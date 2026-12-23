# -*- coding: utf-8 -*-
"""BWiki 角色中文名查询（带重试，可被 server 与 tasks 共用）。"""
from __future__ import annotations

import html as _html
import json
import re
import time
import urllib.parse
import urllib.request

CHAR_CN_PATH = {"wuwa": "wutheringwaves", "zzz": "zzz", "nte": "yh", "silver": "silverpalace", "azur": "ap"}
_CACHE: dict = {}


def lookup_char_cn(game: str, name: str, retries: int = 3, timeout: float = 10.0) -> str:
    """BWiki 搜索角色页，从「全名/本名 XXXX（English）」里取中文名。失败重试、不缓存失败。"""
    name = (name or "").strip()
    if not name:
        return ""
    key = (game, name)
    if _CACHE.get(key):
        return _CACHE[key]
    path = CHAR_CN_PATH.get(game)
    if not path:
        return ""
    out = ""
    for attempt in range(max(1, retries)):
        try:
            u = ("https://wiki.biligame.com/" + path + "/api.php?action=query&list=search&srsearch="
                 + urllib.parse.quote(name) + "&srlimit=5&format=json")
            req = urllib.request.Request(u, headers={"User-Agent": "Mozilla/5.0"})
            data = json.loads(urllib.request.urlopen(req, timeout=timeout).read().decode("utf-8", "replace"))
            arr = (data.get("query") or {}).get("search") or []
            if arr:
                for hit in arr[:5]:
                    sn = _html.unescape(re.sub(r"<[^>]+>", "", hit.get("snippet") or ""))
                    m = re.search(r"(?:全名/本名|全名|本名)\s*(.+?)[（(]", sn)
                    if m:
                        out = m.group(1).strip()
                        break
                if not out and arr[0].get("title"):
                    out = str(arr[0]["title"])
            if out:
                break
        except Exception:  # noqa: BLE001
            out = ""
        if attempt + 1 < retries:
            time.sleep(0.5 * (attempt + 1))
    if not out and game == "silver":
        try:
            out = _lookup_silver_eryou(name)
        except Exception:  # noqa: BLE001
            out = ""
    if out:
        _CACHE[key] = out
    return out


_SILVER_INDEX = None
_SILVER_MAP: dict = {}


def _lookup_silver_eryou(name: str) -> str:
    """白银之城备用源：二游收录站角色档案（英文名与中文名同页）。"""
    global _SILVER_INDEX
    n = (name or "").strip().lower()
    if not n:
        return ""
    if _SILVER_MAP.get(n):
        return _SILVER_MAP[n]
    try:
        if _SILVER_INDEX is None:
            base = "https://www.eryou-wiki.com/baiyin/"
            page = urllib.request.urlopen(urllib.request.Request(
                base + "codex.html", headers={"User-Agent": "Mozilla/5.0"}), timeout=15).read().decode("utf-8", "ignore")
            _SILVER_INDEX = re.findall(
                r'<article[^>]*data-name="([^"]+)"[^>]*>\s*<a href="codex/([^"]+\.html)"', page)
        for cn, href in _SILVER_INDEX:
            try:
                detail = urllib.request.urlopen(urllib.request.Request(
                    "https://www.eryou-wiki.com/baiyin/codex/" + urllib.parse.quote(href),
                    headers={"User-Agent": "Mozilla/5.0"}), timeout=15).read().decode("utf-8", "ignore")
                if re.search(r"(?<![A-Za-z])" + re.escape(name) + r"(?![A-Za-z])", detail, re.I):
                    _SILVER_MAP[n] = cn
                    return cn
            except Exception:  # noqa: BLE001
                continue
    except Exception:  # noqa: BLE001
        pass
    return ""

