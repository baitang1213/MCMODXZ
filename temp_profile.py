# -*- coding: utf-8 -*-
"""MODXZ 临时浏览器 profile 的归属与清理（专属前缀 + owner 标记）。"""
from __future__ import annotations

import json
import os
import shutil
import tempfile
import time
import uuid
from pathlib import Path

PREFIX = "mcmxz_tmp_profile_"
OWNER_NAME = "mcmxz_owner.json"
OWNER = "MODXZ"
_CREATED_DIRS = set()
_K32 = None


def _kernel32():
    """加载带 last-error 捕获的 kernel32，并声明 API 签名（避免 64 位 HANDLE 被截断）。"""
    global _K32
    if _K32 is None:
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        k32.GetExitCodeProcess.restype = wintypes.BOOL
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle.restype = wintypes.BOOL
        _K32 = (ctypes, wintypes, k32)
    return _K32


def _pid_alive(pid) -> bool:
    """判断 pid 是否仍存活；任何不确定状态都返回 True，宁可不删。"""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return True
    if pid <= 0:
        return True
    if os.name == "nt":
        ctypes, wintypes, k32 = _kernel32()
        h = k32.OpenProcess(0x1000, False, pid)        # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            # use_last_error=True 才会保留错误码；必须在其它 API 调用前读取
            if ctypes.get_last_error() == 87:           # ERROR_INVALID_PARAMETER = 不存在
                return False
            return True                                 # 无权限/不可判断 → 保守跳过
        try:
            code = wintypes.DWORD()
            if not k32.GetExitCodeProcess(h, ctypes.byref(code)):
                return True
            return code.value == 259                     # STILL_ACTIVE
        finally:
            k32.CloseHandle(h)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:                           # 明确不存在
        return False
    except PermissionError:                             # 权限不足不能证明已退出
        return True
    except OSError:
        return True                                     # 其他不确定状态保守跳过
    except Exception:  # noqa: BLE001
        return True


def create_profile_dir(parent=None) -> str:
    """创建本项目专属的临时 profile 目录并写入 owner 标记。"""
    root = Path(parent) if parent is not None else Path(tempfile.gettempdir())
    root.mkdir(parents=True, exist_ok=True)
    p = Path(tempfile.mkdtemp(prefix=PREFIX, dir=str(root)))
    mark = {"owner": OWNER, "run_id": uuid.uuid4().hex, "created_at": time.time(),
            "creator_pid": os.getpid(), "pid": os.getpid(), "processes": []}
    (p / OWNER_NAME).write_text(json.dumps(mark), encoding="utf-8")
    _CREATED_DIRS.add(str(p.resolve()))
    return str(p)


def note_profile_process(profile: str, pid: int) -> bool:
    """记录实际使用该 profile 的浏览器进程 pid；失败抛错，不允许静默丢 marker。"""
    p = Path(profile) / OWNER_NAME
    mark = json.loads(p.read_text(encoding="utf-8"))
    arr = list(mark.get("processes") or [])
    if int(pid) not in arr:
        arr.append(int(pid))
    mark["processes"] = arr
    mark["confirmed"] = True
    p.write_text(json.dumps(mark), encoding="utf-8")
    return True


def _is_reparse(p: Path) -> bool:
    try:
        st = os.stat(str(p), follow_symlinks=False)
        return bool(getattr(st, "st_file_attributes", 0) & 0x400)
    except OSError:
        return True


def cleanup_temp_profiles(root=None, include_unconfirmed_own: bool = False) -> int:
    """只清理有 MODXZ owner 标记的专属前缀临时 profile。

    规则：root 的直接子目录 / 前缀 PREFIX / 读得懂 OWNER_NAME 且 owner==MODXZ /
    标记里的进程已退出（或属于当前进程且浏览器进程都已退出）/ 非链接或重解析点。
    未 `note_profile_process` 确认过的 profile（从未真正启动浏览器）：
      - 创建者已退出 → 可删；
      - 创建者是当前进程 → 只有关闭清理（include_unconfirmed_own=True）才删，避免运行中误删。
    任何不确定情况一律跳过。
    """
    r = Path(root) if root is not None else Path(tempfile.gettempdir())
    try:
        r = r.resolve()
    except OSError:
        return 0
    removed = 0
    me = os.getpid()
    try:
        items = list(r.iterdir())
    except OSError:
        return 0
    for p in items:
        try:
            if not p.is_dir() or p.is_symlink() or _is_reparse(p):
                continue
            if not p.name.startswith(PREFIX):
                continue
            mf = p / OWNER_NAME
            if not mf.is_file():
                continue
            mark = json.loads(mf.read_text(encoding="utf-8"))
            if mark.get("owner") != OWNER:
                continue
            owner_pid = mark.get("creator_pid") or mark.get("pid")
            procs = [x for x in (mark.get("processes") or []) if isinstance(x, (int, str))]
            # 非当前进程的旧目录：创建者还活着 = 可能在使用，跳过
            if owner_pid and int(owner_pid) != me and _pid_alive(owner_pid):
                continue
            if not procs:
                # 没有浏览器 PID：从未确认启动过浏览器。创建者已退出可删；
                # 创建者是当前进程时只有关闭清理才删。
                if mark.get("confirmed"):
                    continue
                if not owner_pid:
                    continue
                if int(owner_pid) == me and not include_unconfirmed_own:
                    continue
            elif any(_pid_alive(x) for x in procs):
                # 有实际浏览器进程仍存活或状态不确定 → 跳过
                continue
            shutil.rmtree(p, ignore_errors=True)
            if not p.exists():
                removed += 1
        except Exception:  # noqa: BLE001
            continue
    return removed
