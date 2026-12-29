# -*- coding: utf-8 -*-
"""模序 Modulus 创意工坊公开 API 客户端。

GET https://modulus.top/api/mods?channel=web&gameId=<slug>
返回该游戏全部 Mod（含简介、作者、版本、下载量、modMode 等）。
"""
from __future__ import annotations

import json
import urllib.parse
import urllib.error
import urllib.request

BASE = "https://modulus.top"
API = BASE + "/api"

# 本项目游戏 key -> Modulus gameId/slug
GAME_IDS = {
    "wuwa": "wuthering-waves",
    "zzz": "zzz",
    "nte": "neverness-to-everness",
    "silver": "silver-palace",
    "azur": "azur-promilia",
}
GAME_LABELS = {
    "wuwa": "鸣潮", "zzz": "绝区零", "nte": "异环",
    "silver": "白银之城", "azur": "蓝色星原：旅谣",
}


class ModulusError(Exception):
    pass


def _to_ts(s: str) -> int:
    """'2026-12-05 01:25:54' / ISO -> epoch seconds；失败 0。"""
    s = (s or "").strip()
    if not s:
        return 0
    try:
        from datetime import datetime
        t = s.replace("Z", "+00:00")
        try:
            return int(datetime.fromisoformat(t).timestamp())
        except ValueError:
            return int(datetime.fromisoformat(t[:19]).timestamp())
    except Exception:  # noqa: BLE001
        return 0


def split_modulus_image(image_url: str, mod_id: int, updated_ts: int = 0) -> dict:
    """拆分模序图片信息：原始图 URL、预览 URL、版本。

    列表 API 对部分新 Mod 返回 `/api/mods/{id}/image-preview/0?v=...`，
    这类地址只是预览代理，不能当成原图；详情 API 才会给出外部原始图 URL。
    """
    raw = (image_url or "").strip()
    if not raw:
        return {"orig": "", "preview": "", "version": ""}
    if raw.startswith("/"):
        raw = BASE + raw
    sp = urllib.parse.urlsplit(raw)
    qs = urllib.parse.parse_qs(sp.query)
    version = str((qs.get("v") or [""])[0] or "").strip()
    if not version and updated_ts:
        version = str(int(updated_ts))
    host = (sp.hostname or "").lower()
    is_preview = (host == "modulus.top" and "/image-preview/" in sp.path)
    if is_preview:
        return {"orig": "", "preview": raw, "version": version}
    preview = f"{BASE}/api/mods/{int(mod_id)}/image-preview/0"
    if version:
        preview += "?v=" + urllib.parse.quote(version, safe="")
    return {"orig": raw, "preview": preview, "version": version}


def fetch_mod_image_url(mod_id: int) -> str:
    """从模序详情接口解析外部原始图片 URL；返回空串表示没有可用原图。"""
    url = f"{API}/mods/{int(mod_id)}"
    req = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0", "X-Modulus-Client": "web",
        "Accept": "application/json", "Accept-Encoding": "gzip",
    })
    try:
        with urllib.request.urlopen(req, timeout=8) as r:
            raw = r.read()
            if (r.headers.get("Content-Encoding") or "").lower() == "gzip":
                import gzip
                raw = gzip.decompress(raw)
            data = json.loads(raw.decode("utf-8", "ignore"))
    except Exception as e:  # noqa: BLE001
        raise ModulusError(f"详情请求失败：{e}") from e
    m = data.get("mod") if isinstance(data, dict) else None
    if not isinstance(m, dict):
        m = data if isinstance(data, dict) else {}
    cand = str(m.get("imageUrl") or "").strip()
    if not cand:
        images = m.get("images") or []
        if images and isinstance(images[0], dict):
            cand = str(images[0].get("url") or "").strip()
    if cand.startswith("/"):
        cand = BASE + cand
    sp = urllib.parse.urlsplit(cand)
    host = (sp.hostname or "").lower()
    if sp.scheme != "https" or not host:
        return ""
    if host == "modulus.top" and "/image-preview/" in sp.path:
        return ""
    return cand


def fetch_mod_netdisk(mod_id: int) -> dict:
    """从模序详情接口取网盘链接（列表 API 不返回 PikPak 等字段）。"""
    url = f"{API}/mods/{int(mod_id)}"
    req = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0", "X-Modulus-Client": "web",
        "Accept": "application/json", "Accept-Encoding": "gzip",
    })
    try:
        with urllib.request.urlopen(req, timeout=8) as r:
            raw = r.read()
            if (r.headers.get("Content-Encoding") or "").lower() == "gzip":
                import gzip
                raw = gzip.decompress(raw)
            data = json.loads(raw.decode("utf-8", "ignore"))
    except Exception as e:  # noqa: BLE001
        raise ModulusError(f"详情请求失败：{e}") from e
    m = data.get("mod") if isinstance(data, dict) else None
    if not isinstance(m, dict):
        m = data if isinstance(data, dict) else {}
    return {
        "quark_url": str(m.get("quarkDownloadUrl") or "").strip(),
        "pikpak_url": str(m.get("pikpakDownloadUrl") or "").strip(),
        "download_url": str(m.get("downloadUrl") or "").strip(),
    }


def normalize_mod(m: dict, game: str) -> dict:
    mid = int(m.get("id") or 0)
    images = m.get("images") or []
    image = m.get("imageUrl") or ""
    if not image and images and isinstance(images[0], dict):
        image = images[0].get("url") or ""
    if image.startswith("/"):
        image = BASE + image
    updated_ts = _to_ts(m.get("updatedAt") or "")
    image_parts = split_modulus_image(image, mid, updated_ts)
    tags = []
    for t in (m.get("tags") or []):
        if isinstance(t, dict) and t.get("name"):
            tags.append(t["name"])
    return {
        "id": mid,
        "game": game,
        "name": (m.get("name") or "").strip(),
        "character_name": (m.get("characterName") or "").strip(),
        "version": (m.get("version") or "").strip(),
        "description": (m.get("description") or "").strip(),
        "author": (m.get("author") or "").strip(),
        "updated_at": (m.get("updatedAt") or "").strip(),
        "created_at": (m.get("createdAt") or "").strip(),
        "updated_ts": updated_ts,
        "created_ts": _to_ts(m.get("createdAt") or ""),
        "downloads": int(m.get("downloadCount") or 0),
        "is_nsfw": 1 if m.get("isNsfw") else 0,
        "game_version": (m.get("game_version") or "").strip(),
        "mod_mode": (m.get("modMode") or "").strip(),
        "source_url": (m.get("sourceUrl") or "").strip(),
        "image_url": image,
        "image_orig_url": image_parts["orig"],
        "image_preview_url": image_parts["preview"],
        "image_version": image_parts["version"],
        "web_url": f"{BASE}/mods/?mod={mid}",
        "has_direct": 1 if m.get("hasDirectInstall") else 0,
        "cdn_file_name": (m.get("cdnFileName") or "").strip(),
        "cdn_file_size": int(m.get("cdnFileSize") or 0),
        "cdn_sha256": (m.get("cdnSha256") or "").strip(),
        "quark_url": (m.get("quarkDownloadUrl") or "").strip(),
        "pikpak_url": (m.get("pikpakDownloadUrl") or "").strip(),
        "download_url": (m.get("downloadUrl") or "").strip(),
        "tags_json": json.dumps(tags, ensure_ascii=False),
    }


def _request_mods(game: str, since: str = "") -> dict:
    """请求 Modulus Mod 列表；`since` 可增量拉取。"""
    gid = GAME_IDS.get(game)
    if not gid:
        raise ModulusError(f"未知游戏：{game}")
    url = f"{API}/mods?channel=web&gameId={urllib.parse.quote(gid)}"
    if since:
        url += f"&since={urllib.parse.quote(since)}"
    req = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0", "X-Modulus-Client": "web", "Accept": "application/json",
        "Accept-Encoding": "gzip"})
    try:
        with urllib.request.urlopen(req, timeout=90) as r:
            raw = r.read()
            if (r.headers.get("Content-Encoding") or "").lower() == "gzip":
                import gzip
                raw = gzip.decompress(raw)
            data = json.loads(raw.decode("utf-8", "ignore"))
    except Exception as e:  # noqa: BLE001
        raise ModulusError(f"请求失败：{e}") from e
    if not data.get("success"):
        raise ModulusError(str(data.get("error") or "接口返回失败"))
    return data


def fetch_mods_state(game: str, since: str = "") -> dict:
    """拉取一个游戏的 Modulus 状态（增量/全量）。"""
    data = _request_mods(game, since)
    gid = GAME_IDS.get(game)
    raw = data.get("mods") or []
    recs = [normalize_mod(m, game) for m in raw if (m.get("gameId") or game) == gid]
    deleted_ids = []
    for x in (data.get("deletedIds") or []):
        try:
            deleted_ids.append(int(x))
        except (TypeError, ValueError):
            pass
    return {
        "recs": recs,
        "deleted_ids": deleted_ids,
        "sync_ts": str(data.get("syncTimestamp") or ""),
        "incremental": bool(data.get("isIncremental")),
        "revision": str(data.get("responseRevision") or ""),
    }


def fetch_mods(game: str) -> tuple[list[dict], str]:
    """拉取一个游戏的 Modulus 全部 Mod。返回 (records, syncTimestamp)。"""
    st = fetch_mods_state(game)
    return st["recs"], st["sync_ts"]


class ModulusAuthError(ModulusError):
    pass


def request_install_url(game: str, mod_id: int, mod_mode: str = "", token: str = "") -> dict:
    """请求模序官方「直链下载」接口（需要模序账号登录，未登录返回 code=LOGIN_REQUIRED）。

    成功返回 {"ok": True, "url": ..., "file_name": ...}；未登录/失败返回 {"ok": False, "code": ..., "error": ...}。
    """
    gid = GAME_IDS.get(game) or ""
    data = json.dumps({
        "channel": "web", "gameId": gid, "modMode": mod_mode or "",
        "clientId": "MODXZ-local", "entry": "workshop", "scene": "market-install",
    }).encode("utf-8")
    _h = {"Content-Type": "application/json", "X-Modulus-Client": "web", "User-Agent": "Mozilla/5.0",
          "Origin": BASE, "Referer": BASE + "/mods/"}
    if token:
        _h["Authorization"] = "Bearer " + token
    req = urllib.request.Request(f"{API}/mods/{int(mod_id)}/install-url", data=data, headers=_h, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            d = json.loads(r.read().decode("utf-8", "ignore"))
    except urllib.error.HTTPError as e:
        try:
            j = json.loads(e.read().decode("utf-8", "ignore"))
        except Exception:  # noqa: BLE001
            j = {}
        if e.code == 401:
            return {"ok": False, "code": j.get("code") or "LOGIN_REQUIRED",
                    "error": j.get("error") or "请先登录"}
        return {"ok": False, "code": j.get("code") or str(e.code), "error": j.get("error") or f"HTTP {e.code}"}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": f"请求失败：{e}"}
    if not d.get("success"):
        return {"ok": False, "code": d.get("code") or "", "error": d.get("error") or "直链获取失败"}
    dl = d.get("download") or {}
    if not dl.get("url"):
        return {"ok": False, "error": "直链接口未返回下载地址"}
    return {"ok": True, "url": dl.get("url"), "file_name": dl.get("fileName") or ""}


def auth_login(username: str, password: str) -> dict:
    """模序账号登录，返回 {ok, token, user, error}。"""
    payload = {"username": username, "password": password, "clientId": "MODXZ-local"}
    req = urllib.request.Request(f"{API}/auth/login", data=json.dumps(payload).encode("utf-8"),
                                 headers={"Content-Type": "application/json", "X-Modulus-Client": "web",
                                          "User-Agent": "Mozilla/5.0", "Origin": BASE,
                                          "Referer": BASE + "/mods/"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            d = json.loads(r.read().decode("utf-8", "ignore"))
    except urllib.error.HTTPError as e:
        try: j = json.loads(e.read().decode("utf-8", "ignore"))
        except Exception: j = {}
        return {"ok": False, "error": j.get("error") or f"登录失败（HTTP {e.code}）"}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": f"请求失败：{e}"}
    if not d.get("success") or not d.get("token"):
        return {"ok": False, "error": d.get("error") or "登录失败"}
    return {"ok": True, "token": str(d.get("token")), "user": d.get("user") or {}}


def auth_me(token: str) -> dict:
    req = urllib.request.Request(f"{API}/auth/me", headers={
        "X-Modulus-Client": "web", "User-Agent": "Mozilla/5.0",
        "Authorization": "Bearer " + (token or "")})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            d = json.loads(r.read().decode("utf-8", "ignore"))
        if d.get("success"):
            return {"ok": True, "user": d.get("user") or {}}
        return {"ok": False, "error": d.get("error") or "登录已失效"}
    except urllib.error.HTTPError as e:
        return {"ok": False, "status": e.code, "error": "登录已失效"}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": str(e)}


def auth_logout(token: str) -> None:
    try:
        req = urllib.request.Request(f"{API}/auth/logout", data=b"{}", method="POST", headers={
            "Content-Type": "application/json", "X-Modulus-Client": "web",
            "User-Agent": "Mozilla/5.0", "Authorization": "Bearer " + (token or "")})
        urllib.request.urlopen(req, timeout=10).close()
    except Exception:  # noqa: BLE001
        pass
