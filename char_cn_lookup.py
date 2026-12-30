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

# 站点没有收录/接口变动时的人工补充（英文名 → 中文名）
_MANUAL_CN = {
    "silver": {"Cynthia II": "馨西亚二世"},
}


def lookup_char_cn_status(game: str, name: str, retries: int = 3, timeout: float = 10.0,
                          force: bool = False) -> dict:
    """查询角色中文名，返回 {"name", "source", "failed", "error"}。

    force=True 会绕过模块内 _CACHE；source 可区分 cache/bwiki/eryou/not_found/error。
    网络失败不会伪装成“未找到”。
    """
    name = (name or "").strip()
    key = (game, name)
    if not name:
        return {"name": "", "source": "not_found", "failed": False, "error": None}
    if not force and _CACHE.get(key):
        return {"name": _CACHE[key], "source": "cache", "failed": False, "error": None}
    manual = _MANUAL_CN.get(game, {}).get(name)
    if manual:
        _CACHE[key] = manual
        return {"name": manual, "source": "manual", "failed": False, "error": None}
    path = CHAR_CN_PATH.get(game)
    if not path:
        return {"name": "", "source": "not_found", "failed": False, "error": None}
    out = ""
    err = ""
    from_eryou = False
    for attempt in range(max(1, retries)):
        try:
            u = ("https://wiki.biligame.com/" + path + "/api.php?action=query&list=search&srsearch="
                 + urllib.parse.quote(name) + "&srlimit=5&format=json")
            req = urllib.request.Request(u, headers={"User-Agent": "Mozilla/5.0"})
            data = json.loads(urllib.request.urlopen(req, timeout=timeout).read().decode("utf-8", "replace"))
            arr = (data.get("query") or {}).get("search") or []
            for hit in arr[:5]:
                sn = _html.unescape(re.sub(r"<[^>]+>", "", hit.get("snippet") or ""))
                m = re.search(r"(?:全名/本名|全名|本名)\s*(.+?)[（(]", sn)
                if m:
                    out = m.group(1).strip()
                    break
            if not out and arr and arr[0].get("title"):
                out = str(arr[0]["title"])
            # 请求本身成功了（哪怕没搜到）：不重试。之前没命中也会重试 3 次、白等 1.5 秒
            break
        except Exception as e:  # noqa: BLE001
            err = f"{type(e).__name__}: {str(e)[:160]}"
        if attempt + 1 < retries:
            time.sleep(0.5 * (attempt + 1))
    if not out and game == "silver":
        try:
            out = _lookup_silver_eryou(name)
            from_eryou = bool(out)
        except Exception as e:  # noqa: BLE001
            err = f"{type(e).__name__}: {str(e)[:160]}"
    if out:
        _CACHE[key] = out
        # 原来写的是 `not (game == "silver" and out)`：只要 out 非空，silver 永远被标成
        # eryou，哪怕结果其实来自 BWiki。改成按实际来源标记。
        return {"name": out, "source": "eryou" if from_eryou else "bwiki",
                "failed": False, "error": None}
    return {"name": "", "source": "error" if err else "not_found",
            "failed": bool(err), "error": err or None}


def lookup_char_cn(game: str, name: str, retries: int = 3, timeout: float = 10.0,
                   force: bool = False) -> str:
    """兼容旧调用；需要区分错误/未找到时使用 lookup_char_cn_status。"""
    st = lookup_char_cn_status(game, name, retries=retries, timeout=timeout, force=force)
    return st.get("name") or ""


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
