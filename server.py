# -*- coding: utf-8 -*-
"""本地 HTTP 服务：REST 接口 + 静态页面。仅监听 127.0.0.1。"""
from __future__ import annotations

import collections
import csv
import difflib
import hashlib
import html
import io
import json
import os
import re
import secrets
import sys
import sqlite3
import stat
import subprocess
import tempfile
import threading
import time
import urllib.parse
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from downloader import DownloadManager
from gb_client import GameBananaClient, GAME_IDS
from nexus_client import (NexusAuthError, NexusClient, NexusError,
                          NexusPremiumRequired, DEFAULT_DOMAIN, parse_nxm, GAME_DOMAINS,
                          safe_download_uri)
from store import (NEXUS_DEFAULT_SORT, NEXUS_SORTS, STATE_LABELS, Store,
                   SecretStorageError, files_sig, iso_utc, normalize_published,
                   sort_files, _safe_ids)
from thumb_cache import (size_url, small_url, image_mime, gb_candidates,
                         cloud_candidates, GB_PROXY_DEFAULT, THUMB_SIZE)
from tasks import TaskBusy, TaskManager
from char_cn_lookup import lookup_char_cn_status
from modulus_client import (request_install_url as modulus_install_url, auth_login as modulus_auth_login, auth_me as modulus_auth_me, auth_logout as modulus_auth_logout, fetch_mod_image_url as modulus_fetch_image_url, fetch_mod_netdisk as modulus_fetch_netdisk)



_SQLITE_MAX_INT = 9223372036854775807


def _path_id(raw) -> int | None:
    """路径里的 mod id：必须是十进制数且能放进 SQLite INTEGER。

    超界整数绑定到 SQLite 会抛 OverflowError，接口会变成 500；这里直接当非法 id。
    """
    s = str(raw or "").strip()
    if not s.isdigit():
        return None
    n = int(s)
    return n if n <= _SQLITE_MAX_INT else None


def _close_edge_app_window(profile: Path) -> None:
    """只关掉本实例 profile（data/app_window）对应的 Edge 窗口，不误伤其它进程。"""
    try:
        from edge_window import close_edge_window
        close_edge_window(profile)
    except Exception:  # noqa: BLE001
        pass


def _cleanup_temp_profiles() -> None:
    """退出时清理本项目自己创建、已无人使用的临时浏览器 profile。"""
    try:
        from temp_profile import cleanup_temp_profiles as _ctp
        n = _ctp(include_unconfirmed_own=True)
        if n:
            print(f"[i] 退出清理：已删除 {n} 个临时浏览器 profile")
    except Exception as e:  # noqa: BLE001
        print(f"[i] 退出清理跳过：{e}")


def _shutdown_after_reply(profile: Path) -> None:
    """先让 /api/shutdown 的响应发完，再关窗口并退出进程。"""
    try:
        _close_edge_app_window(profile)
    finally:
        _cleanup_temp_profiles()
        os._exit(0)


APP_VERSION = "1.54.43"

# 更新清单：Gitee 为主，GitHub（jsDelivr 镜像）与 GitHub raw 为备。
# 任一可达即可更新——Gitee 挂了走 GitHub，GitHub 被墙走 Gitee。
# 缩略图首帧是否由服务端同步抓取：有系统代理时图床快（1~2 秒），
# 没代理时直连 530 图要 30 秒以上，只能 302 让浏览器取小尺寸图。
_HAS_SYSTEM_PROXY = bool(urllib.request.getproxies())


UPDATE_MANIFEST_DEFAULT = "https://gitee.com/white-sugar21/white-sugar-21/raw/master/version.json"
UPDATE_MANIFEST_CANDIDATES = [
    "https://gitee.com/white-sugar21/white-sugar-21/raw/master/version.json",
    "https://cdn.jsdelivr.net/gh/baitang1213/MCMODXZ@main/version.json",
    "https://raw.githubusercontent.com/baitang1213/MCMODXZ/main/version.json",
]


_CHAR_CN_CACHE: dict = {}
_CHAR_CN_PATH = {"wuwa": "wutheringwaves", "zzz": "zzz", "nte": "yh", "silver": "silverpalace", "azur": "ap"}


def _lookup_char_cn(game: str, name: str, force: bool = False) -> dict:
    """BWiki 角色名查询；返回 name/source/failed/error。"""
    return lookup_char_cn_status(game, name, force=force)


def _manifest_urls(override: str = "") -> list:
    """候选清单地址：自定义地址优先，其后追加官方多源（去重保序）。"""
    pool = ([override.strip()] if override and override.strip() else []) + UPDATE_MANIFEST_CANDIDATES
    urls = []
    for u in pool:
        if u and u not in urls:
            urls.append(u)
    return urls


def _vkey(v: str) -> list:
    nums = [int(x) for x in re.findall(r"[0-9]+", str(v)[:32])][:8]
    return (nums + [0] * 8)[:8]


_UPDATE_HOSTS = {"gitee.com", "github.com", "raw.githubusercontent.com", "cdn.jsdelivr.net",
                 "objects.githubusercontent.com", "release-assets.githubusercontent.com", "foruda.gitee.com"}


def _valid_version(v: str) -> bool:
    return bool(re.fullmatch(r"[0-9]+(?:\.[0-9]+){1,3}", str(v or "")))


def _valid_sha256(s: str) -> bool:
    t = (s or "").strip().lower()
    return bool(re.fullmatch(r"[0-9a-f]{64}", t)) and set(t) != {"0"}


def _trusted_update_url(u: str) -> bool:
    try:
        p = urllib.parse.urlsplit(str(u))
        return (p.scheme == "https" and (p.hostname or "").lower() in _UPDATE_HOSTS
                and p.username is None and p.password is None and p.port in (None, 443))
    except Exception:  # noqa: BLE001
        return False


_MOD_IMG_RESOLVE_LOCK = threading.Lock()
_MOD_IMG_RESOLVE_FAIL: dict[tuple[str, int], float] = {}
_MOD_IMG_RESOLVE_INFLIGHT: set[tuple[str, int]] = set()

_MOD_IMG_RETRY_LOCK = threading.Lock()
_MOD_IMG_RETRY_STATE: dict[str, tuple[int, float]] = {}
_MOD_IMG_RETRY_MAX = 2
_MOD_IMG_RETRY_WINDOW = 300.0
_MOD_IMG_RETRY_MAX_KEYS = 2000


def _allow_modulus_force_retry(cache_key: str) -> bool:
    """服务端限制“强制重试”次数，不能只依赖前端最多两次。

    同一个图片缓存键在 300 秒窗口内最多放行 2 次；重复 r=1 或 r=999
    都不会无限绕过负缓存。状态表有硬上限，满时拒绝新键。
    """
    if not cache_key:
        return False
    now = time.time()
    with _MOD_IMG_RETRY_LOCK:
        if len(_MOD_IMG_RETRY_STATE) >= _MOD_IMG_RETRY_MAX_KEYS:
            cutoff = now - _MOD_IMG_RETRY_WINDOW
            for k, (_c, ts) in list(_MOD_IMG_RETRY_STATE.items()):
                if ts < cutoff:
                    _MOD_IMG_RETRY_STATE.pop(k, None)
        existed = cache_key in _MOD_IMG_RETRY_STATE
        count, last = _MOD_IMG_RETRY_STATE.get(cache_key, (0, 0.0))
        if now - last > _MOD_IMG_RETRY_WINDOW:
            count = 0
        if count >= _MOD_IMG_RETRY_MAX:
            return False
        if not existed and len(_MOD_IMG_RETRY_STATE) >= _MOD_IMG_RETRY_MAX_KEYS:
            return False
        _MOD_IMG_RETRY_STATE[cache_key] = (count + 1, now)
        return True


def _modulus_force_retry_grant(want_force: bool, cache_key: str, cands: list[str]) -> bool:
    """先确认有有效候选，再消费额度；无效 ID 不会扩张状态表。"""
    if not want_force or not cache_key or not cands:
        return False
    return _allow_modulus_force_retry(cache_key)


def _modulus_detail_retry_candidates(orig: str) -> list[str]:
    """详情解析后只重试新原图，不重复请求已失败的预览。"""
    return [orig] if orig else []


# ------------------------------------------------------------------ Mod 文件夹补预览图
FIXPREV_LOCK = threading.Lock()
FIXPREV_STATE = {
    "running": False, "cancelled": False, "folder": "", "game": "", "total": 0, "done": 0,
    "fixed": 0, "errors": 0, "skipped": 0, "unmatched": [], "failed": [], "message": "",
    "started_at": 0, "finished_at": 0,
}


def _fixprev_set(**kw) -> None:
    with FIXPREV_LOCK:
        FIXPREV_STATE.update(kw)


def _fixprev_snapshot() -> dict:
    with FIXPREV_LOCK:
        d = dict(FIXPREV_STATE)
        d.setdefault("skipped", 0)
        full = list(FIXPREV_STATE.get("unmatched") or [])
        d["unmatched"] = full[-200:]
        d["unmatched_total"] = len(full)      # 明细只回传最后 200 条，计数用全量
        failed = list(FIXPREV_STATE.get("failed") or [])
        d["failed"] = failed[-200:]
        d["failed_total"] = len(failed)
        return d


_TAG_UNITS = (r"(?:k|p|i|fps|bit|hz|f|beta|alpha|preview|demo|test|free|paid|update|fix|"
              r"hotfix|patch|final|build|ver|version|测试|正式|更新|修复|汉化|版)")
# 只剥“纯版本/规格”方括号：原来的 [^\]\)】）]* 太贪，会把 [2B]（角色名）整段吃掉，
# 归一化后只剩 outfit，匹配直接失准。
_VERSION_BRACKET = re.compile(
    rf"[\[\(【（]\s*v?\d+(?:\.\d+)*(?:\s*{_TAG_UNITS})?\s*[\]\)】）]", re.I)
_TAG_BRACKET = re.compile(
    r"[\[\(【（]\s*(?:beta|alpha|free|paid|付费|免费|测试|正式|更新|version|ver)"
    r"[^\]\)】）]*[\]\)】）]", re.I)


def _norm_name(s: str) -> str:
    s = str(s or "").lower()
    s = re.sub(r"^(disabled_|disbaled_)", "", s)
    s = re.sub(r"^序列\d+[-_ ]*", "", s)
    # 去掉常见版本/发布标签，但保留 [CHROMA]、[2B] 这类有区分度的标签
    s = _VERSION_BRACKET.sub("", s)
    s = _TAG_BRACKET.sub("", s)
    s = re.sub(r"(?:^|[-_ ])v?\d+(?:\.\d+)+\s*$", "", s, flags=re.I)
    return re.sub(r"[^0-9a-z\u4e00-\u9fff]+", "", s)


def _lcs_len(a: str, b: str) -> int:
    """最长公共子串长度（名字都很短，DP 足够快）。"""
    if len(a) > len(b):
        a, b = b, a
    best = 0
    prev = [0] * (len(b) + 1)
    for i in range(1, len(a) + 1):
        cur = [0] * (len(b) + 1)
        ai = a[i - 1]
        for j in range(1, len(b) + 1):
            if ai == b[j - 1]:
                cur[j] = prev[j - 1] + 1
                if cur[j] > best:
                    best = cur[j]
        prev = cur
    return best


def _anagram_key(s: str) -> str:
    """字符排序键；名字不足 10 个字符时返回空串（那种名字不参与词序匹配）。"""
    return "".join(sorted(s)) if len(s) >= 10 else ""


def _name_match_score(a: str, b: str, ka: str | None = None, kb: str | None = None) -> int:
    """两个已归一化名字的相似度。

    ka/kb 可选：调用方预先算好的 `_anagram_key`。批量匹配时预算好，避免每一对
    都做两次 sorted()——上万个 Mod 乘上百个文件夹时那是主要开销。
    """
    if not a or not b:
        return 0
    if a == b:
        return 1000
    shorter, longer = (a, b) if len(a) <= len(b) else (b, a)
    if len(shorter) < 4:
        return 0
    if len(shorter) >= 10:
        if ka is None:
            ka = _anagram_key(a)
        if kb is None:
            kb = _anagram_key(b)
        if ka and kb and ka == kb:
            # 词序不同的同一名称（如 phrolovabloodyrose / bloodyrosephrolova）
            return 950
    if len(shorter) >= 6 and shorter in longer:
        # 包含但比例过低时继续走前缀规则，不能直接判 0；
        # shorter 太短（mod / mod1 / new 这类泛名）不参与，否则会配到毫不相干的 Mod。
        ratio = len(shorter) / max(1, len(longer))
        if ratio >= 0.45:
            return 800 + min(len(shorter), 60)
    # 长公共片段也算同名：文件夹名常带作者前缀/后缀，
    # 如 Levi_AnnaDemonQ_Demo 对应 Anna: Demon Queen（公共段 annademonq）。
    # 要求公共段至少 10 字且覆盖较短名字的 60%，否则“只共享 nocturne 这类词”会误配。
    if len(shorter) >= 10 and any(shorter[i:i + 10] in longer
                                 for i in range(len(shorter) - 9)):
        lcs = _lcs_len(shorter, longer)
        if lcs >= 10 and lcs / len(shorter) >= 0.6:
            return 720 + min(len(shorter), 40)
    p = 0
    for x, y in zip(shorter, longer):
        if x != y:
            break
        p += 1
    if p == len(shorter) and len(shorter) >= 6:
        # 整个短名就是长名的开头（目录名 = 中文名 + 英文括注）：强证据
        return 820 + min(len(shorter), 60)   # 高于普通前缀(≈710)但低于词序变体 950，别抢父目录消歧
    if p >= 6 and p / max(1, len(shorter)) >= 0.7:
        # 满足前缀规则就应能过 700 门槛；否则规则实际会退化成“前缀 25 字符”
        return 700 + min(p, 40) * 2
    # 拼写差异较大但整体很像：去掉尾部的 v2/fix 等版本词后做模糊相似度
    # （如 archkeeperv2fix → archkeeper ↔ Ark-ShoreKeeper）
    fa = re.sub(r"(?:v\d*|version\d*|fix|final|update|patch|new|rev\d*)+$", "", a)
    fb = re.sub(r"(?:v\d*|version\d*|fix|final|update|patch|new|rev\d*)+$", "", b)
    fs, fl = (fa, fb) if len(fa) <= len(fb) else (fb, fa)
    if len(fs) >= 6:
        ratio = difflib.SequenceMatcher(None, fs, fl).ratio()
        if ratio >= 0.75:
            return 700 + int((ratio - 0.7) * 1000)
    return 0


_WORD_STOP = {
    "mod", "mods", "pak", "paks", "sig", "ucas", "utoc", "json", "ini", "txt", "png", "jpg",
    "jpeg", "bmp", "webp", "gif", "preview", "main", "content", "data", "textures", "meshes",
    "material", "materials", "blueprint", "blueprints", "files", "readme", "disabled", "default",
    "tags", "qaqm", "dx12", "mod存放", "jasm", "modconfig",
    "components", "blend", "index", "position", "vector", "color", "texcoord",
    "shapekeyoffset", "shapekeyvertexid", "shapekeyvertexoffset",
    "blendremapforward", "blendremapreverse", "blendremapvertexvg", "keystroke",
}


def _name_words(text: str) -> set:
    """把名字/文件名拆成有区分度的词（≥4 字符，去通用词）。"""
    out = set()
    for w in re.split(r"[^0-9a-z\u4e00-\u9fff]+", str(text or "").lower()):
        if len(w) >= 4 and w not in _WORD_STOP:
            out.add(w)
    return out


def _dir_signature_words(d: str) -> set:
    """候选目录的“签名词”：目录名 + 上两级父目录名 + 本层/一层子目录文件名（pak 名常含作者/Mod 名）。"""
    words = _name_words(os.path.basename(d.rstrip("/\\")))
    try:
        _p = Path(d)
        for _ in range(2):
            _p = _p.parent
            if not _p.name:
                break
            words |= _name_words(_p.name)
    except OSError:
        pass
    try:
        base = Path(d)
        for f in base.iterdir():
            if f.is_file():
                words |= _name_words(f.stem)
            elif f.is_dir():
                words |= _name_words(f.name)      # 子目录名常就是 Mod 名（Galbrena_to_Labilu）
                for sub in list(f.iterdir())[:40]:
                    if sub.is_file():
                        words |= _name_words(sub.stem)
    except OSError:
        pass
    return words


def _word_match(w: str, t: str) -> bool:
    """两个词是否算同一个（允许前缀与轻微拼写错误，如 chiristmaseve ↔ christmas）。"""
    if w == t:
        return True
    if len(w) < 4 or len(t) < 4:
        return False
    if (w.startswith(t) or t.startswith(w)) and min(len(w), len(t)) >= 4:
        return True
    return (len(w) >= 6 and len(t) >= 6
            and difflib.SequenceMatcher(None, w, t).ratio() >= 0.8)


def _score_word_overlap(a: set, b: set) -> int:
    """共享词打分：至少 2 个词、且最长匹配词 ≥6 字符才算数；返回匹配词长度之和。"""
    if not a or not b:
        return 0
    matched = set()
    for w in b:
        for t in a:
            if _word_match(w, t):
                matched.add(w)
                break
    if len(matched) < 2:
        return 0
    if max(len(w) for w in matched) < 6:
        return 0
    return sum(len(w) for w in matched)


def _score_strong_exact_word(a: set, b: set) -> int:
    """单个精确相等的强特征词（≥8 字符）得分；用于泛目录名下的唯一长词兜底。"""
    if not a or not b:
        return 0
    common = a & b
    longest = max((len(w) for w in common), default=0)
    return longest if longest >= 8 else 0


def _pick_preview_match(scored: list, parent_scored: list):
    """优先唯一高分目录名；目录名并列时再用父目录名消歧。"""
    def _top(items):
        items = sorted(items, key=lambda x: x[0], reverse=True)
        if not items:
            return None
        if len(items) > 1 and items[1][0] >= items[0][0] - 80:
            return None
        return items[0]
    return _top(scored) or _top(parent_scored)


def _osp(p: str) -> str:
    """Windows 长路径：绝对路径超过 240 字符时加 \\\\?\\ 前缀。

    Windows 默认可执行程序不带 longPathAware 清单时，超过 MAX_PATH(260) 的
    目录 os.walk/open 直接失败，深层的 Mod 会“凭空消失”；加上前缀就能读写。
    """
    if os.name != "nt":
        return p
    ap = os.path.abspath(p)
    if ap.startswith("\\\\?\\") or len(ap) < 240:
        return ap
    if ap.startswith("\\\\"):                # UNC 共享要写成 \\?\UNC\server\share\…
        return "\\\\?\\UNC\\" + ap[2:]
    return "\\\\?\\" + ap


def _ps_folder_script(init: str = "") -> str:
    """PowerShell 原生文件夹选择框脚本（单引号转义成两个单引号）。"""
    safe = str(init or "").replace("'", "''")
    return ("$ErrorActionPreference='Stop';"
            "$shell=New-Object -ComObject Shell.Application;"
            f"$f=$shell.BrowseForFolder(0,'选择 Mod 文件夹',0x0001,'{safe}');"
            "if($f -eq $null){''}else{$f.Self.Path}")


def _pick_folder_powershell(init: str = "") -> str | None:
    """不依赖系统 Python 的文件夹选择：PowerShell + Shell.Application。

    选中返回绝对路径，用户取消返回 ""，PowerShell 不可用返回 None。
    """
    if os.name != "nt":
        return None
    try:
        r = subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
             "-Command", _ps_folder_script(init)],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=900,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except Exception:  # noqa: BLE001
        return None
    lines = [ln.strip() for ln in (r.stdout or "").splitlines() if ln.strip()]
    if not lines:
        return ""
    pth = os.path.normpath(lines[-1])
    return pth if os.path.isdir(pth) else ""


def _folder_fingerprints(files) -> set:
    """把浏览器给的 (webkitRelativePath, size) 变成可比对的指纹集合。

    浏览器给的是「选中的文件夹名/子路径」，而评分用的是相对候选目录的 relpath
    （不含文件夹名）——不补这一层指纹永远对不上，同名文件夹就没法消歧。
    入参不是列表（如字符串）、元素不是对象时直接跳过，别让接口 500。
    """
    out: set = set()
    if not isinstance(files, (list, tuple)):
        return out
    for f in files[:150]:
        if not isinstance(f, dict):
            continue
        try:
            sz = int(f.get("s") or 0)
        except (TypeError, ValueError):
            continue
        raw = str(f.get("p") or "").replace("/", "\\").strip("\\").lower()
        if not raw:
            continue
        out.add((raw, sz))
        if "\\" in raw:                     # 去掉第一段（选中的文件夹名）
            out.add((raw.split("\\", 1)[1], sz))
    return out


def _score_folder(dd: str, picked: set) -> int:
    """候选目录里能对上 (相对路径, 大小) 的文件数；越多越像用户选的那个目录。"""
    if not picked:
        return 0
    sc, cnt = 0, 0
    for dp, _dns, fns in os.walk(dd):
        cnt += 1
        if cnt > 4000:
            break
        for fn in fns:
            full = os.path.join(dp, fn)
            try:
                sz = os.path.getsize(full)
            except OSError:
                continue
            if (os.path.relpath(full, dd).lower(), sz) in picked:
                sc += 1
    return sc


def _walk_find_dir(root: str, name_l: str, skip: set, max_dirs: int = 200000,
                   deadline: float | None = None) -> list[str]:
    """在 root 下找名字等于 name_l 的目录（深度≤5、目录数受限、可设总时限）。

    没有时限时，扫整个盘可能跑几分钟，而 HTTP 线程是单线程的、前端只等 90 秒——
    超时后用户只会看到失败。这里把预算交出去，到时限就带着已找到的返回。
    """
    hits: list[str] = []
    if not name_l:
        return hits
    base = _osp(root)
    cnt = 0
    for dirpath, dirnames, _fns in os.walk(base):
        cnt += 1
        if deadline is not None and time.time() > deadline:
            dirnames[:] = []
            break
        rel = dirpath[len(base):]
        if len(rel.split(os.sep)) > 5:
            dirnames[:] = []
            continue
        dirnames[:] = [x for x in dirnames
                       if not x.startswith(("$", ".")) and x.lower() not in skip]
        if cnt > max_dirs:              # 到量后只收窄、不立刻结束（同层兄弟还能看到）
            dirnames[:] = []
        if os.path.basename(dirpath).rstrip("\\/").lower() == name_l:
            hits.append(dirpath)
    return hits


def _has_preview_file(folder: str) -> bool:
    try:
        base = _osp(folder)
        for name in os.listdir(base):
            low = name.lower()
            if not (low.startswith("preview.") and low.endswith((".png", ".jpg", ".jpeg", ".jfif", ".webp", ".gif", ".bmp", ".avif"))):
                continue
            try:
                fp = os.path.join(base, name)
                if os.path.getsize(fp) < 16:
                    continue
                with open(fp, "rb") as f:
                    head = f.read(32)
                if image_mime(head):
                    return True
            except OSError:
                continue
    except OSError:
        pass
    return False


def _ancestor_has_preview(folder: str, root: str) -> bool:
    """父目录已有预览图时跳过嵌套变体。

    只检查选择目录内部的父级；选择目录本身往往只是“装 Mod 的文件夹”，
    那里放一张封面图不代表所有子 Mod 都已有预览，不能因此全部跳过。
    """
    cur = os.path.abspath(folder)
    root = os.path.abspath(root)
    while True:
        parent = os.path.dirname(cur)
        if parent == cur:
            return False
        if os.path.normcase(parent) == os.path.normcase(root):
            return False                    # 走到选择目录就停，不把容器自己算进去
        try:
            if os.path.commonpath([root, parent]) != root:
                return False                # 越出选择目录
        except ValueError:
            return False
        if _has_preview_file(parent):
            return True
        cur = parent


ARCHIVE_EXTS = (".zip", ".rar", ".7z")
# 真正能单独说明“这是 Mod”的文件；.dll/.asi/.lua 太常见（普通程序目录里到处都有），
# 单独出现不算 Mod，必须和 mod.ini/enabled.txt/main.lua/pak 之类同时出现。
STRONG_MOD_EXTS = (".pak", ".ucas", ".utoc", ".bundle", ".assets")
CODE_MOD_EXTS = (".dll", ".asi", ".lua")
SOLID_MOD_EXTS = tuple(e for e in STRONG_MOD_EXTS if e not in ARCHIVE_EXTS)
WEAK_MOD_EXTS = (".hlsl", ".buf", ".dds", ".ib")
MOD_FILE_EXTS = STRONG_MOD_EXTS + WEAK_MOD_EXTS


UE_WRAPPER_DIRS = ("paks", "~mods", "content")
_ROOT_MARKERS = ("mod.ini", "mod.json", ".jasm_modconfig.json", "d3dx.ini")


def _has_root_marker(d: str) -> bool:
    """目录自身带显式 Mod 标记时，它就是根，不该再按包装目录名往上爬。"""
    try:
        low = {n.lower() for n in os.listdir(d)}
    except OSError:
        return False
    return any(m in low for m in _ROOT_MARKERS)


def _mod_root_for_candidate(dp: str, root: str | None = None) -> str:
    """Content/Paks/~mods 之类深层 Mod 文件，向上找回 Mod 根目录（不得越出选择目录）。

    UE 游戏常见 `Mod\\Content\\Paks\\xxx.pak`，也有 `Mod\\~mods\\xxx.pak`；
    预览图应该落在 Mod 根，而不是 Paks/~mods 这些加载目录里。
    但目录自己带 mod.ini/.JASM_ModConfig.json/d3dx.ini 时，它就是根：
    名字恰好叫 Content 的 Mod 不能被一路爬到上一级去。
    """
    p = Path(dp)
    while (p.name.lower() in UE_WRAPPER_DIRS and p.parent.name
           and not _has_root_marker(str(p))):
        p = p.parent
    cand = str(p) if str(p) not in ("", ".") else dp
    if root:
        try:
            r = os.path.abspath(root)
            c = os.path.abspath(cand)
            if os.path.commonpath([r, c]) != r:
                return dp
        except ValueError:
            return dp
    return cand


def _is_drive_root(path: str) -> bool:
    """判断是不是磁盘根（E:\\ 或 \\\\server\\share）。扫描整盘只会到处误判，直接拒绝。"""
    p = str(path or "").strip()
    if not p:
        return False
    try:
        ap = os.path.abspath(p)
    except (OSError, ValueError):
        return False
    drive, rest = os.path.splitdrive(ap)
    return bool(drive) and rest.strip("\\/") == ""


def _iter_missing_preview_dirs(root: str, stats: dict | None = None, should_stop=None,
                               max_dirs: int = 30000, max_seconds: float = 15.0):
    """扫描 Mod 根目录。

    JASM/XXMI 的 Mod 根目录通常有 `.JASM_ModConfig.json`，其下才是
    Meshes/Textures/可选变体等内部目录；遇到根目录后不再向下把子目录
    误当成独立 Mod。也识别常见 UE/Unity/插件/3Dmigoto 文件格式。

    stats 可选，用于回填扫描统计（archives 顶层未解压压缩包数、
    mods_seen 识别到的 Mod 根目录数），供完成提示区分“都已有预览”
    和“一个 Mod 都没找到”。
    """
    root = os.path.abspath(root)
    stats = stats if stats is not None else {}
    seen: set[str] = set()
    found: list[str] = []
    blocked_roots: list[str] = []
    archive_only_keys: set[str] = set()     # 只因压缩包被判成 Mod 的目录
    root_selected = False                   # 选择目录自己就是 Mod 根

    def _onerr(e: OSError) -> None:
        # 默认 os.walk 会把读不了的子目录直接吞掉，用户只看到“补齐 0 个”；
        # 这里记下来，完成提示里能说清是路径过长还是没权限。
        stats["scan_errors"] = int(stats.get("scan_errors") or 0) + 1
        if "scan_error_sample" not in stats:
            stats["scan_error_sample"] = f"{getattr(e, 'filename', '') or ''}: {e}"

    scanned = 0
    deadline = (time.time() + max_seconds) if max_seconds else None
    for dp, dns, fns in os.walk(_osp(root), onerror=_onerr):
        if should_stop is not None and should_stop():
            # 取消要能尽快生效：目录树很大时，扫描本身就可能跑很久
            stats["scan_stopped"] = True
            return
        scanned += 1
        if (max_dirs and scanned > max_dirs) or (deadline is not None and time.time() > deadline):
            # 选到整盘/游戏目录时，别无限扫下去；已经找到的候选仍然要处理
            stats["scan_truncated"] = True
            break
        if dp.startswith("\\\\?\\"):
            dp = dp[4:]
        absdp = os.path.normcase(os.path.abspath(dp))
        if any(absdp == b or absdp.startswith(b + os.sep) for b in blocked_roots):
            dns[:] = []
            continue
        rel = os.path.relpath(dp, root)
        depth = 0 if rel == "." else len(rel.split(os.sep))
        if depth > 8:
            dns[:] = []
            # 太深的目录不再往下找，但要记一笔：否则用户只看到“补齐 0 个”，
            # 根本不知道是层级太深还是目录里没 Mod。
            stats["too_deep"] = int(stats.get("too_deep") or 0) + 1
            continue
        dns[:] = sorted((d for d in dns if not d.startswith((".", "$"))), key=str.lower)
        if depth == 1 and os.path.basename(dp).lower() == "~mods":
            # 选择目录下的 ~mods 是“共享加载目录”，不是某个 Mod 的根；
            # 否则 _mod_root_for_candidate 会一路爬到选择目录，把整个目录当成一个
            # Mod 剪掉，子 Mod 一个都扫不到。继续往下扫即可。
            continue
        low = [f.lower() for f in fns if f.lower() not in ("desktop.ini", "thumbs.db")]
        # 3Dmigoto/XXMI 的 Mod 根靠 d3dx.ini 认定：贴图和 hlsl 都在子目录里，
        # 只看扩展名会把根误判到 Mod\Textures 上，预览图就落错地方了。
        is_root_marker = ".jasm_modconfig.json" in low or "d3dx.ini" in low
        has_solid = any(f.endswith(SOLID_MOD_EXTS) for f in low)
        has_archive = any(f.endswith(ARCHIVE_EXTS) for f in low)
        has_weak = any(f.endswith(WEAK_MOD_EXTS) for f in low)
        # 只有「png + 1.ini + draw_2d.hlsl」的按键说明目录（Toggles Preview 之类）
        # 不是 Mod：弱证据必须真带贴图/几何数据，单有 .ini 不算。
        weak_ok = has_weak and (
            any(f.endswith(".buf") or f.endswith(".ib") for f in low)   # 几何/索引数据
            or sum(1 for f in low if f.endswith(".dds")) >= 2
        )
        # .dll/.asi/.lua 单凭自己不算 Mod：普通程序目录里到处都是（整盘扫会误判几十个）。
        # 只有和 mod.ini/mod.json/enabled.txt/main.lua/pak 之类同时出现才认。
        code_ok = any(f.endswith(CODE_MOD_EXTS) for f in low) and (
            "enabled.txt" in low or "main.lua" in low or "mod.ini" in low
            or "mod.json" in low or is_root_marker or has_solid)
        if depth == 0:
            # 选择目录一般只是“装 Mod 的文件夹”：里面躺着几个没解压的压缩包
            # 不能把整个目录当成一个 Mod，否则会把所有子 Mod 一起剪掉。
            if has_archive:
                stats["archives"] = stats.get("archives", 0) + sum(
                    1 for f in low if f.endswith(ARCHIVE_EXTS))
            has_mod = (is_root_marker or "mod.ini" in low or "mod.json" in low
                       or has_solid or code_ok or weak_ok)
        else:
            has_mod = (is_root_marker or "mod.ini" in low or "mod.json" in low
                       or has_solid or code_ok or has_archive or weak_ok)
        if has_mod:
            cand = _mod_root_for_candidate(dp, root)
            stats["mods_seen"] = stats.get("mods_seen", 0) + 1
            key = os.path.normcase(os.path.abspath(cand))
            at_root = key == os.path.normcase(os.path.abspath(root))
            # 只靠压缩包认出来的目录是弱证据：里面可能还装着真正的 Mod，
            # 不能像真 Mod 根那样把子树剪掉。
            archive_only = bool(has_archive) and not (
                is_root_marker or "mod.ini" in low or "mod.json" in low
                or has_solid or code_ok or weak_ok)
            if depth == 0:
                # 用户直接选中的就是一个 Mod（JASM/3dmigoto/pak）：它是权威根，
                # 内部 Textures/Content 不该再被当成独立 Mod。
                root_selected = True
            if archive_only and depth > 0:
                archive_only_keys.add(key)
            if depth == 0 or (not at_root and not archive_only):
                blocked_roots.append(key)
            if key not in seen:
                seen.add(key)
                found.append(cand)
            if depth == 0 or (not at_root and not archive_only):
                dns[:] = []                 # Mod 内部目录不是独立 Mod
            # 只有“从子目录一路爬回选择目录”的候选才不剪枝：选择目录里可能还
            # 装着别的 Mod，等全部扫完再按“里面有没有别的 Mod”决定去留。
            continue
    rk = os.path.normcase(os.path.abspath(root))
    if archive_only_keys:
        # 压缩包目录里还扫到了别的 Mod → 它只是“装压缩包的文件夹”，让位给真 Mod
        def _has_child(k: str) -> bool:
            return any(os.path.normcase(os.path.abspath(c)) != k
                       and os.path.normcase(os.path.abspath(c)).startswith(k + os.sep)
                       for c in found)
        drop = {k for k in archive_only_keys if _has_child(k)}
        if drop:
            found = [c for c in found if os.path.normcase(os.path.abspath(c)) not in drop]
    if not root_selected:
        others = [c for c in found if os.path.normcase(os.path.abspath(c)) != rk]
        if others:
            # 选择目录只是个容器：它自己那条候选要丢掉，否则会把所有子 Mod 挤掉
            found = others
    deduped = _drop_nested_mod_dirs(found, root)
    stats["mods_found"] = len(deduped)
    for cand in deduped:
        if not _has_preview_file(cand) and not _ancestor_has_preview(cand, root):
            yield cand


def _drop_nested_mod_dirs(cands: list[str], root: str) -> list[str]:
    """同一 Mod 可能从多个子目录被识别（如 Textures 与 Content/Paks）。

    只保留最上层的根目录，避免同一个 Mod 被补两张预览图；结果与遍历顺序无关。
    """
    keep: list[tuple[str, str]] = []
    for c in cands:
        nc = os.path.normcase(os.path.abspath(c))
        if any(nc == k or nc.startswith(k + os.sep) for k, _ in keep):
            continue                        # 已有更上层的 Mod 根
        keep = [(k, p) for k, p in keep if not k.startswith(nc + os.sep)]
        keep.append((nc, c))
    return [p for _, p in keep]


def _write_preview_file(d: str, data: bytes, mime: str) -> str:
    """原子写入 preview.*；目标已存在则跳过，绝不覆盖。

    临时文件用 mkstemp 排他创建；硬链接失败时在 Windows 用同目录 os.rename
    原子发布，目标已存在则跳过，绝不留半成品到最终路径。
    """
    if _has_preview_file(d):
        return "skip"
    dd = _osp(d)
    # 0 字节/HTML 的“preview.*”不是有效图片：改名留档，避免阻塞补图
    try:
        for name in os.listdir(dd):
            low = name.lower()
            if low.startswith("preview.") and low.endswith((".png", ".jpg", ".jpeg", ".jfif", ".webp", ".gif", ".bmp", ".avif")):
                src = os.path.join(dd, name)
                try:
                    os.replace(src, src + ".invalid")
                except OSError:
                    pass
    except OSError:
        pass
    ext = {"image/png": ".png", "image/webp": ".webp", "image/gif": ".gif",
           "image/bmp": ".bmp", "image/avif": ".avif"}.get(mime, ".jpg")
    target = Path(dd, "preview" + ext)
    fd, tmp_name = tempfile.mkstemp(dir=dd, prefix=".preview-", suffix=".part")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        try:
            os.link(tmp, target)             # 已存在则失败，绝不覆盖用户刚补的预览图
        except FileExistsError:
            return "skip"
        except OSError:
            # 硬链接不可用时，Windows 的 os.rename 是原子移动且目标存在时失败；
            # 不要先创建最终 preview 再写，否则断电会留下被扫描误认的半成品。
            if os.name != "nt":
                raise OSError("hardlink unavailable and atomic rename is unsupported")
            try:
                os.rename(tmp, target)
            except FileExistsError:
                return "skip"
            except OSError:
                if target.exists():
                    return "skip"
                raise
            return "ok"
        return "ok"
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass


def _preferred_game(dirs: list, name_games: dict) -> str:
    """按“名字只属于一个游戏”的文件夹投票，返回有明确多数的游戏；没有就返回空串。

    自动匹配不再选游戏，同名 Mod 跨游戏时会产生并列；只有同一批目录里
    至少两个文件夹稳定指向同一游戏、且明显多于其它游戏时才拿来消歧。
    """
    votes: dict[str, int] = {}
    for d in dirs:
        games = name_games.get(_norm_name(os.path.basename(d)))
        if games and len(games) == 1:
            g = next(iter(games))
            votes[g] = votes.get(g, 0) + 1
    if not votes:
        return ""
    top_g, top_n = max(votes.items(), key=lambda kv: kv[1])
    second = max((n for g, n in votes.items() if g != top_g), default=0)
    if top_n >= 2 and top_n > second:
        return top_g
    return ""


def _handle_fixprev_start(ctx, folder) -> tuple[int, dict]:
    """补预览接口的启动逻辑，返回 (状态码, 响应体)。

    先确认能启动成功再记 prev_folder：任务正忙/正在取消时被 409 顶回来的请求，
    不能把用户已经保存的 Mod 目录改掉（否则设置里会指向一个没跑过的目录）。
    """
    folder = str(folder or "").strip()
    if not folder or not os.path.isdir(folder):
        return 400, {"error": "请选择有效的 Mod 文件夹"}
    if _is_drive_root(folder):
        return 400, {"error": "不要直接选整个磁盘：请选具体的 Mod 文件夹（例如 E:\\mod存放）"}
    if not _start_fix_previews(ctx, folder, "auto"):
        snap = _fixprev_snapshot()
        why = ("正在取消上一个补预览图任务，请稍候再试" if snap.get("cancelled")
               else "补预览图任务正在运行")
        return 409, {"error": why, **snap}
    try:
        ctx.store.set_meta("prev_folder", folder[:1000])
        ctx.store.set_meta("prev_game", "auto")
    except Exception:  # noqa: BLE001  记设置失败不该影响已经起来的任务
        pass
    return 202, {"started": True, **_fixprev_snapshot()}


def _cancel_fix_previews() -> bool:
    """请求取消当前任务；worker 会在下一个目录前停下，并写回“已取消”状态。

    取消后 `cancelled` 保持 True 直到 worker 收尾，期间不允许启动新任务，
    否则旧 worker 的收尾会覆盖新任务的计数。
    """
    with FIXPREV_LOCK:
        if not FIXPREV_STATE.get("running"):
            return False
        FIXPREV_STATE.update({"running": False, "cancelled": True, "message": "正在取消…"})
        return True


def _start_fix_previews(ctx, folder: str, game: str = "auto") -> bool:
    game = game if game in GAME_IDS else "auto"
    with FIXPREV_LOCK:
        if FIXPREV_STATE.get("running") or FIXPREV_STATE.get("cancelled"):
            return False
        FIXPREV_STATE.update({
            "running": True, "cancelled": False, "folder": folder, "game": game,
            "total": 0, "done": 0,
            "fixed": 0, "errors": 0, "skipped": 0, "unmatched": [], "failed": [],
            "message": "准备中…",
            "started_at": int(time.time()), "finished_at": 0,
        })

    def work() -> None:
        try:
            if game in GAME_IDS:
                rows = ctx.store._conn().execute(
                    "SELECT id,name,thumb,game FROM mods "
                    "WHERE game=? AND thumb IS NOT NULL AND thumb!='' ",
                    (game,)).fetchall()
            else:
                rows = ctx.store._conn().execute(
                    "SELECT id,name,thumb,game FROM mods "
                    "WHERE thumb IS NOT NULL AND thumb!='' ").fetchall()
            mods = []
            name_games: dict[str, set] = {}
            for row in rows:
                mid, name, thumb = int(row[0]), str(row[1] or ""), str(row[2] or "")
                if not thumb:
                    continue
                nname = _norm_name(name)
                g = str(row[3] or "") if len(row) > 3 else ""
                mods.append((mid, name, thumb, nname, g, _anagram_key(nname)))
                if nname:
                    name_games.setdefault(nname, set()).add(g)
            stats: dict = {}
            dirs = list(_iter_missing_preview_dirs(
                folder, stats, lambda: not FIXPREV_STATE.get("running")))
            _fixprev_set(total=len(dirs), message=f"找到 {len(dirs)} 个待补目录")
            fixed = errors = skipped = done = 0
            unmatched = []
            failed = []
            min_score = 700
            # 自动匹配时同名 Mod 可能横跨多个游戏而并列；用本目录里“名字唯一归属某游戏”
            # 的文件夹投票，形成明确多数时用作消歧依据（没有明确多数就仍算未匹配）。
            prefer = _preferred_game(dirs, name_games)
            mod_words = {m[0]: _name_words(m[1]) for m in mods}
            guessed = 0
            jobs: list[tuple[int, str, list, bool]] = []
            for idx, d in enumerate(dirs, 1):
                if not FIXPREV_STATE.get("running"):
                    break
                if _has_preview_file(d) or _ancestor_has_preview(d, folder):
                    skipped += 1
                    done = idx
                    _fixprev_set(done=done, skipped=skipped, message=f"匹配 {idx}/{len(dirs)}…")
                    continue
                base = _norm_name(os.path.basename(d))
                parent = _norm_name(os.path.basename(os.path.dirname(d)))
                scored = []
                parent_scored = []
                # 父目录名只接受“强信号”消歧：容器常叫 mods / outfits / skins 这类泛词，
                # 它们和某些 Mod 名能凑出 800 分左右的包含关系（mods→modsign、
                # outfits→zeromrpgoutfits），拿它配图就会把图写错。
                parent_ok = len(parent) >= 8
                base_key = _anagram_key(base)
                parent_key = _anagram_key(parent)
                for mid, name, thumb, nname, g, nkey in mods:
                    base_score = _name_match_score(base, nname, base_key, nkey)
                    if base_score >= min_score:
                        scored.append((base_score, mid, name, thumb, g))
                    if parent_ok:
                        parent_score = _name_match_score(parent, nname, parent_key, nkey)
                        if parent_score >= 900:
                            parent_scored.append((parent_score, mid, name, thumb, g))

                best = _pick_preview_match(scored, parent_scored)
                used_prefer = False
                # 父目录名与库里某个 Mod 精确同名（如 ZANI CASUAL）时，子目录是同包的变体
                # （zani top/bottom/menu/alt…），优先用父包唯一的预览，别被“Zani - Bottom Heavy”这类名字拐跑
                parent_exact = []
                if parent:
                    parent_exact = [(1000, mid, name, thumb, g)
                                    for mid, name, thumb, nname, g, nkey in mods
                                    if nname == parent]
                if len(parent_exact) == 1 and (not best or best[0] < 900):
                    best = parent_exact[0]
                if not best and prefer:
                    best = _pick_preview_match(
                        [x for x in scored if x[4] == prefer],
                        [x for x in parent_scored if x[4] == prefer])
                    used_prefer = bool(best)
                if not best:
                    # 目录名太泛（如 lingerie）但里面的 pak 文件名常带作者/Mod 名：
                    # 用“目录+文件名”的签名词再匹配一次（Zankou_Lingerie_Nighty_P → Zankou Lingerie Outfit）
                    dw = _dir_signature_words(d)
                    if dw:
                        # 先看单个强特征词的精确匹配（≥8 字符，如 yourbride）：
                        # 泛词组合（Ashley+Outfit）可能命中很多同名角色 Mod，不能压过唯一长词
                        strong = []
                        for mid, name, thumb, nname, g, nkey in mods:
                            longest = _score_strong_exact_word(dw, mod_words.get(mid) or set())
                            if longest:
                                strong.append((longest, mid, name, thumb, g))
                        strong.sort(key=lambda x: x[0], reverse=True)
                        if strong and (len(strong) == 1
                                       or strong[1][0] <= strong[0][0] * 0.6):
                            best = strong[0]
                            used_prefer = False
                    if not best and dw:
                        wscored = []
                        for mid, name, thumb, nname, g, nkey in mods:
                            sc = _score_word_overlap(dw, mod_words.get(mid) or set())
                            if sc >= 12:
                                wscored.append((sc, mid, name, thumb, g))
                        wscored.sort(key=lambda x: x[0], reverse=True)
                        if wscored and (len(wscored) == 1 or wscored[1][0] <= wscored[0][0] * 0.6):
                            best = wscored[0]
                            used_prefer = False
                # 必须唯一高置信：并列或与第二名太接近时列为未匹配，绝不静默写错图
                if not best:
                    unmatched.append(d)
                    done = idx
                    _fixprev_set(done=done, unmatched=unmatched, message=f"匹配 {idx}/{len(dirs)}…")
                    continue
                _, mid, name, thumb, _g = best
                # 预览优先用 530 档（通常几十 KB）；失败再回退原图。
                raw_proxy = ctx.store.get_meta("gb_proxy_base")
                if raw_proxy is None:
                    raw_proxy = GB_PROXY_DEFAULT
                urls = []
                for u in (size_url(thumb, THUMB_SIZE), size_url(thumb, "orig")):
                    for c in gb_candidates(str(raw_proxy or ""), u):
                        if c and c not in urls:
                            urls.append(c)
                if ctx.thumbs and urls:
                    jobs.append((idx, d, urls, used_prefer))
                else:
                    errors += 1
                    failed.append(d)
                    done = idx
            # 下载是真正的瓶颈（图床单张 2~5 秒），用有限并发跑；
            # 取消后不再提交新任务，已发出的最多等它们跑完。
            if jobs:
                from concurrent.futures import ThreadPoolExecutor, as_completed

                def _fetch(urls):
                    try:
                        return ctx.thumbs.fetch_bytes(urls, timeout=30.0, attempts=2)
                    except Exception:  # noqa: BLE001
                        return None

                finished_jobs = 0
                workers = max(1, min(4, len(jobs)))
                with ThreadPoolExecutor(max_workers=workers) as ex:
                    inflight: dict = {}
                    pending = iter(jobs)

                    def _submit_next() -> bool:
                        for job in pending:
                            if not FIXPREV_STATE.get("running"):
                                return False
                            jidx, jd, jurls, jpref = job
                            inflight[ex.submit(_fetch, jurls)] = (jidx, jd, jpref)
                            return True
                        return False

                    for _ in range(workers):
                        if not _submit_next():
                            break
                    while inflight:
                        fut = next(as_completed(list(inflight)))
                        _jidx, jd, jpref = inflight.pop(fut)
                        try:
                            data = fut.result()
                        except Exception:  # noqa: BLE001
                            data = None
                        mime = image_mime(data) if data else ""
                        if not data or not mime:
                            # 抓到 HTML/JSON 错误页时不能落成 preview.jpg
                            errors += 1
                            failed.append(jd)
                        else:
                            try:
                                if _write_preview_file(jd, data, mime) == "ok":
                                    fixed += 1
                                    # 只有真的写成了才算“按同目录游戏倾向判断”的成果
                                    if jpref:
                                        guessed += 1
                                else:
                                    skipped += 1
                            except OSError:
                                errors += 1
                                failed.append(jd)
                        finished_jobs += 1
                        _fixprev_set(done=skipped + len(unmatched) + fixed + errors,
                                     fixed=fixed, errors=errors, skipped=skipped,
                                     unmatched=unmatched, failed=failed,
                                     message=f"下载预览图 {finished_jobs}/{len(jobs)}…")
                        _submit_next()
            done = skipped + len(unmatched) + fixed + errors
            _fixprev_set(done=done, fixed=fixed, errors=errors, skipped=skipped,
                         unmatched=unmatched, failed=failed)
            cancelled = bool(FIXPREV_STATE.get("cancelled"))
            mods_found = int(stats.get("mods_found") or 0)
            have = max(0, mods_found - len(dirs))      # 扫描到但已有预览，不再重复补
            left = max(0, len(dirs) - done)
            if cancelled:
                if left:
                    finished = (f"已取消：补齐 {fixed} 个，跳过 {skipped} 个，失败 {errors} 个，"
                                f"未匹配 {len(unmatched)} 个（剩余 {left} 个未处理）")
                else:
                    finished = (f"已取消：补齐 {fixed} 个，跳过 {skipped} 个，失败 {errors} 个，"
                                f"未匹配 {len(unmatched)} 个")
                if stats.get("scan_stopped"):
                    finished += "（目录还没扫完就停了，没扫到的 Mod 下次再补）"
            else:
                finished = (f"完成：补齐 {fixed} 个，跳过 {skipped} 个，"
                            f"失败 {errors} 个，未匹配 {len(unmatched)} 个")
                extra = []
                if have:
                    extra.append(f"另有 {have} 个已有预览")
                if guessed:
                    extra.append(f"其中 {guessed} 个按同目录游戏倾向判断")
                if extra:
                    finished += "（" + "；".join(extra) + "）"
                if not dirs and mods_found:
                    finished = f"完成：{mods_found} 个 Mod 都已有预览图，无需补齐"
                elif not dirs and not mods_found and stats.get("archives"):
                    finished = (f"没有找到 Mod 文件夹（发现 {stats['archives']} 个未解压压缩包，"
                                f"解压出 Mod 文件夹后再点一次）")
                elif not dirs and not mods_found and not stats.get("scan_errors") \
                        and not stats.get("too_deep"):
                    finished = ("没有找到 Mod 文件夹（这个目录里没有 mod.ini、"
                                ".JASM_ModConfig.json、d3dx.ini 或 pak 之类的 Mod 文件）")
                if stats.get("archives") and (dirs or mods_found):
                    finished += f"；另有 {stats['archives']} 个未解压压缩包没有处理"
                scan_err = int(stats.get("scan_errors") or 0)
                if scan_err:
                    finished += f"；另有 {scan_err} 个目录读不了（路径过长或没有权限）"
                too_deep = int(stats.get("too_deep") or 0)
                if too_deep:
                    finished += f"；另有 {too_deep} 个目录层级超过 8 层，没有继续往下找"
                if stats.get("scan_truncated"):
                    finished += "；目录太多，只扫了一部分就停了（建议选更具体的 Mod 文件夹）"
            _fixprev_set(running=False, cancelled=False, done=done, fixed=fixed, errors=errors,
                         skipped=skipped, unmatched=unmatched, failed=failed,
                         finished_at=int(time.time()), message=finished)
        except Exception as e:  # noqa: BLE001
            _fixprev_set(running=False, cancelled=False, finished_at=int(time.time()),
                         message=f"失败：{e}")

    threading.Thread(target=work, daemon=True).start()
    return True


def _resolve_modulus_image_orig(ctx, mid: int, game: str) -> str:
    """懒解析模序详情里的原始图地址；失败后短暂冷却，并合并并发解析。"""
    info = ctx.store.modulus_image_info(int(mid), game)
    if info.get("orig"):
        return info["orig"]
    key = (game, int(mid))
    now = time.time()
    with _MOD_IMG_RESOLVE_LOCK:
        if _MOD_IMG_RESOLVE_FAIL.get(key, 0) > now or key in _MOD_IMG_RESOLVE_INFLIGHT:
            return ""
        _MOD_IMG_RESOLVE_INFLIGHT.add(key)
    try:
        try:
            orig = modulus_fetch_image_url(int(mid))
        except Exception:  # noqa: BLE001
            orig = ""
    finally:
        with _MOD_IMG_RESOLVE_LOCK:
            _MOD_IMG_RESOLVE_INFLIGHT.discard(key)
    if orig:
        try:
            ctx.store.set_modulus_image_orig(int(mid), game, orig)
        except Exception:  # noqa: BLE001
            pass
        return orig
    with _MOD_IMG_RESOLVE_LOCK:
        _MOD_IMG_RESOLVE_FAIL[key] = now + 300
    return ""


class _StrictUpdateRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not _trusted_update_url(newurl):
            raise ValueError("untrusted update redirect: " + str(newurl)[:200])
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _check_update_redirect_chain(url: str) -> tuple[bool, str]:
    """预检更新 URL 重定向链，返回 (allowed, reason)。

    直连与系统代理都会尝试；仅当重定向目标不可信时 allowed=False。
    网络暂不可达（两种线路都失败）返回 (True, "unreachable")，由实际下载阶段的
    _StrictHostRedirect 继续强制白名单，避免代理环境或临时网络故障隐藏更新。
    """
    if not _trusted_update_url(url):
        return False, "invalid_manifest_url"
    openers = (
        urllib.request.build_opener(urllib.request.ProxyHandler({}), _StrictUpdateRedirect()),
        urllib.request.build_opener(_StrictUpdateRedirect()),   # 使用系统/环境代理
    )
    for op in openers:
        try:
            req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": "Mozilla/5.0"})
            with op.open(req, timeout=15) as r:
                final = r.geturl()
            if _trusted_update_url(final):
                return True, "ok"
            return False, "invalid_manifest_redirect"
        except ValueError as ex:
            msg = str(ex)
            if "untrusted update redirect" in msg or "redirect host not allowed" in msg:
                return False, "invalid_manifest_redirect"
        except Exception:  # noqa: BLE001  网络/HTTP 错误：换下一条线路
            pass
    return True, "unreachable"


def _validate_update_redirect_chain(url: str) -> str:
    """预检更新 URL 的每一跳重定向；可信（或网络暂不可达）返回 URL，目标不可信返回空串。"""
    allowed, _reason = _check_update_redirect_chain(url)
    return url if allowed else ""


def _manifest_invalid_reason(data: dict) -> str:
    """校验单份更新清单；有效返回空串，否则返回 invalid_manifest_* 原因。"""
    latest = str(data.get("version") or "")
    sha = str(data.get("sha256") or "").strip().lower()
    url = str(data.get("url") or "")
    size_raw = data.get("size")
    if not _valid_version(latest):
        return "invalid_manifest_version"
    if not _valid_sha256(sha):
        return "invalid_manifest_sha"
    if not (type(size_raw) is int and size_raw > 0):
        return "invalid_manifest_size"
    if not _trusted_update_url(url):
        return "invalid_manifest_url"
    if not _validate_update_redirect_chain(url):
        return "invalid_manifest_redirect"
    return ""


def _select_valid_manifest(candidates: list[dict]) -> tuple[dict | None, str]:
    """按版本号从高到低逐份校验，返回首个有效清单；全部无效时返回 (None, 首个原因)。"""
    ordered = sorted(
        candidates, key=lambda d: _vkey(str(d.get("version") or "")), reverse=True)
    reason = ""
    for data in ordered:
        r = _manifest_invalid_reason(data)
        if r:
            reason = reason or r
            continue
        return data, ""
    return None, reason


def _file_sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _is_link_or_reparse(path) -> bool:
    try:
        if Path(path).is_symlink():
            return True
        st = os.stat(path, follow_symlinks=False)
        return bool(getattr(st, "st_file_attributes", 0) & 0x400)  # FILE_ATTRIBUTE_REPARSE_POINT
    except OSError:
        return True


def copy_text_to_clipboard(text: str) -> bool:
    """把文本写入 Windows 剪贴板（用于 nxm 直链自动复制）。"""
    import ctypes
    from ctypes import wintypes
    cf_unicode, gmem_moveable = 13, 0x0002
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
    kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    if not user32.OpenClipboard(None):
        return False
    try:
        user32.EmptyClipboard()
        data = text.encode("utf-16-le") + b"\x00\x00"
        handle = kernel32.GlobalAlloc(gmem_moveable, len(data))
        if not handle:
            return False
        ptr = kernel32.GlobalLock(handle)
        if not ptr:
            return False
        ctypes.memmove(ptr, data, len(data))
        kernel32.GlobalUnlock(handle)
        if not user32.SetClipboardData(cf_unicode, handle):
            return False
        return True
    finally:
        user32.CloseClipboard()


# ---------------------------------------------------------------- 简介清洗与翻译
_BBCODE_RE = re.compile(
    r"\[/?(?:size|b|i|u|color|font|center|left|right|url|img|quote|spoiler|list|table|tr|td|th"
    r"|h[1-6]|code|noparse|hr|sup|sub|youtube|media)(?:=[^\]]*)?\]", re.I)
MAX_TRANSLATE_CHARS = 3500


def clean_description(s: str) -> str:
    """Nexus 简介（BBCode + HTML 混排）→ 纯文本。"""
    s = s or ""
    s = re.sub(r"\[img[^\]]*\].*?\[/img\]", "[图片]", s, flags=re.I | re.S)
    s = re.sub(r"\[youtube[^\]]*\].*?\[/youtube\]", "[视频]", s, flags=re.I | re.S)
    s = re.sub(r"<br\s*/?>", "\n", s, flags=re.I)
    s = re.sub(r"<[^>]+>", "", s)
    s = _BBCODE_RE.sub("", s)
    s = html.unescape(s)
    s = re.sub(r"[ \t]+\n", "\n", s)
    s = re.sub(r"\n{3,}", "\n\n", s)
    return s.strip()


def _split_chunks(text: str, limit: int = 450) -> list[str]:
    """按句子/换行切分为不超过 limit 字符的块（MyMemory 单次上限 500 字符）。"""
    parts = re.split(r"(?<=[.!?。！？])\s+|\n+", text)
    chunks, cur = [], ""
    for p in parts:
        p = p.strip()
        if not p:
            continue
        if not cur:
            cur = p
        elif len(cur) + 1 + len(p) <= limit:
            cur += " " + p
        else:
            chunks.append(cur)
            cur = p
        while len(cur) > limit:
            chunks.append(cur[:limit])
            cur = cur[limit:]
    if cur:
        chunks.append(cur)
    return [c for c in chunks if c.strip()]


def _fetch_json(url: str, payload=None, headers=None, timeout: float = 8.0):
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data, headers=headers or {},
                                 method="POST" if data is not None else "GET")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def _fetch_text(url: str, timeout: float = 6.0) -> str:
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def _mt_bing(text: str) -> str:
    token = _fetch_text("https://edge.microsoft.com/translate/auth", timeout=5).strip()
    if len(token) < 20:
        raise RuntimeError("未获取到 Microsoft 翻译令牌")
    d = _fetch_json(
        "https://api-edge.cognitive.microsofttranslator.com/translate?api-version=3.0&from=en&to=zh-Hans",
        payload=[{"Text": text}],
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        timeout=8)
    return str(((d[0] or {}).get("translations") or [{}])[0].get("text") or "").strip()


def _mt_google(text: str) -> str:
    url = ("https://translate.googleapis.com/translate_a/single?client=gtx&sl=en&tl=zh-CN&dt=t&q="
           + urllib.parse.quote(text))
    d = _fetch_json(url, timeout=6)
    return "".join(seg[0] for seg in d[0] if seg and seg[0]).strip()


def _mt_mymemory(text: str) -> str:
    url = ("https://api.mymemory.translated.net/get?langpair=en%7Czh-CN&q="
           + urllib.parse.quote(text))
    d = _fetch_json(url, timeout=8)
    if int(d.get("responseStatus") or 0) != 200:
        raise RuntimeError(str(d.get("responseDetails") or "MyMemory 异常")[:80])
    out = str(((d.get("responseData") or {}).get("translatedText")) or "").strip()
    return html.unescape(out)


def translate_text(store: Store, text: str) -> dict:
    """英译中：多通道回退（Bing → Google → MyMemory），结果按文本哈希缓存。"""
    text = (text or "").strip()
    if not text:
        return {"error": "没有可翻译的文本"}
    truncated = len(text) > MAX_TRANSLATE_CHARS
    if truncated:
        text = text[:MAX_TRANSLATE_CHARS]
    key = hashlib.sha1(("zh-CN|" + text).encode("utf-8")).hexdigest()
    hit = store.trans_get(key)
    if hit:
        return {"ok": True, "text": hit[0], "provider": hit[1], "cached": True,
                "truncated": truncated}
    dead: set = set()
    out_parts: list = []
    used = ""
    partial = False
    for chunk in _split_chunks(text):
        translated, provider_name = "", ""
        for name, fn in (("bing", _mt_bing), ("google", _mt_google), ("mymemory", _mt_mymemory)):
            if name in dead:
                continue
            try:
                translated = fn(chunk)
            except Exception:  # noqa: BLE001
                translated = ""
            if translated:
                provider_name = name
                break
            dead.add(name)
        if not translated:
            if out_parts:
                partial = True
                break                       # 部分成功：返回已翻译部分
            return {"error": "翻译通道全部不可用（请稍后重试）"}
        used = provider_name
        out_parts.append(translated)
    result = "\n".join(out_parts).strip()
    if not result:
        return {"error": "翻译失败"}
    if partial:
        # 半截译文不能写缓存：否则以后同样文本永远只拿到残缺结果
        return {"ok": True, "text": result, "provider": used, "cached": False,
                "truncated": truncated, "partial": True}
    store.trans_put(key, result, used or "unknown")
    return {"ok": True, "text": result, "provider": used, "cached": False, "truncated": truncated}


def supports_vortex_any(store: Store) -> bool:
    """检查鸣潮是否存在任何支持"管理器下载"的 Mod（Nexus 官方字段，24 小时缓存）。

    该字段决定 nxm 通道当前是否可用：全部为 False 时，设置里的 NXM 区块自动隐藏。
    （仅扫描列表前 100 个，超出部分以缓存期的抽查为准。）
    """
    now = int(time.time())

    def _read_cache():
        try:
            d = json.loads(store.get_meta("supports_vortex_cache") or "{}")
            ts = int(d.get("ts") or 0)
            ttl = 3600 if d.get("fail") else 86400
            if now - ts < ttl:
                return bool(d.get("any")), True
        except Exception:  # noqa: BLE001
            pass
        return False, False

    cached, fresh = _read_cache()
    if fresh:
        return cached
    any_v = False
    try:
        payload = json.dumps({
            "query": """query ($dom: String!) {
              mods(filter: {gameDomainName: [{value: $dom}]}, count: 100) {
                nodes { supportsVortex }
              }
            }""",
            "variables": {"dom": DEFAULT_DOMAIN},
        }).encode("utf-8")
        req = urllib.request.Request("https://api.nexusmods.com/v2/graphql", data=payload,
                                     method="POST",
                                     headers={"Content-Type": "application/json",
                                              "User-Agent": "WuWaModLinkFetcher/1.1"})
        with urllib.request.urlopen(req, timeout=15) as r:
            data = json.loads(r.read().decode("utf-8"))
        nodes = ((data.get("data") or {}).get("mods") or {}).get("nodes") or []
        any_v = any(bool(n.get("supportsVortex")) for n in nodes)
        store.set_meta("supports_vortex_cache", json.dumps({"ts": now, "any": any_v}))
    except Exception:  # noqa: BLE001
        store.set_meta("supports_vortex_cache",
                       json.dumps({"ts": now, "any": False, "fail": True}))
    return any_v


def nxm_registered() -> bool:
    """检查 nxm:// 是否已注册指向本应用。"""
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                            r"Software\Classes\nxm\shell\open\command") as k:
            value, _ = winreg.QueryValueEx(k, "")
        return "--nxm" in str(value) and "app.py" in str(value)
    except OSError:
        return False


class AppContext:
    def __init__(self, store: Store, client: GameBananaClient, tasks: TaskManager,
                 web_dir: Path, exports_dir: Path, nexus_factory=None,
                 downloads_dir: Path | None = None, thumbs=None):
        self.store = store
        self.client = client
        self.tasks = tasks
        self.web_dir = Path(web_dir)
        self.exports_dir = Path(exports_dir)
        self.nexus_factory = nexus_factory
        self.thumbs = thumbs
        # 每次启动生成一次性会话令牌：页面从 / 注入，之后所有 /api/* 写操作都要带上。
        # 目的：即使本机有别的网页/程序能连到 127.0.0.1，也拿不到令牌，无法操控应用。
        self.token = secrets.token_urlsafe(24)
        # 更新状态：只在本次进程内存里，重启即清；锁保护 pending / hash cache
        self.update_lock = threading.RLock()
        self.update_pending = None
        self.update_hash_cache = collections.OrderedDict()
        self.update_check_epoch = 0
        self.downloads = DownloadManager(
            Path(downloads_dir) if downloads_dir else Path(web_dir).parent / "downloads",
            store, installer_protector=self._protected_installer_names)

    def _protected_installer_names(self) -> set[str]:
        """当前仍在有效期待安装窗口内的安装包文件名（延迟清扫必须保留）。"""
        with self.update_lock:
            p = self.update_pending
            if not p:
                return set()
            try:
                expires = int(p.get("expires_at") or 0)
            except (TypeError, ValueError):
                return set()
            if time.time() > expires:
                return set()
            name = str(p.get("filename") or "")
            return {name} if name else set()

    def nexus(self, game: str = "wuwa") -> NexusClient:
        if self.nexus_factory is None:
            raise NexusError("Nexus 模块未启用")
        return self.nexus_factory(game)


CSV_HEADERS = ["mod_id", "Mod名称", "作者", "角色", "分类", "Mod下载量", "点赞", "浏览",
               "Mod页面", "文件下载量", "文件名", "大小", "文件版本", "文件说明",
               "查毒结果", "安全分析", "MD5", "下载链接", "链接发布时间(UTC)", "时间状态"]


def fmt_bytes(n) -> str:
    n = int(n or 0)
    if n < 1024:
        return f"{n} B"
    if n < 1048576:
        return f"{round(n / 1024)} KB"
    if n >= 1073741824:
        return f"{n / 1073741824:.2f} GB"
    return f"{n / 1048576:.2f} MB"


def _pub_cells(fl: dict) -> list:
    """导出用的两列：发布时间(UTC) + 时间状态。缺失统一标注「未知」。"""
    at = fl.get("published_at") or iso_utc(fl.get("added_ts") or fl.get("date_ts"))
    state = fl.get("published_state") or ("ok" if at else "unknown")
    return [at or STATE_LABELS["unknown"], STATE_LABELS.get(state, state)]


def build_csv(rows: list[dict]) -> bytes:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(CSV_HEADERS)
    for r in rows:
        files = r.get("files") or []
        if not files:
            w.writerow([r["id"], r["name"], r["author"] or "", r["sub_cat"] or "", r["root_cat"] or "",
                        "" if r["downloads"] is None else r["downloads"], r["likes"], r["views"],
                        r["url"] or "", "", "", "", "", "", "", "", "", "", "", ""])
            continue
        for fl in files:
            w.writerow([r["id"], r["name"], r["author"] or "", r["sub_cat"] or "", r["root_cat"] or "",
                        "" if r["downloads"] is None else r["downloads"], r["likes"], r["views"],
                        r["url"] or "", fl.get("dl_count") or 0, fl.get("name") or "",
                        fmt_bytes(fl.get("size")), fl.get("version") or "",
                        fl.get("desc") or "", fl.get("av") or "", fl.get("analysis") or "",
                        fl.get("md5") or "", fl.get("url") or ""] + _pub_cells(fl))
    return buf.getvalue().encode("utf-8-sig")


def build_json(rows: list[dict]) -> bytes:
    return json.dumps({
        "source": "GameBanana public API v11",
        "game": "Wuthering Waves (Game ID 20357)",
        "exported_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "count": len(rows),
        "mods": rows,
    }, ensure_ascii=False, indent=2).encode("utf-8")


def _prune_exports(d: Path, keep: int = 20) -> None:
    """导出目录只保留最近的 keep 个文件：每次导出都写一份带时间戳的文件，不清理会一直涨。"""
    try:
        files = [p for p in d.iterdir() if p.is_file()]
        if len(files) <= keep:
            return
        files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        for p in files[keep:]:
            try:
                p.unlink()
            except OSError:
                pass
    except OSError:
        pass


def build_txt(rows: list[dict]) -> bytes:
    lines = [fl["url"] for r in rows for fl in (r.get("files") or []) if fl.get("url")]
    return ("\n".join(lines) + ("\n" if lines else "")).encode("utf-8")


LINKS_CSV_HEADERS = ["数据源", "mod_id", "Mod名称", "角色/分类", "Mod页面", "文件ID", "文件名",
                     "下载链接", "发布时间(UTC)", "发布时间戳", "时间状态", "时间口径"]

BASIS_LABELS = {"file": "文件发布时间", "mod": "Mod发布时间(回退)", "none": "无来源"}


def build_links_csv(rows: list[dict]) -> bytes:
    """链接级完整结果：一行一个下载链接 + 对应发布时间。"""
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(LINKS_CSV_HEADERS)
    for r in rows:
        w.writerow([
            r.get("source") or "", r.get("mod_id") or "", r.get("mod_name") or "",
            r.get("category") or "", r.get("mod_url") or "", r.get("file_id") or "",
            r.get("file_name") or "", r.get("url") or "",
            r.get("published_at") or STATE_LABELS["unknown"],
            r.get("published_ts") if r.get("published_ts") else "",
            STATE_LABELS.get(r.get("state") or "unknown", r.get("state") or ""),
            BASIS_LABELS.get(r.get("basis") or "none", r.get("basis") or ""),
        ])
    return buf.getvalue().encode("utf-8-sig")


def build_links_json(rows: list[dict]) -> bytes:
    return json.dumps({
        "schema": "links+published_at/1",
        "time_format": "ISO8601 UTC (YYYY-MM-DDTHH:MM:SSZ)，字典序即时间序",
        "unknown_marker": STATE_LABELS["unknown"],
        "exported_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "count": len(rows),
        "links": rows,
    }, ensure_ascii=False, indent=2).encode("utf-8")


NEXUS_CSV_HEADERS = ["mod_id", "Mod名称", "作者", "版本", "分类", "下载量", "认可数", "成人内容",
                     "Mod更新时间", "Mod页面", "文件ID", "文件名", "文件版本", "文件分类", "大小",
                     "文件上传时间(UTC)", "时间状态", "文件下载量", "文件页(手动下载)"]


def _date_str(ts) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(int(ts))) if ts else ""


def build_nexus_csv(rows: list[dict], domain: str = DEFAULT_DOMAIN) -> bytes:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(NEXUS_CSV_HEADERS)
    for r in rows:
        base = [r["id"], r["name"], r["author"] or "", r["version"] or "", r["category"] or "",
                r["downloads"], r["endorsements"], "是" if r["adult"] else "否",
                _date_str(r["updated_ts"]), r["url"] or ""]
        files = r.get("files") or []
        if not files:
            w.writerow(base + [""] * 9)
            continue
        for fl in files:
            w.writerow(base + [fl.get("id") or "", fl.get("name") or "", fl.get("version") or "",
                               fl.get("category") or "", fmt_bytes(fl.get("size"))]
                       + _pub_cells(fl)
                       + [fl.get("downloads") or 0,
                          NexusClient.manual_file_url(r["id"], fl.get("id") or 0, domain)])
    return buf.getvalue().encode("utf-8-sig")


def build_nexus_json(rows: list[dict], domain: str = DEFAULT_DOMAIN) -> bytes:
    return json.dumps({
        "source": "Nexus Mods v2 GraphQL + v1 REST",
        "game": f"nexusmods.com/{domain}",
        "exported_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "count": len(rows),
        "mods": rows,
    }, ensure_ascii=False, indent=2).encode("utf-8")


def build_nexus_txt(rows: list[dict], domain: str = DEFAULT_DOMAIN) -> bytes:
    lines, seen = [], set()
    for r in rows:
        for fl in (r.get("files") or []):
            url = NexusClient.manual_file_url(r["id"], fl.get("id") or 0, domain)
            if url not in seen:
                seen.add(url)
                lines.append(url)
    return ("\n".join(lines) + ("\n" if lines else "")).encode("utf-8")


def make_handler(ctx: AppContext):
    class Handler(BaseHTTPRequestHandler):
        server_version = "WuWaModLinkFetcher/1.0"
        protocol_version = "HTTP/1.1"
        timeout = 15                     # 慢速请求/空转连接 15 秒超时
        _MAX_JSON_BODY = 2 * 1024 * 1024  # 2 MiB 请求体上限

        # ---------------------------------------------------------- 工具
        def log_message(self, fmt, *args):  # 静默访问日志
            pass

        # -------------------------------------------------- 本地接口防护
        _TOKEN_FREE = ("/api/health",)            # 供「防双开」探测，只读
        _TOKEN_FREE_PREFIX = ("/api/thumb/",)     # <img src> 无法附加自定义请求头

        def _host_ok(self) -> bool:
            """Host 白名单：阻断 DNS rebinding（攻击域解析到 127.0.0.1 后冒充同源）。"""
            host = (self.headers.get("Host") or "").strip()
            if not host:
                return False
            h = host.rsplit(":", 1)[0].strip().strip("[]").lower()
            return h in ("127.0.0.1", "localhost", "::1")

        def _deny(self, why: str):
            self._json({"error": "forbidden", "detail": why}, 403)

        def _guard(self, path: str) -> bool:
            """Host 校验 + 会话令牌（防 CSRF / 本机其它程序操控）。返回 True=放行。"""
            if not self._host_ok():
                self._deny("host")
                return False
            if not path.startswith("/api/"):
                return True
            if path in self._TOKEN_FREE or path.startswith(self._TOKEN_FREE_PREFIX):
                return True
            if not ctx.token or (self.headers.get("X-MCMX-Token") or "").strip() != ctx.token:
                self._deny("token")
                return False
            return True

        def _bytes(self, body: bytes, mime: str, code: int = 200, filename: str | None = None):
            self.send_response(code)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            if filename:
                q = urllib.parse.quote(filename)
                self.send_header("Content-Disposition",
                                 f"attachment; filename*=UTF-8''{q}")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, obj, code: int = 200):
            self._bytes(json.dumps(obj, ensure_ascii=False).encode("utf-8"),
                        "application/json; charset=utf-8", code)

        def _text(self, s: str, mime: str = "text/plain; charset=utf-8", code: int = 200):
            self._bytes(s.encode("utf-8"), mime, code)

        ALLOWED_OPEN_DOMAINS = ("nexusmods.com", "nexus-cdn.com", "gamebanana.com", "modulus.top", "pan.baidu.com", "pan.quark.cn", "mypikpak.com", "pikpak.com", "r2.dev",
                                 # 备用链接（gb_client.MIRROR_HOSTS）常落的站点，否则「打开」按钮会被白名单 400
                                 "github.com", "drive.google.com", "mediafire.com", "mega.nz", "123pan.com",
                                 "123684.com", "alipan.com", "aliyundrive.com", "quark.cn", "cloud.189.cn",
                                 "catbox.moe", "onedrive.live.com")
        _IDM_PATHS = (
            r"C:\Program Files (x86)\Internet Download Manager\IDMan.exe",
            r"C:\Program Files\Internet Download Manager\IDMan.exe",
            r"D:\IDMpojie\IDMan.exe",
        )
        _idm_path_cache = None

        @classmethod
        def _find_idm_exe(cls):
            if cls._idm_path_cache:
                return cls._idm_path_cache
            for cand in cls._IDM_PATHS:
                if Path(cand).exists():
                    cls._idm_path_cache = cand
                    return cand
            try:
                ps = subprocess.run(
                    ["powershell", "-NoProfile", "-Command",
                     "(Get-CimInstance Win32_Process -Filter \"Name='IDMan.exe'\" | "
                     "Select-Object -ExpandProperty ExecutablePath -First 1)"],
                    capture_output=True, text=True, timeout=5,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                p = (ps.stdout or "").strip()
                if p and Path(p).exists():
                    cls._idm_path_cache = p
                    return p
            except Exception:  # noqa: BLE001
                pass
            return ""

        def _push_external_download(self, url: str, name: str, mode: str):
            mode = (mode or "").lower()
            if mode == "gopeed":
                payload = json.dumps({"req": {"url": url, "name": name}}).encode()
                req = urllib.request.Request("http://127.0.0.1:9999/api/v1/tasks",
                                             data=payload, headers={"Content-Type": "application/json"},
                                             method="POST")
                try:
                    with urllib.request.urlopen(req, timeout=8) as r:
                        data = json.loads(r.read().decode("utf-8", "ignore"))
                except Exception as e:  # noqa: BLE001
                    return {"ok": False, "message": "未连接到 Gopeed（127.0.0.1:9999）"}
                if int(data.get("code") or 0) != 0:
                    return {"ok": False, "message": str(data.get("msg") or "Gopeed 推送失败")}
                return {"ok": True, "message": "已推送到 Gopeed", "task_id": str(data.get("data") or "")}
            if mode == "idm":
                exe = self._find_idm_exe()
                if not exe:
                    return {"ok": False, "message": "未找到 IDMan.exe，请确认已安装 IDM"}
                subprocess.Popen([exe, "/a", "/d", url], close_fds=True)
                return {"ok": True, "message": "已推送到 IDM"}
            return {"ok": False, "message": "未知的下载方式"}

        def _open_allowed(cls, host: str | None) -> bool:
            host = (host or "").lower()
            return any(host == d or host.endswith("." + d) for d in cls.ALLOWED_OPEN_DOMAINS)

        def _open_external(self, qs: dict):
            """把链接交给系统默认浏览器打开（保证使用用户已登录的浏览器上下文）。"""
            url = self._g(qs, "url").strip()
            parts = urllib.parse.urlsplit(url)
            if parts.scheme != "https" or not self._open_allowed(parts.hostname):
                return self._json({"error": "仅允许打开受信任站点（Nexus / GameBanana / 模序 / 网盘）的 https 链接"}, 400)
            try:
                # Windows 前台锁：不最小化应用，改用临时置顶把新浏览器窗口提到前台。
                _snap = None; _u32 = None
                try:
                    import ctypes
                    _u32 = ctypes.windll.user32
                    _EP = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
                    def _windows():
                        out = set()
                        def _cb(h, _l):
                            out.add(h); return True
                        _u32.EnumWindows(_EP(_cb), None)
                        return out
                    _snap = _windows()
                except Exception:  # noqa: BLE001
                    _snap = None
                try:
                    os.startfile(url)                  # ShellExecute：比 webbrowser 更少卡顿
                except Exception:  # noqa: BLE001
                    webbrowser.open(url)
                if _snap is not None:
                    def _front_new():
                        try:
                            import ctypes
                            u32 = ctypes.windll.user32; k32 = ctypes.windll.kernel32
                            _EP = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
                            for _ in range(24):
                                time.sleep(0.25)
                                new = [h for h in (_windows() - _snap) if _u32.IsWindowVisible(h)]
                                if not new:
                                    continue
                                hwnd = new[-1]
                                fg = u32.GetForegroundWindow()
                                cur = k32.GetCurrentThreadId()
                                fg_tid = u32.GetWindowThreadProcessId(fg, None) if fg else 0
                                attached = False
                                if fg and fg != hwnd and fg_tid and fg_tid != cur:
                                    attached = bool(u32.AttachThreadInput(cur, fg_tid, True))
                                u32.keybd_event(0x12, 0, 0, 0)           # ALT down
                                u32.SetForegroundWindow(hwnd)
                                u32.keybd_event(0x12, 0, 2, 0)           # ALT up
                                u32.SetWindowPos(hwnd, -1, 0, 0, 0, 0, 0x0053)   # TOPMOST
                                u32.SetWindowPos(hwnd, -2, 0, 0, 0, 0, 0x0053)   # NOTOPMOST
                                u32.BringWindowToTop(hwnd)
                                if attached:
                                    u32.AttachThreadInput(cur, fg_tid, False)
                                u32.SwitchToThisWindow(hwnd, True)
                                return
                        except Exception:  # noqa: BLE001
                            pass
                    import threading as _threading
                    _threading.Thread(target=_front_new, daemon=True).start()
                return self._json({"ok": True, "url": url})
            except Exception as e:  # noqa: BLE001
                return self._json({"error": f"打开失败：{e}"}, 500)

        @staticmethod
        def _g(qs: dict, key: str, default: str = "") -> str:
            v = qs.get(key)
            return (v[0] if v else default)

        def _filters(self, qs: dict) -> dict:
            return {"q": self._g(qs, "q"), "char": self._g(qs, "char", "all"),
                    "sort": self._g(qs, "sort", "updated_desc"),
                    "rated": self._g(qs, "rated", "all"),
                    "fetched": self._g(qs, "fetched", "all"),
                    "fmt": self._g(qs, "fmt", ""),
                    "game": self._g(qs, "game", "wuwa") or "wuwa"}

        def _ids(self, qs: dict) -> list[int]:
            raw = self._g(qs, "ids")
            ids = []
            for x in raw.split(","):
                x = x.strip()
                if x.isdigit():
                    ids.append(int(x))
            return ids[:5000]

        def _body_size_ok(self) -> bool:
            """读正文前先校验 Content-Length：非法/超限直接拒绝，避免未鉴权占用内存。"""
            te = (self.headers.get("Transfer-Encoding") or "").strip().lower()
            if te:
                self._json({"error": "不支持 Transfer-Encoding，请提供 Content-Length"}, 400)
                return False
            raw = self.headers.get("Content-Length")
            if raw is None:
                return True
            try:
                n = int(raw)
            except (TypeError, ValueError):
                self._json({"error": "Content-Length 不合法"}, 400)
                return False
            if n < 0:
                self._json({"error": "Content-Length 不合法"}, 400)
                return False
            if n > self._MAX_JSON_BODY:
                self.close_connection = True
                self._json({"error": "请求体过大"}, 413)
                return False
            return True

        def _read_json(self) -> dict:
            try:
                raw = self.headers.get("Content-Length")
                n = int(raw or 0)
                if n <= 0 or n > self._MAX_JSON_BODY:
                    return {}
                # Infinity / NaN 不是标准 JSON，但 Python json 默认接受；它们进 int() 会抛
                # OverflowError（limit/page 等直接变 500）。按“未提供”处理。
                data = json.loads(self.rfile.read(n).decode("utf-8"),
                                  parse_constant=lambda _c: None)
                # 合法 JSON 但不是对象（如 [1,2] / "str" / null）：各处理器都按 dict 用，
                # 这里直接当成空对象，免得后面 .get 抛 AttributeError 变成 500。
                return data if isinstance(data, dict) else {}
            except Exception:  # noqa: BLE001
                return {}

        def _serve_index(self):
            p = ctx.web_dir / "index.html"
            if not p.exists():
                return self._text("index.html 缺失", code=500)
            html_txt = p.read_text(encoding="utf-8", errors="replace")
            # 把本次启动的会话令牌注入页面（页面里以 __MCMX_TOKEN_VALUE__ 占位）
            html_txt = html_txt.replace("__MCMX_TOKEN_VALUE__", ctx.token)
            self._bytes(html_txt.encode("utf-8"), "text/html; charset=utf-8")

        # ---------------------------------------------------------- GET
        def do_GET(self):
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path
            qs = urllib.parse.parse_qs(parsed.query)
            # parse_qs 默认丢空值：?ids=（显式空 id 集）会变成没有 ids 参数 → 退化成全量。
            # 补回空串，让 ids 的存在被识别并按空集处理。
            if "ids" not in qs and re.search(r"(?:^|&)ids(?:=|&|$)", parsed.query):
                qs["ids"] = [""]
            try:
                if not self._guard(path):
                    return
                if path in ("/", "/index.html"):
                    return self._serve_index()
                if path == "/favicon.ico":
                    return self._bytes(b"", "image/x-icon", 204)
                if path == "/api/update/check":
                    # 所有检查都会让旧 pending/claim/倒计时状态失效；失败路径不清空导致复用
                    with ctx.update_lock:
                        ctx.update_check_epoch += 1
                        epoch = ctx.update_check_epoch
                        ctx.update_pending = None
                        ctx.update_hash_cache.clear()
                    override = (ctx.store.get_meta("update_url") or "").strip()
                    urls = _manifest_urls(override)
                    if not urls:
                        return self._json({"configured": False, "current": APP_VERSION})
                    candidates = []
                    errors = []
                    for manifest_url in urls:
                        data = None
                        err = ""
                        for opn in (urllib.request.build_opener(urllib.request.ProxyHandler({})),
                                    urllib.request.build_opener()):
                            try:
                                with opn.open(urllib.request.Request(
                                        manifest_url, headers={"User-Agent": "Mozilla/5.0"}),
                                        timeout=6) as r:
                                    data = json.loads(r.read().decode("utf-8"))
                                break
                            except Exception as ex:  # noqa: BLE001
                                err = f"{type(ex).__name__}: {str(ex)[:60]}"
                        if isinstance(data, dict):
                            candidates.append(data)
                        else:
                            errors.append(f"{urllib.parse.urlsplit(manifest_url).netloc}: {err}")
                    # 逐份校验后再从有效清单里选版本最高者；无效首选不遮挡有效备用源
                    candidates.sort(
                        key=lambda d: _vkey(str(d.get("version") or "")), reverse=True)
                    best, best_reason = _select_valid_manifest(candidates)
                    if best is None:
                        if candidates:
                            top_latest = str(candidates[0].get("version") or "")
                            reason = best_reason or "invalid_manifest"
                            return self._json({"configured": True, "current": APP_VERSION,
                                               "latest": top_latest, "newer": False,
                                               "reason": reason,
                                               "error": "更新清单无效：" + reason})
                        return self._json({"configured": True, "current": APP_VERSION,
                                           "error": "清单不可达 " + "; ".join(errors)[:200]})
                    latest = str(best.get("version") or "")
                    sha = str(best.get("sha256") or "").strip().lower()
                    url = str(best.get("url") or "")
                    size_raw = best.get("size")
                    newer = _vkey(latest) > _vkey(APP_VERSION)
                    with ctx.update_lock:
                        if ctx.update_check_epoch != epoch:
                            return self._json({"configured": True, "current": APP_VERSION,
                                               "newer": False, "superseded": True,
                                               "error": "更新检查已被新的检查取代"})
                        ctx.update_pending = None
                        ctx.update_hash_cache.clear()
                        if newer:
                            token = secrets.token_urlsafe(24)
                            ctx.update_pending = {
                                "check_id": secrets.token_urlsafe(12), "version": latest,
                                "sha256": sha, "url": url,
                                "filename": f"MODXZ-安装程序-v{latest}.exe",
                                "size": int(size_raw), "token": token,
                                "expires_at": int(time.time()) + 600, "claim": None,
                                "checked_at": int(time.time()),
                            }
                            resp_update = {"token": ctx.update_pending["token"],
                                           "filename": ctx.update_pending["filename"],
                                           "size": ctx.update_pending["size"],
                                           "expires_at": ctx.update_pending["expires_at"]}
                        else:
                            resp_update = {}
                    resp = {"configured": True, "current": APP_VERSION, "latest": latest,
                            "newer": bool(newer), "notes": str(best.get("notes") or "")[:200],
                            "sha256": sha, "url": url}
                    resp.update(resp_update)
                    return self._json(resp)

                if path == "/api/health":
                    try:
                        ui_ver = int((ctx.web_dir / "index.html").stat().st_mtime)
                    except OSError:
                        ui_ver = 0
                    return self._json({"ok": True, "app": "MODXZ", "ui": ui_ver,
                                       "version": APP_VERSION, "ts": int(time.time())})
                if path == "/api/open":
                    return self._open_external(qs)
                if path == "/api/char_cn":
                    _cg = self._g(qs, "game", "wuwa") or "wuwa"
                    _cn = self._g(qs, "name", "")
                    _force = str(self._g(qs, "force", "") or "") == "1"
                    if not _force:
                        _hit = ctx.store.char_cn_cache_get(_cg, _cn)
                        if _hit:
                            return self._json({"name": _hit})
                        # 已连续查不到 >=3 次：负缓存生效，别每次 loadStats 都再去 BWiki 搜一遍
                        if ctx.store.char_cn_cache_tries(_cg, _cn) >= 3:
                            return self._json({"name": "", "source": "not_found",
                                               "failed": False, "error": None})
                    _st = _lookup_char_cn(_cg, _cn, force=_force)
                    _got = _st.get("name") or ""
                    _failed = bool(_st.get("failed"))
                    if _got:
                        ctx.store.char_cn_cache_put(_cg, _cn, _got)
                    elif not _failed:
                        ctx.store.char_cn_cache_miss(_cg, _cn)
                    return self._json({"name": _got, "source": _st.get("source") or "",
                                       "failed": _failed, "error": _st.get("error")})
                if path == "/api/stats":
                    _g = self._g(qs, "game", "wuwa") or "wuwa"
                    s = ctx.store.stats(_g)
                    s["categories"] = ctx.store.categories(_g)
                    s["task"] = ctx.tasks.status()
                    s["min_interval"] = ctx.client.min_interval
                    s["blur_sensitive"] = (ctx.store.get_meta("blur_sensitive") or "0") == "1"
                    # 生效的更新源（出厂默认或用户覆盖）：全新安装后设置页能自动回填，
                    # 用户不再需要手找 Gitee 地址
                    s["update_url"] = (ctx.store.get_meta("update_url")
                                       or UPDATE_MANIFEST_DEFAULT).strip()
                    s["prev_folder"] = ctx.store.get_meta("prev_folder") or ""
                    s["prev_game"] = ctx.store.get_meta("prev_game") or ""
                    return self._json(s)
                if path == "/api/fix_previews":
                    return self._json(_fixprev_snapshot())
                if path == "/api/downloads":
                    return self._json({"downloads": ctx.downloads.list(),
                                       "dir": str(ctx.downloads.download_dir()),
                                       "route": ctx.store.get_meta("dl_route") or "auto",
                                       "proxy_url": ctx.store.get_meta("dl_proxy_url") or "",
                                       "rate_limit_kb": ctx.store.meta_int("dl_rate_limit") // 1024,
                                       "max_concurrent": ctx.downloads.get_max_concurrent()})
                if path == "/api/mods":
                    try: page = int(self._g(qs, "page", "1") or 1)
                    except (TypeError, ValueError): page = 1
                    try: perpage = int(self._g(qs, "perpage", "50") or 50)
                    except (TypeError, ValueError): perpage = 50
                    page = max(1, page); perpage = max(1, min(200, perpage))
                    filters = self._filters(qs)
                    if "ids" in qs:          # 显式 ids=（空集）→ 空集，不能退化成无过滤全量
                        filters["ids"] = self._ids(qs)
                    total, items = ctx.store.query_mods(filters, page, perpage)
                    if ctx.thumbs:
                        # 预热当前页 + 下一页：列表用 220 档；有云端代理时同时带代理候选
                        try:
                            raw_proxy = ctx.store.get_meta("gb_proxy_base")
                            if raw_proxy is None:
                                raw_proxy = GB_PROXY_DEFAULT

                            def _enq_thumbs(rows):
                                buf = []
                                for m in rows:
                                    u = size_url(m.get("thumb") or "", THUMB_SIZE)
                                    if u:
                                        buf.append((m["id"], u,
                                                    gb_candidates(str(raw_proxy or ""), u)))
                                if buf:
                                    ctx.thumbs.enqueue(buf, urgent=True)
                            _enq_thumbs(items)
                            _, nxt = ctx.store.query_mods(filters, page + 1, perpage)
                            _enq_thumbs(nxt)
                        except Exception:  # noqa: BLE001  预热失败不影响列表
                            pass
                    return self._json({"total": total, "page": page,
                                       "perpage": perpage, "items": items})
                if path == "/api/thumb/stats":
                    return self._json(ctx.thumbs.stats() if ctx.thumbs else {})
                if path.startswith("/api/thumb/"):
                    return self._thumb(path, qs)
                if path.startswith("/api/mods/"):
                    mid_i = _path_id(path.rsplit("/", 1)[1])
                    if mid_i is None:
                        return self._json({"error": "非法 id"}, 400)
                    d = ctx.store.get_mod(mid_i)
                    if not d:
                        return self._json({"error": "未找到该 mod"}, 404)
                    return self._json(d)
                if path == "/api/links.txt":
                    rows = ctx.store.export_rows({"ids": self._ids(qs), "sort": "name_asc",
                                                  "game": self._g(qs, "game", "wuwa") or "wuwa"})
                    return self._text(build_txt(rows).decode("utf-8"))
                if path == "/api/export":
                    return self._export(qs)
                if path == "/api/links":
                    return self._links_export(qs)
                if path == "/api/links/stats":
                    return self._json(ctx.store.link_stats())
                if path.startswith("/api/gb/mods/"):
                    return self._gb_detail(path)
                if path.startswith("/api/nexus/"):
                    return self._nexus_get(path, qs)
                if path.startswith("/api/modulus/"):
                    return self._modulus_get(path, qs)
                return self._json({"error": "not found"}, 404)
            except BrokenPipeError:
                pass
            except Exception as e:  # noqa: BLE001
                return self._json({"error": f"服务器异常：{e}"}, 500)

        # ---------------------------------------------------------- POST
        def do_POST(self):
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path
            try:
                if not self._guard(path):
                    return
                if not self._body_size_ok():
                    return
                body = self._read_json()
                if path == "/api/sync/all":
                    ctx.tasks.start_sync_all(body.get("games") or None)
                    return self._json({"started": True, "task": ctx.tasks.status()}, 202)
                if path == "/api/sync":
                    ctx.tasks.start_sync(str(body.get("game") or "wuwa"))
                    return self._json({"started": True, "task": ctx.tasks.status()}, 202)
                if path == "/api/translate":
                    return self._translate(body)
                if path == "/api/speedtest":
                    return self._speedtest(body)
                if path == "/api/downloads/batch":
                    return self._downloads_batch(body)
                if path == "/api/downloads/start":
                    url = str(body.get("url") or "")
                    name = str(body.get("name") or "")
                    try:
                        size = int(body.get("size") or 0)
                    except (TypeError, ValueError):
                        size = 0
                    mod_id = body.get("mod_id")
                    try:
                        mod_id = int(mod_id) if mod_id else None
                    except (TypeError, ValueError):
                        mod_id = None
                    try:
                        _strict = None
                        _keep_name = False
                        _ut = str(body.get("update_token") or "")
                        if _ut:
                            with ctx.update_lock:
                                _p = ctx.update_pending
                                if (_p and secrets.compare_digest(_ut, _p.get("token") or "")
                                        and name == _p.get("filename")):
                                    _strict = _UPDATE_HOSTS
                                    _keep_name = True
                        did, existed = ctx.downloads.start(url, name, size, mod_id,
                                                            strict_hosts=_strict,
                                                            keep_name=_keep_name)
                    except ValueError as e:
                        return self._json({"error": str(e)}, 400)
                    except Exception as e:  # noqa: BLE001
                        return self._json({"error": f"启动下载失败：{e}"}, 500)
                    return self._json({"ok": True, "id": did, "existing": existed}, 202)
                if path == "/api/downloads/cancel":
                    return self._json({"ok": ctx.downloads.cancel(str(body.get("id") or ""))})
                if path == "/api/downloads/pause":
                    return self._json({"ok": ctx.downloads.pause(str(body.get("id") or ""))})
                if path == "/api/downloads/resume":
                    return self._json({"ok": ctx.downloads.resume(str(body.get("id") or ""))})
                if path == "/api/pick_folder":
                    """原生文件夹选择：优先借用系统 Python 3.14（自带 tkinter），
                    没有系统 Python（大多数机器）时用 PowerShell + Shell.Application 兜底。"""
                    helper = Path(ctx.store.path).parent.parent / "scripts" / "pick_folder_helper.py"
                    if not helper.is_file():       # 打包运行时：从解包目录取
                        mep = getattr(sys, "_MEIPASS", "")
                        if mep:
                            helper = Path(mep) / "scripts" / "pick_folder_helper.py"
                    py314 = Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "WindowsApps" / "python.exe"
                    init = urllib.parse.unquote(str((body or {}).get("init") or "").strip())
                    if helper.is_file() and py314.is_file():
                        try:
                            r = subprocess.run([str(py314), str(helper), init],
                                               capture_output=True, text=True, encoding="utf-8", errors="replace",
                                               timeout=900,
                                               creationflags=subprocess.CREATE_NO_WINDOW if hasattr(subprocess, "CREATE_NO_WINDOW") else 0)
                            pth = (r.stdout or "").strip().splitlines()[-1] if (r.stdout or "").strip() else ""
                            if pth: pth = os.path.normpath(pth)
                            if pth and os.path.isdir(pth):
                                return self._json({"path": pth})
                            return self._json({"path": ""})       # 用户取消
                        except subprocess.TimeoutExpired:
                            return self._json({"path": "", "error": "选择超时"}, 500)
                        except Exception:  # noqa: BLE001  助手不可用 → 继续走 PowerShell 兜底
                            pass
                    pth = _pick_folder_powershell(init)
                    if pth is None:
                        return self._json({"unsupported": True})
                    return self._json({"path": pth})
                if path == "/api/resolve_folder":
                    return self._resolve_folder(body)
                if path == "/api/update/downloaded":
                    try:
                        with ctx.update_lock:
                            p = ctx.update_pending
                            if not p or time.time() > int(p.get("expires_at") or 0):
                                return self._json({})
                            fname = p.get("filename") or ""
                            sha0 = p.get("sha256") or ""
                            size0 = int(p.get("size") or 0)
                            ver = p.get("version") or ""
                        f = Path(ctx.downloads.download_dir()) / fname
                        if not f.is_file() or _is_link_or_reparse(str(f)):
                            return self._json({})
                        st = os.stat(str(f), follow_symlinks=False)
                        if int(st.st_size) != size0:
                            return self._json({})
                        key = (str(f), int(st.st_size), int(st.st_mtime_ns))
                        now = time.time()
                        with ctx.update_lock:
                            ent = ctx.update_hash_cache.get(key)
                            if ent is not None and now - ent[0] <= 30:
                                hit = ent[1]
                                ctx.update_hash_cache.move_to_end(key)
                            else:
                                hit = None
                        if hit is None:
                            try:
                                hit = _file_sha256(str(f))
                            except OSError:
                                return self._json({})
                            with ctx.update_lock:
                                ctx.update_hash_cache[key] = (time.time(), hit)
                                ctx.update_hash_cache.move_to_end(key)
                                while len(ctx.update_hash_cache) > 32:
                                    ctx.update_hash_cache.popitem(last=False)
                        if str(hit).lower() != sha0:
                            return self._json({})
                        with ctx.update_lock:
                            if ctx.update_pending is not p:
                                return self._json({})
                        return self._json({"path": str(f), "name": fname,
                                           "size": int(st.st_size), "sha256": str(hit).lower(),
                                           "version": ver, "mtime": int(st.st_mtime)})
                    except Exception:  # noqa: BLE001
                        pass
                    return self._json({})
                if path == "/api/update/install":
                    import subprocess as _sp
                    pth = str((body or {}).get("path") or "").strip()
                    token = str((body or {}).get("token") or "")
                    with ctx.update_lock:
                        p = ctx.update_pending
                        if not p:
                            return self._json({"error": "没有待安装的更新，请先检查更新"}, 400)
                        if time.time() > int(p.get("expires_at") or 0):
                            ctx.update_pending = None
                            return self._json({"error": "更新凭证已过期，请重新检查更新"}, 400)
                        if not token or not secrets.compare_digest(token, p.get("token") or ""):
                            return self._json({"error": "更新凭证不匹配"}, 400)
                        if p.get("claim"):
                            return self._json({"error": "该更新正在安装中"}, 409)
                        p["claim"] = secrets.token_urlsafe(8)
                        claim = p["claim"]; check_id = p["check_id"]
                        fname = p.get("filename") or ""; want = p.get("sha256") or ""
                        size0 = int(p.get("size") or 0); vver = p.get("version") or ""

                    def _release_claim():
                        # claim 后的本地校验失败必须释放，避免后续重试一直 409
                        with ctx.update_lock:
                            if ctx.update_pending is p and p.get("claim") == claim:
                                p["claim"] = None

                    if not pth or os.path.basename(pth) != fname:
                        _release_claim()
                        return self._json({"error": "安装包文件名与待更新版本不符"}, 400)
                    try:
                        real = Path(pth).resolve()
                        dl_dir = Path(ctx.downloads.download_dir()).resolve()
                        if real.parent != dl_dir or not real.is_file():
                            _release_claim()
                            return self._json({"error": "安装包必须位于下载目录内"}, 400)
                    except OSError:
                        _release_claim()
                        return self._json({"error": "安装包路径无效"}, 400)
                    if _is_link_or_reparse(pth):
                        _release_claim()
                        return self._json({"error": "安装包不能是链接或重解析点"}, 400)
                    try:
                        st = os.stat(pth, follow_symlinks=False)
                        if int(st.st_size) != size0:
                            _release_claim()
                            return self._json({"error": "安装包大小不匹配"}, 400)
                        h = _file_sha256(pth)
                    except OSError as e:  # noqa: BLE001
                        _release_claim()
                        return self._json({"error": f"读取安装包失败：{e}"}, 400)
                    if h.lower() != want:
                        with ctx.update_lock:
                            ctx.update_pending = None
                            ctx.update_hash_cache.clear()
                        return self._json({"error": "安装包校验失败（sha256 不匹配），已拒绝运行"}, 400)
                    # 哈希完成后回到锁内确认 claim 仍对应本次检查，且文件 stat 未变
                    with ctx.update_lock:
                        if (ctx.update_pending is not p or p.get("claim") != claim
                                or p.get("check_id") != check_id):
                            return self._json({"error": "更新状态已失效，请重新检查更新"}, 400)
                        try:
                            st2 = os.stat(pth, follow_symlinks=False)
                            if int(st2.st_size) != size0 or int(st2.st_mtime_ns) != int(st.st_mtime_ns):
                                _release_claim()
                                return self._json({"error": "安装包在验证后被修改，已拒绝运行"}, 400)
                        except OSError:
                            _release_claim()
                            return self._json({"error": "安装包不存在"}, 400)
                        ctx.update_pending = None
                        ctx.update_hash_cache.clear()
                    # staging：把已验证文件先复制到受限目录，再校验副本并使用副本启动，缩窄 TOCTOU 窗口
                    try:
                        import shutil as _sh
                        stage_dir = Path(ctx.store.path).parent / "update_staging"
                        stage_dir.mkdir(parents=True, exist_ok=True)
                        stage = stage_dir / fname
                        _sh.copyfile(pth, stage)
                        if _file_sha256(str(stage)).lower() != want:
                            return self._json({"error": "安装包副本校验失败"}, 400)
                    except Exception as e:  # noqa: BLE001
                        return self._json({"error": f"准备安装副本失败：{e}"}, 500)
                    import threading as _th
                    def _launch():
                        time.sleep(0.8)
                        try:
                            if _file_sha256(str(stage)).lower() != want:
                                return
                            try:
                                _sp.Popen([str(stage), "--auto"])
                            except OSError:
                                try:
                                    os.startfile(str(stage))
                                except OSError:
                                    pass
                        except Exception:  # noqa: BLE001
                            pass
                    _th.Timer(0.1, _launch).start()
                    return self._json({"ok": True, "message": "安装器已启动，应用将自动退出并在安装后重启"})
                if path == "/api/downloads/delete":
                    return self._json({"ok": ctx.downloads.delete(
                        str(body.get("id") or ""),
                        remove_file=bool(body.get("remove_file")))})
                if path == "/api/downloads/clear":
                    return self._json({"ok": True, "removed": ctx.downloads.clear_finished()})
                if path == "/api/downloads/open":
                    try:
                        ctx.downloads.open_folder()
                        return self._json({"ok": True})
                    except Exception as e:  # noqa: BLE001
                        return self._json({"error": f"打开文件夹失败：{e}"}, 500)
                if path == "/api/shutdown":
                    profile = Path(ctx.store.path).parent / "app_window"
                    threading.Timer(0.8, _shutdown_after_reply, args=(profile,)).start()
                    return self._json({"ok": True, "bye": True})
                if path == "/api/links/all":
                    return self._links_all(body)
                if path == "/api/links":
                    return self._links(body)
                if path == "/api/stop":
                    ctx.tasks.stop()
                    return self._json({"stopped": True, "task": ctx.tasks.status()})
                if path == "/api/settings":
                    iv = body.get("min_interval")
                    if iv is not None:
                        iv = max(0.2, min(10.0, float(iv)))
                        ctx.client.min_interval = iv
                        ctx.store.set_meta("min_interval", str(iv))
                    blur = body.get("blur_sensitive")
                    if blur is not None:
                        ctx.store.set_meta("blur_sensitive",
                                           "1" if str(blur) in ("1", "true", "True") else "0")
                    auto_sync = body.get("auto_sync_daily")
                    if auto_sync is not None:
                        ctx.store.set_meta("auto_sync_daily",
                                           "1" if str(auto_sync) in ("1", "true", "True") else "0")
                    purl = body.get("dl_proxy_url")
                    if purl is not None:
                        purl = str(purl).strip()[:200]
                        if purl and not purl.lower().startswith(("http://", "https://", "socks5://")):
                            purl = "http://" + purl
                        ctx.store.set_meta("dl_proxy_url", purl)
                    route = body.get("dl_route")
                    if route is not None:
                        route = str(route).strip().lower()
                        if route not in ("auto", "direct", "proxy"):
                            route = "auto"
                        ctx.store.set_meta("dl_route", route)
                    upd = body.get("update_url")
                    if upd is not None:
                        ctx.store.set_meta("update_url", str(upd).strip()[:300])
                    gpb = body.get("gb_proxy_base")
                    if gpb is not None:
                        gpb = str(gpb).strip().rstrip("/")[:300]
                        if gpb and not gpb.lower().startswith(("http://", "https://")):
                            return self._json({"error": "GB 图片代理地址必须是 http:// 或 https:// 开头"}, 400)
                        ctx.store.set_meta("gb_proxy_base", gpb)
                    ft = body.get("fetch_threads")
                    if ft is not None:
                        try:
                            ctx.store.set_meta("fetch_threads",
                                               str(max(0, min(10, int(ft)))))
                        except (TypeError, ValueError):
                            pass
                    dl_dir = body.get("download_dir")
                    if dl_dir is not None:
                        v = str(dl_dir).strip()
                        if v and not Path(v).is_absolute():
                            return self._json({"error": "下载目录必须是绝对路径"}, 400)
                        if v and (any(ord(c) < 32 for c in v)
                                  or any(c in '<>"|?*' for c in v)):
                            return self._json({"error": "下载目录包含非法字符"}, 400)
                        ctx.store.set_meta("download_dir", v)
                    pf = body.get("prev_folder")
                    if pf is not None:
                        ctx.store.set_meta("prev_folder", str(pf).strip()[:1000])
                    pg = body.get("prev_game")
                    if pg is not None and str(pg) in GAME_IDS:
                        ctx.store.set_meta("prev_game", str(pg))
                    mc = body.get("dl_max_concurrent")
                    if mc is not None:
                        try: mc = int(mc)
                        except (TypeError, ValueError): mc = 3
                        ctx.downloads.set_max_concurrent(mc)
                        ctx.store.set_meta("dl_max_concurrent", str(ctx.downloads.get_max_concurrent()))
                    rl = body.get("dl_rate_limit")
                    if rl is not None:
                        try:
                            rl_kb = max(0, min(1024 * 100, int(float(rl))))   # 单位 KB/s，0=不限
                        except (TypeError, ValueError, OverflowError):
                            rl_kb = 0
                        ctx.store.set_meta("dl_rate_limit", str(rl_kb * 1024))
                        try:
                            ctx.downloads.set_rate_limit(rl_kb * 1024)
                        except Exception:  # noqa: BLE001
                            pass
                    return self._json({
                        "ok": True,
                        "min_interval": ctx.client.min_interval,
                        "blur_sensitive": (ctx.store.get_meta("blur_sensitive") or "0") == "1",
                        "download_dir": str(ctx.downloads.download_dir()),
                        "dl_rate_limit_kb": ctx.store.meta_int("dl_rate_limit") // 1024,
                    })
                if path == "/api/fix_previews":
                    code, payload = _handle_fixprev_start(ctx, (body or {}).get("folder"))
                    return self._json(payload, code)
                if path == "/api/fix_previews/cancel":
                    ok = _cancel_fix_previews()
                    return self._json({"ok": ok, **_fixprev_snapshot()}, 200 if ok else 409)
                if path.startswith("/api/nexus/"):
                    return self._nexus_post(path, body)
                if path.startswith("/api/modulus/"):
                    return self._modulus_post(path, body)
                return self._json({"error": "not found"}, 404)
            except TaskBusy as e:
                return self._json({"error": str(e)}, 409)
            except (ValueError, TypeError) as e:
                return self._json({"error": f"参数错误：{e}"}, 400)
            except BrokenPipeError:
                pass
            except Exception as e:  # noqa: BLE001
                return self._json({"error": f"服务器异常：{e}"}, 500)

        # ---------------------------------------------------------- 业务
        def _links(self, body: dict):
            mode = str(body.get("mode") or "filter")
            force = bool(body.get("force"))
            if mode == "ids":
                ids = _safe_ids(str(i) for i in (body.get("ids") or []) if str(i).isdigit())
                if not ids:
                    return self._json({"error": "未选择任何 mod"}, 400)
                if not force:
                    ids = ctx.store.filter_not_fetched(ids)
            elif mode in ("filter", "all"):
                filters = dict(body.get("filters") or {}) if mode == "filter" else {}
                filters.setdefault("game", str(body.get("game") or "wuwa"))
                if not force:
                    filters["fetched"] = "0"
                limit = body.get("limit")
                limit = int(limit) if limit else None
                ids = ctx.store.fetch_target_ids(filters, limit)
            else:
                return self._json({"error": f"未知模式：{mode}"}, 400)
            if not ids:
                return self._json({"started": False, "queued": 0,
                                   "message": "没有需要抓取的 mod（都已抓取过或筛选为空）"})
            ctx.tasks.start_links(ids)
            return self._json({"started": True, "queued": len(ids),
                               "task": ctx.tasks.status()}, 202)

        def _links_all(self, body: dict):
            """全部 4 个游戏同时抓取未抓取链接；忽略当前筛选和已勾选，按 per-game limit。"""
            force = bool(body.get("force"))
            try:
                limit = int(body.get("limit")) if body.get("limit") else None
            except (TypeError, ValueError):
                limit = None
            raw_games = body.get("games")
            wanted = set(raw_games) if isinstance(raw_games, list) and raw_games else set(GAME_IDS)
            ids_by_game = {}
            for g in GAME_IDS:
                if g not in wanted:
                    continue
                f = {"game": g}
                if not force:
                    f["fetched"] = "0"
                ids = ctx.store.fetch_target_ids(f, limit)
                if ids:
                    ids_by_game[g] = ids
            total = sum(len(v) for v in ids_by_game.values())
            if not total:
                return self._json({"started": False, "queued": 0,
                                   "message": "没有需要抓取的 mod（都已抓取过或筛选为空）"})
            ctx.tasks.start_links_all(ids_by_game)
            return self._json({"started": True, "queued": total,
                               "per_game": {g: len(v) for g, v in ids_by_game.items()},
                               "task": ctx.tasks.status()}, 202)

        def _export(self, qs: dict):
            fmt = (self._g(qs, "format", "csv") or "csv").lower()
            scope = (self._g(qs, "scope", "filter") or "filter").lower()
            # scope 会拼进导出文件名，必须限定取值（否则 ../ 能拼出路径穿越的文件名）
            if scope not in ("all", "ids", "filter"):
                return self._json({"error": "scope 只能是 all / ids / filter"}, 400)
            sort = self._g(qs, "sort", "updated_desc")
            if scope == "all":
                f = {"sort": sort}
            elif scope == "ids":
                f = {"ids": self._ids(qs), "sort": sort}
            else:
                f = self._filters(qs)
            f.setdefault("game", self._g(qs, "game", "wuwa") or "wuwa")
            rows = ctx.store.export_rows(f)
            ts = time.strftime("%Y%m%d_%H%M%S")
            if fmt == "json":
                content, mime, ext = build_json(rows), "application/json; charset=utf-8", "json"
            elif fmt == "txt":
                content, mime, ext = build_txt(rows), "text/plain; charset=utf-8", "txt"
            else:
                content, mime, ext = build_csv(rows), "text/csv; charset=utf-8", "csv"
            name = f"wuwa_mods_{scope}_{ts}.{ext}"
            try:
                ctx.exports_dir.mkdir(parents=True, exist_ok=True)
                (ctx.exports_dir / name).write_bytes(content)
                _prune_exports(ctx.exports_dir)
            except OSError:
                pass
            self._bytes(content, mime, filename=name)

        def _thumb(self, path: str, qs: dict | None = None):
            """缩略图代理：本地命中直接返回（<10ms）；未命中 302 到图床并后台预热。

            图床跨境单张 5~14 秒且无 Cache-Control，翻页体验取决于这一层。
            ?s=100/220/530 选档：列表 100、简介预览 530；530 档只按需缓存不进全量预热。
            模序新记录常只有预览地址，预览 502 时同步回退原图并懒解析详情。
            """
            mid = (path.rsplit("/", 1)[-1] or "").split(".")[0]
            if _path_id(mid) is None:
                return self._json({"error": "非法 id"}, 400)
            size = THUMB_SIZE
            try:
                raw = (qs or {}).get("s", [str(THUMB_SIZE)])[0]
                size = "orig" if raw == "orig" else int(raw)
            except (TypeError, ValueError):
                size = THUMB_SIZE
            size = size if size in (100, 220, 530, "orig") else 100
            _src = (qs or {}).get("src", ["gb"])[0]
            if _src == "modulus":
                from thumb_cache import _valid_image_url
                _mg = (qs or {}).get("game", ["wuwa"])[0] or "wuwa"
                mid_i = int(mid)
                rendition = "orig" if size == "orig" else "preview"
                _retry = str((qs or {}).get("r", [""])[0] or "").strip()
                want_force = _retry.isdigit() and int(_retry) > 0
                info = ctx.store.modulus_image_info(mid_i, _mg, rendition=rendition)
                orig_first = (rendition == "orig")
                raw_proxy = ctx.store.get_meta("gb_proxy_base")
                if raw_proxy is None:
                    raw_proxy = GB_PROXY_DEFAULT
                proxy_base = str(raw_proxy or "")

                def _cands(inf):
                    order = ((inf.get("orig"), inf.get("preview")) if orig_first
                             else (inf.get("preview"), inf.get("orig")))
                    out = []
                    for u in order:
                        if not u:
                            continue
                        for c in cloud_candidates(proxy_base, u):
                            if c and _valid_image_url(c) and c not in out:
                                out.append(c)
                    return out

                cache_key = info.get("cache_key") or f"modulus:{_mg}:{mid_i}:{rendition}"
                cands = _cands(info)
                if not cands:
                    return self._json({"error": "该 mod 没有缩略图"}, 404)
                force_retry = _modulus_force_retry_grant(want_force, cache_key, cands)
                data = ctx.thumbs.get_by_key(mid_i, cache_key) if ctx.thumbs else None
                if not data and ctx.thumbs and cands:
                    data = ctx.thumbs.fetch_now(mid_i, cache_key, cands, timeout=3.0,
                                                force=force_retry)
                if not data and not info.get("orig"):
                    orig = _resolve_modulus_image_orig(ctx, mid_i, _mg)
                    if orig:
                        info = ctx.store.modulus_image_info(mid_i, _mg, rendition=rendition)
                        cands = _cands(info)
                        # 只尝试刚解析出的原图；不要再用 force 重抓刚失败并已负缓存的预览。
                        retry_cands = []
                        for c in cloud_candidates(proxy_base, orig):
                            if c and _valid_image_url(c) and c not in retry_cands:
                                retry_cands.append(c)
                        if ctx.thumbs and retry_cands:
                            data = ctx.thumbs.fetch_now(mid_i, cache_key, retry_cands, timeout=3.0,
                                                        force=False)
                if data:
                    mime = image_mime(data) or "image/webp"
                    self.send_response(200)
                    self.send_header("Content-Type", mime)
                    self.send_header("Content-Length", str(len(data)))
                    self.send_header("Cache-Control", "public, max-age=604800, immutable")
                    self.end_headers()
                    self.wfile.write(data)
                    return
                if ctx.thumbs and cands:
                    ctx.thumbs.enqueue_candidates([(mid_i, cache_key, cands)], urgent=True)
                # 服务端 3 秒抓不到（模序图床偶发慢）就直接 302 让浏览器自己去取候选图，
                # 而不是回 503 让卡片显示“图片加载失败”；同时后台继续预热缓存。
                if cands:
                    self.send_response(302)
                    self.send_header("Location", cands[0])
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                return self._json({"error": "该 mod 没有缩略图"}, 404)
            if _src == "nexus":
                from thumb_cache import _valid_image_url
                mid_i = int(mid)
                _ng = (qs or {}).get("game", ["wuwa"])[0] or "wuwa"
                raw_proxy = ctx.store.get_meta("gb_proxy_base")
                if raw_proxy is None:
                    raw_proxy = GB_PROXY_DEFAULT
                thumb = ctx.store.nexus_thumb_of(mid_i, _ng,
                                                  prefer_picture=(size in (530, "orig")))
                if not thumb:
                    return self._json({"error": "该 mod 没有缩略图"}, 404)
                cands = [c for c in cloud_candidates(str(raw_proxy or ""), thumb)
                         if c and _valid_image_url(c)]
                if not cands:
                    return self._json({"error": "该 mod 没有缩略图"}, 404)
                cache_key = f"nexus:{_ng}:{thumb}"
                data = ctx.thumbs.get_by_key(mid_i, cache_key) if ctx.thumbs else None
                if not data and ctx.thumbs:
                    data = ctx.thumbs.fetch_now(mid_i, cache_key, cands, timeout=6.0)
                if data:
                    self.send_response(200)
                    self.send_header("Content-Type", image_mime(data) or "image/jpeg")
                    self.send_header("Content-Length", str(len(data)))
                    self.send_header("Cache-Control", "public, max-age=604800, immutable")
                    self.end_headers()
                    self.wfile.write(data)
                    return
                if ctx.thumbs:
                    ctx.thumbs.enqueue_candidates([(mid_i, cache_key, cands)], urgent=True)
                self.send_response(302)
                self.send_header("Location", cands[0])
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            url = size_url(ctx.store.thumb_of(int(mid)), size)
            if not url:
                return self._json({"error": "该 mod 没有缩略图"}, 404)
            raw_proxy = ctx.store.get_meta("gb_proxy_base")
            if raw_proxy is None:
                raw_proxy = GB_PROXY_DEFAULT
            cands = gb_candidates(str(raw_proxy or ""), url)
            proxy_url = cands[0] if len(cands) > 1 and cands[0] != url else ""
            data = ctx.thumbs.get(int(mid), url) if ctx.thumbs else None
            if not data and ctx.thumbs and (proxy_url or _HAS_SYSTEM_PROXY):
                # 代理配置存在或系统有代理时由服务端同步抓一次，直接回图；
                # 否则仍 302 让浏览器直连，同时后台预热。
                data = ctx.thumbs.fetch_now(int(mid), url, cands,
                                            timeout=6.0 if proxy_url else 8.0)
            if data:
                self.send_response(200)
                self.send_header("Content-Type", image_mime(data) or "image/jpeg")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "public, max-age=604800, immutable")
                self.end_headers()
                self.wfile.write(data)
                return
            if ctx.thumbs:
                ctx.thumbs.enqueue_candidates([(int(mid), url, cands)], urgent=True)
            self.send_response(302)
            self.send_header("Location", proxy_url or url)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def _links_export(self, qs: dict):
            """链接级导出：每个已抓取链接 + 其发布时间（可比较格式，缺失标注「未知」）。

            历史事故：本函数曾命名 `_links`，与 890 行的抓取处理同名——Python 后定义
            覆盖先定义，导致 POST /api/links（抓取）实际执行的是导出，返回 CSV，
            前端 `r.started` 报 null（04-E39）。改名后两个功能各归其位。
            """
            fmt = (self._g(qs, "format", self._g(qs, "fmt", "csv")) or "csv").lower()
            source = (self._g(qs, "source", "all") or "all").lower()
            state = (self._g(qs, "state", "all") or "all").lower()
            if source not in ("all", "gb", "nexus"):
                return self._json({"error": "source 只能是 all / gb / nexus"}, 400)
            if state not in ("all", "ok", "estimated", "unknown"):
                return self._json({"error": "state 只能是 all / ok / estimated / unknown"}, 400)
            rows = ctx.store.link_rows(source, state)
            ts = time.strftime("%Y%m%d_%H%M%S")
            if fmt == "json":
                content = build_links_json(rows)
                mime, ext = "application/json; charset=utf-8", "json"
            else:
                content = build_links_csv(rows)
                mime, ext = "text/csv; charset=utf-8", "csv"
            name = f"links_published_{source}_{state}_{ts}.{ext}"
            try:
                ctx.exports_dir.mkdir(parents=True, exist_ok=True)
                (ctx.exports_dir / name).write_bytes(content)
                _prune_exports(ctx.exports_dir)
            except OSError:
                pass
            self._bytes(content, mime, filename=name)

        # ---------------------------------------------------------- Nexus
        def _nexus_filters(self, qs: dict) -> dict:
            return {"q": self._g(qs, "q"), "sort": self._g(qs, "sort", NEXUS_DEFAULT_SORT),
                    "files": self._g(qs, "files", "all"), "adult": self._g(qs, "adult", "all"),
                    "char": self._g(qs, "char", "all"), "fmt": self._g(qs, "fmt", ""),
                    "game": self._g(qs, "game", "wuwa") or "wuwa"}

        def _modulus_filters(self, qs: dict) -> dict:
            return {"q": self._g(qs, "q"), "sort": self._g(qs, "sort", "updated_desc"),
                    "char": self._g(qs, "char", "all"), "mode": self._g(qs, "mode", "all"),
                    "ids": self._ids(qs) if "ids" in qs else None,
                    "game": self._g(qs, "game", "wuwa") or "wuwa"}

        def _modulus_get(self, path: str, qs: dict):
            if path == "/api/modulus/stats":
                _mg = self._g(qs, "game", "wuwa") or "wuwa"
                return self._json(ctx.store.modulus_stats(_mg))
            if path.startswith("/api/modulus/links/"):
                raw_id = path[len("/api/modulus/links/"):].strip("/")
                try:
                    mid = int(raw_id)
                except (TypeError, ValueError):
                    return self._json({"ok": False, "error": "非法 mod id"}, 400)
                if mid <= 0:
                    return self._json({"ok": False, "error": "非法 mod id"}, 400)
                try:
                    links = modulus_fetch_netdisk(mid)
                except Exception as e:  # noqa: BLE001
                    return self._json({"ok": False, "error": str(e)[:160]}, 502)
                return self._json({"ok": True, **links})
            if path == "/api/modulus/mods":
                try: page = int(self._g(qs, "page", "1") or 1)
                except (TypeError, ValueError): page = 1
                try: perpage = int(self._g(qs, "perpage", "100") or 100)
                except (TypeError, ValueError): perpage = 100
                page = max(1, page); perpage = max(1, min(200, perpage))
                _mf = self._modulus_filters(qs); _mg = _mf["game"]
                total, items = ctx.store.modulus_query(_mf, page, perpage)
                if ctx.thumbs:
                    try:
                        raw_proxy = ctx.store.get_meta("gb_proxy_base")
                        if raw_proxy is None:
                            raw_proxy = GB_PROXY_DEFAULT
                        _, _nx = ctx.store.modulus_query(_mf, page + 1, perpage)
                        buf = []
                        for m in list(items) + list(_nx):
                            key, cands = ctx.store.modulus_image_candidates(
                                m["id"], _mg, rendition="preview")
                            cc = []
                            for u in cands:
                                for c in cloud_candidates(str(raw_proxy or ""), u):
                                    if c and c not in cc:
                                        cc.append(c)
                            if cc:
                                buf.append((m["id"], key, cc))
                        if buf:
                            ctx.thumbs.enqueue(buf, urgent=True)
                    except Exception:  # noqa: BLE001
                        pass
                return self._json({"total": total, "page": page, "perpage": perpage, "items": items})
            if path.startswith("/api/modulus/mods/"):
                _mp = [x for x in path[len("/api/modulus/mods/"):].split("/") if x]
                if len(_mp) == 1 and _path_id(_mp[0]) is not None:
                    _mg = self._g(qs, "game", "wuwa") or "wuwa"
                    _d = ctx.store.modulus_get(_path_id(_mp[0]), _mg)
                    if not _d:
                        return self._json({"error": "未找到该 mod"}, 404)
                    return self._json(_d)
                return self._json({"error": "非法 id"}, 400)
            if path == "/api/modulus/account":
                _tok = ctx.store.get_secret("modulus_auth_token") or ""
                if not _tok:
                    return self._json({"logged_in": False})
                _r = modulus_auth_me(_tok)
                if _r.get("ok"):
                    _u = _r.get("user") or {}
                    return self._json({"logged_in": True, "username": _u.get("username") or ctx.store.get_meta("modulus_user_name") or ""})
                return self._json({"logged_in": False, "expired": bool(_r.get("status") == 401)})
            return self._json({"error": "not found"}, 404)

        def _modulus_post(self, path: str, body: dict):
            if path == "/api/modulus/sync":
                games = body.get("games")
                if not isinstance(games, list):
                    games = [body.get("game")] if body.get("game") else None
                ctx.tasks.start_modulus_sync(games)
                return self._json({"started": True, "task": ctx.tasks.status()}, 202)
            if path == "/api/modulus/install-url":
                try: mid = int(body.get("id") or 0)
                except (TypeError, ValueError): mid = 0
                if mid <= 0:
                    return self._json({"ok": False, "error": "缺少 Mod id"}, 400)
                _tok = ctx.store.get_secret("modulus_auth_token") or ""
                return self._json(modulus_install_url(str(body.get("game") or "wuwa"), mid,
                                                        str(body.get("modMode") or ""), _tok))
            if path == "/api/modulus/login":
                _u = str(body.get("username") or "").strip()
                _pw = str(body.get("password") or "")
                if not _u or not _pw:
                    return self._json({"ok": False, "error": "请输入模序用户名和密码"}, 400)
                _r = modulus_auth_login(_u, _pw)
                if not _r.get("ok"):
                    return self._json({"ok": False, "error": _r.get("error") or "登录失败"}, 400)
                try:
                    ctx.store.set_secret("modulus_auth_token", _r.get("token") or "")
                except SecretStorageError as e:
                    return self._json({"ok": False, "error": f"无法安全保存登录令牌：{e}"}, 500)
                _usr = _r.get("user") or {}
                ctx.store.set_meta("modulus_user_name", _usr.get("username") or _u)
                return self._json({"ok": True, "username": _usr.get("username") or _u})
            if path == "/api/modulus/logout":
                _tok = ctx.store.get_secret("modulus_auth_token") or ""
                if _tok: modulus_auth_logout(_tok)
                ctx.store.set_secret("modulus_auth_token", "")
                ctx.store.set_meta("modulus_user_name", "")
                return self._json({"ok": True})
            return self._json({"error": "not found"}, 404)

        def _nexus_get(self, path: str, qs: dict):
            if path == "/api/nexus/settings":
                _ng = self._g(qs, "game", "wuwa") or "wuwa"
                key = ctx.store.get_secret("nexus_api_key") or ""
                hint = ("…" + key[-4:]) if len(key) >= 8 else ("已保存" if key else "")
                try:
                    rate = json.loads(ctx.store.get_meta("nexus_rate_info") or "{}")
                except json.JSONDecodeError:
                    rate = {}
                return self._json({
                    "has_key": bool(key), "key_hint": hint,
                    "user": ctx.store.get_meta("nexus_user_name") or "",
                    "is_premium": (ctx.store.get_meta("nexus_is_premium") or "0") == "1",
                    "domain": GAME_DOMAINS.get(_ng, DEFAULT_DOMAIN),
                    "game": _ng,
                    "rate": rate,
                    "stats": ctx.store.nexus_stats(_ng),
                    "task": ctx.tasks.status(),
                    "nxm_registered": nxm_registered(),
                    "nxm_usable": supports_vortex_any(ctx.store),
                })
            if path == "/api/nexus/mods":
                try: page = int(self._g(qs, "page", "1") or 1)
                except (TypeError, ValueError): page = 1
                try: perpage = int(self._g(qs, "perpage", "50") or 50)
                except (TypeError, ValueError): perpage = 50
                page = max(1, page); perpage = max(1, min(200, perpage))
                _nf = self._nexus_filters(qs)
                if "ids" in qs: _nf["ids"] = self._ids(qs)
                total, items = ctx.store.nexus_query(_nf, page, perpage)
                if ctx.thumbs:
                    try:
                        raw_proxy = ctx.store.get_meta("gb_proxy_base")
                        if raw_proxy is None:
                            raw_proxy = GB_PROXY_DEFAULT
                        buf = []
                        _ngx = _nf.get("game") or "wuwa"
                        for m in items:
                            th = m.get("picture") or m.get("thumb") or ""
                            if th:
                                key = f"nexus:{_ngx}:{th}"
                                buf.append((m["id"], key,
                                            cloud_candidates(str(raw_proxy or ""), th)))
                        if buf:
                            ctx.thumbs.enqueue(buf, urgent=True)
                    except Exception:  # noqa: BLE001
                        pass
                return self._json({"total": total, "page": page, "perpage": perpage, "items": items})
            if path.startswith("/api/nexus/mods/"):
                rest = [p for p in path[len("/api/nexus/mods/"):].split("/") if p]
                _ng = self._g(qs, "game", "wuwa") or "wuwa"
                _mid = _path_id(rest[0]) if rest else None
                if len(rest) == 2 and _mid is not None and rest[1] == "description":
                    return self._nexus_description(_mid, _ng)
                if len(rest) == 1 and _mid is not None:
                    d = ctx.store.nexus_get(_mid, _ng)
                    if not d:
                        return self._json({"error": "未找到该 mod（请先同步 Nexus 列表）"}, 404)
                    return self._json(d)
                return self._json({"error": "非法 id"}, 400)
            if path == "/api/nexus/inbox":
                return self._json({"items": self._inbox_load()})
            if path == "/api/nexus/download":
                return self._nexus_download(qs)
            if path == "/api/nexus/links.txt":
                _ng = self._g(qs, "game", "wuwa") or "wuwa"
                _nd = GAME_DOMAINS.get(_ng, DEFAULT_DOMAIN)
                rows = ctx.store.nexus_export_rows({"ids": self._ids(qs), "game": _ng})
                lines, seen = [], set()
                for r in rows:
                    for fl in (r.get("files") or []):
                        u = NexusClient.manual_file_url(r["id"], fl.get("id") or 0, _nd)
                        if u not in seen:
                            seen.add(u)
                            lines.append(u)
                return self._text("\n".join(lines) + ("\n" if lines else ""))
            if path == "/api/nexus/export":
                return self._nexus_export(qs)
            return self._json({"error": "not found"}, 404)

        # ---------------------------------------------------------- 简介与翻译
        def _detect_jasm_dirs(self) -> list:
            hits = []
            for base in (Path(os.environ.get("LOCALAPPDATA", "")) / "JASM",
                         Path(os.environ.get("APPDATA", "")) / "JASM"):
                if not base.is_dir():
                    continue
                for cfg in base.glob("ApplicationData_*/LocalSettings.json"):
                    try:
                        raw = json.loads(cfg.read_text(encoding="utf-8-sig"))
                        mm = json.loads(raw.get("ModManagerOptions") or "{}")
                        pth = mm.get("ModsFolderPath") or ""
                        if pth and os.path.isdir(pth):
                            hits.append({"game": cfg.parent.name.replace("ApplicationData_", ""),
                                         "mods_dir": pth})
                    except Exception:  # noqa: BLE001
                        pass
            return hits


        def _resolve_folder(self, body: dict):
            """按文件夹名解析绝对路径：JASM/已知基目录优先，再扫描盘根（深度≤3，限量）。"""
            name = str((body or {}).get("name") or "").strip().strip("\\/")
            if not name:
                return self._json({"matches": []})
            name_l = name.lower()
            picked_s = _folder_fingerprints((body or {}).get("files") or [])
            bases = []
            try:
                bases += [h["mods_dir"] for h in self._detect_jasm_dirs()]
            except Exception:  # noqa: BLE001
                pass
            _prof = os.environ.get("USERPROFILE") or str(Path.home())
            bases += [str(Path(ctx.store.path).parent.parent), "E:\\MCMOD", "E:\\MCMODXZ",
                      str(Path(_prof) / "Desktop"), "E:\\", "D:\\"]
            seen, out = set(), []

            def _push(pth: str) -> None:
                if pth not in seen and os.path.basename(pth.rstrip("\\/").lower()) == name_l:
                    seen.add(pth)
                    out.append(pth)

            for b in bases:
                bp = Path(b)
                if bp.is_dir():
                    _push(str(bp))
                    try:
                        for ch in bp.iterdir():
                            if not ch.is_dir():
                                continue
                            _push(str(ch))
                            # 再看一层：常见布局是 <盘根>\mod存放\<Mod 名>
                            try:
                                for g in ch.iterdir():
                                    if g.is_dir():
                                        _push(str(g))
                            except OSError:
                                pass
                    except OSError:
                        pass
            if len(out) < 2 or picked_s:       # 唯一命中且无指纹时才跳过扫描；否则全根扫
                skip = {"$recycle.bin", "system volume information", "windows",
                        "program files", "program files (x86)", "steamlibrary",
                        "steamapps", "comfyui-aki-v1.7", "appdata"}
                prof = Path(os.environ.get("USERPROFILE") or str(Path.home()))
                roots = [str(prof / "Desktop"), str(prof / "Downloads"),
                         str(prof / "Documents"), "E:\\", "D:\\", str(prof)]
                deadline = time.time() + 6.0        # 兜底定位最多占 6 秒，别把界面挂死
                for root in roots:
                    if not Path(root).is_dir():
                        continue
                    for dirpath in _walk_find_dir(root, name_l, skip, 8000, deadline):
                        _push(dirpath)
                    if time.time() > deadline:
                        break

            if len(out) > 1 and picked_s:
                out.sort(key=lambda d: _score_folder(d, picked_s), reverse=True)
            return self._json({"matches": out[:6]})

        def _gb_detail(self, path: str):
            """GameBanana 单 mod 详情：简介（库内缓存，缺失才实时）+ 文件列表（实时）。

            简介/备用链接落库（mods.desc_full / mirrors_json）：GB ProfilePage 跨境
            1~5 秒且内容基本不变，已访问过的 mod 不再重复请求——**已访问的详情
            只剩一次 /Files 轻量校准**。文件列表始终走 /Files（ProfilePage 的
            _aFiles 只给最新未归档文件，见 04-E33），集合变化时回写校准。
            """
            parts = [p for p in path.split("/") if p]      # api gb mods <id> detail
            if len(parts) < 5 or _path_id(parts[3]) is None:
                return self._json({"error": "非法 id"}, 400)
            mid = _path_id(parts[3])
            row = ctx.store.get_mod(mid)
            desc = (row or {}).get("desc_full") or ""
            mirrors = (row or {}).get("mirrors") or []
            d = None
            if not desc:                    # 首次访问：ProfilePage 拉简介/备用链接
                try:
                    d = ctx.client.mod_detail(mid)
                except Exception as e:  # noqa: BLE001
                    return self._json({"error": f"获取失败：{e}"}, 502)
                desc = (d.get("description") or "").strip()
                mirrors = d.get("mirrors") or []
            files_err = ""
            try:
                live = ctx.client.mod_files(mid).get("files") or []
            except Exception as e:  # noqa: BLE001  轻量接口失败时退回详情页数据（或库内快照）
                files_err = f"{type(e).__name__}: {e}"[:300]
                live = (d or {}).get("files") or (row or {}).get("files") or []
            reconciled = 0
            fallback = (row or {}).get("added_ts")
            try:
                need_write = False
                if live and files_sig((row or {}).get("files") or []) != files_sig(live):
                    need_write = True
                if desc and not (row or {}).get("desc_full"):
                    need_write = True       # 简介是刚拉的，落库供下次秒出
                if need_write:
                    ctx.store.set_detail({"id": mid, "files": live,
                                          "description": desc, "mirrors": mirrors})
                    if live and files_sig((row or {}).get("files") or []) != files_sig(live):
                        reconciled = 1 if (row or {}).get("links_fetched") else 2
            except Exception:  # noqa: BLE001  校准失败不影响详情展示
                pass
            # 实时返回的文件也要带规范化时间字段，否则前端渲染成「未知」；
            # 并按发布时间倒序统一顺序（接口原顺序不保证有序）
            files_out = sort_files([normalize_published(f, fallback) for f in live])
            return self._json({"id": mid,
                               "name": (row or {}).get("name") or ((d or {}).get("name") or ""),
                               "description": desc,
                               "mirrors": mirrors,
                               "files": files_out, "file_count": len(files_out),
                               "reconciled": reconciled, "files_err": files_err})

        def _nexus_description(self, mod_id: int, game: str = "wuwa"):
            try:
                info = ctx.nexus(game).mod_description(mod_id)
            except (NexusError, NexusAuthError, NexusPremiumRequired) as e:
                return self._json({"error": f"获取简介失败：{e}"}, 502)
            info["description"] = clean_description(info.get("description") or "")
            return self._json(info)

        def _translate(self, body: dict):
            text = str(body.get("text") or "")
            result = translate_text(ctx.store, text)
            if result.get("error"):
                return self._json(result, 502)
            return self._json(result)

        def _speedtest(self, body: dict):
            """线路测速：对 GameBanana / Nexus / 国际基线 各做一次限速下载采样。

            GB 直连优先（国内可直连，代理常 502），其余代理优先；
            任一通道失败自动回退另一条路（每条路独立 10 秒预算）。
            """
            direct = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            proxied = urllib.request.build_opener()
            targets = [
                ("GameBanana 直链", "https://gamebanana.com/dl/1827223",
                 {"Range": "bytes=0-3145727", "User-Agent": "Mozilla/5.0"}, True),
                ("Nexus CDN", "https://staticdelivery.nexusmods.com/mods/6466/images/2/"
                              "2-1717005303-1715587612.png",
                 {"User-Agent": "Mozilla/5.0", "Referer": "https://www.nexusmods.com/"}, False),
                ("国际基线 Cloudflare", "https://speed.cloudflare.com/__down?bytes=8000000",
                 {"User-Agent": "Mozilla/5.0"}, False),
            ]
            results = []
            for name, url, headers, prefer_direct in targets:
                entry = {"name": name, "ok": False, "rate_bps": 0, "ttfb_ms": None,
                         "bytes": 0, "error": ""}
                openers = ([("直连", direct), ("代理", proxied)] if prefer_direct
                           else [("代理", proxied), ("直连", direct)])
                for via, opener in openers:
                    a_start = time.time()
                    try:
                        req = urllib.request.Request(url, headers=headers)
                        total, first = 0, None
                        with opener.open(req, timeout=15) as r:
                            while True:
                                if time.time() - a_start > 10.0 or total >= 3_000_000:
                                    break
                                chunk = r.read(65536)
                                if not chunk:
                                    break
                                if first is None:
                                    first = time.time()
                                total += len(chunk)
                        elapsed = time.time() - a_start
                        entry.update({"ok": total > 0,
                                      "rate_bps": int(total / max(0.001, elapsed)),
                                      "ttfb_ms": int((first - a_start) * 1000) if first else None,
                                      "bytes": total, "via": via})
                        break
                    except Exception as e:  # noqa: BLE001
                        entry["error"] = f"{via}：{str(e)[:80]}"
                        continue
                results.append(entry)
            return self._json({"ok": True, "results": results})

        def _downloads_batch(self, body: dict):
            """把勾选的 Mod 加入下载队列：每个 Mod 取最新非归档的主文件。"""
            src = str(body.get("source") or "gb").lower()
            mode = str(body.get("mode") or "internal").lower()
            game = str(body.get("game") or "wuwa")
            try:
                ids = _safe_ids([int(x) for x in (body.get("ids") or [])])
            except (TypeError, ValueError):
                return self._json({"error": "ids 参数错误"}, 400)
            ids = list(dict.fromkeys(ids))[:500]
            if not ids:
                return self._json({"error": "未选择任何 Mod"}, 400)
            if src == "nexus":
                if not (ctx.store.get_secret("nexus_api_key") or ""):
                    return self._json({"ok": False, "reason": "no_key",
                                       "message": "Nexus 批量下载需要 API Key（且账号为 Premium）才能取直链"})
                try:
                    nx = ctx.nexus(game)
                except Exception as e:  # noqa: BLE001
                    return self._json({"ok": False, "reason": "error", "message": str(e)})
                queued = existing = no_file = 0
                errs = []
                for mid in ids:
                    d = ctx.store.nexus_get(mid, game)
                    if not d:
                        errs.append(f"{mid}: 未找到")
                        continue
                    fs = d.get("files") or []
                    cand = [f for f in fs if f.get("id") and str(f.get("category") or "").upper() in ("MAIN", "UPDATE")]
                    if not cand:
                        cand = [f for f in fs if f.get("id") and str(f.get("category") or "").upper() not in ("ARCHIVED", "OLD_VERSION")]
                    if not cand:
                        no_file += 1
                        continue
                    f = sorted(cand, key=lambda x: int(x.get("published_ts") or x.get("date_ts") or 0), reverse=True)[0]
                    try:
                        links = nx.premium_download_link(mid, int(f["id"]))
                    except NexusPremiumRequired as e:
                        return self._json({"ok": False, "reason": "not_premium", "message": str(e)})
                    except NexusAuthError as e:
                        return self._json({"ok": False, "reason": "bad_key", "message": str(e)})
                    except NexusError as e:
                        errs.append(f"{mid}: {str(e)[:80]}")
                        continue
                    if not links:
                        no_file += 1
                        continue
                    uri = links[0].get("uri") or ""
                    try:
                        did, ex = ctx.downloads.start(uri, f.get("name") or d.get("name") or "nexus_download",
                                                      int(f.get("size") or 0), mid)
                        if ex: existing += 1
                        else: queued += 1
                    except Exception as e:  # noqa: BLE001
                        errs.append(f"{mid}: {str(e)[:60]}")
                return self._json({"ok": True, "source": src, "requested": len(ids), "queued": queued,
                                   "existing": existing, "no_file": no_file, "failed": len(errs), "errors": errs[:20]})
            queued = existing = no_file = 0
            errs = []
            task_ids = []
            for mid in ids:
                d = ctx.store.get_mod(mid)
                if not d:
                    errs.append(f"{mid}: 未找到"); continue
                fs = sort_files(d.get("files") or [])
                cand = [f for f in fs if f.get("url") and not f.get("archived")
                        and str(f.get("av") or "").lower() != "infected"]
                if not cand:
                    cand = [f for f in fs if f.get("url") and not f.get("archived")]
                if not cand:
                    no_file += 1; continue
                f = cand[0]
                try:
                    if mode in ("idm", "gopeed"):
                        pushed = self._push_external_download(f["url"], f.get("name") or d.get("name") or "download", mode)
                        if not pushed.get("ok"):
                            errs.append(f"{mid}: {str(pushed.get('message') or '推送失败')[:80]}")
                            continue
                        queued += 1
                        if pushed.get("task_id"):
                            task_ids.append(str(pushed["task_id"]))
                    else:
                        did, ex = ctx.downloads.start(f["url"], f.get("name") or d.get("name") or "download",
                                                      int(f.get("size") or 0), mid)
                        if ex: existing += 1
                        else: queued += 1
                except Exception as e:  # noqa: BLE001
                    errs.append(f"{mid}: {str(e)[:60]}")
            return self._json({"ok": True, "source": src, "mode": mode, "requested": len(ids), "queued": queued,
                               "existing": existing, "no_file": no_file, "failed": len(errs), "errors": errs[:20],
                               "task_ids": task_ids})

        def _nexus_download(self, qs: dict):
            mid = self._g(qs, "mod_id")
            fid = self._g(qs, "file_id")
            _ng = self._g(qs, "game", "wuwa") or "wuwa"
            if not (mid.isdigit() and fid.isdigit()):
                return self._json({"error": "缺少 mod_id / file_id 参数"}, 400)
            mid, fid = int(mid), int(fid)
            manual = NexusClient.manual_file_url(mid, fid, GAME_DOMAINS.get(_ng, DEFAULT_DOMAIN))
            if not (ctx.store.get_secret("nexus_api_key") or ""):
                return self._json({
                    "ok": False, "reason": "no_key", "manual_url": manual,
                    "message": "未配置 API Key：配置 Key 且账号为 Premium 后可经接口获取直链；"
                               "否则请到文件页手动下载。"})
            try:
                links = ctx.nexus(_ng).premium_download_link(mid, fid)
                safe_links = []
                for l in links:
                    u = safe_download_uri(l.get("uri") or "")
                    if u:
                        safe_links.append({"name": l.get("name"), "uri": u})
                if not safe_links:
                    return self._json({"ok": False, "reason": "bad_uri", "manual_url": manual,
                                       "message": "Nexus 返回的下载地址协议或主机不受信任，已拒绝。"})
                return self._json({"ok": True, "manual_url": manual, "links": safe_links})
            except NexusPremiumRequired as e:
                return self._json({"ok": False, "reason": "not_premium",
                                   "manual_url": manual, "message": str(e)})
            except NexusAuthError as e:
                return self._json({"ok": False, "reason": "bad_key",
                                   "manual_url": manual, "message": str(e)})
            except NexusError as e:
                return self._json({"ok": False, "reason": "error",
                                   "manual_url": manual, "message": str(e)})

        def _nexus_export(self, qs: dict):
            fmt = (self._g(qs, "format", "csv") or "csv").lower()
            scope = (self._g(qs, "scope", "filter") or "filter").lower()
            if scope not in ("all", "ids", "filter"):
                return self._json({"error": "scope 只能是 all / ids / filter"}, 400)
            _ng = self._g(qs, "game", "wuwa") or "wuwa"
            _nd = GAME_DOMAINS.get(_ng, DEFAULT_DOMAIN)
            if scope == "all":
                f = {"game": _ng}
            elif scope == "ids":
                f = {"ids": self._ids(qs), "game": _ng}
            else:
                f = self._nexus_filters(qs)
            rows = ctx.store.nexus_export_rows(f)
            ts = time.strftime("%Y%m%d_%H%M%S")
            if fmt == "json":
                content, mime, ext = build_nexus_json(rows, _nd), "application/json; charset=utf-8", "json"
            elif fmt == "txt":
                content, mime, ext = build_nexus_txt(rows, _nd), "text/plain; charset=utf-8", "txt"
            else:
                content, mime, ext = build_nexus_csv(rows, _nd), "text/csv; charset=utf-8", "csv"
            name = f"nexus_mods_{scope}_{ts}.{ext}"
            try:
                ctx.exports_dir.mkdir(parents=True, exist_ok=True)
                (ctx.exports_dir / name).write_bytes(content)
                _prune_exports(ctx.exports_dir)
            except OSError:
                pass
            self._bytes(content, mime, filename=name)

        # ---------------------------------------------------------- nxm 收件箱
        def _inbox_load(self) -> list:
            try:
                data = json.loads(ctx.store.get_meta("nxm_inbox") or "[]")
            except (json.JSONDecodeError, TypeError):
                return []
            # 损坏/旧格式（不是数组、或混入非对象元素）当空收件箱，避免 _inbox_push 的 insert 崩成 500
            if not isinstance(data, list):
                return []
            return [x for x in data if isinstance(x, dict)]

        def _inbox_push(self, item: dict) -> None:
            items = self._inbox_load()
            items.insert(0, item)
            ctx.store.set_meta("nxm_inbox", json.dumps(items[:5], ensure_ascii=False))

        def _nexus_nxm(self, body: dict):
            """接收网页「Mod manager download」生成的 nxm:// 链接，解析出下载直链。

            非会员凭链接里的 key+expires 走 Nexus 官方接口拿直链（合规通道），
            拿到后自动复制到剪贴板，并记入收件箱。
            """
            url = str(body.get("url") or "").strip()
            try:
                info = parse_nxm(url)
            except NexusError as e:
                return self._json({"error": str(e)}, 400)
            domain = info.get("domain") or ""
            if domain not in GAME_DOMAINS.values():
                return self._json(
                    {"error": f"该链接属于 {domain or '未知游戏'}，本应用不支持"}, 400)
            _ng = next((k for k, v in GAME_DOMAINS.items() if v == domain), "wuwa")
            try:
                mid, fid = int(info["mod_id"]), int(info["file_id"])
            except (TypeError, ValueError):
                return self._json({"error": "nxm 链接缺少 mod_id / file_id"}, 400)
            key = info.get("key") or None
            exp_raw = str(info.get("expires") or "")
            expires = int(exp_raw) if exp_raw.isdigit() else None
            manual = NexusClient.manual_file_url(mid, fid, domain)
            item = {"ts": int(time.time()), "mod_id": mid, "file_id": fid}
            try:
                links = ctx.nexus(_ng).premium_download_link(mid, fid, key=key, expires=expires)
                link = ((links[0] or {}).get("uri") if links else None) or ""
                if not link:
                    raise NexusError("Nexus 未返回下载直链")
                item.update({"ok": True, "link": link,
                             "cdn": (links[0] or {}).get("name") or "",
                             "copied": copy_text_to_clipboard(link)})
            except NexusPremiumRequired as e:
                item.update({"ok": False, "message": str(e), "manual_url": manual})
            except NexusAuthError as e:
                item.update({"ok": False, "message": str(e), "manual_url": manual})
            except NexusError as e:
                item.update({"ok": False, "message": str(e), "manual_url": manual})
            self._inbox_push(item)
            return self._json({"item": item})

        def _nexus_post(self, path: str, body: dict):
            # 注意：本函数只处理 /api/nexus/* 路径；/api/translate 在 do_POST 调度
            if path == "/api/nexus/key":
                key = (body.get("api_key") or "").strip()
                if not key:
                    for k in ("nexus_api_key", "nexus_user_name", "nexus_is_premium"):
                        ctx.store.set_meta(k, "")
                    return self._json({"ok": True, "cleared": True})
                nx = NexusClient(api_key=key, min_interval=ctx.client.min_interval)
                try:
                    info = nx.validate_key()
                except (NexusAuthError, NexusError) as e:
                    return self._json({"error": f"Key 校验失败：{e}"}, 400)
                try:
                    ctx.store.set_secret("nexus_api_key", key)
                except SecretStorageError as e:
                    return self._json({"error": f"无法安全保存 API Key：{e}"}, 500)
                ctx.store.set_meta("nexus_user_name", str(info.get("name") or ""))
                ctx.store.set_meta("nexus_is_premium", "1" if info.get("is_premium") else "0")
                return self._json({"ok": True, "user": info.get("name"),
                                   "is_premium": bool(info.get("is_premium"))})
            if path == "/api/nexus/sync/all":
                ctx.tasks.start_nexus_sync_all(body.get("games") or None)
                return self._json({"started": True, "task": ctx.tasks.status()}, 202)
            if path == "/api/nexus/sync":
                ctx.tasks.start_nexus_sync(str(body.get("game") or "wuwa"))
                return self._json({"started": True, "task": ctx.tasks.status()}, 202)
            if path == "/api/nexus/nxm":
                return self._nexus_nxm(body)
            if path == "/api/nexus/files/all":
                force = bool(body.get("force"))
                raw_games = body.get("games")
                wanted = set(raw_games) if isinstance(raw_games, list) and raw_games else set(GAME_IDS)
                ids_by_game = {}
                for g in GAME_IDS:
                    if g not in wanted:
                        continue
                    f = {"game": g}
                    if not force:
                        f["files"] = "0"
                    ids = ctx.store.nexus_target_ids(f, None)
                    if ids:
                        ids_by_game[g] = ids
                total = sum(len(v) for v in ids_by_game.values())
                if not total:
                    return self._json({"started": False, "queued": 0,
                                       "message": "没有需要抓取的 mod（都已抓取过或筛选为空）"})
                ctx.tasks.start_nexus_files_all(ids_by_game)
                return self._json({"started": True, "queued": total,
                                   "per_game": {g: len(v) for g, v in ids_by_game.items()},
                                   "task": ctx.tasks.status()}, 202)
            if path == "/api/nexus/files":
                mode = str(body.get("mode") or "filter")
                force = bool(body.get("force"))
                _ng = str(body.get("game") or "wuwa")
                limit = body.get("limit")
                limit = int(limit) if limit else None
                if mode == "ids":
                    ids = _safe_ids(str(i) for i in (body.get("ids") or []) if str(i).isdigit())
                    if not ids:
                        return self._json({"error": "未选择任何 mod"}, 400)
                    if not force:
                        ids = ctx.store.nexus_filter_not_fetched(ids, _ng)
                elif mode in ("filter", "all"):
                    filters = dict(body.get("filters") or {}) if mode == "filter" else {}
                    filters.setdefault("game", _ng)
                    if not force:
                        filters["files"] = "0"
                    ids = ctx.store.nexus_target_ids(filters, limit)
                else:
                    return self._json({"error": f"未知模式：{mode}"}, 400)
                if not ids:
                    return self._json({"started": False, "queued": 0,
                                       "message": "没有需要抓取的 mod（都已抓取过或筛选为空）"})
                ctx.tasks.start_nexus_files(ids, _ng)
                return self._json({"started": True, "queued": len(ids),
                                   "task": ctx.tasks.status()}, 202)
            return self._json({"error": "not found"}, 404)

    return Handler


class LocalServer(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        """吞掉连接被强关的噪音（应用被安装器杀掉/页面刷新时的正常现象）。"""
        import sys as _s
        exc = _s.exc_info()[1]
        if isinstance(exc, (ConnectionResetError, ConnectionAbortedError, TimeoutError)):
            return
        super().handle_error(request, client_address)

    """仅本机使用：禁用地址复用，避免 Windows 下两个进程同时绑定同一端口。"""
    allow_reuse_address = False
    daemon_threads = True


def create_server(store: Store, client: GameBananaClient, tasks: TaskManager,
                  host: str, port: int, web_dir: Path, exports_dir: Path,
                  nexus_factory=None, downloads_dir: Path | None = None,
                  thumbs=None) -> ThreadingHTTPServer:
    ctx = AppContext(store, client, tasks, web_dir, exports_dir, nexus_factory,
                     downloads_dir, thumbs)
    return LocalServer((host, port), make_handler(ctx))
