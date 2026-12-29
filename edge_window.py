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


def _query_processes() -> list[dict] | None:
    try:
        r = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", _QUERY_PS],
            capture_output=True, text=True, timeout=20,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except Exception:  # noqa: BLE001
        return None
    if r.returncode != 0:
        return None
    txt = (r.stdout or "").strip()
    if not txt:
        return []
    try:
        data = json.loads(txt)
    except Exception:  # noqa: BLE001
        return None
    if isinstance(data, dict):
        data = [data]
    return data if isinstance(data, list) else None


def _matched_pids(profile) -> list[int] | None:
    try:
        target = _norm_profile(profile)
    except Exception:  # noqa: BLE001
        return None
    procs = _query_processes()
    if procs is None:
        return None
    out = []
    for proc in procs:
        if not isinstance(proc, dict):
            continue
        pid = proc.get("ProcessId")
        if isinstance(pid, int) and _profile_from_cmdline(proc.get("CommandLine") or "") == target:
            out.append(pid)
    return out


def edge_window_status(profile) -> str:
    """'found' | 'none' | 'error'；查询失败不要当成窗口不存在。"""
    try:
        pids = _matched_pids(profile)
        if pids is None:
            return "error"
        return "found" if pids else "none"
    except Exception:  # noqa: BLE001
        return "error"


def edge_window_pids(profile) -> list[int]:
    """返回使用指定 profile 目录的 Edge 进程 PID（精确匹配，不误伤其它 app_window）。"""
    try:
        return _matched_pids(profile) or []
    except Exception:  # noqa: BLE001
        return []


def edge_window_exists(profile) -> bool:
    return edge_window_status(profile) == "found"


def close_edge_window(profile) -> int:
    """只结束使用本实例 profile 的 Edge 进程；返回实际发起并成功的数量。"""
    pids = edge_window_pids(profile)
    if not pids:
        return 0
    try:
        r = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command",
             "Stop-Process -Id " + ",".join(str(p) for p in pids)
             + " -Force -ErrorAction SilentlyContinue"],
            capture_output=True, timeout=20,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if getattr(r, "returncode", 1) != 0:
            return 0
    except Exception:  # noqa: BLE001
        return 0
    return len(pids)
