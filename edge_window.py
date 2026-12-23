# -*- coding: utf-8 -*-
"""Edge 应用窗口进程识别：按规范化后的 --user-data-dir 精确匹配本实例 profile。"""
from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path

_QUERY_PS = (
    "Get-CimInstance Win32_Process -Filter \"Name='msedge.exe'\" | "
    "Select-Object ProcessId,CommandLine | ConvertTo-Json -Compress"
)


def _norm_profile(p) -> str:
    return os.path.normcase(os.path.abspath(str(p)))


def _profile_from_cmdline(cmdline: str) -> str | None:
    """从 Edge 命令行中提取 --user-data-dir 并规范化；支持带空格路径的两种引号形式。"""
    cl = cmdline or ""
    m = (re.search(r'--user-data-dir="([^"]+)"', cl, re.I)
         or re.search(r'"--user-data-dir=([^"]+)"', cl, re.I)
         or re.search(r'--user-data-dir=([^\s"]+)', cl, re.I))
    if not m:
        return None
    raw = (m.group(1) or "").strip()
    if not raw:
        return None
    try:
        return _norm_profile(raw)
    except Exception:  # noqa: BLE001
        return None


def _query_processes() -> list[dict]:
    r = subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", _QUERY_PS],
        capture_output=True, text=True, timeout=20,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if r.returncode != 0:
        return []
    txt = (r.stdout or "").strip()
    if not txt:
        return []
    data = json.loads(txt)
    if isinstance(data, dict):
        data = [data]
    return data if isinstance(data, list) else []


def edge_window_pids(profile) -> list[int]:
    """返回使用指定 profile 目录的 Edge 进程 PID（精确匹配，不误伤其它 app_window）。"""
    try:
        target = _norm_profile(profile)
        out = []
        for proc in _query_processes():
            pid = proc.get("ProcessId")
            if isinstance(pid, int) and _profile_from_cmdline(proc.get("CommandLine") or "") == target:
                out.append(pid)
        return out
    except Exception:  # noqa: BLE001
        return []


def edge_window_exists(profile) -> bool:
    return bool(edge_window_pids(profile))


def close_edge_window(profile) -> int:
    """只结束使用本实例 profile 的 Edge 进程；返回结束的数量。"""
    pids = edge_window_pids(profile)
    if not pids:
        return 0
    try:
        subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command",
             "Stop-Process -Id " + ",".join(str(p) for p in pids)
             + " -Force -ErrorAction SilentlyContinue"],
            capture_output=True, timeout=20,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except Exception:  # noqa: BLE001
        pass
    return len(pids)
