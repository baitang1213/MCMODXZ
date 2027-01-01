# -*- coding: utf-8 -*-
"""MODXZ（本地应用入口）。

用法：
    python app.py                  # 启动：自动选择空闲端口 + 打开应用窗口
    python app.py --port 8767      # 指定起始端口（被占用会自动顺延）
    python app.py --interval 1.5   # 请求间隔（秒/次），也可在界面里调
    python app.py --no-browser     # 不自动打开窗口
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from pathlib import Path

# 打包模式（PyInstaller）：web 等只读资源在 _MEIPASS 临时目录，数据/工作目录在 exe 旁。
# 注意：exe 旁可能残留安装器放下的 .py（server.py 等），frozen 时绝不能让它排在
# bundle 前面，否则会出现“exe 是 1.53.35、接口却报 1.53.36”这种模块错位；
# 这里只把它追加到末尾，bundle 里的模块永远优先。
_FROZEN = bool(getattr(sys, "frozen", False))
if _FROZEN:
    BASE = Path(sys.executable).resolve().parent
    RESOURCE_DIR = Path(getattr(sys, "_MEIPASS", BASE))
else:
    BASE = Path(__file__).resolve().parent
    RESOURCE_DIR = BASE
if str(BASE) not in sys.path:
    if _FROZEN:
        sys.path.append(str(BASE))
    else:
        sys.path.insert(0, str(BASE))

from gb_client import GAME_IDS, GameBananaClient          # noqa: E402
from nexus_client import GAME_DOMAINS, NexusClient            # noqa: E402
from modulus_client import GAME_IDS as MODULUS_GAME_IDS          # noqa: E402
from server import create_server                # noqa: E402
from store import Store                         # noqa: E402
from tasks import TaskManager                   # noqa: E402
from thumb_cache import (ThumbCache, size_url, gb_candidates,   # noqa: E402
                         GB_PROXY_DEFAULT, THUMB_SIZE)

APP_MARKER = "MODXZ"
EDGE_PATHS = (
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
)


class _Tee:
    """同时写原流与日志文件；pythonw 启动时原流为 None 也不会崩。"""

    def __init__(self, stream, logfile):
        self._stream, self._file = stream, logfile

    def write(self, s):
        if self._stream is not None:
            try:
                self._stream.write(s)
            except Exception:  # noqa: BLE001
                pass
        try:
            self._file.write(s)
            self._file.flush()
        except Exception:  # noqa: BLE001
            pass

    def flush(self):
        for x in (self._stream, self._file):
            try:
                if x is not None:
                    x.flush()
            except Exception:  # noqa: BLE001
                pass


def _local_json(url: str, timeout: float = 2.0) -> dict:
    """直连本机服务读取 JSON（显式绕过系统代理）。"""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(url, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def _safe_float(v, default: float) -> float:
    """把 meta 里的字符串转 float；缺失/损坏（比如 "abc"）时回退默认值，别让启动崩掉。"""
    if v in (None, ""):
        return float(default)
    try:
        return float(v)
    except (TypeError, ValueError):
        return float(default)


def _url_host(host: str) -> str:
    """URL 里的主机写法：IPv6 字面量要加方括号（http://[::1]:8767/）。"""
    h = str(host or "").strip()
    if ":" in h and not h.startswith("["):
        return f"[{h}]"
    return h


def port_free(port: int) -> bool:
    """连接探测：能连上 = 被占用（Windows 的 SO_REUSEADDR 会让 bind 探测假成功）。"""
    with socket.socket() as s:
        s.settimeout(0.35)
        return s.connect_ex(("127.0.0.1", port)) != 0


def find_port(start: int, span: int = 16) -> int:
    for p in range(start, start + span):
        if port_free(p):
            return p
    with socket.socket() as s:      # 兜底：让系统随机分配
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def existing_instance(data_dir):
    """已有实例在运行则返回其端口号（用于防双开）。"""
    lock = Path(data_dir) / "app.port"
    if not lock.exists():
        return None
    try:
        port = int(lock.read_text(encoding="ascii").strip())
    except (ValueError, OSError):
        return None
    try:
        info = _local_json(f"http://127.0.0.1:{port}/api/health")
        if info.get("app") == APP_MARKER:
            return port
    except Exception:  # noqa: BLE001
        pass
    return None


INSTALL_MARKER = ".modxz-install.json"
_KNOWN_APP_FILES = ("MODXZ.exe", "icon.ico", "使用说明.txt")


def _is_link(p: Path) -> bool:
    """符号链接 / Windows 重解析点（junction、mount point 等）。"""
    try:
        p = Path(p)
        if p.is_symlink():
            return True
        st = os.lstat(str(p))
        return bool(getattr(st, "st_file_attributes", 0) & 0x400)
    except OSError:
        return False


def _sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _has_link_component(root: Path, p: Path) -> bool:
    """从 root 到 p 的路径中是否存在符号链接/重解析点。"""
    try:
        rel = Path(p).resolve().relative_to(Path(root).resolve())
    except (OSError, ValueError):
        return True
    cur = Path(root)
    for part in rel.parts:
        cur = cur / part
        if _is_link(cur):
            return True
    return False


def _user_data_dirs() -> set:
    """常见用户数据目录：绝不允许被当作安装/清理目标（即使恰好为空）。"""
    try:
        home = Path.home().resolve()
    except OSError:
        home = Path.home()
    names = ("Desktop", "Documents", "Downloads", "Pictures", "Music", "Videos",
             "OneDrive", "Favorites", "Links", "Contacts", "Searches", "Saved Games")
    return {home / n for n in names}


def _unsafe_cleanup_dir(p: Path) -> bool:
    r"""清理/卸载前的安全检查：盘符根、系统目录、用户主目录与常见用户数据目录一律拒绝。"""
    try:
        t = Path(p).resolve()
    except OSError:
        t = Path(p)
    if not t.anchor or len(t.parts) < 2:
        return True
    root = Path(t.anchor)
    if t == root:
        return True
    try:
        home = Path.home().resolve()
    except OSError:
        home = Path.home()
    exact = {root / "Windows", root / "Users", root / "Program Files",
             root / "Program Files (x86)", root / "ProgramData", home}
    exact |= _user_data_dirs()
    if t in exact:
        return True
    win = str(root / "Windows").lower() + os.sep
    if str(t).lower().startswith(win):
        return True
    return False


def _is_within(root: Path, p: Path) -> bool:
    """p 是否严格位于 root 内部（不区分大小写）。"""
    try:
        rp = p.resolve()
        rr = root.resolve()
    except OSError:
        return False
    if rp == rr:
        return False
    a = os.path.normcase(str(rp))
    b = os.path.normcase(str(rr)).rstrip("\\/") + os.sep
    return a.startswith(b)


def _load_install_manifest(target: Path) -> dict | None:
    """读取并校验安装清单：必须是同一安装实例生成的 v2 清单（目录与 exe 哈希都匹配）。"""
    target = Path(target)
    mp = target / INSTALL_MARKER
    if _is_link(mp) or not mp.is_file():
        return None
    try:
        raw = json.loads(mp.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict) or raw.get("app") != "MODXZ" or raw.get("version") != 2:
        return None
    try:
        if os.path.normcase(os.path.abspath(str(raw.get("install_dir") or ""))) != \
                os.path.normcase(str(target.resolve())):
            return None
    except (OSError, ValueError):
        return None
    exe = target / "MODXZ.exe"
    if _is_link(exe) or not exe.is_file():
        return None
    try:
        if str(raw.get("exe_sha256") or "") != _sha256_file(exe):
            return None
    except OSError:
        return None
    if not isinstance(raw.get("files"), list) or not isinstance(raw.get("data_dirs"), list):
        return None
    return raw


def _manifest_targets(target: Path) -> tuple[list[Path], list[Path]] | None:
    """把安装清单解析成受保护的绝对路径（必须都在 target 内，拒绝 ..、绝对路径与链接）。"""
    target = Path(target)
    man = _load_install_manifest(target)
    if man is None:
        return None
    files: list[Path] = []
    dirs: list[Path] = []
    for rel in man.get("files") or []:
        if not isinstance(rel, str) or not rel.strip():
            continue
        p = target / rel
        if _is_within(target, p) and p.is_file() and not _has_link_component(target, p):
            files.append(p)
    for rel in man.get("data_dirs") or []:
        if not isinstance(rel, str) or not rel.strip():
            continue
        p = target / rel
        if _is_within(target, p) and p.is_dir() and not _has_link_component(target, p):
            dirs.append(p)
    return files, dirs


def remove_manifest_entries(target: Path) -> list[Path]:
    """卸载清理：只删除安装清单列出的文件与声明的数据目录，然后自底向上删空目录。

    返回未能删除的路径（通常是被占用、需要退出后延迟删除的 exe）。不触碰清单外文件。
    """
    target = Path(target)
    files, dirs = _manifest_targets(target) or ([], [])
    for name in _KNOWN_APP_FILES:
        p = target / name
        if p.is_file() and p not in files and not _is_link(p):
            files.append(p)
    left: list[Path] = []
    for d in dirs:
        if _is_link(d) or _has_link_component(target, d):
            continue
        shutil.rmtree(d, ignore_errors=True)
    for f in files:
        if _is_link(f):
            continue
        try:
            f.unlink(missing_ok=True)
        except OSError:
            left.append(f)
    # 只删空目录：从深到浅尝试 rmdir，不递归清空目录内容
    for root, _ds, _fs in os.walk(target, topdown=False):
        p = Path(root)
        if p == target:
            continue
        try:
            p.rmdir()
        except OSError:
            pass
    return left


def run_uninstaller() -> int:
    """打包版的卸载入口：清理快捷方式、注册表条目与清单内的程序文件。"""
    import ctypes
    import winreg

    user32 = ctypes.windll.user32
    MB_YESNO, MB_ICONWARN, MB_ICONINFO, IDYES = 0x4, 0x30, 0x40, 6

    def msg(text, flags=0):
        return user32.MessageBoxW(0, text, "MODXZ 卸载", flags)

    target = Path(sys.executable).resolve().parent
    if _unsafe_cleanup_dir(target):
        msg(f"程序所在目录为：\n{target}\n\n这看起来是盘符根目录、系统目录或常见用户目录，"
            "为避免误删，已取消自动清除目录。\n请手动删除程序文件。", MB_ICONWARN)
        return 1
    manifest = _load_install_manifest(target)
    if manifest is None:
        msg("没有找到安装清单（.modxz-install.json）。\n"
            "为安全起见只删除已知程序文件，不会递归清空整个目录。", MB_ICONINFO)
    if msg("确定要完全移除 MODXZ 吗？\n\n"
           "将按安装清单删除程序文件与应用数据（data\\ 内的数据），\n"
           "并删除桌面与开始菜单快捷方式；目录中的其他文件会保留。",
           MB_YESNO | MB_ICONWARN) != IDYES:
        return 0
    if not _stop_running_instance(target):
        msg("检测到 MODXZ 仍在运行且未能退出，已取消卸载。\n请先在窗口里关闭它再重试。",
            MB_ICONWARN)
        return 1
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                            r"Software\Microsoft\Windows\CurrentVersion"
                            r"\Explorer\Shell Folders") as k:
            desktop = Path(winreg.QueryValueEx(k, "Desktop")[0])
    except OSError:
        desktop = Path.home() / "Desktop"
    try:
        (desktop / "MODXZ.lnk").unlink(missing_ok=True)
    except OSError:
        pass
    shutil.rmtree(Path(os.environ.get("APPDATA", "")) / "Microsoft" / "Windows"
                  / "Start Menu" / "Programs" / "MODXZ", ignore_errors=True)
    try:
        winreg.DeleteKey(winreg.HKEY_CURRENT_USER,
                         r"Software\Microsoft\Windows\CurrentVersion"
                         r"\Uninstall\MODXZ")
    except OSError:
        pass

    left = remove_manifest_entries(target)
    # 只对仍被占用的文件安排延迟删除（通常是正在运行的 MODXZ.exe），绝不 rd /s /q 整个目录
    if left:
        quoted = " ".join('"' + str(p).replace('"', '') + '"' for p in left if p.is_file())
        if quoted:
            subprocess.Popen(["cmd", "/c", f'timeout /t 3 /nobreak >nul & del /f /q {quoted}'],
                             creationflags=0x08000008)   # CREATE_NO_WINDOW | DETACHED
        msg("已卸载完成。仍被占用的程序文件将在几秒内自动删除，其余文件已按清单清理。", MB_ICONINFO)
    else:
        msg("已卸载完成。程序文件与应用数据已按清单清理。", MB_ICONINFO)
    return 0


def _stop_running_instance(target: Path, wait_s: float = 10.0) -> bool:
    """卸载/更新前停掉仍在运行的实例，否则 exe、数据库被占用，rd 删一半留残骸。

    返回 True 表示现在已无实例在运行（本来就没运行也算）。
    """
    data_dir = Path(target) / "data"
    port = existing_instance(data_dir)
    if port is None:
        return True
    try:
        tok = _local_token(port) if port else ""
        _post_json(f"http://127.0.0.1:{port}/api/shutdown", {}, timeout=5.0,
                   headers={"X-MCMX-Token": tok} if tok else None)
    except Exception:  # noqa: BLE001
        pass
    deadline = time.time() + max(0.0, float(wait_s))
    while time.time() < deadline:
        time.sleep(0.25)
        if existing_instance(data_dir) is None:
            return True
    return existing_instance(data_dir) is None


def _post_json(url: str, obj: dict, timeout: float = 30.0, headers: dict | None = None) -> dict:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    h = {"Content-Type": "application/json"}
    if headers:
        h.update(headers)
    req = urllib.request.Request(url, data=json.dumps(obj).encode("utf-8"),
                                 headers=h, method="POST")
    with opener.open(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def _token_from_html(html: str) -> str:
    m = re.search(r'__MCMX_TOKEN__\s*=\s*"([^"]+)"', html or "")
    return m.group(1) if m else ""


def _local_token(port: int) -> str:
    """取本机服务本次会话的令牌（首页里注入的 window.__MCMX_TOKEN__）。

    /api/nexus/nxm 和其它 /api/* 一样要令牌；nxm:// 入口不是浏览器，拿不到页面里的
    变量，只能先请求一次首页。只走 127.0.0.1 并绕过系统代理。
    """
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(f"http://127.0.0.1:{int(port)}/", timeout=5) as r:
            return _token_from_html(r.read().decode("utf-8", "replace"))
    except Exception:  # noqa: BLE001
        return ""


def deliver_nxm(nxm_url: str, base: Path, data_dir: Path | None = None) -> int:
    """nxm:// 协议入口：把链接交给应用实例处理；实例未运行时先启动应用。

    data_dir 要跟着启动参数 --data 走，否则自定义数据目录时永远找不到实例的 app.port。
    """
    print(f"[nxm] 收到请求：{nxm_url[:140]}")
    dd = Path(data_dir) if data_dir is not None else Path(base) / "data"
    port = existing_instance(dd)
    if port is None:
        print("[nxm] 应用未运行，先启动应用…")
        bat = base / "MODXZ-App.bat"
        try:
            if bat.exists():
                os.startfile(str(bat))
            else:
                subprocess.Popen([sys.executable, str(base / "app.py")])
        except OSError as e:
            print(f"[nxm] 启动失败：{e}")
            return 1
        for _ in range(60):            # 最多等 30 秒
            time.sleep(0.5)
            port = existing_instance(dd)
            if port:
                break
        if port is None:
            print("[nxm] 等待应用启动超时")
            return 1
    try:
        tok = _local_token(port)
        resp = _post_json(f"http://127.0.0.1:{port}/api/nexus/nxm", {"url": nxm_url},
                          headers={"X-MCMX-Token": tok} if tok else None)
        item = resp.get("item") or {}
        if item.get("ok"):
            print(f"[nxm] 已获取直链并复制到剪贴板：{str(item.get('link', ''))[:80]}…")
            return 0
        print(f"[nxm] 处理未成功：{item.get('message') or resp}")
        return 2
    except urllib.error.HTTPError as e:
        body = ""
        try:
            body = e.read().decode("utf-8", "replace")[:300]
        except Exception:  # noqa: BLE001
            pass
        print(f"[nxm] 应用拒绝了该链接（HTTP {e.code}）：{body}")
        return 2
    except Exception as e:  # noqa: BLE001
        print(f"[nxm] 转发失败：{e}")
        return 1


def app_edge_window_status(profile: Path | None = None) -> str:
    """'found' | 'none' | 'error'；查询失败不要当成窗口不存在。"""
    if profile is None:
        profile = BASE / "data" / "app_window"
    try:
        from edge_window import edge_window_status
        return edge_window_status(profile)
    except Exception:  # noqa: BLE001
        return "error"


def app_edge_window_exists(profile: Path | None = None) -> bool:
    """检测本实例 profile（data/app_window）对应的 Edge 窗口是否已存在，防重复开窗。"""
    return app_edge_window_status(profile) == "found"


def cleanup_temp_profiles() -> None:
    """退出时清理本项目自己创建、已无人使用的临时浏览器 profile。"""
    try:
        from temp_profile import cleanup_temp_profiles as _ctp
        n = _ctp(include_unconfirmed_own=True)
        if n:
            print(f"[i] 退出清理：已删除 {n} 个临时浏览器 profile")
    except Exception as e:  # noqa: BLE001
        print(f"[i] 退出清理跳过：{e}")


def open_app_window(url: str, base: Path) -> bool:
    """优先用 Edge 的 --app 模式打开无地址栏窗口，观感等同桌面应用。

    使用独立的"干净"配置（app_window）：不登录、不同步、无扩展，
    与用户的日常浏览器完全隔离。已有应用窗口时不再重复开窗。
    """
    profile = base / "data" / "app_window"
    st = app_edge_window_status(profile)
    if st == "found":
        print("[i] 应用窗口已存在，跳过重复开窗")
        return False
    if st == "error":
        print("[i] 窗口状态查询失败，按未开窗处理")
    for exe in EDGE_PATHS:
        if os.path.exists(exe):
            try:
                profile.mkdir(parents=True, exist_ok=True)
                subprocess.Popen([exe, f"--app={url}", "--window-size=1500,980",
                                  f"--user-data-dir={profile}", "--no-first-run",
                                  "--no-default-browser-check", "--disable-sync"])
                return True
            except OSError:
                continue
    try:
        webbrowser.open(url)
        return True
    except Exception:  # noqa: BLE001
        return False


def _warm_thumbs(thumbs, store, batch: int = 60) -> None:
    """启动后全量预热缩略图（限速后台跑，连接复用提速见 thumb_cache._fetch）。

    列表页卡片用 **220 档**（25KB）：直连用户也能在几秒内出图，代理用户更快；
    530/原图只在点开大图时按需取，不在启动时全量预热。
    """
    try:
        rows = store._conn().execute(
            "SELECT id, thumb FROM mods WHERE thumb IS NOT NULL AND thumb!='' "
            "ORDER BY COALESCE(updated_ts, 0) DESC").fetchall()
        raw_proxy = store.get_meta("gb_proxy_base")
        if raw_proxy is None:
            raw_proxy = GB_PROXY_DEFAULT
        proxy_base = str(raw_proxy or "")
        buf = []
        for mid, url in rows:
            u = size_url(url, THUMB_SIZE)
            buf.append((mid, u, gb_candidates(proxy_base, u)))
            if len(buf) >= batch:
                thumbs.enqueue(buf)
                buf = []
                while thumbs.backlog() > 300:
                    time.sleep(3)
        if buf:
            thumbs.enqueue(buf)
        # 模序图片：候选地址共享稳定缓存键，预览失败时后台回退原图
        mrows = store._conn().execute(
            "SELECT game, id FROM modulus_mods WHERE image_url IS NOT NULL AND image_url!='' "
            "ORDER BY updated_ts DESC").fetchall()
        mbuf = []
        for g, mid in mrows:
            key, cands = store.modulus_image_candidates(int(mid), g, rendition="preview")
            if not cands:
                continue
            mbuf.append((int(mid), key, cands))
            if len(mbuf) >= batch:
                thumbs.enqueue(mbuf); mbuf = []
                while thumbs.backlog() > 300: time.sleep(3)
        if mbuf: thumbs.enqueue(mbuf)
    except Exception:  # noqa: BLE001  预热失败不影响应用
        pass



def daily_auto_sync_plan(store) -> list[tuple[str, str]]:
    """每天首次打开时，列出所有还没在当天同步过的 (来源, 游戏)。"""
    today = time.strftime("%Y-%m-%d")
    out = []
    for game in GAME_IDS:
        sfx = "" if game == "wuwa" else "__" + game
        kinds = [("gb", "last_sync_ts" + sfx)]
        if game in GAME_DOMAINS:
            kinds.append(("nexus", "nexus_last_sync" + sfx))
        if game in MODULUS_GAME_IDS:
            kinds.append(("modulus", "modulus_last_sync_ts" + sfx))
        for kind, key in kinds:
            try:
                day = time.strftime("%Y-%m-%d", time.localtime(int(float(store.get_meta(key) or 0))))
            except (ValueError, TypeError, OSError, OverflowError):
                day = ""
            if day != today:
                out.append((kind, game))
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description="MODXZ（多游戏 Mod 链接整合）")
    ap.add_argument("--host", default="127.0.0.1", help="监听地址（默认仅本机）")
    ap.add_argument("--port", type=int, default=8767, help="起始端口（被占用自动顺延）")
    ap.add_argument("--interval", type=float, default=1.0, help="请求间隔，秒/次")
    ap.add_argument("--no-browser", action="store_true", help="不自动打开应用窗口")
    ap.add_argument("--data", default=str(BASE / "data"), help="数据目录（默认 ./data）")
    ap.add_argument("--no-auto-sync", action="store_true", help="不触发每日自动同步（测试用）")
    ap.add_argument("--nxm", default="", help=argparse.SUPPRESS)   # nxm:// 协议入口（内部使用）
    ap.add_argument("--uninstall", action="store_true", help=argparse.SUPPRESS)
    args = ap.parse_args()

    # 卸载入口（Windows"设置→应用"或手动调用）：清理快捷方式/注册表/程序目录
    if getattr(args, "uninstall", False) and getattr(sys, "frozen", False):
        return run_uninstaller()

    data_dir = Path(args.data)
    data_dir.mkdir(parents=True, exist_ok=True)

    # 启动先清上次崩溃/强杀留下的临时浏览器 profile（创建者已退出的才删）
    try:
        from temp_profile import cleanup_temp_profiles as _ctp_start
        _ctp_start()
    except Exception:  # noqa: BLE001
        pass

    # 日志兜底：pythonw 下 sys.stdout/stderr 为 None，直接 print 会崩
    log_file = open(data_dir / "app.log", "a", encoding="utf-8")
    if sys.stdout is not None and hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            pass
    sys.stdout = _Tee(sys.stdout, log_file)
    sys.stderr = _Tee(sys.stderr, log_file)

    # nxm:// 协议入口（由注册表处理器调用）：转发给实例处理后立即退出
    if args.nxm.strip():
        return deliver_nxm(args.nxm.strip(), BASE, data_dir)

    # 防双开：已有实例时只打开窗口
    running = existing_instance(data_dir)
    if running:
        url = f"http://127.0.0.1:{running}/"
        print(f"[i] 应用已在运行，直接打开窗口：{url}")
        if not args.no_browser:
            open_app_window(url, data_dir.parent)
        return 0

    store = Store(data_dir / "wuwa_mods.db")
    saved = store.get_meta("min_interval")
    interval = _safe_float(saved, args.interval)
    client = GameBananaClient(min_interval=interval)

    def nexus_factory(game: str = "wuwa"):
        """按当前配置懒创建 Nexus 客户端（Key 可在界面中修改）。"""
        return NexusClient(api_key=store.get_secret("nexus_api_key") or "",
                           domain=GAME_DOMAINS.get(game, "wutheringwaves"),
                           min_interval=client.min_interval)

    tasks = TaskManager(store, client, nexus_factory)

    port = 0 if args.port == 0 else find_port(args.port)
    try:
        _cap_mb = int(float(store.get_meta("thumb_cache_mb") or 400))
    except (TypeError, ValueError, OverflowError):
        _cap_mb = 400
    thumbs = ThumbCache(data_dir / "thumbs", cap_bytes=max(0, _cap_mb) * 1024 * 1024)
    try:
        httpd = create_server(store, client, tasks, args.host, port,
                              RESOURCE_DIR / "web", data_dir.parent / "exports", nexus_factory,
                              downloads_dir=data_dir.parent / "downloads",
                              thumbs=thumbs)
        port = int(getattr(httpd, "server_port", port) or port)
        # 默认不整库预热：云端每 2 小时自动更新图片缓存，本地只在列表/补预览时才向云端取图。
        # 需要本机全量缓存时把 meta local_warm_all 设为 1。
        if (store.get_meta("local_warm_all") or "0") == "1":
            threading.Thread(target=_warm_thumbs, args=(thumbs, store), daemon=True,
                             name="thumb-warm").start()
    except OSError as e:
        # 端口被占 = 已有实例（如安装器重启竞态）→ 打开它的窗口即可，绝不开第二个实例
        prev = existing_instance(data_dir)
        if prev:
            print(f"[i] 检测到已有实例（端口 {prev}），转而打开其窗口")
            url2 = f"http://127.0.0.1:{prev}/"
            if not args.no_browser:
                open_app_window(url2, data_dir.parent)
            return 0
        print(f"[x] 启动失败：地址 {args.host}:{port} 不可用（{e}）")
        return 1

    url = f"http://{_url_host(args.host)}:{port}/"
    st = store.stats()
    ns = store.nexus_stats()
    print("=" * 62)
    print("  MODXZ")
    print(f"  界面地址 : {url}")
    print(f"  数据文件 : {data_dir / 'wuwa_mods.db'}")
    print(f"  本地进度 : GameBanana {st['total_mods']} 个 ｜ Nexus {ns['total_mods']} 个")
    print(f"  请求间隔 : {client.min_interval:.1f} 秒/次（界面底部可调）")
    print("  退出方式 : 关闭此窗口 或 按 Ctrl+C")
    print("=" * 62)

    (data_dir / "app.port").write_text(str(port), encoding="ascii")
    if not args.no_browser:
        threading.Timer(0.6, lambda: open_app_window(url, data_dir.parent)).start()

    def _watch_window_closed(server):
        """窗口被用户直接关掉（点 X）时，让后台进程也退出并触发清理。"""
        time.sleep(3.0)
        profile = data_dir / "app_window"
        try:
            st = app_edge_window_status(profile)
            if st == "none":
                return
            while True:
                time.sleep(1.5)
                st = app_edge_window_status(profile)
                if st == "none":
                    print("[i] 窗口已关闭，后台进程自动退出并清理临时 profile")
                    break
                # st == "error"：查询失败不等于窗口关闭，继续等待
        except Exception:  # noqa: BLE001
            return
        try:
            server.shutdown()
        except Exception:  # noqa: BLE001
            pass

    if not args.no_browser:
        threading.Thread(target=_watch_window_closed, args=(httpd,), daemon=True,
                         name="window-close-watch").start()

    # 每日首次打开：自动触发所有游戏的「同步 Mod 列表」+「同步 Nexus 列表」（可在设置中关闭）
    if (not args.no_auto_sync) and (store.get_meta("auto_sync_daily") or "1") == "1":
        def _auto_sync():
            time.sleep(2.5)   # 等界面就绪后再启动
            plan = daily_auto_sync_plan(store)
            gb_games = [g for k, g in plan if k == "gb"]
            nx_games = [g for k, g in plan if k == "nexus"]
            md_games = [g for k, g in plan if k == "modulus"]
            if not gb_games and not nx_games and not md_games:
                print("[i] 每日自动同步：今天都同步过了，跳过")
                return
            try:
                # 所有游戏（Mod 列表 + Nexus 列表 + 模序列表）一起并行，不再一个接一个等
                tasks.start_daily_sync(gb_games, nx_games, md_games)
                print(f"[i] 每日自动同步：{len(gb_games)} 个游戏的 Mod 列表 + "
                      f"{len(nx_games)} 个游戏的 Nexus 列表 + {len(md_games)} 个游戏的模序列表并行更新")
            except Exception as e:  # noqa: BLE001
                print(f"[i] 每日自动同步跳过：{e}")
            else:
                while tasks.status().get("state") == "running":
                    time.sleep(1)
                print("[i] 每日自动同步完成")
        threading.Thread(target=_auto_sync, daemon=True, name="daily-auto-sync").start()

    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n[√] 已退出")
    finally:
        httpd.server_close()
        try:
            (data_dir / "app.port").unlink(missing_ok=True)
        except OSError:
            pass
        cleanup_temp_profiles()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
