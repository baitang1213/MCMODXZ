# -*- coding: utf-8 -*-
"""MODXZ 安装程序 GUI（单文件版；纯标准库 + ctypes，无 tkinter 依赖）。

载荷（由 PyInstaller --add-binary/--add-data 打入 _MEIPASS）：
  MODXZ.exe    应用主程序（自带 Python 运行时）
  icon.ico       应用图标
  使用说明.txt
"""
from __future__ import annotations

import ctypes
import hashlib
import json
import os
import shutil
import tempfile
import time
import subprocess
import sys
import uuid
import winreg
import zipfile
from ctypes import wintypes
from pathlib import Path

APP_NAME = "MODXZ"
RES = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
PAYLOAD_EXE = RES / "MODXZ.exe"
ICON = RES / "icon.ico"
README = RES / "使用说明.txt"
DEFAULT_CANDIDATES = ["E:\\XZQ", "D:\\XZQ", "C:\\XZQ"]
UNINSTALL_KEY = r"Software\Microsoft\Windows\CurrentVersion\Uninstall\MODXZ"
INSTALL_MARKER = ".modxz-install.json"


def _user_data_dirs() -> set:
    try:
        home = Path.home().resolve()
    except OSError:
        home = Path.home()
    names = ("Desktop", "Documents", "Downloads", "Pictures", "Music", "Videos",
             "OneDrive", "Favorites", "Links", "Contacts", "Searches", "Saved Games")
    return {home / n for n in names}


def _is_link(p: Path) -> bool:
    """符号链接 / Windows 重解析点（junction、mount point 等）。"""
    try:
        p = Path(p)
        if p.is_symlink():
            return True
        st = os.lstat(str(p))
        return bool(getattr(st, "st_file_attributes", 0) & 0x400)  # FILE_ATTRIBUTE_REPARSE_POINT
    except OSError:
        return False


def _sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _norm_abs(p: Path) -> str:
    return os.path.normcase(os.path.abspath(str(p)))


def read_verified_marker(target: Path) -> dict | None:
    """只接受能证明属于同一安装实例的清单：app/version=2、install_dir 匹配、exe 哈希匹配。"""
    t = Path(target)
    mp = t / INSTALL_MARKER
    if _is_link(mp) or not mp.is_file():
        return None
    try:
        raw = json.loads(mp.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict) or raw.get("app") != "MODXZ" or raw.get("version") != 2:
        return None
    try:
        if _norm_abs(Path(str(raw.get("install_dir") or ""))) != _norm_abs(t):
            return None
    except (OSError, ValueError):
        return None
    exe = t / "MODXZ.exe"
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


def has_install_marker(target: Path) -> bool:
    return read_verified_marker(target) is not None


def is_dedicated_legacy_install(target: Path) -> bool:
    """旧版本（尚无安装标记）的专装目录：根下存在非链接的 MODXZ.exe。"""
    exe = Path(target) / "MODXZ.exe"
    return exe.is_file() and not _is_link(exe)


def install_target_block_reason(target: Path) -> str | None:
    """返回不允许安装的原因；None 表示通过。"""
    t = Path(target)
    if _is_link(t):
        return "目标路径是符号链接/重解析点"
    if unsafe_install_dir(t):
        return "安装目录不能是盘符根目录、系统目录、用户主目录或常见用户目录"
    if t.exists():
        if not t.is_dir():
            return "目标路径不是文件夹"
        try:
            non_empty = any(t.iterdir())
        except OSError:
            return "目标目录无法读取"
        if non_empty and not (has_install_marker(t) or is_dedicated_legacy_install(t)):
            return "目标目录非空且不是 MODXZ 的安装目录；请选择空目录或新建专用子目录"
    return None


def _check_no_link_components(target: Path, rel_parts: tuple[str, ...]) -> bool:
    """从 target 到目标路径的每一级都必须是真实目录/文件，不能经过链接/重解析点。"""
    cur = Path(target)
    if _is_link(cur):
        return False
    for part in rel_parts:
        cur = cur / part
        if _is_link(cur):
            return False
    return True


def _atomic_write_bytes(target: Path, dest_name: str, data: bytes) -> None:
    """独占创建临时文件 + 校验路径在目标内 + 原子替换（拒绝链接/重解析点）。"""
    t = Path(target)
    dest = t / dest_name
    if _is_link(dest) or not _check_no_link_components(t, (dest_name,)):
        raise ValueError(f"目的路径是符号链接/重解析点：{dest_name}")
    fd, tmp = tempfile.mkstemp(prefix=".modxz-tmp-", dir=str(t))
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        if _is_link(dest):
            raise ValueError(f"目的路径变成了链接：{dest_name}")
        # 确认解析路径仍在 target 内
        if os.path.normcase(str(dest.resolve())).startswith(
                os.path.normcase(str(t.resolve())).rstrip("\\/") + os.sep) is False:
            raise ValueError(f"目的路径逃出安装目录：{dest_name}")
        os.replace(tmp, dest)
        tmp = ""
    finally:
        if tmp:
            try:
                os.remove(tmp)
            except OSError:
                pass


def _atomic_copy_into(target: Path, dest_name: str, src: Path) -> None:
    if _is_link(target / dest_name):
        raise ValueError(f"目的路径是符号链接/重解析点：{dest_name}")
    t = Path(target)
    dest = t / dest_name
    fd, tmp = tempfile.mkstemp(prefix=".modxz-tmp-", dir=str(t))
    try:
        with os.fdopen(fd, "wb") as out, open(src, "rb") as inp:
            shutil.copyfileobj(inp, out)
            out.flush()
            os.fsync(out.fileno())
        if _is_link(dest):
            raise ValueError(f"目的路径变成了链接：{dest_name}")
        if not _check_no_link_components(t, (dest_name,)):
            raise ValueError(f"目的路径包含链接/重解析点：{dest_name}")
        if not os.path.normcase(str(dest.resolve())).startswith(
                os.path.normcase(str(t.resolve())).rstrip("\\/") + os.sep):
            raise ValueError(f"目的路径逃出安装目录：{dest_name}")
        os.replace(tmp, dest)
        tmp = ""
    finally:
        if tmp:
            try:
                os.remove(tmp)
            except OSError:
                pass


def write_install_marker(target: Path, install_id: str | None = None,
                         data_dirs: list[str] | None = None) -> None:
    t = Path(target)
    exe = t / "MODXZ.exe"
    files = [INSTALL_MARKER]
    for name in ("MODXZ.exe", "icon.ico", "使用说明.txt"):
        p = t / name
        if p.is_file() and not _is_link(p):
            files.append(name)
    owned_data = [d for d in (data_dirs or []) if d == "data" and (t / d).is_dir()
                  and not _is_link(t / d)]
    manifest = {
        "app": "MODXZ",
        "version": 2,
        "install_id": install_id or uuid.uuid4().hex,
        "install_dir": str(t.resolve()),
        "exe_sha256": _sha256_file(exe) if (exe.is_file() and not _is_link(exe)) else "",
        "files": files,
        "data_dirs": owned_data,
    }
    _atomic_write_bytes(t, INSTALL_MARKER,
                        json.dumps(manifest, ensure_ascii=False, indent=1).encode("utf-8"))

user32 = ctypes.windll.user32
ole32 = ctypes.windll.ole32
shell32 = ctypes.windll.shell32

MB_OK, MB_OKCANCEL, MB_YESNO = 0x0, 0x1, 0x4
MB_ICONINFO, MB_ICONWARN = 0x40, 0x30
IDYES = 6


def msg(text: str, flags: int = MB_OK) -> int:
    return user32.MessageBoxW(0, text, APP_NAME, flags)


def pick_folder(default: str) -> str | None:
    ole32.CoInitializeEx(None, 2)
    BFFM_INITIALIZED = 1
    BFFM_SETSELECTIONW = 0x400 + 103

    CMPFUNC = ctypes.WINFUNCTYPE(wintypes.HWND, wintypes.HWND, wintypes.UINT,
                                 wintypes.WPARAM, wintypes.LPARAM)
    init_buf = ctypes.create_unicode_buffer(default)

    def cb(hwnd, umsg, wp, lp):
        if umsg == BFFM_INITIALIZED:
            user32.SendMessageW(hwnd, BFFM_SETSELECTIONW, 1,
                                ctypes.cast(init_buf, wintypes.LPARAM))
        return 0

    proc = CMPFUNC(cb)
    display = ctypes.create_unicode_buffer(wintypes.MAX_PATH)

    class BROWSEINFOW(ctypes.Structure):
        _fields_ = [("hwndOwner", wintypes.HWND),
                    ("pidlRoot", ctypes.c_void_p),
                    ("pszDisplayName", wintypes.LPWSTR),
                    ("lpszTitle", wintypes.LPCWSTR),
                    ("ulFlags", wintypes.UINT),
                    ("lpfn", CMPFUNC),
                    ("lParam", ctypes.c_void_p),
                    ("iImage", ctypes.c_int)]

    shell32.SHBrowseForFolderW.restype = ctypes.c_void_p
    bi = BROWSEINFOW()
    bi.hwndOwner = None
    bi.pszDisplayName = ctypes.cast(display, wintypes.LPWSTR)
    bi.lpszTitle = "请选择 MODXZ 的安装目录（可新建文件夹）："
    bi.ulFlags = 0x1 | 0x40
    bi.lpfn = proc
    pidl = shell32.SHBrowseForFolderW(ctypes.byref(bi))
    if not pidl:
        return None
    buf = ctypes.create_unicode_buffer(wintypes.MAX_PATH)
    shell32.SHGetPathFromIDListW.argtypes = [ctypes.c_void_p, wintypes.LPWSTR]
    shell32.SHGetPathFromIDListW(ctypes.c_void_p(pidl), buf)
    ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]
    ole32.CoTaskMemFree(ctypes.c_void_p(pidl))
    return buf.value or None


def make_shortcuts(target: Path, icon: str) -> None:
    exe = str(target / "MODXZ.exe")
    script = f'''Set ws = WScript.CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
desk = ws.SpecialFolders("Desktop")
sm = ws.SpecialFolders("Programs") & "\\MODXZ"
If Not fso.FolderExists(sm) Then fso.CreateFolder(sm)
Set lnk = ws.CreateShortcut(desk & "\\MODXZ.lnk")
lnk.TargetPath = "{exe}"
lnk.WorkingDirectory = "{target}"
lnk.IconLocation = "{icon}"
lnk.Description = "{APP_NAME}"
lnk.Save
Set lnk2 = ws.CreateShortcut(sm & "\\MODXZ.lnk")
lnk2.TargetPath = "{exe}"
lnk2.WorkingDirectory = "{target}"
lnk2.IconLocation = "{icon}"
lnk2.Description = "{APP_NAME}"
lnk2.Save
'''
    vbs = Path(os.environ.get("TEMP", ".")) / "_modxz_links.vbs"
    vbs.write_text(script, encoding="gbk")
    subprocess.run(["cscript", "//nologo", str(vbs)], check=True, capture_output=True)
    vbs.unlink(missing_ok=True)


def register_uninstall(target: Path, icon: str) -> None:
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, UNINSTALL_KEY) as k:
        vals = {
            "DisplayName": APP_NAME,
            "DisplayVersion": "1.0.0",
            "Publisher": "MODXZ",
            "DisplayIcon": icon,
            "InstallLocation": str(target),
            "UninstallString": f'"{target / "MODXZ.exe"}" --uninstall',
            "NoModify": 1,
            "NoRepair": 1,
        }
        for name, v in vals.items():
            winreg.SetValueEx(k, name, 0,
                              winreg.REG_SZ if isinstance(v, str) else winreg.REG_DWORD, v)


def unsafe_install_dir(target: Path) -> bool:
    """盘符根 / 系统目录 / 用户主目录 / 常见用户数据目录不能作为安装目录。"""
    try:
        t = Path(target).resolve()
    except OSError:
        t = Path(target)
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


def install_to(target: Path, quiet: bool = False) -> bool:
    target = Path(target)
    reason = install_target_block_reason(target)
    if reason:
        if not quiet:
            msg(reason + "，请重新选择。", MB_ICONWARN)
        return False
    existing_marker = read_verified_marker(target) if target.is_dir() else None
    owned_data = [d for d in ((existing_marker or {}).get("data_dirs") or []) if d == "data"]
    # 所有目的项及临时项都不能是符号链接/重解析点
    for rel in (("MODXZ.exe",), ("icon.ico",), ("使用说明.txt",),
                (INSTALL_MARKER,), ("data",), ("data", "thumbs")):
        if _is_link(target.joinpath(*rel)) or not _check_no_link_components(target, rel):
            if not quiet:
                msg("安装目录中的程序文件/数据目录是符号链接或重解析点，已拒绝安装。", MB_ICONWARN)
            return False
    target.mkdir(parents=True, exist_ok=True)
    exe_target = target / "MODXZ.exe"
    is_update = exe_target.is_file() and not _is_link(exe_target)
    if is_update:                      # 更新场景：应用可能正在运行（exe 被锁定）
        if not quiet:
            msg("检测到已安装旧版本，将自动关闭正在运行的 MODXZ…",
                MB_OK | MB_ICONINFO)
        # 应用的 Edge 窗口（专用配置 app_window）随应用一起关闭
        try:
            marker = "app" + "_window"
            pw = ["po" + "wershell", "-NoProfile", "-Command",
                  "Get-CimInstance Win32_Process -Filter \"Name='msedge.exe'\" | "
                  "Where-Object {$_.CommandLine -like '*" + marker + "*'} | "
                  "Select-Object -ExpandProperty ProcessId"]
            ps = subprocess.run(pw, capture_output=True, text=True, timeout=20)
            for pid in (ps.stdout or "").split():
                if pid.strip().isdigit():
                    subprocess.run(["taskkill", "/PID", pid.strip(), "/F"], capture_output=True)
        except Exception:  # noqa: BLE001
            pass
        for _ in range(10):            # 反复强杀直到进程消失（最多约 10 秒）
            subprocess.run(["taskkill", "/IM", "MODXZ.exe", "/F"], capture_output=True)
            chk = subprocess.run(["tasklist", "/FI", "IMAGENAME eq MODXZ.exe"],
                                 capture_output=True)          # 不解码：字节级匹配（免 GBK 干扰）
            if b"MODXZ.exe" not in (chk.stdout or b""):
                break
            time.sleep(1.0)
    for i in range(3):                 # 句柄释放可能延迟 → 复制重试
        try:
            _atomic_copy_into(target, "MODXZ.exe", PAYLOAD_EXE)
            break
        except PermissionError:
            if i == 2:
                raise
            time.sleep(1.5)
    if ICON.exists():
        _atomic_copy_into(target, "icon.ico", ICON)
    if README.exists():
        _atomic_copy_into(target, "使用说明.txt", README)
    # 预置缩略图缓存（--add-data "data/thumbs;data/thumbs" 打入 _MEIPASS）：
    # 朋友首次安装即全命中，省去 ~40 分钟的跨境预热；更新场景不覆盖已有缓存
    preset = RES / "data" / "thumbs"
    if preset.is_dir():
        data_dir = target / "data"
        dst = data_dir / "thumbs"
        try:
            created_data = not data_dir.exists()
            if _is_link(data_dir) or _is_link(dst):
                raise ValueError("data 目录是符号链接/重解析点")
            dst.mkdir(parents=True, exist_ok=True)
            if not _check_no_link_components(target, ("data", "thumbs")):
                raise ValueError("data/thumbs 包含链接/重解析点")
            if created_data and "data" not in owned_data:
                owned_data.append("data")     # 只登记安装器本次创建的 data 目录
            for f in preset.rglob("*.jpg"):
                if not f.is_file() or _is_link(f):
                    continue
                rel = f.relative_to(preset)
                sub = dst.joinpath(*rel.parts[:-1])
                try:
                    if _is_link(sub) or not _check_no_link_components(
                            target, ("data", "thumbs") + rel.parts[:-1]):
                        continue
                    sub.mkdir(parents=True, exist_ok=True)
                    d = sub / f.name
                    if not d.exists() and not _is_link(d):
                        _atomic_copy_into(sub, f.name, f)
                except OSError:
                    continue
        except Exception:  # noqa: BLE001  预置失败不影响安装
            pass
    # 全量缓存包：缩略图打成单个 data/thumbs.zip，避免 PyInstaller 单文件内几万个小文件
    preset_zip = RES / "data" / "thumbs.zip"
    if preset_zip.is_file():
        data_dir = target / "data"
        dst = data_dir / "thumbs"
        try:
            created_data = not data_dir.exists()
            if _is_link(data_dir) or _is_link(dst):
                raise ValueError("data 目录是符号链接/重解析点")
            dst.mkdir(parents=True, exist_ok=True)
            if not _check_no_link_components(target, ("data", "thumbs")):
                raise ValueError("data/thumbs 包含链接/重解析点")
            if created_data and "data" not in owned_data:
                owned_data.append("data")
            with zipfile.ZipFile(preset_zip) as zf:
                for info in zf.infolist():
                    if info.is_dir():
                        continue
                    name = info.filename.replace("\\", "/")
                    if not name.lower().endswith(".jpg"):
                        continue
                    parts = [p for p in name.split("/") if p not in ("", ".")]
                    if not parts or any(p == ".." or ":" in p for p in parts):
                        continue
                    sub = dst.joinpath(*parts[:-1])
                    try:
                        if _is_link(sub) or not _check_no_link_components(
                                target, ("data", "thumbs") + tuple(parts[:-1])):
                            continue
                        sub.mkdir(parents=True, exist_ok=True)
                        d = sub / parts[-1]
                        if d.exists() or _is_link(d):
                            continue
                        _atomic_write_bytes(sub, parts[-1], zf.read(info))
                    except Exception:  # noqa: BLE001
                        continue
        except Exception:  # noqa: BLE001
            pass
    if is_update and not quiet:
        try:
            subprocess.Popen([str(exe_target)], cwd=str(target))
        except Exception:  # noqa: BLE001
            pass
    if is_update and quiet and getattr(sys, "frozen", False):
        try:                                       # --auto 静默模式：装完也要重启应用
            subprocess.Popen([str(exe_target)], cwd=str(target))
        except Exception:  # noqa: BLE001
            pass
    write_install_marker(target, install_id=(existing_marker or {}).get("install_id"),
                         data_dirs=owned_data)
    icon = str(target / "icon.ico") if (target / "icon.ico").exists() else str(target / "MODXZ.exe")
    if not quiet:
        make_shortcuts(target, icon)
        register_uninstall(target, icon)
    return True


def prev_install_dir() -> Path | None:
    """从注册表读取上次安装目录（无则 None）。"""
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, UNINSTALL_KEY) as k:
            loc = winreg.QueryValueEx(k, "InstallLocation")[0]
            return Path(loc) if loc and Path(loc).is_dir() else None
    except Exception:  # noqa: BLE001
        return None


def main() -> int:
    auto = "--auto" in sys.argv[1:]            # 应用内更新调起：全程零交互
    prev = prev_install_dir()

    if prev:                                   # 检测到上次安装 → 无论怎么调起都静默沿用旧目录
        if not install_to(prev, quiet=True):
            msg(f"上次安装目录异常（盘符根或系统目录）：\n{prev}\n已取消自动更新。", MB_ICONWARN)
            return 1
        subprocess.Popen([str(prev / "MODXZ.exe")], cwd=str(prev))
        # 自删：延迟删除下载目录里的安装包本体（不影响已装程序，仅清理下载副本）
        try:
            self_exe = Path(sys.executable).resolve()
            if not self_exe.samefile(prev / "MODXZ.exe"):
                subprocess.Popen(
                    ["cmd", "/c", "ping -n 5 127.0.0.1 > nul & del /f "
                     + f'"{self_exe}"'], creationflags=0x08000000)   # CREATE_NO_WINDOW
        except Exception:  # noqa: BLE001
            pass
        return 0

    if msg(f"将安装 {APP_NAME}。\n\n"
           "包含：本地 Mod 目录与下载链接抓取（GameBanana / Nexus Mods）、\n"
           "应用内简介与中文翻译、放大预览图、直链/链接导出。\n\n"
           + ("检测到已安装，将沿用原目录并自动完成。\n\n" if (prev and False) else
              "点击「确定」选择安装目录。"), MB_OKCANCEL | MB_ICONINFO) != 1:
        return 0
    default = str(prev) if prev else next((c for c in DEFAULT_CANDIDATES
                                           if os.path.exists(Path(c).anchor)), "C:\\XZQ")
    chosen = pick_folder(default)
    if not chosen:
        return 0
    target = Path(chosen)
    if not install_to(target):
        return 1
    if msg("安装完成！\n\n桌面与开始菜单已创建快捷方式（带应用图标）。\n"
           "已注册到 Windows「设置 → 应用」，可随时卸载。\n\n"
           "是否立即启动？", MB_YESNO | MB_ICONINFO) == IDYES:
        subprocess.Popen([str(target / "MODXZ.exe")], cwd=str(target))
    return 0


if __name__ == "__main__":
    args = sys.argv[1:]
    if "--quiet" in args:                      # 静默测试模式：仅复制文件
        d = Path(args[args.index("--quiet") + 1]) if len(args) > args.index("--quiet") + 1 \
            else Path(os.environ.get("TEMP", ".")) / "mcxq_quiet"
        ok = install_to(d, quiet=True)
        print(("quiet install -> " if ok else "UNSAFE quiet install dir -> ") + str(d))
        raise SystemExit(0 if ok else 2)
    raise SystemExit(main())
