# -*- coding: utf-8 -*-
"""应用内下载管理器 v5：GameBanana 文件多线程分段下载。

特性：
  多级直链回退（存储直链 → API 解析 → /dl/ 页）×（直连优先/代理兜底）
  ≥10MB 自动 6 线程分段 + 自适应增线程（每连接 <200KB/s 时增至最多 10）
  取消 = 立即关闭连接（不再等超时）；同文件防重复任务
  首字节看门狗：25 秒无数据自动换下一个源；全部失败给出明确原因
  压缩包魔数校验：杜绝把错误网页存成 Mod
  临时隔离：分片与半成品写在 <下载目录>/.mcmx_tmp/<任务id>/（隐藏属性），
            合并校验通过才 os.replace 出最终文件——下载中目录里看不到半成品
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.request
import uuid
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

class _StrictHostRedirect(urllib.request.HTTPRedirectHandler):
    """更新下载专用：重定向每一跳都必须仍是 HTTPS + 白名单 host。"""
    def __init__(self, allowed):
        self.allowed = set(allowed or ())

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        u = urlsplit(newurl)
        if (u.scheme != "https" or (u.hostname or "").lower() not in self.allowed
                or u.username is not None or u.password is not None
                or u.port not in (None, 443)):
            raise urllib.error.HTTPError(newurl, code, "redirect host not allowed", headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/155.0.0.0 Safari/537.36 Edg/155.0.0.0"
MULTI_MIN = 3 * 1024 * 1024
MIN_VALID_BYTES = 16           # 合法小文件下限（605B 的 Mod 文件应可用）；1B 错误响应仍拒绝
SEG_MAX = 320                  # 兼容旧引用；实际按站点取值见下
SEG_MAX_GB = 192               # GameBanana filecache：每连接 15~25KB/s，靠堆并发（192→3.8MB/s，231017 实测）
SEG_MAX_NEXUS = 24             # Nexus CDN：不限单连接，少而稳更快，段太多反而被 429/RST
SEG_MIN_GB = 1 * 1024 * 1024   # GB：每段 1MB（站点限流时更细的段收益不稳定，且更易触发风控）
SEG_MIN_NEXUS = 1 * 1024 * 1024  # Nexus：小块反而增加请求开销
SEG_BUDGET = 256               # 全局并发预算：多任务同时下载时按任务数均分，避免叠加过量连接
CHUNK_SLOW = 32768             # 慢速站点小块读：断流/看门狗更灵敏
CHUNK_FAST = 262144            # 快速站点大块读：少 syscall、少 GIL 争用
SEG_MIN_BYTES = 1 * 1024 * 1024   # 单段最小 1MB（再小就是建连开销大于收益）
PER_CONN_SLOW = 200 * 1024


def _retry_after_seconds(value, default: float = 3.0) -> float:
    """解析 Retry-After（秒数）；没有/非法就用默认值。上限 120 秒，避免被离谱值挂死。"""
    try:
        v = float(str(value).strip())
        if v >= 0:
            return min(120.0, v)
    except (TypeError, ValueError):
        pass
    return float(default)


def _tail_timeouts(remaining: int) -> tuple[float, float]:
    """尾段小剩量时缩短超时，让“卡住的段”更快重连；返回 (请求超时, 首字节超时)。"""
    if remaining < 512 * 1024:
        return 5.0, 5.0
    if remaining < 2 * 1024 * 1024:
        return 8.0, 8.0
    return 20.0, float(FIRSTBYTE_TIMEOUT)


def _tail_stall_limit(remaining: int) -> float:
    """段级看门狗：剩得越少越快强关重连（站点常对个别区间直接不返数据）。"""
    if remaining < 512 * 1024:
        return 5.0
    if remaining < 4 * 1024 * 1024:
        return 10.0
    return float(SEG_STALL_CLOSE)


def _ema_rate(prev: float, raw: float, alpha: float = 0.4) -> float:
    """显示用速率指数平滑：GB 的 filecache 一阵一阵爆发，瞬时值会让「剩余时间」跳得离谱。"""
    return raw if prev <= 0 else prev * (1 - alpha) + raw * alpha


def _max_segs_for(size: int, host_cap: int, is_gb: bool) -> int:
    """按文件大小与站点连接上限算分段数：**每个任务独立跑满自己的 host_cap**。
    旧版把 256 的全局预算按并发任务数均分（3 个一起下只剩 85 线程）→ 三个一起慢。"""
    if is_gb:
        return max(2, min(host_cap, max(2, size // (128 * 1024))))
    return max(2, min(host_cap, size // SEG_MIN_NEXUS))
PROXY_MAX_SEGS = 32      # 走代理时的并发上限（实测代理聚合在 32 并发就接近饱和）
MONITOR_EVERY = 3.0
FIRSTBYTE_TIMEOUT = 25
SEG_STALL_CLOSE = 40           # 单段 40 秒零字节才强关重连（12 秒会误杀慢连接）
STALL_ABORT = 45               # 全段连续无进展多少秒判定"挂了"（而不是无限等待）
TMP_DIRNAME = ".mcmx_tmp"      # 下载临时目录名（带隐藏属性，每任务一个子目录）
TMP_ORPHAN_AGE = 30            # 孤儿临时目录最小年龄（秒），避开"刚建目录"的竞态窗口
INSTALLER_SWEEP_AGE = 15 * 60  # 安装包至少闲置这么久才允许清扫（待安装凭证 600 秒过期）


class _Cancelled(Exception):
    pass


class _Stuck(Exception):
    pass


class _RateLimited(Exception):
    """站点返回 429/503：要求降并发并退避重试。"""
    def __init__(self, retry_after: float = 0.0):
        super().__init__("rate limited")
        self.retry_after = float(retry_after or 0.0)


class _Seg:
    __slots__ = ("idx", "start", "end", "done", "path", "resp", "last_progress")

    def __init__(self, idx, start, end, path):
        # end=None 表示未知总长（无 Content-Length 的流式下载），按顺序连续写入
        self.idx, self.start, self.end, self.path = idx, start, end, path
        self.done = 0
        self.resp = None              # 当前连接的响应（看门狗据此强关）
        self.last_progress = time.time()

    @property
    def remaining(self):
        if self.end is None:
            return 10**18
        return self.end - (self.start + self.done) + 1


def _stuck_check(got_flag: dict, r) -> None:
    """首字节看门狗：到点仍无数据 → 关闭响应，让阻塞中的读取立即报错换源。"""
    if got_flag["n"] == 0:
        _safe_close(r)


def _safe_close(r) -> None:
    try:
        r.close()
    except Exception:  # noqa: BLE001
        pass


def _hide(path: Path) -> None:
    """给临时目录打 Windows 隐藏属性（Explorer 默认不显示）。失败不影响功能。"""
    try:
        import ctypes
        k32 = ctypes.windll.kernel32
        attrs = k32.GetFileAttributesW(str(path))
        if attrs != -1 and not (attrs & 0x02):          # FILE_ATTRIBUTE_HIDDEN
            k32.SetFileAttributesW(str(path), attrs | 0x02)
    except Exception:  # noqa: BLE001  非 Windows / 无权限：忽略（目录名已带点前缀）
        pass


def _looks_like_html(head: bytes) -> bool:
    """识别错误页/网页内容；只对非 .html/.htm 文件用于最终校验。"""
    h = (head or b"")[:512].lstrip().lower()
    return (h.startswith(b"<!doctype html") or h.startswith(b"<html")
            or h.startswith(b"<head") or h.startswith(b"<body")
            or b"<html" in h[:256] or b"<!doctype" in h[:256])


_WIN_RESERVED = {"CON", "PRN", "AUX", "NUL",
                 *("COM%d" % i for i in range(1, 10)),
                 *("LPT%d" % i for i in range(1, 10))}


def safe_name(name: str) -> str:
    s = re.sub(r'[\\/:*?"<>|\r\n]+', "_", (name or "").strip())
    s = s.strip(" .")                       # Windows 不允许结尾的点/空格
    if not s or set(s) <= {"."}:            # "" / "." / ".." 都不是合法文件名（".." 还会指到上级目录）
        return "download.bin"
    if s.split(".", 1)[0].upper() in _WIN_RESERVED:   # CON/NUL/COM1 之类是设备名
        s = "_" + s
    return s[:150].rstrip(" .") or "download.bin"


def cd_filename(cd: str) -> str:
    """从 Content-Disposition 解析文件名：支持 filename*=UTF-8''百分号编码 与普通 filename。

    下载阶段与探测阶段必须用同一套解析，否则 filename* 里的 %XX 会被当成字面文件名。
    """
    if not cd:
        return ""
    m = re.search(r"filename\*?=\s*\"?(?:UTF-8'')?([^\";]+)\"?", cd, re.I)
    if not m:
        return ""
    raw = m.group(1).strip()
    try:
        raw = raw.encode("latin-1").decode("utf-8")   # 修复 UTF-8 头被按 latin-1 解码的乱码
    except (UnicodeDecodeError, UnicodeEncodeError):
        pass
    return urllib.parse.unquote(raw)


def unique_target(d, fname: str, used: set, keep_name: bool = False) -> tuple[str, Path]:
    """目标文件已存在或被别的任务占用时自动加 (1)(2)…，避免静默覆盖已有文件。

    keep_name=True 仅供已验证的更新任务使用（固定文件名）；普通下载即使名字以
    MODXZ- 开头也必须走冲突改名，不能被服务端 Content-Disposition 利用来覆盖现有文件。
    """
    d = Path(d)
    path = d / fname
    if keep_name:
        return fname, path
    base, ext = os.path.splitext(fname)
    n = 1
    while path.exists() or str(path).lower() in used:
        fname = f"{base} ({n}){ext}"
        path = d / fname
        n += 1
        if n > 500:
            break
    return fname, path


class DownloadManager:
    def __init__(self, base_dir: Path, store=None, installer_protector=None):
        self.base_dir = Path(base_dir)
        self.store = store
        self._installer_protector = installer_protector
        self.items: dict[str, dict] = {}
        self.lock = threading.Lock()
        self._responses: dict[str, list] = {}     # did -> [response]（取消/暂停时强关）
        self._runners: dict[str, threading.Thread] = {}   # did -> 当前下载线程（暂停/恢复用）
        # 全局限速令牌桶（0 = 不限速）
        self._rate_limit_bps = 0
        self._rl_lock = threading.Lock()
        self._rl_tokens = 0.0
        self._rl_last = time.time()
        # 站点限流（429/503）计数与冷却：_note_rate_limited 累加，各任务据此收敛并发
        self._rl_hits = 0
        self._rl_until = 0.0
        if store is not None:
            try:
                self._rate_limit_bps = max(0, int(store.get_meta("dl_rate_limit") or 0))
            except (TypeError, ValueError):
                self._rate_limit_bps = 0
        # 同时下载数量上限（0 = 不限）；默认 3
        self._max_concurrent = 3
        if store is not None:
            try:
                raw_mc = store.get_meta("dl_max_concurrent")
                if raw_mc not in (None, ""):
                    self._max_concurrent = max(0, min(20, int(raw_mc)))
            except (TypeError, ValueError):
                self._max_concurrent = 3
        # 延迟清扫：启动 3 分钟后清理下载目录里确认过期的更新安装包残留
        # （当前有效待安装文件与刚下载的文件都会跳过）
        threading.Thread(target=self._delayed_installer_sweep, daemon=True).start()
        # 下载持久化恢复：未完成的标记中断；下载目录孤儿文件恢复为本地记录
        if store is not None:
            threading.Thread(target=self._load_persisted, daemon=True,
                             name="dl-restore").start()

    def _protected_installers(self) -> set[str] | None:
        """当前待安装更新文件名（小写）；判断失败返回 None，表示保守跳过清扫。"""
        if not callable(self._installer_protector):
            return set()
        try:
            names = self._installer_protector() or ()
            return {str(x).lower() for x in names if str(x)}
        except Exception:  # noqa: BLE001
            return None

    def _sweep_installers(self, min_age: float) -> None:
        """只清理闲置超过 min_age 的旧安装包，排除待安装文件与活跃任务目标。"""
        protected = self._protected_installers()
        if protected is None:
            return
        cutoff = time.time() - max(0.0, float(min_age))
        with self.lock:
            active_paths = {str(e.get("path") or "").lower()
                            for e in self.items.values()
                            if e.get("state") not in ("done", "cancelled", "failed")}
        try:
            d = self.download_dir()
            for f in d.glob("MODXZ-*.exe"):
                try:
                    lname = f.name.lower()
                    if lname == "modxz.exe" or lname in protected:
                        continue
                    if str(f).lower() in active_paths:
                        continue
                    if f.stat().st_mtime > cutoff:
                        continue
                    f.unlink(missing_ok=True)
                except OSError:
                    pass
        except Exception:  # noqa: BLE001
            pass

    def _delayed_installer_sweep(self) -> None:
        time.sleep(180)
        self._sweep_installers(INSTALLER_SWEEP_AGE)

    def download_dir(self) -> Path:
        custom = ""
        if self.store is not None:
            custom = (self.store.get_meta("download_dir") or "").strip()
        d = Path(custom) if custom else self.base_dir
        try:
            d.mkdir(parents=True, exist_ok=True)
        except (OSError, ValueError):
            # 含 NUL 等非法字符的路径 mkdir 抛 ValueError（不是 OSError），同样回退默认目录
            d = self.base_dir / "downloads"
            try:
                d.mkdir(parents=True, exist_ok=True)
            except (OSError, ValueError):
                pass
        return d

    @staticmethod
    def _path_key(p) -> str:
        """路径比较键：大小写/斜杠/相对写法不同也算同一个文件（避免恢复出重复本地记录）。"""
        if not p:
            return ""
        try:
            return os.path.normcase(os.path.abspath(str(p)))
        except (TypeError, ValueError):
            return str(p).lower()

    @staticmethod
    def _allowed(url: str) -> bool:
        return (urlsplit(url).scheme or "").lower() in ("http", "https")

    @staticmethod
    def _is_gb(url: str) -> bool:
        host = (urlsplit(url).hostname or "").lower()
        return host == "gamebanana.com" or host.endswith(".gamebanana.com")

    def _persist(self, e: dict) -> None:
        if self.store is None:
            return
        try:
            self.store.dl_upsert(e)
        except Exception:  # noqa: BLE001  持久化失败不影响下载
            pass

    def _load_persisted(self) -> None:
        """启动恢复：未完成的标记中断；下载目录孤儿文件恢复为本地记录。"""
        if self.store is None:
            return
        time.sleep(1.0)                    # 等启动初期稳定
        known_paths = set()
        try:
            for rec in self.store.dl_load():
                if rec.get("id") in self.items:      # 本次启动后新入队/在跑的任务，别被"恢复"覆盖
                    continue
                for k, v in (("rate_bps", 0), ("eta_s", None), ("error", ""), ("via", ""),
                             ("tmp_dir", ""), ("tmp_note", ""), ("needs_probe", False),
                             ("orig_name", rec.get("name")), ("orig_path", rec.get("path")),
                             ("mod_id", None)):
                    rec.setdefault(k, v)
                if rec.get("state") in ("queued", "downloading"):
                    rec["state"] = "interrupted"
                    rec["phase"] = "应用退出时中断，重新点下载即可"
                with self.lock:
                    self.items[rec["id"]] = rec
                known_paths.add(self._path_key(rec.get("path") or ""))
        except Exception:  # noqa: BLE001
            return
        try:                               # 孤儿文件：目录里有、记录里没有 → 恢复为本地文件
            dirs = [self.download_dir()]
            legacy = self.base_dir / "downloads"      # 改过下载目录的老用户：旧目录里的历史文件也恢复
            if legacy != dirs[0] and legacy.is_dir():
                dirs.append(legacy)
            for dd in dirs:
              for f in dd.iterdir():
                if not f.is_file() or f.suffix.lower() not in (".zip", ".rar", ".7z"):
                    continue
                if self._path_key(f) in known_paths:
                    continue
                st = f.stat()
                rec = {"id": "local" + uuid.uuid4().hex[:6], "url": "", "name": f.name,
                       "orig_name": f.name, "size": st.st_size, "done": st.st_size,
                       "state": "done", "phase": "本地文件", "rate_bps": 0, "eta_s": None,
                       "error": "", "via": "本地", "path": str(f), "orig_path": str(f),
                       "tmp_dir": "", "tmp_note": "", "started_at": int(st.st_mtime),
                       "finished_at": int(st.st_mtime), "needs_probe": False, "mod_id": None}
                with self.lock:
                    self.items[rec["id"]] = rec
                self._persist(rec)
        except Exception:  # noqa: BLE001
            pass

    def start(self, url: str, name: str = "", size: int = 0, mod_id: int | None = None,
              strict_hosts: list | None = None, keep_name: bool = False) -> tuple[str, bool]:
        url = (url or "").strip()
        if not self._allowed(url):
            raise ValueError("仅支持 http/https 链接")
        if any(ord(c) > 127 for c in url):   # 含中文等非 ASCII → 百分号编码（HTTP 请求要求 ASCII）
            sp = urlsplit(url)
            # 查询串也要编码：只编 path 的话 ?name=中文 会让 http.client 抛 ascii codec 错误
            url = urlunsplit((sp.scheme, sp.netloc,
                              urllib.parse.quote(sp.path),
                              urllib.parse.quote(sp.query, safe="=&%+/?:@!$'()*,;~-._"),
                              sp.fragment))
        if not name:                       # 通用下载：从 URL 推导文件名
            base = urlsplit(url).path.rstrip("/").rsplit("/", 1)[-1]
            name = urllib.parse.unquote(base) or "download"
        with self.lock:
            for x in self.items.values():      # 同链接防重复任务
                if x.get("url") == url and x["state"] in ("queued", "downloading"):
                    return x["id"], True
        did = uuid.uuid4().hex[:8]
        d = self.download_dir()
        with self.lock:
            # 选名 + 入表放在同一把锁里，避免两个并发请求挑到同一个文件名
            used = {str(x.get("path") or "").lower() for x in self.items.values()}
            fname, target = unique_target(d, safe_name(name), used, keep_name=bool(keep_name))
            entry = {"id": did, "url": url, "name": name, "orig_name": fname,
                     "keep_name": bool(keep_name),
                     "size": int(size or 0), "done": 0, "state": "queued",
                     "phase": "排队中", "rate_bps": 0, "eta_s": None, "error": "", "via": "",
                     "path": str(target), "orig_path": str(target),
                     "tmp_dir": str(d / TMP_DIRNAME / did), "tmp_note": "",
                     "started_at": int(time.time()),
                     "needs_probe": not size,
                     "_want_size": int(size or 0),
                     "strict_hosts": list(strict_hosts or []),
                     "mod_id": int(mod_id) if mod_id else None}
            self.items[did] = entry
            self._responses[did] = []
            self._ensure_tmp_dir(entry)   # 持锁建目录：清扫线程不会看到"未入表"的目录
        self._persist(entry)
        self._kick_queue()
        return did, False

    @staticmethod
    def _ensure_tmp_dir(e: dict) -> None:
        """确保任务临时目录存在并隐藏；建不了就回退旧式 .part 布局（功能不降级）。"""
        td = e.get("tmp_dir") or ""
        if not td:
            return
        p = Path(td)
        try:
            p.mkdir(parents=True, exist_ok=True)
            _hide(p.parent)
            _hide(p)
        except OSError as ex:
            e["tmp_dir"] = ""                     # 回退：payload 写 <目标>.part（旧行为）
            e["tmp_note"] = f"临时目录不可用：{str(ex)[:60]}"

    @staticmethod
    def _payload_path(e: dict) -> Path:
        """未完成内容的落点：优先任务临时目录（下载目录里看不到半成品），回退 <目标>.part。"""
        td = e.get("tmp_dir") or ""
        return (Path(td) / "payload") if td else Path(e["path"] + ".part")

    # --------------------------------------------------------- 断点续传：分段布局落盘
    @staticmethod
    def _plan_file(e: dict) -> Path | None:
        td = e.get("tmp_dir") or ""
        return (Path(td) / "segplan.json") if td else None

    def _save_plan(self, e: dict, segs: list, size: int) -> None:
        pf = self._plan_file(e)
        if not pf:
            return
        try:
            data = {"url": e.get("url"), "size": int(size),
                    "segs": [{"i": s.idx, "s": s.start, "e": s.end, "d": s.done}
                             for s in segs]}
            tmp = pf.parent / (pf.name + ".tmp")
            tmp.write_text(json.dumps(data), encoding="utf-8")
            os.replace(tmp, pf)
        except OSError:
            pass

    def _migrate_legacy(self, part: Path, segs: list) -> None:
        """把旧版的 .sN 分片并进 payload（一次性迁移），之后统一按原地写入续传。"""
        with open(str(part), "r+b") as out:
            for sg in segs:
                old = Path(str(part) + f".s{sg.idx}")
                if sg.done and old.exists():
                    with old.open("rb") as f:
                        off = sg.start
                        while True:
                            buf = f.read(1 << 20)
                            if not buf:
                                break
                            out.seek(off)
                            out.write(buf)
                            off += len(buf)
                try:
                    old.unlink(missing_ok=True)
                except OSError:
                    pass

    def _load_plan(self, e: dict, part: Path, size: int):
        """读取分段布局。返回 (segs, legacy)；size 不一致或数据非法返回 None。"""
        pf = self._plan_file(e)
        if not pf or not pf.exists():
            return None
        try:
            data = json.loads(pf.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            return None
        try:
            if int(data.get("size") or 0) != int(size):
                return None
            segs, legacy = [], False
            for it in data.get("segs") or []:
                i, s0, e0 = int(it["i"]), int(it["s"]), int(it["e"])
                if s0 < 0 or e0 < s0 or e0 >= size:
                    return None
                sg = _Seg(i, s0, e0, str(part))
                length = e0 - s0 + 1
                if "d" in it:
                    sg.done = max(0, min(int(it["d"]), length))
                else:                       # 旧格式：done 由 .sN 文件大小推出，并标记为待迁移
                    legacy = True
                    sp = Path(str(part) + f".s{i}")
                    if sp.exists():
                        sg.done = max(0, min(sp.stat().st_size, length))
                segs.append(sg)
            return (segs, legacy) if segs else None
        except (KeyError, TypeError, ValueError, OSError):
            return None

    @staticmethod
    def _stopped(e: dict) -> bool:
        """用户按下取消或暂停 —— 工作线程据此停下（两种都保留已下载进度）。"""
        return e.get("state") in ("cancelled", "paused")

    # --------------------------------------------------------- 全局限速
    def set_rate_limit(self, bps: int) -> None:
        self._rate_limit_bps = max(0, int(bps or 0))
        with self._rl_lock:
            self._rl_tokens = 0.0
            self._rl_last = time.time()

    def _note_rate_limited(self, wait: float) -> None:
        """记录一次站点限流：累加计数并延长冷却窗口（任务据此减半并发、暂停新增分段）。"""
        with self.lock:
            self._rl_hits += 1
            self._rl_until = max(getattr(self, "_rl_until", 0.0),
                                 time.time() + max(1.0, min(120.0, float(wait or 0.0))))

    def get_max_concurrent(self) -> int:
        return int(getattr(self, "_max_concurrent", 0) or 0)

    def set_max_concurrent(self, n: int) -> None:
        try:
            n = int(n)
        except (TypeError, ValueError):
            n = 3
        self._max_concurrent = max(0, min(20, n))
        self._kick_queue()

    def _kick_queue(self) -> None:
        """按同时下载上限从 queued 里取任务启动；0 = 不限。"""
        with self.lock:
            limit = int(getattr(self, "_max_concurrent", 0) or 0)
            active = sum(1 for x in self.items.values() if x.get("state") == "downloading")
            for did, e in list(self.items.items()):
                if e.get("state") != "queued":
                    continue
                oldth = self._runners.get(did)
                if oldth is not None and oldth.is_alive():
                    continue
                if oldth is not None:
                    self._runners.pop(did, None)
                if limit > 0 and active >= limit:
                    break
                e["state"] = "downloading"
                e["phase"] = "开始下载…"
                th = threading.Thread(target=self._run, args=(did,), daemon=True)
                self._runners[did] = th
                th.start()
                active += 1

    def _throttle(self, n: int) -> None:
        lim = self._rate_limit_bps
        if lim <= 0 or n <= 0:
            return
        with self._rl_lock:
            now = time.time()
            self._rl_tokens = min(float(lim), self._rl_tokens + (now - self._rl_last) * lim)
            self._rl_last = now
            self._rl_tokens -= n
            deficit = -self._rl_tokens
        if deficit > 0:
            time.sleep(min(2.0, deficit / lim))

    def list(self) -> list[dict]:
        with self.lock:
            items = [dict(e) for e in self.items.values()]
        items.sort(key=lambda x: (x["state"] in ("done", "failed", "cancelled"),
                                  -x.get("started_at", 0)))
        self._sweep_orphans()
        return items

    def _sweep_orphans(self) -> None:
        """清扫不属于任何活跃任务的临时产物（兜底所有泄漏路径；句柄未释放的下轮再试）。

        临时布局：<下载目录>/.mcmx_tmp/<任务id>/{payload, payload.sN}
        """
        with self.lock:     # 现取活跃任务，不用 list() 的旧快照（避免误删刚入表的任务目录）
            # 除已完成/已取消外，暂停/中断/失败的任务都保留临时目录，供断点续传
            keep_ids = {did for did, e in self.items.items()
                        if e.get("state") not in ("done", "cancelled")}
            keep_paths = {e.get("path") for did, e in self.items.items()
                          if e.get("state") not in ("done", "cancelled")}
        active_ids, active_paths = keep_ids, keep_paths
        d = self.download_dir()
        try:
            # 更新安装包残留：只清闲置超过 INSTALLER_SWEEP_AGE 的旧包；
            # 当前待安装文件与活跃任务目标一律保留。
            protected = self._protected_installers()
            if protected is not None:
                cutoff = time.time() - INSTALLER_SWEEP_AGE
                active_lower = {str(p).lower() for p in active_paths if p}
                for f in d.glob("MODXZ-*.exe"):
                    try:
                        lname = f.name.lower()
                        if lname == "modxz.exe" or lname in protected:
                            continue
                        if str(f).lower() in active_lower:
                            continue
                        if f.stat().st_mtime > cutoff:
                            continue
                        f.unlink(missing_ok=True)
                    except OSError:
                        pass
            # 旧式残留（≤1.49.11 直接写在下载目录的 .part/.part.sN）：只清本程序自己任务的
            # 临时文件。用户自己（或 Firefox 等浏览器）留在下载目录里的 *.part 不能动。
            with self.lock:
                known_targets = {str(e.get("path") or "").lower()
                                 for e in self.items.values()}
            active_lower_paths = {str(p).lower() for p in active_paths if p}
            for f in d.glob("*.part*"):
                name = f.name
                if name.endswith(".part"):
                    base = name[:-5]
                elif ".part.s" in name:
                    base = name.split(".part.s")[0]
                else:
                    continue
                tgt = str(d / base).lower()
                if tgt in active_lower_paths:
                    continue        # 活跃任务的临时文件，保留
                if tgt not in known_targets:
                    continue        # 不是本程序任务的目标 → 别人的文件，别删
                f.unlink(missing_ok=True)
            # 任务临时目录：不在活跃表里的整目录删除（崩溃/强杀/清理失败残留）
            root = d / TMP_DIRNAME
            if root.is_dir():
                now = time.time()
                for sub in list(root.iterdir()):
                    if not sub.is_dir() or sub.name in active_ids:
                        continue
                    try:
                        if now - sub.stat().st_mtime < TMP_ORPHAN_AGE:
                            continue        # 刚建的目录：留给任务自己用
                    except OSError:
                        continue
                    shutil.rmtree(sub, ignore_errors=True)
                try:
                    root.rmdir()            # 空了就一并移除（非空必失败，安全）
                except OSError:
                    pass
        except OSError:
            pass

    def _cleanup_temp(self, e: dict) -> int:
        """删除本任务的临时产物（任务临时目录 / 旧式 .part 与 .part.sN）。返回残留项数。"""
        left = 0
        td = e.get("tmp_dir") or ""
        if td:
            p = Path(td)
            try:
                if p.is_dir():
                    shutil.rmtree(p, ignore_errors=True)
                    try:
                        p.parent.rmdir()      # 临时根空了就一并移除（非空必失败，安全）
                    except OSError:
                        pass
            except OSError:
                pass
            if p.exists():
                left += 1
        for cand in (e.get("orig_path"), e.get("path")):
            if not cand:
                continue
            try:
                Path(str(cand) + ".part").unlink(missing_ok=True)
                for i in range(4096):
                    Path(str(cand) + f".part.s{i}").unlink(missing_ok=True)
            except OSError:
                pass
        for cand in (e.get("orig_path"), e.get("path")):
            if not cand:
                continue
            cp = Path(str(cand))
            if Path(str(cand) + ".part").exists():
                left += 1
            try:
                left += len(list(cp.parent.glob(cp.name + ".part.s*")))
            except OSError:
                pass
        return left

    def _cleanup_temp_async(self, e: dict) -> None:
        """延迟重试清理：等分段线程退出、文件句柄释放后再删（Windows 删打开中的文件会失败）。"""
        def go():
            for _ in range(12):
                time.sleep(3.0)
                if self._cleanup_temp(e) == 0:
                    return
        threading.Thread(target=go, daemon=True).start()

    def cancel(self, did: str) -> bool:
        with self.lock:
            e = self.items.get(did)
            if not e or e["state"] in ("done", "failed", "cancelled"):
                return False
            e["state"] = "cancelled"
            e["phase"] = "已取消"
            e["rate_bps"] = 0
            e["eta_s"] = None
            rs = list(self._responses.get(did) or [])
            runner = self._runners.get(did)
        # 立即强关连接；随后短暂等待下载线程退出，避免句柄未释放导致残留
        for r in rs:
            threading.Thread(target=_safe_close, args=(r,), daemon=True).start()
        if runner is not None and runner.is_alive():
            runner.join(timeout=6.0)

        def clean():
            # 等待 0~5 秒，让关闭调用真正生效，再反复清残留
            time.sleep(0.2)
            for _ in range(60):
                try:
                    if self._cleanup_temp(e) == 0:
                        return
                except Exception:  # noqa: BLE001
                    pass
                time.sleep(0.5)
            try:
                self._cleanup_temp(e)
            except Exception:  # noqa: BLE001
                pass

        threading.Thread(target=clean, daemon=True).start()
        return True

    def pause(self, did: str) -> bool:
        """暂停：置状态并强关连接（分片进度保留，可继续）。"""
        with self.lock:
            e = self.items.get(did)
            if not e or e["state"] not in ("queued", "downloading"):
                return False
            e["state"] = "paused"
            e["phase"] = "已暂停"
            e["rate_bps"] = 0
            e["eta_s"] = None
            rs = list(self._responses.get(did) or [])
        for r in rs:
            threading.Thread(target=_safe_close, args=(r,), daemon=True).start()
        self._persist(e)
        return True

    def resume(self, did: str) -> bool:
        """继续：从暂停/中断/失败处按已下载分片续传。"""
        with self.lock:
            e = self.items.get(did)
            if not e or e["state"] not in ("paused", "interrupted", "failed"):
                return False
            old = self._runners.get(did)
        if old is not None and old.is_alive():
            # 先把旧线程等退：此时 e 还是 paused → `_stopped(e)` 为真 → 它能看见并安静退出。
            # 旧写法先把 state 置 queued 再 join → 旧线程看不到 stopped 继续跑（join 空等 12s，
            # 这期间界面显示“排队中”、并发计数也不对）。
            old.join(timeout=12)
            if old.is_alive():
                return False
        with self.lock:
            e2 = self.items.get(did)
            if e2 is not e or e2["state"] not in ("paused", "interrupted", "failed"):
                return False
            e2["state"] = "queued"
            e2["phase"] = "继续下载…"
            e2["error"] = ""
            e2["rate_bps"] = 0
        self._persist(e2)
        self._kick_queue()
        return True

    def delete(self, did: str, remove_file: bool = False) -> bool:
        """移除任务记录；进行中的任务会先取消并清理临时文件。
        remove_file=True 时连已下载的成品文件一起删掉。"""
        with self.lock:
            e = self.items.get(did)
            if not e:
                return False
            was_active = e["state"] in ("queued", "downloading")
            need_clean = e["state"] != "done"      # 未完成的任务删除时一并清掉分片
            rs = []
            if was_active:
                e["state"] = "cancelled"
                e["phase"] = "已取消"
                rs = list(self._responses.get(did) or [])
            self.items.pop(did, None)
            if self.store is not None:
                try:
                    self.store.dl_delete([did])
                except Exception:  # noqa: BLE001
                    pass
        for r in rs:
            threading.Thread(target=_safe_close, args=(r,), daemon=True).start()
        if need_clean:
            self._cleanup_temp_async(e)
        if remove_file:
            try:
                pth = Path(e.get("path") or "")
                if pth.is_file():
                    pth.unlink()
            except OSError:
                pass
        return True

    def clear_finished(self) -> int:
        with self.lock:
            done_ids = [did for did, e in self.items.items()
                        if e["state"] in ("done", "failed", "cancelled")]
            for did in done_ids:
                self.items.pop(did, None)
            if self.store is not None and done_ids:
                try:
                    self.store.dl_delete(done_ids)
                except Exception:  # noqa: BLE001
                    pass
        return len(done_ids)

    def open_folder(self) -> None:
        path = str(self.download_dir())
        try:
            # explorer <path>：直接打开文件夹内部，新窗口原生置顶（无需任何 Win32 魔法）
            subprocess.Popen(["explorer", path])
        except OSError:
            os.startfile(path)
        # 兜底：万一窗口仍被压后（罕见），模糊匹配标题再提一次前台
        threading.Thread(target=self._front_explorer, args=(Path(path).name,),
                         daemon=True).start()

    @staticmethod
    def _front_explorer(title: str) -> None:
        """把资源管理器窗口提到最前：枚举 CabinetWClass 模糊匹配标题（兼容"显示完整路径"设置）。"""
        try:
            import ctypes
            user32 = ctypes.windll.user32
            k32 = ctypes.windll.kernel32
            hwnd = 0
            tl = title.lower()
            EnumProc = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

            def _cb(w, _l):
                nonlocal hwnd
                if hwnd:
                    return True
                cls = ctypes.create_unicode_buffer(64)
                user32.GetClassNameW(w, cls, 64)
                if cls.value != "CabinetWClass":
                    return True
                buf = ctypes.create_unicode_buffer(260)
                user32.GetWindowTextW(w, buf, 260)
                if tl in buf.value.lower():
                    hwnd = w
                    return False
                return True

            for _ in range(10):                  # 等窗口创建（最多约 4 秒）
                time.sleep(0.4)
                user32.EnumWindows(EnumProc(_cb), None)
                if hwnd:
                    break
            if not hwnd:
                return
            user32.ShowWindow(hwnd, 9)           # SW_RESTORE：最小化也能弹回
            for _ in range(4):                   # 最多试 4 轮，直到确认成为前台
                fg = user32.GetForegroundWindow()
                cur = k32.GetCurrentThreadId()
                fg_tid = user32.GetWindowThreadProcessId(fg, None) if fg else 0
                attached = False
                if fg and fg != hwnd and fg_tid and fg_tid != cur:
                    attached = bool(user32.AttachThreadInput(cur, fg_tid, True))
                user32.keybd_event(0x12, 0, 0, 0)        # ALT down：解锁前台限制
                user32.SetForegroundWindow(hwnd)
                user32.keybd_event(0x12, 0, 2, 0)        # ALT up
                user32.SetWindowPos(hwnd, -1, 0, 0, 0, 0, 0x0053)   # HWND_TOPMOST：先置顶
                user32.SetWindowPos(hwnd, -2, 0, 0, 0, 0, 0x0053)   # HWND_NOTOPMOST：再取消（绕过前台锁）
                user32.BringWindowToTop(hwnd)
                if attached:
                    user32.AttachThreadInput(cur, fg_tid, False)
                user32.SwitchToThisWindow(hwnd, True)    # 兜底：未公开 API，通常有效
                time.sleep(0.3)
                if user32.GetForegroundWindow() == hwnd:
                    return
                time.sleep(0.4)
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------------------------ 内部
    def _reg(self, did: str, r) -> None:
        with self.lock:
            self._responses.setdefault(did, []).append(r)

    def _unreg(self, did: str, r) -> None:
        with self.lock:
            lst = self._responses.get(did) or []
            if r in lst:
                lst.remove(r)

    def _build_chain(self, e: dict) -> list[tuple[str, str]]:
        chain: list[tuple[str, str]] = []
        if not self._is_gb(e["url"]):      # 通用链接：单一直连，不做 GB 源猜测
            return [("直接链接", e["url"])]
        guess = f"https://files.gamebanana.com/mods/{e.get('orig_name')}"
        chain.append(("存储直链", guess))
        if e.get("mod_id"):
            try:
                sfile = self._resolve_sfile(int(e["mod_id"]), e["url"])
                if sfile:
                    chain.append(("API解析直链",
                                  f"https://files.gamebanana.com/mods/{sfile}"))
            except Exception:  # noqa: BLE001
                pass
        # /dl/<id> 多数 302 到 gamebanana.com/mods/download/<id>（HTML 下载页，不是文件），
        # 少数仍 302 直出文件（如 /dl/1827223 → filecache…rar）。
        # 放第一位 → 第一轮必「返回的是网页而非文件」白等；删掉 → 少数能直出的也没了。
        # 所以挪到最后当兜底：files 直链 / API 解析直链 先试。
        chain.append(("下载页链接", e["url"]))
        seen, out = set(), []
        for tag, u in chain:
            if u and u not in seen:
                seen.add(u)
                out.append((tag, u))
        return out

    def _route_order(self, e: dict, probe_url: str | None = None) -> list:
        """返回 (标签, opener) 的尝试顺序。支持 meta dl_route=auto|direct|proxy。"""
        # auto 实测探针要用「真实文件候选」的 URL：e["url"] 现在是 /dl/ 的 HTML 下载页，
        # 拿它测速比的是网页（49KB HTML 也能过 16KB 门槛）→ 会选错线路。
        _sh = _StrictHostRedirect(e.get("strict_hosts") or ()) if e.get("strict_hosts") else None
        direct = urllib.request.build_opener(urllib.request.ProxyHandler({}), *([_sh] if _sh else []))
        # 代理地址：优先用户自定义，其次系统代理（Clash/V2Ray 等）；都没有则为空
        custom = ""
        if self.store is not None:
            custom = (self.store.get_meta("dl_proxy_url") or "").strip()
        if custom:
            proxied = urllib.request.build_opener(urllib.request.ProxyHandler(
                {"http": custom, "https": custom}), *([_sh] if _sh else []))
            has_proxy = True
        else:
            proxied = urllib.request.build_opener(*([_sh] if _sh else []))
            try:
                px = urllib.request.getproxies()
            except Exception:  # noqa: BLE001
                px = {}
            has_proxy = bool(px.get("https") or px.get("http"))
        mode = "auto"
        if self.store is not None:
            mode = (self.store.get_meta("dl_route") or "auto").strip().lower()
        if mode == "proxy":
            return [("代理", proxied)] if has_proxy else [("直连", direct)]
        if mode == "direct":
            return [("直连", direct)]
        if not has_proxy:
            # 没配代理：直接走直连，一个字节都不浪费在探测上
            return [("直连", direct)]
        # auto：两条线路各取 64KB 实测，谁快用谁（HEAD 探测不可靠：直连能握手但 GET 被限速）
        res = []
        probe_u = probe_url or e.get("url") or ""
        for tag, op in (("直连", direct), ("代理", proxied)):
            t0 = time.time()
            try:
                h = {"User-Agent": UA, "Range": "bytes=0-65535"}
                with op.open(urllib.request.Request(probe_u, headers=h), timeout=6) as r:
                    n = 0
                    while n < 65536:
                        b = r.read(16384)
                        if not b:
                            break
                        n += len(b)
                if n >= 16384:
                    res.append((time.time() - t0, tag, op))
            except Exception:  # noqa: BLE001
                pass
        if not res:
            return [("直连", direct), ("代理", proxied)]
        res.sort(key=lambda x: x[0])
        out = [(tag, op) for _, tag, op in res]
        for tag, op in (("直连", direct), ("代理", proxied)):
            if all(t != tag for t, _ in out):
                out.append((tag, op))
        return out

    def _resolve_sfile(self, mod_id: int, dl_url: str) -> str | None:
        last = ""
        for opener in (urllib.request.build_opener(urllib.request.ProxyHandler({})),
                       urllib.request.build_opener()):
            try:
                req = urllib.request.Request(
                    f"https://gamebanana.com/apiv11/Mod/{mod_id}/ProfilePage",
                    headers={"User-Agent": UA, "Accept": "application/json"})
                with opener.open(req, timeout=8) as r:
                    d = json.loads(r.read().decode("utf-8"))
                for f in (d.get("_aFiles") or []):
                    if (f.get("_sDownloadUrl") or "").rstrip("/") == dl_url.rstrip("/") or \
                       str(f.get("_idRow")) == str(dl_url).rsplit("/", 1)[-1].split("?")[0]:
                        return (f.get("_sFile") or "").strip() or None
                return None
            except Exception as e:  # noqa: BLE001
                last = str(e)[:80]
                continue
        raise RuntimeError(f"ProfilePage 获取失败：{last}")

    def _run(self, did: str) -> None:
        self._runners[did] = threading.current_thread()
        try:
            e = self.items.get(did)
            if not e:
                return
            if e.get("needs_probe"):           # 通用链接：后台探测文件名与大小（不阻塞入队）
                e["phase"] = "获取文件信息…"
                for op in (urllib.request.build_opener(urllib.request.ProxyHandler({})),
                           urllib.request.build_opener()):
                    try:
                        req = urllib.request.Request(e["url"], method="HEAD",
                                                     headers={"User-Agent": UA})
                        with op.open(req, timeout=8) as hr:
                            if not e["size"]:
                                e["size"] = int(hr.headers.get("Content-Length") or 0)
                            cd = hr.headers.get("Content-Disposition") or ""
                            raw_name = cd_filename(cd)
                            if raw_name:
                                new_name = safe_name(raw_name)
                            else:
                                # 用「最终跳转后的地址」取文件名：/dl/1908676 本身没有文件名
                                final_url = hr.geturl() or e["url"]
                                base = urlsplit(final_url).path.rstrip("/").rsplit("/", 1)[-1]
                                new_name = safe_name(urllib.parse.unquote(base)) or e["name"]
                            # 仍无扩展名（如 1908676）→ 按 Content-Type 补一个
                            if new_name and "." not in new_name:
                                ct = (hr.headers.get("Content-Type") or "").lower()
                                ext = {"application/zip": ".zip",
                                       "application/x-zip-compressed": ".zip",
                                       "application/x-7z-compressed": ".7z",
                                       "application/x-rar-compressed": ".rar",
                                       "application/vnd.rar": ".rar"}.get(ct, "")
                                if ext:
                                    new_name += ext
                            if new_name and new_name != e["name"]:
                                old_path = Path(e["path"])
                                # 同 CD 改名：也要 unique_target，不能同名覆盖下载目录里已有的文件
                                with self.lock:
                                    used = {str(x.get("path") or "").lower()
                                            for x in self.items.values() if x.get("id") != did}
                                nn, tgt = unique_target(old_path.parent, new_name, used,
                                                        keep_name=bool(e.get("keep_name")))
                                e["name"] = nn
                                e["path"] = str(tgt)
                                e["orig_path"] = e["path"]
                        e["phase"] = "排队中"
                        break
                    except Exception:  # noqa: BLE001  直连失败换代理
                        continue
            e["state"] = "downloading"
            self._ensure_tmp_dir(e)            # 兜底：目录被外部清掉则重建（失败回退 .part）
            part = self._payload_path(e)
            chain = self._build_chain(e)
            finished = False
            _order = self._route_order(e, chain[0][1] if chain else None)   # 每条链路复用同一探测结果；探针用真实文件候选
            for tag, url in chain:
                attempts = _order
                for via, opener in attempts:
                    if self._stopped(e):
                        break
                    try:
                        self._download_with(opener, e, part, url, via=via)
                        e["state"] = "done"
                        e["via"] = f"{tag}·{via}"
                        e["phase"] = "完成"
                        e["rate_bps"] = 0
                        e["finished_at"] = int(time.time())
                        self._persist(e)
                        e["eta_s"] = None
                        finished = True
                        break
                    except _Cancelled:
                        if e.get("state") != "paused":
                            e["state"] = "cancelled"
                            e["phase"] = "已取消"
                        self._persist(e)
                        break
                    except Exception as ex:  # noqa: BLE001
                        e["error"] = f"{tag}·{via}：{ex}"[:200]
                        if not e.get("tmp_dir"):
                            e["done"] = 0      # 仅旧式单文件布局要归零；多段有 segplan，进度由它恢复
                        e["phase"] = "连接失败，尝试下一个源…"
                        continue
                if finished or self._stopped(e):
                    break
            if not finished and e["state"] == "downloading":
                e["state"] = "failed"
                self._persist(e)
                e["phase"] = "失败"
            with self.lock:
                self._responses.pop(did, None)
            # 成功/明确取消才清临时目录；暂停/中断/失败保留，以便断点续传
            if e.get("state") in ("done", "cancelled"):
                if self._cleanup_temp(e) > 0:
                    self._cleanup_temp_async(e)

        except Exception as ex:  # noqa: BLE001  顶层兜底：任何崩溃显式失败，不静默卡住
            with self.lock:
                e = self.items.get(did)
                if e and e.get("state") == "downloading":
                    e["state"] = "failed"
                    self._persist(e)
                    e["error"] = str(ex)[:120]
                    e["phase"] = f"失败：{str(ex)[:60]}"
            # 保留分片文件，用户可点「继续」断点续传；不在此清理
        finally:
            self._runners.pop(did, None)
            self._kick_queue()

    def _download_with(self, opener, e: dict, part: Path, url: str, via: str = "") -> None:
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        with opener.open(req, timeout=20) as r:   # 6s 太短：跨境握手常 >6s，会把好源误判成「连接失败」
            self._reg(e["id"], r)
            try:
                cd = r.headers.get("Content-Disposition") or ""
                raw_name = cd_filename(cd)
                if raw_name:
                    new_name = safe_name(raw_name)
                    if new_name != Path(e["path"]).name:
                        # 按 CD 文件名改名时也要过 unique_target：否则同名会把下载目录里已有文件默默覆盖
                        with self.lock:
                            used = {str(x.get("path") or "").lower()
                                    for x in self.items.values() if x.get("id") != e.get("id")}
                        nn, tgt = unique_target(Path(e["path"]).parent, new_name, used,
                                                keep_name=bool(e.get("keep_name")))
                        e["path"] = str(tgt)
                        e["name"] = nn
                        # 注意：临时落点固定在任务临时目录（payload），改名不影响分片路径
                ct = (r.headers.get("Content-Type") or "").lower()
                if "html" in ct:
                    raise ValueError("返回的是网页而非文件")
                want = int(e.get("_want_size") or 0)
                expected = int(e.get("size") or 0)
                cl = r.headers.get("Content-Length")
                cl_size = int(cl) if cl and cl.isdigit() else 0
                size = cl_size or expected
                if size:
                    e["size"] = size
                if size and size < MIN_VALID_BYTES:
                    raise ValueError(f"返回内容过小（{size} 字节），可能是错误页")
                if expected and size and abs(size - expected) > max(65536, expected * 0.02):
                    raise ValueError(f"文件大小不符：期望 {expected} 字节，实际 {size} 字节（可能被截断）")
                if want and size and abs(size - want) > max(65536, want * 0.02):
                    raise ValueError(f"文件大小不符：期望 {want} 字节，实际 {size} 字节（可能被截断）")
                if cl_size >= MULTI_MIN and (r.headers.get("Accept-Ranges", "").lower() == "bytes"):
                    self._multi_segment(opener, e, part, url, cl_size, via=via)
                    size = cl_size
                else:
                    e["phase"] = "下载中"
                    e["rate_bps"] = 0
                    # 只有响应给出 Content-Length 才设固定上界；否则一直读到 EOF，
                    # 再按实际字节数校验，避免把超长响应截断在预期大小处误报完成。
                    seg = _Seg(0, 0, (cl_size - 1) if cl_size else None, str(part))
                    self._seg_worker(opener, e, url, seg, use_range=False)
                    if self._stopped(e):
                        raise _Cancelled()      # 暂停/取消：不能把部分内容当成品
                    actual = seg.done
                    if cl_size:
                        if actual != cl_size:
                            raise ValueError(f"下载不完整：{actual}/{cl_size} 字节")
                        size = cl_size
                    else:
                        if expected and actual != expected:
                            raise ValueError(
                                f"文件大小不符：期望 {expected} 字节，实际 {actual} 字节"
                                f"（响应无 Content-Length）")
                        size = actual
                        e["done"] = actual
                    if size < MIN_VALID_BYTES:
                        raise ValueError(f"返回内容过小（{size} 字节），可能是错误页")
                    if want and abs(size - want) > max(65536, want * 0.02):
                        raise ValueError(f"文件大小不符：期望 {want} 字节，实际 {size} 字节（可能被截断）")
                self._assemble(part, e)
                head = part.open("rb").read(512)
                fname = Path(e["path"]).name.lower()
                valid = (head[:2] == b"PK" if fname.endswith(".zip") else
                         head[:4] == b"Rar!" if fname.endswith(".rar") else
                         head[:6] == b"7z\xbc\xaf\x27\x1c" if fname.endswith(".7z") else True)
                if not valid:
                    raise ValueError("下载内容不是有效的压缩包")
                if not fname.endswith((".html", ".htm")) and _looks_like_html(head):
                    raise ValueError("下载内容看起来是网页而非文件")
                os.replace(part, e["path"])
                e["size"] = int(size)
                e["done"] = int(size)
                e["phase"] = "完成"
            finally:
                self._unreg(e["id"], r)

    def _multi_segment(self, opener, e: dict, part: Path, url: str, size: int, via: str = "") -> None:
        # 站点策略：GB 每连接被限到 15~25KB/s（并发近似线性），Nexus CDN 不限单连接（少而稳更快）。
        is_gb = self._is_gb(url)
        host_cap = SEG_MAX_GB if is_gb else SEG_MAX_NEXUS
        if via == "代理":
            host_cap = min(host_cap, PROXY_MAX_SEGS)   # 代理带宽是瓶颈，开太多连接只会互相挤
        chunk_sz = CHUNK_SLOW if is_gb else CHUNK_FAST
        # 每个任务都跑满自己的 host_cap —— 不再按 active 任务数均分 256 的全局预算
        # （3 任务均分只剩 85 线程 → 三个一起慢）。GB 单连接限速，吞吐≈并发数线性。
        if is_gb:
            # 实测：GB 聚合吞吐随并发近似线性（8→0.25、24→0.59、64→1.25 MB/s），
            # 所以按 ~128KB 一段直接铺满并发，小文件也能吃满连接数
            max_segs = _max_segs_for(size, host_cap, True)
            n_start = max_segs
        else:
            max_segs = _max_segs_for(size, host_cap, False)
            n_start = max_segs
        split_floor = (64 * 1024) if is_gb else SEG_MIN_NEXUS   # GB：尾部可以拆到 64KB 一段

        # 原地写入：预分配最终大小的 payload，各段用 pwrite 写到自己的偏移。
        # 下完即成品 —— 省掉「分片再合并」的一次全量读写，磁盘占用也从 2× 降到 1×。
        try:
            part.parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        # 预分配最终大小（稀疏文件即可），各线程用独立 r+b 句柄 seek 到自己的偏移写入
        with open(str(part), "ab") as _pf:
            pass
        with open(str(part), "r+b") as _pf:
            if _pf.seek(0, os.SEEK_END) != size:
                _pf.truncate(size)

        loaded = self._load_plan(e, part, size)
        segs, legacy = (loaded if loaded else ([], False))
        if segs:
            if legacy:
                self._migrate_legacy(part, segs)
            resumed_done = sum(s.done for s in segs)
            with self.lock:
                e["done"] = resumed_done
            next_idx = max((s.idx for s in segs), default=-1) + 1
            max_segs = max(max_segs, len([s for s in segs if s.remaining > 0]) or 1)
            e["phase"] = f"续传中（已完成 {resumed_done // 1024} KB）"
        else:
            # 没有可用 segplan（新任务 / 尺寸变了）：这一轮确实从 0 开始，进度必须归零，
            # 否则 _run 不再清零后会把上一次源残留的 done 显示成“已完成很多”。
            with self.lock:
                e["done"] = 0
            n_init = n_start         # 起步并发：GB 先按 1MB 段，慢了再动态切细
            seg_size = size // n_init
            segs = []
            for i in range(n_init):
                s0 = i * seg_size
                en = (i + 1) * seg_size - 1 if i < n_init - 1 else size - 1
                segs.append(_Seg(i, s0, en, str(part)))
            next_idx = n_init
        self._save_plan(e, segs, size)

        threads: list[threading.Thread] = []

        def spawn(seg: _Seg) -> None:
            t = threading.Thread(target=self._seg_worker,
                                 args=(opener, e, url, seg, True, 5, True, chunk_sz), daemon=True)
            threads.append(t)
            t.start()

        for seg in segs:
            spawn(seg)

        last_t = time.time()
        last_done = int(e.get("done") or 0)     # 续传时这里已经是已下载量：用 0 会把历史字节算进第一帧速率
        rate_ema = 0.0
        rl_seen = self._rl_hits
        throttle_until = 0.0
        stall_since = 0.0
        last_plan = 0.0
        try:
            while True:
                time.sleep(MONITOR_EVERY)
                if self._stopped(e):
                    raise _Cancelled()
                alive = [s for s in segs if s.remaining > 0]
                if not alive:
                    break
                now = time.time()
                # 段级看门狗：普通段 40 秒无进展才重连；尾段（剩余 <2MB）10 秒即重连，
                # 避免最后几十 KB 卡在死连接上，表现成“100% 等很久再突然续传完成”。
                for s in alive:
                    stall_limit = _tail_stall_limit(s.remaining)
                    if now - s.last_progress > stall_limit and s.resp is not None:
                        _safe_close(s.resp)
                        s.last_progress = now
                if self._rl_hits != rl_seen:
                    rl_seen = self._rl_hits
                    max_segs = max(2, max_segs // 2)      # 越限越狠：立刻减半并发
                    throttle_until = max(throttle_until, time.time() + 4.0)
                with self.lock:
                    now_done = e["done"]
                raw_rate = max(0.0, (now_done - last_done) / max(1e-6, now - last_t))
                rate = _ema_rate(rate_ema, raw_rate)   # 显示/ETA 用平滑值，避免瞬时爆发把剩余时间算成几秒
                rate_ema = rate
                if now_done > last_done:
                    stall_since = 0.0
                else:
                    stall_since = stall_since or now
                    if now - stall_since > STALL_ABORT:
                        raise ValueError(f"连续 {STALL_ABORT} 秒无进展（站点限速或线路中断）")
                last_t, last_done = now, now_done
                per_conn = rate / max(1, len(alive))
                big_rem = max(s.remaining for s in alive)
                tail_case = len(alive) <= 64 and big_rem >= 64 * 1024
                floor = 64 * 1024 if tail_case else split_floor
                if time.time() >= throttle_until and \
                        (tail_case or (per_conn < PER_CONN_SLOW and big_rem >= floor)) \
                        and len(alive) < max_segs:
                    want = 8 if (tail_case or per_conn < 50 * 1024) else 2
                    for _ in range(want):
                        if len(alive) >= max_segs:
                            break
                        cand = [x for x in alive if x.remaining >= floor]
                        if not cand:
                            break
                        big = max(cand, key=lambda x: x.remaining)
                        half = big.start + big.done + big.remaining // 2
                        nxt = _Seg(next_idx, half + 1, big.end, str(part))
                        next_idx += 1
                        with self.lock:      # 与 _seg_attempt 的「界内判定+写盘」互斥
                            big.end = half
                        segs.append(nxt)
                        alive.append(nxt)
                        spawn(nxt)
                if now - last_plan > 2.0:    # 进度快照：崩溃/断电后少重下
                    self._save_plan(e, segs, size)
                    last_plan = now
                e["rate_bps"] = int(rate)
                e["eta_s"] = int((size - now_done) / rate) if rate > 1024 else None
                e["phase"] = f"分段下载 · {len(alive)} 线程"

            join_deadline = time.time() + 10
            for th in threads:               # 等分段线程退出（释放句柄）
                th.join(timeout=max(0.0, join_deadline - time.time()))
            ordered = sorted(segs, key=lambda s: s.start)
            total = sum(s.done for s in segs)
            if total != size:
                raise ValueError(f"分片总长不符（{total}/{size}）")
            pos = 0
            for s in ordered:                # 覆盖必须首尾相接
                if s.start != pos:
                    raise ValueError(f"分片不连续：期望偏移 {pos}，实际 {s.start}")
                pos = s.end + 1
            if pos != size:
                raise ValueError(f"分片覆盖不全：{pos}/{size}")
            e["phase"] = "收尾…"
            e["rate_bps"] = 0
            e["eta_s"] = None
        finally:
            try:
                with open(str(part), "r+b") as _pf:
                    os.fsync(_pf.fileno())
            except OSError:
                pass

    def _seg_worker(self, opener, e: dict, url: str, seg: _Seg, use_range: bool = True,
                    max_retry: int = 5, inplace: bool = False, chunk: int = CHUNK_SLOW) -> None:
        """单个分段的工作线程。

        ⚠ GameBanana 的 filecache 单连接只给 100~400KB 就主动断流（约 15~20 秒），
        这不是错误而是常态——必须**从新偏移续传重连**直到本段取满，否则线程"正常结束"
        退出后没人接手，任务表面 16 线程实际大半是死线程（v1.49.13 修复的慢速根因）。
        max_retry = 连续「零进展」尝试上限（有进展即清零，长下载不会被正常断流打断）。
        """
        sp = Path(seg.path)
        fails = 0
        while True:
            if self._stopped(e):
                return                      # 暂停/取消：线程安静退出
            before = seg.done
            try:
                if use_range:
                    _rt, _fbt = _tail_timeouts(seg.remaining)
                else:
                    # 单线程模式断了就得从 0 重下，绝不能为了“尾段快重连”把慢连接误杀
                    _rt, _fbt = 20.0, float(FIRSTBYTE_TIMEOUT)
                self._seg_attempt(opener, e, url, seg, sp, use_range, inplace, chunk,
                                  req_timeout=_rt, firstbyte_timeout=_fbt)
            except _Cancelled:
                return                      # 暂停/取消：线程安静退出，进度已落盘
            except _RateLimited as rl:
                # 站点限流：退避等待 + 通知管理器收敛并发；多段模式不因它死线程
                wait = rl.retry_after or min(30.0, 2.0 * (fails + 1))
                self._note_rate_limited(wait)
                if not use_range:
                    fails += 1
                    if fails > max_retry:
                        raise TimeoutError("被站点限流（429/503）")
                time.sleep(min(60.0, wait))
                continue
            except Exception:  # noqa: BLE001  断线/超时 → 从已下载字节续传重试
                if not use_range:
                    # 无 Range 的重试会从字节 0 重新请求：必须清空临时文件并归零计数，
                    # 否则追加写入会把整文件再拼一遍。
                    try:
                        with open(sp, "wb"):
                            pass
                    except OSError:
                        pass
                    with self.lock:
                        e["done"] = max(0, int(e.get("done") or 0) - seg.done)
                        seg.done = 0
                    seg.last_progress = time.time()
                fails += 1
                if fails > max_retry:
                    if not use_range:
                        raise          # 单线程模式是同步调用：交给 _run 换源/判失败，不能在这里空转
                    # 多段线程不能 raise 死掉：该段剩余数据没人接手，主循环还把它算在 alive 里。
                    # 清零计数 + 长退避继续重试；全段 45s 无进展由主循环的 STALL_ABORT 兜底。
                    fails = 0
                    time.sleep(5.0)
                    continue
                time.sleep(1.0)
                continue
            if not use_range or seg.remaining <= 0:
                return                      # 单线程模式无法续传；或本段已取满
            if seg.done > before:           # 提前断流：有进展就接着续
                fails = 0
                continue
            fails += 1                      # 一个字节都没拿到 → 计一次失败
            if fails > max_retry:
                if not use_range:
                    raise TimeoutError("分段长时间无数据")
                fails = 0
                time.sleep(5.0)
                continue
            time.sleep(1.0)

    def _seg_attempt(self, opener, e: dict, url: str, seg: _Seg, sp: Path,
                     use_range: bool, inplace: bool = False, chunk: int = CHUNK_SLOW,
                     req_timeout: float = 20, firstbyte_timeout: float = FIRSTBYTE_TIMEOUT,
                     ) -> None:
        start = seg.start + seg.done
        if seg.end is not None and start > seg.end:
            return
        headers = {"User-Agent": UA}
        if use_range:
            headers["Range"] = f"bytes={start}-{seg.end}"
        got_flag = {"n": 0}
        r_holder = {"r": None}
        watchdog = threading.Timer(firstbyte_timeout,
                                   lambda: _stuck_check(got_flag, r_holder["r"]))
        watchdog.start()
        fobj = open(sp, "r+b" if inplace else ("ab" if seg.done else "wb"),
                    buffering=0 if inplace else -1)
        try:
            with opener.open(urllib.request.Request(url, headers=headers), timeout=req_timeout) as r:
                r_holder["r"] = r
                seg.resp = r
                self._reg(e["id"], r)
                try:
                    if use_range and r.status != 206:
                        # 服务器忽略 Range 会给 200 整文件：硬收会导致分段数据错位，必须报错
                        raise ValueError(f"分段请求返回 {r.status}（不支持 Range）")
                    while True:
                        if self._stopped(e):
                            raise _Cancelled()
                        buf = r.read(chunk)     # 慢站小块读、快站大块读（见 CHUNK_*）
                        if not buf:
                            break
                        # 界内判定 + 写盘 + 计数必须在同一把锁里：否则切段瞬间
                        # （big.end 被改小）本线程可能多写一段，与新段重叠 → 文件被拼坏
                        seg_finished = False
                        with self.lock:
                            if seg.end is None:
                                room = len(buf)       # 未知总长：连续写入，不设上界
                            else:
                                room = seg.end + 1 - (seg.start + seg.done)
                                if room <= 0:
                                    break           # 本段被再次切分 → 到界即停
                                if len(buf) > room:
                                    buf = buf[:room]
                            if inplace:
                                fobj.seek(seg.start + seg.done)
                            fobj.write(buf)
                            n = len(buf)
                            seg.done += n
                            e["done"] += n
                            seg_finished = (seg.end is not None and
                                            seg.start + seg.done >= seg.end + 1)
                        if n:
                            self._throttle(n)   # 全局限速（未设置时为空操作）
                        seg.last_progress = time.time()
                        got_flag["n"] += n
                        if seg_finished:
                            # 本段已写满：不要再读一次等服务器发 EOF 后才退出，
                            # 否则文件末尾会表现为“速度突然归零、线程卡很久”。
                            break
                finally:
                    self._unreg(e["id"], r)
                    seg.resp = None
                    watchdog.cancel()
        except _Stuck:
            raise TimeoutError(f"连接 {FIRSTBYTE_TIMEOUT} 秒无数据")
        except urllib.error.HTTPError as he:
            if he.code in (429, 503):
                raise _RateLimited(_retry_after_seconds(he.headers.get("Retry-After"), 3.0)) from he
            raise
        finally:
            watchdog.cancel()          # opener.open 就抛错时内层 finally 跑不到，这里兜底取消看门狗
            if fobj is not None:
                try:
                    fobj.close()
                except OSError:
                    pass

    def _assemble(self, part: Path, e: dict) -> None:
        pass


