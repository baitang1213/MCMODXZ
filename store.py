# -*- coding: utf-8 -*-
"""SQLite 存储层：mod 列表、文件下载链接、任务元数据。

设计要点：
- 线程局部连接（WAL 模式），配合 ThreadingHTTPServer 的多线程访问。
- links_fetched 标记位保证「抓取下载链接」任务可断点续抓。
"""
from __future__ import annotations

import base64
import calendar
import json
import sqlite3
import threading
import time
import urllib.parse
from pathlib import Path

from nexus_fmt_seed import NEXUS_FMT_SEED


import re as _re

_FMT_3D_RE = _re.compile(r"3d\s*migoto|d3d11|ntmi|xxmi", _re.I)
_FMT_PAK_RE = _re.compile(r"(?<![a-z])pak(mod)?s?(?![a-z])|~mods|\.pak\b", _re.I)

# SQLite 绑定整数只能是 64 位有符号；超界的 page/limit/ids 直接绑定会抛 OverflowError → 500
_SQLITE_MAX_INT = 9223372036854775807
_PAGE_MAX = 1_000_000


def _safe_int(value) -> int | None:
    """转成 SQLite 可绑定的 64 位整数；非法或超界返回 None。"""
    try:
        n = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return n if -_SQLITE_MAX_INT <= n <= _SQLITE_MAX_INT else None


def _safe_ids(values) -> list[int]:
    out = []
    for v in (values or []):
        n = _safe_int(v)
        if n is not None:
            out.append(n)
    return out


def _ue4ss_positive(t: str) -> bool:
    low = t.lower()
    i = 0
    while True:
        i = low.find("ue4ss", i)
        if i < 0:
            return False
        w = low[max(0, i - 120): i + 29]
        if not any(x in w for x in ("without", "无需", "不需要", "不用", "coexist", "兼容")):
            return True
        i += 5


def guess_fmt_tag(name: str = "", desc: str = "", file_names=None) -> str:
    """按名称/简介/文件名猜异环 mod 的格式：pak（UE 重打包）或 3Dmigoto。猜不出返回空串。"""
    t = " ".join(x or "" for x in [name, desc] + list(file_names or []))
    if _ue4ss_positive(t):
        return "UE4SS"
    if _FMT_3D_RE.search(t):
        return "3Dmigoto"
    if _FMT_PAK_RE.search(t):
        return "pak"
    return ""


_NX_CHAR_SKIP = {"未分类", "NPCs & Entities", "NPCs and Entities", "Character UI", "Icons", "Safety"}
_NX_CHAR_EXTRA = {"nte": ["Aurelia", "Xun"]}


def _nx_char_norm(s: str) -> str:
    return _re.sub(r"[^a-z0-9\u4e00-\u9fff]", "", (s or "").lower())


def _nx_char_token(tok: str, text_low: str) -> bool:
    return _re.search(r"(?<![a-z])" + _re.escape(tok) + r"(?![a-z])", text_low) is not None


def classify_nexus_char(game: str, name: str, summary: str, candidates: list[str]) -> str:
    """按标题/简介里的角色名归类；优先最长全名，再退到唯一短名。找不到返回 ''。"""
    text = (name or "") + " " + (summary or "")
    tn = _nx_char_norm(text); tl = text.lower()
    for n in sorted(candidates, key=lambda x: -len(_nx_char_norm(x))):
        nl = _nx_char_norm(n)
        if len(nl) >= 6 and nl in tn:
            return n
        if len(nl) < 6 and _nx_char_token(n.lower(), tl):
            return n
    # 唯一 token 别名
    cnt = {}
    for n in candidates:
        for t in _re.findall(r"[A-Za-z]+", n):
            if len(t) >= 4:
                cnt[t.lower()] = cnt.get(t.lower(), 0) + 1
    for n in candidates:
        for t in _re.findall(r"[A-Za-z]+", n):
            if len(t) >= 4 and cnt.get(t.lower()) == 1 and _nx_char_token(t.lower(), tl):
                return n
    if game == "wuwa" and "rover" in tl:
        return "Rover Male" if ("male" in tl and "female" not in tl) else "Rover Female"
    if game == "zzz":
        for a, b in [("quingyi", "Qingyi"), ("rina", "Alexandrina Sebastiane"), ("pheonix", "Phoenix Reffaella"),
                     ("nekomata", "Nekomiya Mana"), ("kafka", "Kafka"), ("robin", "Robin"), ("anby", "Anby Demara")]:
            if a in tl and b in candidates and not ("soldier" in tl and a == "anby"):
                return b
    if game == "nte":
        for a, b in [("daffodil", "Daffodill"), ("aurelia", "Aurelia"), ("xun", "Xun"), ("nitsa", "Nitsa")]:
            if a in tl and b in candidates:
                return b
        if ("zero" in tl or "femaleplayer" in tl or "male mc" in tl or "male esper" in tl) and (
                "Zero (F)" in candidates and "Zero (M)" in candidates):
            return "Zero (M)" if ("male" in tl and "female" not in tl) else "Zero (F)"
    return ""


def _dpapi(data: bytes, protect: bool) -> bytes:
    """调用 Windows DPAPI：加密/解密只对「当前用户+当前机器」有效。

    拷走数据库文件到别的机器或别的账户解不开，避免明文 API Key 泄漏。
    """
    import ctypes
    from ctypes import wintypes

    class DATA_BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD),
                    ("pbData", ctypes.POINTER(ctypes.c_char))]

    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    buf = ctypes.create_string_buffer(data, len(data))
    blob_in = DATA_BLOB(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    blob_out = DATA_BLOB()
    fn = crypt32.CryptProtectData if protect else crypt32.CryptUnprotectData
    # 两个函数的参数个数一致：(pDataIn, ppszDescr, pEntropy, pvReserved, pPrompt, flags, pDataOut)
    if not fn(ctypes.byref(blob_in), None, None, None, None, 0, ctypes.byref(blob_out)):
        raise OSError("DPAPI 调用失败")
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        kernel32.LocalFree(blob_out.pbData)


_SECRET_PREFIX = "dpapi:"


class SecretStorageError(RuntimeError):
    """DPAPI 加密/解密不可用：拒绝保存或返回明文敏感值。"""

SCHEMA = """
CREATE TABLE IF NOT EXISTS mods (
    id            INTEGER PRIMARY KEY,
    name          TEXT NOT NULL,
    author        TEXT,
    author_url    TEXT,
    root_cat      TEXT,
    sub_cat       TEXT,
    url           TEXT,
    added_ts      INTEGER,
    modified_ts   INTEGER,
    updated_ts    INTEGER,
    likes         INTEGER DEFAULT 0,
    views         INTEGER DEFAULT 0,
    version       TEXT,
    rated         INTEGER DEFAULT 0,      -- GameBanana 内容分级标记（Skimpy/NSFW 等）
    ratings       TEXT,                   -- 分级标签 JSON（详情抓取后填充）
    thumb         TEXT,
    downloads     INTEGER,                -- mod 总下载量（详情抓取后填充）
    files_json    TEXT,                   -- 文件与下载链接 JSON
    file_count    INTEGER DEFAULT 0,
    links_fetched INTEGER DEFAULT 0,      -- 1 = 已抓取下载链接
    published_at  TEXT,                   -- 该 Mod 最早链接发布时间（ISO8601 UTC，空=未知）
    fetched_at    INTEGER,
    last_error    TEXT
);
CREATE INDEX IF NOT EXISTS idx_mods_updated  ON mods(updated_ts DESC);
CREATE INDEX IF NOT EXISTS idx_mods_likes    ON mods(likes DESC);
CREATE INDEX IF NOT EXISTS idx_mods_fetched  ON mods(links_fetched);
CREATE INDEX IF NOT EXISTS idx_mods_subcat   ON mods(sub_cat);
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);

CREATE TABLE IF NOT EXISTS downloads (
  id TEXT PRIMARY KEY, url TEXT DEFAULT '', name TEXT DEFAULT '',
  size INTEGER DEFAULT 0, done INTEGER DEFAULT 0, state TEXT DEFAULT '',
  phase TEXT DEFAULT '', path TEXT DEFAULT '', mod_id INTEGER,
  started_at INTEGER, finished_at INTEGER
);

CREATE TABLE IF NOT EXISTS nexus_mods (
    game          TEXT NOT NULL DEFAULT 'wuwa',
    id            INTEGER NOT NULL,         -- Nexus modId（该游戏内唯一）
    name          TEXT NOT NULL,
    author        TEXT,
    uploader      TEXT,
    version       TEXT,
    summary       TEXT,
    picture       TEXT,
    thumb         TEXT,
    downloads     INTEGER DEFAULT 0,
    endorsements  INTEGER DEFAULT 0,
    adult         INTEGER DEFAULT 0,        -- adultContent 标记
    status        TEXT,
    file_size     INTEGER DEFAULT 0,
    created_ts    INTEGER,
    updated_ts    INTEGER,
    category      TEXT,
    url           TEXT,
    files_json    TEXT,                     -- 文件列表 JSON（含手动下载页链接所需字段）
    file_count    INTEGER DEFAULT 0,
    files_fetched INTEGER DEFAULT 0,        -- 1 = 已抓取文件信息
    fetched_at    INTEGER,
    last_error    TEXT,
    char_tag      TEXT DEFAULT '',
    fmt_tag       TEXT DEFAULT '',
    PRIMARY KEY (game, id)
);
CREATE INDEX IF NOT EXISTS idx_nx_updated   ON nexus_mods(updated_ts DESC);
CREATE INDEX IF NOT EXISTS idx_nx_downloads ON nexus_mods(downloads DESC);
CREATE INDEX IF NOT EXISTS idx_nx_fetched   ON nexus_mods(files_fetched);

CREATE TABLE IF NOT EXISTS modulus_mods (
    game            TEXT NOT NULL DEFAULT 'wuwa',
    id              INTEGER NOT NULL,
    name            TEXT NOT NULL,
    character_name  TEXT DEFAULT '',
    version         TEXT DEFAULT '',
    description     TEXT DEFAULT '',
    author          TEXT DEFAULT '',
    updated_at      TEXT DEFAULT '',
    created_at      TEXT DEFAULT '',
    updated_ts      INTEGER DEFAULT 0,
    created_ts      INTEGER DEFAULT 0,
    downloads       INTEGER DEFAULT 0,
    is_nsfw         INTEGER DEFAULT 0,
    game_version    TEXT DEFAULT '',
    mod_mode        TEXT DEFAULT '',
    source_url      TEXT DEFAULT '',
    image_url       TEXT DEFAULT '',
    image_orig_url  TEXT DEFAULT '',
    image_preview_url TEXT DEFAULT '',
    image_version   TEXT DEFAULT '',
    web_url         TEXT DEFAULT '',
    has_direct      INTEGER DEFAULT 0,
    cdn_file_name   TEXT DEFAULT '',
    cdn_file_size   INTEGER DEFAULT 0,
    cdn_sha256      TEXT DEFAULT '',
    quark_url       TEXT DEFAULT '',
    pikpak_url      TEXT DEFAULT '',
    download_url    TEXT DEFAULT '',
    tags_json       TEXT DEFAULT '[]',
    PRIMARY KEY (game, id)
);
CREATE INDEX IF NOT EXISTS idx_md_updated   ON modulus_mods(updated_ts DESC);
CREATE INDEX IF NOT EXISTS idx_md_downloads ON modulus_mods(downloads DESC);
CREATE TABLE IF NOT EXISTS translations (
    k         TEXT PRIMARY KEY,      -- sha1(源文本)
    v         TEXT NOT NULL,         -- 译文
    provider  TEXT,                  -- 翻译通道
    ts        INTEGER
);

CREATE TABLE IF NOT EXISTS char_cn_cache (
    game      TEXT NOT NULL,
    name      TEXT NOT NULL,
    cn_name   TEXT NOT NULL DEFAULT '',
    source    TEXT NOT NULL DEFAULT '',
    status    TEXT NOT NULL DEFAULT '',
    tries     INTEGER NOT NULL DEFAULT 0,
    updated_at INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (game, name)
);

-- 链接级发布时间（每个已抓取下载链接一行）
CREATE TABLE IF NOT EXISTS link_published (
    source       TEXT NOT NULL,                 -- gb / nexus
    game         TEXT NOT NULL DEFAULT '',      -- 所属游戏；Nexus 的 mod_id 各游戏各自编号，必须带 game
    mod_id       INTEGER NOT NULL,
    file_id      INTEGER NOT NULL DEFAULT 0,    -- 文件 id；缺失时用负序号占位
    file_name    TEXT NOT NULL DEFAULT '',      -- 文件名（导出可读性）
    url          TEXT NOT NULL DEFAULT '',      -- 下载链接（原样）
    published_ts INTEGER,                       -- Unix 秒；NULL = 无法获取
    published_at TEXT,                          -- ISO8601 UTC；'' = 无法获取
    state        TEXT NOT NULL DEFAULT 'unknown',  -- ok / estimated / unknown
    basis        TEXT NOT NULL DEFAULT 'none',     -- file / mod / none
    updated_at   INTEGER,
    PRIMARY KEY (source, game, mod_id, file_id)
);
"""

MIGRATIONS = """
CREATE INDEX IF NOT EXISTS idx_mods_published ON mods(published_at DESC);
CREATE INDEX IF NOT EXISTS idx_lp_at          ON link_published(published_at DESC);
CREATE INDEX IF NOT EXISTS idx_lp_state       ON link_published(state);
CREATE INDEX IF NOT EXISTS idx_lp_mod         ON link_published(source, mod_id);
"""

STATE_LABELS = {"ok": "正常", "estimated": "估计", "unknown": "未知"}


def iso_utc(ts) -> str:
    """Unix 秒 → ISO8601 UTC（YYYY-MM-DDTHH:MM:SSZ）。

    同格式字符串的字典序 == 时间先后，可直接比较/排序；非法或缺失返回 ''。
    """
    try:
        n = int(float(ts))
    except (TypeError, ValueError, OverflowError):
        return ""
    if n <= 0:
        return ""
    try:
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(n))
    except (OverflowError, OSError, ValueError):
        return ""


def parse_iso_utc(s) -> int:
    """ISO8601 UTC（YYYY-MM-DDTHH:MM:SSZ）→ Unix 秒；失败返回 0。"""
    txt = (s or "").strip()
    if not txt:
        return 0
    try:
        return int(calendar.timegm(time.strptime(txt, "%Y-%m-%dT%H:%M:%SZ")))
    except (ValueError, OverflowError):
        return 0


def normalize_published(f: dict, mod_fallback_ts=None) -> dict:
    """为单个链接（文件记录）补齐规范化的发布时间字段。

    - published_ts / published_at / published_state / published_basis
    - 优先级：文件自身时间（added_ts / date_ts） > 已规范化的 published_at > Mod 发布时间 > 未知
    - 幂等：对已规范化的记录再跑一次，结果不变
    - 不修改入参，返回浅拷贝
    """
    out = dict(f or {})
    ts, basis = 0, "file"
    # 1) 源字段（新抓取的文件记录一定有）：added_ts / date_ts = 文件自身发布时间
    for key in ("added_ts", "date_ts"):
        try:
            ts = int(float(out.get(key) or 0))
        except (TypeError, ValueError, OverflowError):
            ts = 0
        if ts > 0:
            basis = "file"
            break
    # 2) 已规范化记录：沿用原 basis，避免把"估计值"洗成"真实值"
    if ts <= 0 and out.get("published_at"):
        ts = parse_iso_utc(out.get("published_at"))
        basis = out.get("published_basis") or "file"
    if ts <= 0 and out.get("published_ts"):
        try:
            ts = int(float(out.get("published_ts") or 0))
        except (TypeError, ValueError, OverflowError):
            ts = 0
        if ts > 0:
            basis = out.get("published_basis") or "file"
    if ts <= 0:
        ts = parse_iso_utc(out.get("published_at"))
        if ts > 0:
            basis = out.get("published_basis") or "file"
    if ts <= 0:
        try:
            ts = int(float(mod_fallback_ts or 0))
        except (TypeError, ValueError, OverflowError):
            ts = 0
        basis = "mod" if ts > 0 else "none"
    if ts > 0:
        out["published_ts"] = ts
        out["published_at"] = iso_utc(ts)
        out["published_state"] = "unknown" if basis == "none" else (
            "ok" if basis == "file" else "estimated")
    else:
        out["published_ts"] = None
        out["published_at"] = ""
        out["published_state"] = "unknown"
    out["published_basis"] = basis
    return out


def sort_files(files: list) -> list:
    """统一文件顺序：发布时间倒序（最新在前），同一时间按 file id 倒序。

    GB 的 /Files 与 ProfilePage 返回顺序都不保证有序（实测同一 mod 会出现
    06-08 → 06-09 这种局部逆序），前端按数组顺序渲染就会时正时倒。
    """
    def key(f):
        try:
            ts = int(f.get("published_ts") or f.get("added_ts") or f.get("date_ts") or 0)
        except (TypeError, ValueError):
            ts = 0
        try:
            fid = int(f.get("id") or 0)
        except (TypeError, ValueError):
            fid = 0
        return (ts, fid)
    return sorted(files or [], key=key, reverse=True)


def _files_from_json(raw) -> list[dict]:
    """files_json → 文件记录列表；损坏或形状不对（非数组、非对象元素）时跳过坏项，别让接口 500。"""
    try:
        data = json.loads(raw or "[]")
    except (json.JSONDecodeError, TypeError):
        return []
    if not isinstance(data, list):
        return []
    return [f for f in data if isinstance(f, dict)]


def _json_list(raw) -> list:
    """JSON 数组字段（ratings / mirrors_json 等）容错：解析失败或不是数组时返回空列表。"""
    try:
        data = json.loads(raw or "[]")
    except (json.JSONDecodeError, TypeError):
        return []
    return data if isinstance(data, list) else []


def files_sig(files) -> tuple:
    """文件集合指纹：判断实时数据与库内快照是否同一批文件。

    只取稳定字段（id/name/size/url/added_ts），忽略 desc 等会随接口变化的描述。
    """
    return tuple(sorted(
        (str(f.get("id") or ""), f.get("name") or "", int(f.get("size") or 0),
         f.get("url") or "", int(f.get("added_ts") or 0))
        for f in (files or [])
    ))


def earliest_published(files: list[dict]) -> str:
    """一组已规范化文件里最早的 published_at。

    优先取文件自身时间（basis=file），全为估计值时才退回估计值，
    避免"回退到 Mod 发布时间"的条目把整体时间拉早。
    """
    exact = [f.get("published_at") for f in files
             if f.get("published_at") and f.get("published_basis") == "file"]
    if exact:
        return min(exact)
    any_ = [f.get("published_at") for f in files if f.get("published_at")]
    return min(any_) if any_ else ""


SORTS = {
    "updated_desc": "updated_ts DESC, id DESC",
    "added_desc":   "added_ts DESC, id DESC",
    "published_desc": "(published_at IS NULL OR published_at='') ASC, published_at DESC, id DESC",
    "likes_desc":   "likes DESC, views DESC",
    "views_desc":   "views DESC, likes DESC",
    "downloads_desc": "(downloads IS NULL) ASC, downloads DESC, likes DESC",
    "name_asc":     "name COLLATE NOCASE ASC",
}
DEFAULT_SORT = "updated_desc"

MOD_COLS = ("id, name, author, author_url, root_cat, sub_cat, url, added_ts, modified_ts, "
            "updated_ts, likes, views, version, rated, ratings, thumb, downloads, file_count, "
            "links_fetched, published_at, fetched_at, last_error, fmt_tag")

NEXUS_SORTS = {
    "updated_desc":      "updated_ts DESC, id DESC",
    "created_desc":      "created_ts DESC, id DESC",
    "downloads_desc":    "downloads DESC, endorsements DESC",
    "endorsements_desc": "endorsements DESC, downloads DESC",
    "name_asc":          "name COLLATE NOCASE ASC",
}
NEXUS_DEFAULT_SORT = "updated_desc"
NEXUS_COLS = ("id, name, author, uploader, version, summary, picture, thumb, downloads, "
              "endorsements, adult, status, file_size, created_ts, updated_ts, category, url, "
              "file_count, files_fetched, fetched_at, last_error, char_tag, fmt_tag")


class Store:
    def __init__(self, path: str | Path):
        self.path = str(path)
        self._fts = False
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._local = threading.local()
        conn = self._conn()
        conn.executescript(SCHEMA)
        self._migrate(conn)
        conn.commit()

    def _migrate(self, conn: sqlite3.Connection) -> None:
        """幂等迁移：旧库补列，再建依赖这些列的索引。"""
        cols = {r[1] for r in conn.execute("PRAGMA table_info(mods)")}
        if "published_at" not in cols:
            conn.execute("ALTER TABLE mods ADD COLUMN published_at TEXT")
        if "desc_full" not in cols:
            conn.execute("ALTER TABLE mods ADD COLUMN desc_full TEXT NOT NULL DEFAULT ''")
        if "mirrors_json" not in cols:
            conn.execute("ALTER TABLE mods ADD COLUMN mirrors_json TEXT NOT NULL DEFAULT '[]'")
        if "game" not in cols:
            conn.execute("ALTER TABLE mods ADD COLUMN game TEXT NOT NULL DEFAULT 'wuwa'")
        if "fmt_tag" not in cols:
            conn.execute("ALTER TABLE mods ADD COLUMN fmt_tag TEXT NOT NULL DEFAULT ''")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_mods_game ON mods(game)")
        nx_cols = {r[1] for r in conn.execute("PRAGMA table_info(nexus_mods)")}
        if nx_cols and "char_tag" not in nx_cols:
            conn.execute("ALTER TABLE nexus_mods ADD COLUMN char_tag TEXT NOT NULL DEFAULT ''")
        if nx_cols and "fmt_tag" not in nx_cols:
            conn.execute("ALTER TABLE nexus_mods ADD COLUMN fmt_tag TEXT NOT NULL DEFAULT ''")
        if nx_cols and "game" not in nx_cols:
            old_cols = [r[1] for r in conn.execute("PRAGMA table_info(nexus_mods)")]
            conn.execute("ALTER TABLE nexus_mods RENAME TO nexus_mods_old")
            conn.executescript("""CREATE TABLE nexus_mods (
    game          TEXT NOT NULL DEFAULT 'wuwa',
    id            INTEGER NOT NULL,
    name          TEXT NOT NULL,
    author        TEXT,
    uploader      TEXT,
    version       TEXT,
    summary       TEXT,
    picture       TEXT,
    thumb         TEXT,
    downloads     INTEGER DEFAULT 0,
    endorsements  INTEGER DEFAULT 0,
    adult         INTEGER DEFAULT 0,
    status        TEXT,
    file_size     INTEGER DEFAULT 0,
    created_ts    INTEGER,
    updated_ts    INTEGER,
    category      TEXT,
    url           TEXT,
    files_json    TEXT,
    file_count    INTEGER DEFAULT 0,
    files_fetched INTEGER DEFAULT 0,
    fetched_at    INTEGER,
    last_error    TEXT,
    char_tag      TEXT DEFAULT '',
    fmt_tag       TEXT DEFAULT '',
    PRIMARY KEY (game, id)
);
CREATE INDEX IF NOT EXISTS idx_nx_game      ON nexus_mods(game);
CREATE INDEX IF NOT EXISTS idx_nx_updated   ON nexus_mods(updated_ts DESC);
CREATE INDEX IF NOT EXISTS idx_nx_downloads ON nexus_mods(downloads DESC);
CREATE INDEX IF NOT EXISTS idx_nx_fetched   ON nexus_mods(files_fetched);""")
            cc = ",".join(old_cols)
            conn.execute(f"INSERT INTO nexus_mods (game,{cc}) SELECT 'wuwa',{cc} FROM nexus_mods_old")
            conn.execute("DROP TABLE nexus_mods_old")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_nx_game ON nexus_mods(game)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_nx_updated ON nexus_mods(updated_ts DESC)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_nx_downloads ON nexus_mods(downloads DESC)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_nx_fetched ON nexus_mods(files_fetched)")
        lp_cols = {r[1] for r in conn.execute("PRAGMA table_info(link_published)")}
        if lp_cols and "file_name" not in lp_cols:
            conn.execute("ALTER TABLE link_published ADD COLUMN file_name TEXT NOT NULL DEFAULT ''")
        if lp_cols and "game" not in lp_cols:
            # 旧表主键 (source, mod_id, file_id) 不含 game：Nexus 的 mod_id 是按游戏各自编号的，
            # 不同游戏同 id 的链接会互相覆盖（同主键），导出时还会被 JOIN 成多行。
            conn.execute("ALTER TABLE link_published RENAME TO link_published_old")
            conn.executescript("""CREATE TABLE link_published (
    source       TEXT NOT NULL,
    game         TEXT NOT NULL DEFAULT '',
    mod_id       INTEGER NOT NULL,
    file_id      INTEGER NOT NULL DEFAULT 0,
    file_name    TEXT NOT NULL DEFAULT '',
    url          TEXT NOT NULL DEFAULT '',
    published_ts INTEGER,
    published_at TEXT,
    state        TEXT NOT NULL DEFAULT 'unknown',
    basis        TEXT NOT NULL DEFAULT 'none',
    updated_at   INTEGER,
    PRIMARY KEY (source, game, mod_id, file_id)
);""")
            conn.execute(
                "INSERT INTO link_published "
                "(source, game, mod_id, file_id, file_name, url, published_ts, published_at, "
                " state, basis, updated_at) "
                "SELECT source, CASE WHEN source='gb' "
                "  THEN COALESCE((SELECT game FROM mods WHERE id=mod_id), '') ELSE '' END, "
                " mod_id, file_id, file_name, url, published_ts, published_at, state, basis, updated_at "
                "FROM link_published_old")
            conn.execute("DROP TABLE link_published_old")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_lp_at ON link_published(published_at DESC)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_lp_state ON link_published(state)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_lp_mod ON link_published(source, mod_id)")
        dl_cols = {r[1] for r in conn.execute("PRAGMA table_info(downloads)")}
        if dl_cols and "tmp_dir" not in dl_cols:
            # 断点续传需要知道分片落在哪个临时目录，重启后据此接着下
            conn.execute("ALTER TABLE downloads ADD COLUMN tmp_dir TEXT NOT NULL DEFAULT ''")
        md_cols = {r[1] for r in conn.execute("PRAGMA table_info(modulus_mods)")}
        for col in ("image_orig_url", "image_preview_url", "image_version", "pikpak_url"):
            if md_cols and col not in md_cols:
                conn.execute(f"ALTER TABLE modulus_mods ADD COLUMN {col} TEXT DEFAULT ''")
        # 旧库回填：把历史 image_url 拆成原图/预览/版本，避免新链路丢掉外部原图
        try:
            from modulus_client import split_modulus_image as _split_md_img
        except Exception:  # noqa: BLE001
            _split_md_img = None
        if _split_md_img:
            old_rows = conn.execute(
                "SELECT game,id,image_url,updated_ts FROM modulus_mods "
                "WHERE image_url IS NOT NULL AND image_url!='' "
                "AND COALESCE(image_orig_url,'')='' AND COALESCE(image_preview_url,'')=''"
            ).fetchall()
            for g, mid, img, uts in old_rows:
                parts = _split_md_img(img, int(mid), int(uts or 0))
                conn.execute(
                    "UPDATE modulus_mods SET image_orig_url=?, image_preview_url=?, image_version=? "
                    "WHERE game=? AND id=?",
                    (parts["orig"], parts["preview"], parts["version"], g, int(mid)))
        conn.executescript(MIGRATIONS)
        if "fmt_tag" in {r[1] for r in conn.execute("PRAGMA table_info(nexus_mods)")}:
            self._apply_nexus_fmt_seed(conn)
        self._init_fts(conn)

    def _init_fts(self, conn: sqlite3.Connection) -> None:
        """建立 FTS5 全文索引（trigram 分词，支持中英文子串）。失败则永久退回 LIKE。"""
        try:
            conn.execute(
                "CREATE VIRTUAL TABLE IF NOT EXISTS mods_fts USING fts5("
                "name, author, sub_cat, content='mods', content_rowid='id', "
                "tokenize='trigram')")
            conn.executescript(
                """CREATE TRIGGER IF NOT EXISTS mods_fts_ai AFTER INSERT ON mods BEGIN
                     INSERT INTO mods_fts(rowid,name,author,sub_cat)
                     VALUES (new.id,new.name,new.author,new.sub_cat);
                   END;
                   CREATE TRIGGER IF NOT EXISTS mods_fts_ad AFTER DELETE ON mods BEGIN
                     INSERT INTO mods_fts(mods_fts,rowid,name,author,sub_cat)
                     VALUES ('delete',old.id,old.name,old.author,old.sub_cat);
                   END;
                   CREATE TRIGGER IF NOT EXISTS mods_fts_au AFTER UPDATE ON mods BEGIN
                     INSERT INTO mods_fts(mods_fts,rowid,name,author,sub_cat)
                     VALUES ('delete',old.id,old.name,old.author,old.sub_cat);
                     INSERT INTO mods_fts(rowid,name,author,sub_cat)
                     VALUES (new.id,new.name,new.author,new.sub_cat);
                   END;""")
            # 首次或库里有数据但索引为空时重建一次
            cnt_fts = conn.execute("SELECT count(*) FROM mods_fts").fetchone()[0]
            flag = conn.execute("SELECT v FROM meta WHERE k='fts_built'").fetchone()
            if not flag or cnt_fts == 0:
                conn.execute("INSERT INTO mods_fts(mods_fts) VALUES('rebuild')")
                conn.execute("INSERT INTO meta(k,v) VALUES('fts_built','1') "
                             "ON CONFLICT(k) DO UPDATE SET v=excluded.v")
            self._fts = True
        except sqlite3.Error:
            self._fts = False

    def _conn(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(self.path, timeout=30)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            self._local.conn = conn
        return conn

    # ------------------------------------------------------------------ 写入
    def upsert_mods(self, recs: list[dict], game: str = "wuwa") -> None:
        if not recs:
            return
        rows = [(r["id"], r["name"], r["author"], r["author_url"], r["root_cat"], r["sub_cat"],
                 r["url"], r["added_ts"], r["modified_ts"], r["updated_ts"], r["likes"], r["views"],
                 r["version"], r["rated"], r["thumb"], game) for r in recs]
        conn = self._conn()
        conn.executemany(
            """INSERT INTO mods
               (id, name, author, author_url, root_cat, sub_cat, url, added_ts, modified_ts,
                updated_ts, likes, views, version, rated, thumb, game)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(id) DO UPDATE SET
                 name=excluded.name, author=excluded.author, author_url=excluded.author_url,
                 root_cat=excluded.root_cat, sub_cat=excluded.sub_cat, url=excluded.url,
                 added_ts=excluded.added_ts, modified_ts=excluded.modified_ts,
                 updated_ts=excluded.updated_ts, likes=excluded.likes, views=excluded.views,
                 version=excluded.version, rated=excluded.rated, thumb=excluded.thumb,
                 game=excluded.game""",
            rows)
        conn.commit()

    def _write_links(self, conn: sqlite3.Connection, source: str, mod_id: int,
                     files: list[dict], game: str = "") -> str:
        """把链接级发布时间落表；返回该 Mod 最早发布时间（ISO8601 UTC）。

        file_id 缺失时用负序号占位，保证 (source, game, mod_id, file_id) 唯一。
        """
        now = int(time.time())
        rows = []
        for i, f in enumerate(files):
            try:
                fid = int(f.get("id"))
            except (TypeError, ValueError):
                fid = 0
            if fid <= 0:
                fid = -(i + 1)
            rows.append((source, str(game or ""), int(mod_id), fid, f.get("name") or "",
                         f.get("url") or "", f.get("published_ts"), f.get("published_at") or "",
                         f.get("published_state") or "unknown",
                         f.get("published_basis") or "none", now))
        if rows:
            conn.executemany(
                """INSERT INTO link_published
                   (source, game, mod_id, file_id, file_name, url, published_ts, published_at,
                    state, basis, updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(source, game, mod_id, file_id) DO UPDATE SET
                     file_name=excluded.file_name, url=excluded.url,
                     published_ts=COALESCE(excluded.published_ts, link_published.published_ts),
                     published_at=CASE WHEN excluded.published_at != ''
                                       THEN excluded.published_at
                                       ELSE link_published.published_at END,
                     state=CASE WHEN excluded.state='unknown' AND link_published.state!='unknown'
                                THEN link_published.state ELSE excluded.state END,
                     basis=CASE WHEN excluded.state='unknown' AND link_published.state!='unknown'
                                THEN link_published.basis ELSE excluded.basis END,
                     updated_at=excluded.updated_at""", rows)
            # 作者删文件/换文件后，旧链接不能留在表里（否则导出会多出记录）
            keep = {r[3] for r in rows}
            stale = [e[0] for e in conn.execute(
                "SELECT file_id FROM link_published WHERE source=? AND game=? AND mod_id=?",
                (source, str(game or ""), int(mod_id))).fetchall() if e[0] not in keep]
            if stale:
                conn.executemany(
                    "DELETE FROM link_published WHERE source=? AND game=? AND mod_id=? AND file_id=?",
                    [(source, str(game or ""), int(mod_id), fid) for fid in stale])
        return earliest_published(files)

    def set_detail(self, detail: dict) -> None:
        conn = self._conn()
        mid = int(detail["id"])
        row = conn.execute("SELECT added_ts, files_json, game FROM mods WHERE id=?", (mid,)).fetchone()
        fallback = detail.get("added_ts") or (row["added_ts"] if row else None)
        # 详情自愈路径可能传入"没有时间"的文件记录；已抓到的时间不能被抹掉
        prev = {}
        try:
            for of in _files_from_json(row["files_json"] if row else ""):
                if of.get("published_at"):
                    prev[of.get("id")] = of
        except json.JSONDecodeError:
            prev = {}
        files = []
        for f in (detail.get("files") or []):
            nf = normalize_published(f, fallback)
            old = prev.get(nf.get("id"))
            if old:
                # 库里是文件级真实时间、新数据只有 Mod 级回退 → 保留旧值，禁止降级
                if (nf["published_state"] == "unknown"
                        or (nf["published_basis"] == "mod"
                            and old.get("published_basis") == "file")):
                    nf.update({k: old.get(k) for k in
                               ("published_ts", "published_at", "published_state", "published_basis")})
                # 轻量 /Files 不带文件说明：库里已有的说明不能被实时数据洗掉
                if not (nf.get("desc") or "").strip() and (old.get("desc") or "").strip():
                    nf["desc"] = old["desc"]
            files.append(nf)
        files = sort_files(files)
        # 接口偶发返回空列表时不要把已有快照洗成 0 个文件
        if not files and row is not None and (row["files_json"] or "[]") not in ("[]", ""):
            return
        pub = self._write_links(conn, "gb", mid, files, (row["game"] if row else "") or "")
        desc_full = (detail.get("description") or "").strip()
        mirrors_json = json.dumps(detail.get("mirrors") or [], ensure_ascii=False)
        fmt_tag = guess_fmt_tag(detail.get("name") or "", desc_full,
                                [f.get("name") or "" for f in files])
        conn.execute(
            """INSERT INTO mods (id, name, downloads, ratings, files_json, file_count,
                                 links_fetched, published_at, fetched_at, last_error,
                                 desc_full, mirrors_json, fmt_tag)
               VALUES (?,?,?,?,?,?,1,?,?,NULL,?,?,?)
               ON CONFLICT(id) DO UPDATE SET
                 downloads=CASE WHEN excluded.downloads>0 THEN excluded.downloads
                                ELSE mods.downloads END,
                 ratings=CASE WHEN excluded.ratings!='[]' THEN excluded.ratings
                              ELSE mods.ratings END,
                 files_json=excluded.files_json, file_count=excluded.file_count,
                 links_fetched=1, published_at=excluded.published_at,
                 fetched_at=excluded.fetched_at, last_error=NULL,
                 desc_full=CASE WHEN excluded.desc_full!='' THEN excluded.desc_full
                                ELSE mods.desc_full END,
                 mirrors_json=CASE WHEN excluded.mirrors_json!='[]' THEN excluded.mirrors_json
                                   ELSE mods.mirrors_json END,
                 fmt_tag=CASE WHEN excluded.fmt_tag!='' THEN excluded.fmt_tag
                              ELSE mods.fmt_tag END""",
            (mid, detail.get("name") or "",
             detail.get("downloads") or 0,
             json.dumps(detail.get("ratings") or [], ensure_ascii=False),
             json.dumps(files, ensure_ascii=False),
             len(files), pub, int(time.time()), desc_full, mirrors_json, fmt_tag))
        conn.commit()

    def filter_not_fetched(self, ids: list[int]) -> list[int]:
        """从给定 id 中剔除已抓取过下载链接的（不在库中的保留，将按插入处理）。"""
        ids = _safe_ids(ids)
        if not ids:
            return []
        conn = self._conn()
        q = ",".join("?" * len(ids))
        done = {r[0] for r in conn.execute(
            f"SELECT id FROM mods WHERE id IN ({q}) AND links_fetched=1", ids)}
        return [i for i in ids if i not in done]

    def set_error(self, mod_id: int, msg: str) -> None:
        conn = self._conn()
        conn.execute("UPDATE mods SET last_error=? WHERE id=?", (msg[:400], int(mod_id)))
        conn.commit()

    # ------------------------------------------------------------------ 查询
    def _where(self, f: dict):
        clauses, args = [], []
        game = (f.get("game") or "wuwa").strip() or "wuwa"
        clauses.append("game = ?")
        args.append(game)
        if "ids" in f:  # 显式指定 id 集合；空集合按空集处理，避免误导出全量
            ids = _safe_ids(f.get("ids") or [])[:5000]
            if ids:
                clauses.append(f"id IN ({','.join('?' * len(ids))})")
                args += ids
            else:
                clauses.append("0")
        q = (f.get("q") or "").strip().replace("\x00", "")   # FTS5 MATCH 遇到 NUL 报 unterminated string
        if q:
            # 优先用 FTS5（trigram 分词，支持中英文子串，≥3 字符）；否则退回 LIKE
            if getattr(self, "_fts", False) and len(q) >= 3:
                phrase = '"' + q.replace('"', '""') + '"'
                clauses.append("id IN (SELECT rowid FROM mods_fts WHERE mods_fts MATCH ?)")
                args.append(phrase)
            else:
                like = f"%{q.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')}%"
                clauses.append("(name LIKE ? ESCAPE '\\' OR author LIKE ? ESCAPE '\\' "
                               "OR sub_cat LIKE ? ESCAPE '\\')")
                args += [like, like, like]
        char = (f.get("char") or "").strip()
        if char and char != "all":
            if char == "未分类":
                clauses.append("(sub_cat IS NULL OR TRIM(sub_cat) = '' OR sub_cat = '未分类')")
            else:
                clauses.append("sub_cat = ?")
                args.append(char)
        rated = str(f.get("rated", "all"))
        if rated == "1":
            clauses.append("rated = 1")
        elif rated == "0":
            clauses.append("rated = 0")
        fetched = str(f.get("fetched", "all"))
        if fetched == "1":
            clauses.append("links_fetched = 1")
        elif fetched == "0":
            clauses.append("links_fetched = 0")
        fmt = str(f.get("fmt") or "").strip()
        if fmt == "none":
            clauses.append("fmt_tag = ''")
        elif fmt:
            clauses.append("fmt_tag = ?")
            args.append(fmt)
        return (" WHERE " + " AND ".join(clauses)) if clauses else "", args

    def query_mods(self, f: dict, page: int = 1, perpage: int = 50):
        where, args = self._where(f)
        order = SORTS.get(str(f.get("sort") or DEFAULT_SORT), SORTS[DEFAULT_SORT])
        perpage = max(1, min(200, int(perpage)))
        page = max(1, min(_PAGE_MAX, int(page)))
        conn = self._conn()
        total = conn.execute(f"SELECT COUNT(*) FROM mods{where}", args).fetchone()[0]
        rows = conn.execute(
            f"SELECT {MOD_COLS} FROM mods{where} ORDER BY {order} LIMIT ? OFFSET ?",
            args + [perpage, (page - 1) * perpage]).fetchall()
        return total, [dict(r) for r in rows]

    def fetch_target_ids(self, f: dict, limit: int | None = None) -> list[int]:
        """按筛选条件列出「需要抓取下载链接」的 mod id（默认跳过已抓取的）。"""
        where, args = self._where(f)
        order = SORTS.get(str(f.get("sort") or DEFAULT_SORT), SORTS[DEFAULT_SORT])
        sql = f"SELECT id FROM mods{where} ORDER BY {order}"
        limit = _safe_int(limit)
        if limit and limit > 0:
            sql += " LIMIT ?"
            args = args + [limit]
        conn = self._conn()
        return [r[0] for r in conn.execute(sql, args).fetchall()]

    def dl_upsert(self, rec: dict) -> None:
        """下载任务持久化：start/终态/退出快照时调用（低频全量 REPLACE）。"""
        conn = self._conn()
        conn.execute(
            """INSERT INTO downloads (id, url, name, size, done, state, phase, path,
                                      mod_id, started_at, finished_at, tmp_dir)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(id) DO UPDATE SET
                 url=excluded.url, name=excluded.name, size=excluded.size, path=excluded.path,
                 done=excluded.done, state=excluded.state, phase=excluded.phase,
                 tmp_dir=excluded.tmp_dir,
                 finished_at=COALESCE(excluded.finished_at, downloads.finished_at)""",
            (str(rec.get("id")), rec.get("url") or "", rec.get("name") or "",
             int(rec.get("size") or 0), int(rec.get("done") or 0),
             str(rec.get("state") or ""), str(rec.get("phase") or ""),
             rec.get("path") or "",
             int(rec["mod_id"]) if rec.get("mod_id") else None,
             int(rec.get("started_at") or 0),
             int(rec.get("finished_at")) if rec.get("finished_at") else None,
             str(rec.get("tmp_dir") or "")))
        conn.commit()

    def dl_delete(self, ids) -> None:
        conn = self._conn()
        q = ",".join("?" * len(ids)) if ids else "SELECT 1"
        if ids:
            conn.execute(f"DELETE FROM downloads WHERE id IN ({q})", [str(i) for i in ids])
            conn.commit()

    def dl_load(self) -> list[dict]:
        conn = self._conn()
        return [dict(r) for r in conn.execute("SELECT * FROM downloads")]

    def thumb_of(self, mod_id: int) -> str:
        """取单条缩略图 URL（缩略图代理用，避免整行反序列化）。"""
        row = self._conn().execute("SELECT thumb FROM mods WHERE id=?",
                                   (int(mod_id),)).fetchone()
        return (row[0] if row and row[0] else "") or ""

    def get_mod(self, mod_id: int) -> dict | None:
        conn = self._conn()
        row = conn.execute(f"SELECT {MOD_COLS}, files_json, desc_full, mirrors_json FROM mods WHERE id=?",
                           (int(mod_id),)).fetchone()
        if not row:
            return None
        d = dict(row)
        try:
            d["files"] = sort_files(_files_from_json(d.pop("files_json")))
        except json.JSONDecodeError:
            d["files"] = []
        d["ratings"] = _json_list(d.pop("ratings"))
        d["mirrors"] = _json_list(d.pop("mirrors_json"))
        d["desc_full"] = d.get("desc_full") or ""
        return d

    def export_rows(self, f: dict) -> list[dict]:
        where, args = self._where(f)
        order = SORTS.get(str(f.get("sort") or DEFAULT_SORT), SORTS[DEFAULT_SORT])
        conn = self._conn()
        rows = conn.execute(
            f"SELECT {MOD_COLS}, files_json FROM mods{where} ORDER BY {order}", args).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            try:
                d["files"] = sort_files(_files_from_json(d.pop("files_json")))
            except json.JSONDecodeError:
                d["files"] = []
            out.append(d)
        return out

    # ------------------------------------------------------------------ 统计
    def stats(self, game: str = "wuwa") -> dict:
        conn = self._conn()
        one = lambda sql, *a: conn.execute(sql, a).fetchone()[0]  # noqa: E731
        sfx = "" if game == "wuwa" else ("__" + game)
        total_files = one("SELECT COALESCE(SUM(file_count),0) FROM mods WHERE links_fetched=1 AND game=?", game)
        return {
            "total_mods": one("SELECT COUNT(*) FROM mods WHERE game=?", game),
            "rated_mods": one("SELECT COUNT(*) FROM mods WHERE rated=1 AND game=?", game),
            "fetched_mods": one("SELECT COUNT(*) FROM mods WHERE links_fetched=1 AND game=?", game),
            "failed_mods": one("SELECT COUNT(*) FROM mods WHERE last_error IS NOT NULL AND game=?", game),
            "total_files": total_files,
            "last_sync_ts": self.meta_int("last_sync_ts" + sfx),
            "auto_sync_daily": (self.get_meta("auto_sync_daily") or "1") == "1",
            "fetch_threads": max(0, min(10, self.meta_int("fetch_threads"))),
            "update_url": self.get_meta("update_url") or "",
            "target_total": self.meta_int("total_count" + sfx) or one("SELECT COUNT(*) FROM mods WHERE game=?", game),
            "game": game,
        }

    def count_mods(self, game: str | None = None) -> int:
        conn = self._conn()
        if game:
            return int(conn.execute("SELECT COUNT(*) FROM mods WHERE game=?", (game,)).fetchone()[0])
        return int(conn.execute("SELECT COUNT(*) FROM mods").fetchone()[0])

    def categories(self, game: str = "wuwa") -> list[dict]:
        conn = self._conn()
        # NULL / 空串 / 字面“未分类”统一算一类，否则下拉里会出现两个“未分类”
        return [{"name": r[0], "count": r[1]} for r in conn.execute(
            "SELECT COALESCE(NULLIF(TRIM(sub_cat), ''), '未分类') AS cat_name, COUNT(*) c "
            "FROM mods WHERE game=? GROUP BY cat_name ORDER BY c DESC, cat_name",
            (game,))]

    # ------------------------------------------------------------------ Nexus
    def _apply_nexus_fmt_seed(self, conn) -> None:
        for mid, tag in NEXUS_FMT_SEED.items():
            conn.execute("UPDATE nexus_mods SET fmt_tag=? WHERE game='nte' AND id=? "
                         "AND (fmt_tag IS NULL OR fmt_tag='')", (tag, int(mid)))

    def nexus_upsert(self, recs: list[dict], game: str = "wuwa") -> None:
        if not recs:
            return
        rows = [(game, r["id"], r["name"], r["author"], r["uploader"], r["version"], r["summary"],
                 r["picture"], r["thumb"], r["downloads"], r["endorsements"], r["adult"],
                 r["status"], r["file_size"], r["created_ts"], r["updated_ts"], r["category"],
                 r["url"]) for r in recs]
        conn = self._conn()
        conn.executemany(
            """INSERT INTO nexus_mods
               (game, id, name, author, uploader, version, summary, picture, thumb, downloads,
                endorsements, adult, status, file_size, created_ts, updated_ts, category, url)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(game, id) DO UPDATE SET
                 name=excluded.name, author=excluded.author, uploader=excluded.uploader,
                 version=excluded.version, summary=excluded.summary, picture=excluded.picture,
                 thumb=excluded.thumb, downloads=excluded.downloads,
                 endorsements=excluded.endorsements, adult=excluded.adult, status=excluded.status,
                 file_size=excluded.file_size, created_ts=excluded.created_ts,
                 updated_ts=excluded.updated_ts, category=excluded.category, url=excluded.url""",
            rows)
        conn.commit()
        if game == "nte":
            self._apply_nexus_fmt_seed(conn); conn.commit()
        self.refresh_nexus_chars(game)

    def nexus_set_files(self, mod_id: int, files: list[dict], game: str = "wuwa") -> None:
        conn = self._conn()
        mid = int(mod_id)
        row = conn.execute("SELECT created_ts, files_json FROM nexus_mods WHERE id=? AND game=?",
                           (mid, game)).fetchone()
        fallback = row["created_ts"] if row else None
        prev = {}
        try:
            for of in _files_from_json(row["files_json"] if row else ""):
                if of.get("published_at"):
                    prev[of.get("id")] = of
        except json.JSONDecodeError:
            prev = {}
        norm = []
        for f in (files or []):
            nf = normalize_published(f, fallback)
            old = prev.get(nf.get("id"))
            if old:
                if (nf["published_state"] == "unknown"
                        or (nf["published_basis"] == "mod"
                            and old.get("published_basis") == "file")):
                    nf.update({k: old.get(k) for k in
                               ("published_ts", "published_at", "published_state", "published_basis")})
                # 轻量 /Files 不带文件说明：库里已有的说明不能被实时数据洗掉
                if not (nf.get("desc") or "").strip() and (old.get("desc") or "").strip():
                    nf["desc"] = old["desc"]
            norm.append(nf)
        norm = sort_files(norm)
        # 同上：空结果不覆盖已有快照
        if not norm and row is not None and (row["files_json"] or "[]") not in ("[]", ""):
            return
        self._write_links(conn, "nexus", mid, norm, game)
        conn.execute(
            """UPDATE nexus_mods SET files_json=?, file_count=?, files_fetched=1,
                                     fetched_at=?, last_error=NULL WHERE id=? AND game=?""",
            (json.dumps(norm, ensure_ascii=False), len(norm), int(time.time()), mid, game))
        conn.commit()

    def nexus_filter_not_fetched(self, ids: list[int], game: str = "wuwa") -> list[int]:
        ids = _safe_ids(ids)
        if not ids:
            return []
        conn = self._conn()
        q = ",".join("?" * len(ids))
        done = {r[0] for r in conn.execute(
            f"SELECT id FROM nexus_mods WHERE id IN ({q}) AND files_fetched=1 AND game=?", ids + [game])}
        return [i for i in ids if i not in done]

    def nexus_set_error(self, mod_id: int, msg: str, game: str = "wuwa") -> None:
        conn = self._conn()
        conn.execute("UPDATE nexus_mods SET last_error=? WHERE id=? AND game=?", (msg[:400], int(mod_id), game))
        conn.commit()

    def _nexus_where(self, f: dict):
        clauses, args = [], []
        game = (f.get("game") or "wuwa").strip() or "wuwa"
        clauses.append("game = ?")
        args.append(game)
        if "ids" in f:
            ids = _safe_ids(f.get("ids") or [])[:5000]
            if ids:
                clauses.append(f"id IN ({','.join('?' * len(ids))})")
                args += ids
            else:
                clauses.append("0")
        q = (f.get("q") or "").strip().replace("\x00", "")
        if q:
            like = f"%{q.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')}%"
            clauses.append("(name LIKE ? ESCAPE '\\' OR author LIKE ? ESCAPE '\\' "
                           "OR summary LIKE ? ESCAPE '\\')")
            args += [like, like, like]
        files = str(f.get("files", "all"))
        if files == "1":
            clauses.append("files_fetched = 1")
        elif files == "0":
            clauses.append("files_fetched = 0")
        adult = str(f.get("adult", "all"))
        if adult == "1":
            clauses.append("adult = 1")
        elif adult == "0":
            clauses.append("adult = 0")
        ch = str(f.get("char", "all") or "all")
        if ch == "未分类":
            clauses.append("(char_tag IS NULL OR char_tag = '')")
        elif ch and ch != "all":
            clauses.append("char_tag = ?")
            args.append(ch)
        fmt = str(f.get("fmt") or "").strip()
        if fmt == "none":
            clauses.append("(fmt_tag IS NULL OR fmt_tag = '')")
        elif fmt:
            clauses.append("fmt_tag = ?")
            args.append(fmt)
        return (" WHERE " + " AND ".join(clauses)) if clauses else "", args

    def refresh_nexus_chars(self, game: str) -> int:
        """重算该游戏所有 Nexus Mod 的 char_tag（名称/简介匹配角色名）。"""
        conn = self._conn()
        names = [r[0] for r in conn.execute("SELECT DISTINCT sub_cat FROM mods WHERE game=?", (game,)).fetchall()
                 if r[0] and r[0] not in _NX_CHAR_SKIP]
        for x in _NX_CHAR_EXTRA.get(game, []):
            if x not in names:
                names.append(x)
        rows = conn.execute("SELECT id, name, summary, char_tag FROM nexus_mods WHERE game=?", (game,)).fetchall()
        n = 0
        for r in rows:
            tag = classify_nexus_char(game, r["name"] or "", r["summary"] or "", names)
            if (r["char_tag"] or "") != tag:
                conn.execute("UPDATE nexus_mods SET char_tag=? WHERE game=? AND id=?", (tag, game, r["id"]))
                n += 1
        conn.commit()
        return n

    def nexus_query(self, f: dict, page: int = 1, perpage: int = 50):
        where, args = self._nexus_where(f)
        order = NEXUS_SORTS.get(str(f.get("sort") or NEXUS_DEFAULT_SORT), NEXUS_SORTS[NEXUS_DEFAULT_SORT])
        perpage = max(1, min(200, int(perpage)))
        page = max(1, min(_PAGE_MAX, int(page)))
        conn = self._conn()
        total = conn.execute(f"SELECT COUNT(*) FROM nexus_mods{where}", args).fetchone()[0]
        rows = conn.execute(
            f"SELECT {NEXUS_COLS} FROM nexus_mods{where} ORDER BY {order} LIMIT ? OFFSET ?",
            args + [perpage, (page - 1) * perpage]).fetchall()
        return total, [dict(r) for r in rows]

    def nexus_target_ids(self, f: dict, limit: int | None = None) -> list[int]:
        where, args = self._nexus_where(f)
        order = NEXUS_SORTS.get(str(f.get("sort") or NEXUS_DEFAULT_SORT), NEXUS_SORTS[NEXUS_DEFAULT_SORT])
        sql = f"SELECT id FROM nexus_mods{where} ORDER BY {order}"
        limit = _safe_int(limit)
        if limit and limit > 0:
            sql += " LIMIT ?"
            args = args + [limit]
        conn = self._conn()
        return [r[0] for r in conn.execute(sql, args).fetchall()]

    def nexus_get(self, mod_id: int, game: str = "wuwa") -> dict | None:
        conn = self._conn()
        row = conn.execute(f"SELECT {NEXUS_COLS}, files_json FROM nexus_mods WHERE id=? AND game=?",
                           (int(mod_id), game)).fetchone()
        if not row:
            return None
        d = dict(row)
        try:
            d["files"] = sort_files(_files_from_json(d.pop("files_json")))
        except json.JSONDecodeError:
            d["files"] = []
        return d

    def nexus_thumb_of(self, mod_id: int, game: str = "wuwa", prefer_picture: bool = False) -> str:
        """Nexus 缩略图/原图 URL（必须按 game+id 查，id 在不同游戏间会重复）。"""
        row = self._conn().execute(
            "SELECT thumb, picture FROM nexus_mods WHERE id=? AND game=? LIMIT 1",
            (int(mod_id), str(game or "wuwa"))).fetchone()
        if not row:
            return ""
        if prefer_picture:
            return str(row["picture"] or row["thumb"] or "")
        return str(row["thumb"] or row["picture"] or "")

    def nexus_stats(self, game: str = "wuwa") -> dict:
        conn = self._conn()
        sfx = "" if game == "wuwa" else ("__" + game)
        one = lambda sql: conn.execute(sql, (game,)).fetchone()[0]  # noqa: E731
        return {
            "total_mods": one("SELECT COUNT(*) FROM nexus_mods WHERE game=?"),
            "adult_mods": one("SELECT COUNT(*) FROM nexus_mods WHERE adult=1 AND game=?"),
            "files_fetched": one("SELECT COUNT(*) FROM nexus_mods WHERE files_fetched=1 AND game=?"),
            "total_files": one("SELECT COALESCE(SUM(file_count),0) FROM nexus_mods WHERE files_fetched=1 AND game=?"),
            "failed_mods": one("SELECT COUNT(*) FROM nexus_mods WHERE last_error IS NOT NULL AND game=?"),
            "char_counts": [dict(r) for r in conn.execute(
                "SELECT char_tag AS name, COUNT(*) AS count FROM nexus_mods WHERE game=? AND char_tag<>'' "
                "GROUP BY char_tag ORDER BY COUNT(*) DESC, char_tag", (game,)).fetchall()]
                + ([{"name": "未分类", "count": conn.execute(
                    "SELECT COUNT(*) FROM nexus_mods WHERE game=? AND (char_tag IS NULL OR char_tag='')",
                    (game,)).fetchone()[0]}] if conn.execute(
                    "SELECT COUNT(*) FROM nexus_mods WHERE game=? AND (char_tag IS NULL OR char_tag='')",
                    (game,)).fetchone()[0] else []),
            "last_sync_ts": self.meta_int("nexus_last_sync" + sfx),
        }

    def nexus_export_rows(self, f: dict) -> list[dict]:
        where, args = self._nexus_where(f)
        order = NEXUS_SORTS.get(str(f.get("sort") or NEXUS_DEFAULT_SORT), NEXUS_SORTS[NEXUS_DEFAULT_SORT])
        conn = self._conn()
        rows = conn.execute(
            f"SELECT {NEXUS_COLS}, files_json FROM nexus_mods{where} ORDER BY {order}", args).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            try:
                d["files"] = sort_files(_files_from_json(d.pop("files_json")))
            except json.JSONDecodeError:
                d["files"] = []
            out.append(d)
        return out

    # ------------------------------------------------------------------ 模序 Modulus
    def _modulus_rows(self, game: str, recs: list[dict]) -> list[tuple]:
        return [(r.get("game") or game, int(r["id"]), r.get("name") or "",
                 r.get("character_name") or "", r.get("version") or "", r.get("description") or "",
                 r.get("author") or "", r.get("updated_at") or "", r.get("created_at") or "",
                 int(r.get("updated_ts") or 0), int(r.get("created_ts") or 0),
                 int(r.get("downloads") or 0), int(r.get("is_nsfw") or 0),
                 r.get("game_version") or "", r.get("mod_mode") or "", r.get("source_url") or "",
                 r.get("image_url") or "", r.get("web_url") or "", int(r.get("has_direct") or 0),
                 r.get("cdn_file_name") or "", int(r.get("cdn_file_size") or 0),
                 r.get("cdn_sha256") or "", r.get("quark_url") or "", r.get("pikpak_url") or "",
                 r.get("download_url") or "", r.get("tags_json") or "[]", r.get("image_orig_url") or "",
                 r.get("image_preview_url") or "", r.get("image_version") or "") for r in recs]

    _MODULUS_COLS = (
        "game,id,name,character_name,version,description,author,updated_at,created_at,"
        "updated_ts,created_ts,downloads,is_nsfw,game_version,mod_mode,source_url,image_url,"
        "web_url,has_direct,cdn_file_name,cdn_file_size,cdn_sha256,quark_url,pikpak_url,"
        "download_url,tags_json,image_orig_url,image_preview_url,image_version")

    def _modulus_upsert_rows(self, conn, rows: list[tuple]) -> None:
        if not rows:
            return
        conn.executemany(
            "INSERT INTO modulus_mods (" + self._MODULUS_COLS + ") VALUES (" +
            ",".join("?" * 29) + ") ON CONFLICT(game,id) DO UPDATE SET "
            "name=excluded.name,character_name=excluded.character_name,version=excluded.version,"
            "description=excluded.description,author=excluded.author,updated_at=excluded.updated_at,"
            "created_at=excluded.created_at,updated_ts=excluded.updated_ts,created_ts=excluded.created_ts,"
            "downloads=excluded.downloads,is_nsfw=excluded.is_nsfw,game_version=excluded.game_version,"
            "mod_mode=excluded.mod_mode,source_url=excluded.source_url,"
            "image_url=CASE WHEN excluded.image_url!='' THEN excluded.image_url ELSE modulus_mods.image_url END,"
            "web_url=excluded.web_url,has_direct=excluded.has_direct,cdn_file_name=excluded.cdn_file_name,"
            "cdn_file_size=excluded.cdn_file_size,cdn_sha256=excluded.cdn_sha256,"
            "quark_url=excluded.quark_url,pikpak_url=excluded.pikpak_url,download_url=excluded.download_url,tags_json=excluded.tags_json,"
            "image_orig_url=CASE WHEN excluded.image_orig_url!='' THEN excluded.image_orig_url ELSE modulus_mods.image_orig_url END,"
            "image_preview_url=CASE WHEN excluded.image_preview_url!='' THEN excluded.image_preview_url ELSE modulus_mods.image_preview_url END,"
            "image_version=CASE WHEN excluded.image_version!='' THEN excluded.image_version ELSE modulus_mods.image_version END",
            rows)

    def modulus_apply_delta(self, game: str, recs: list[dict], deleted_ids: list[int]) -> None:
        """增量应用模序数据：只更新传入记录，删除指定 ID；保留已解析的原图地址。"""
        conn = self._conn()
        self._modulus_upsert_rows(conn, self._modulus_rows(game, recs))
        if deleted_ids:
            conn.executemany("DELETE FROM modulus_mods WHERE game=? AND id=?",
                             [(game, int(mid)) for mid in deleted_ids])
        conn.commit()

    def modulus_replace(self, game: str, recs: list[dict]) -> None:
        conn = self._conn()
        self._modulus_upsert_rows(conn, self._modulus_rows(game, recs))
        keep = {int(r["id"]) for r in recs}
        old_ids = [int(x[0]) for x in conn.execute(
            "SELECT id FROM modulus_mods WHERE game=?", (game,)).fetchall()]
        missing = [mid for mid in old_ids if mid not in keep]
        if missing:
            conn.executemany("DELETE FROM modulus_mods WHERE game=? AND id=?",
                             [(game, mid) for mid in missing])
        conn.commit()

    def modulus_query(self, f: dict, page: int = 1, perpage: int = 100):
        game = (f.get("game") or "wuwa").strip() or "wuwa"
        clauses, args = ["game = ?"], [game]
        ids = f.get("ids")
        if ids is not None:
            try:
                ids = _safe_ids(x for x in (ids or []) if str(x).strip().lstrip("-").isdigit())
            except Exception:  # noqa: BLE001
                ids = []
            ids = list(dict.fromkeys(ids))[:5000]
            if not ids:
                clauses.append("0")
            else:
                clauses.append(f"id IN ({','.join('?' * len(ids))})")
                args += ids
        q = (f.get("q") or "").strip().replace("\x00", "")
        if q:
            # 与 GameBanana / Nexus 搜索一致：% 和 _ 按字面匹配，不能当通配符
            like = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
            clauses.append("(name LIKE ? ESCAPE '\\' OR author LIKE ? ESCAPE '\\' "
                           "OR character_name LIKE ? ESCAPE '\\' OR description LIKE ? ESCAPE '\\')")
            args += [like, like, like, like]
        ch = str(f.get("char") or "all")
        if ch and ch != "all":
            if ch == "未分类":
                clauses.append("(character_name IS NULL OR character_name='')")
            else:
                clauses.append("character_name = ?"); args.append(ch)
        mode = str(f.get("mode") or "all")
        if mode and mode != "all":
            clauses.append("mod_mode = ?"); args.append(mode)
        sorts = {"updated_desc": "updated_ts DESC, id DESC",
                 "created_desc": "created_ts DESC, id DESC",
                 "downloads_desc": "downloads DESC, id DESC",
                 "name_asc": "name COLLATE NOCASE ASC, id DESC"}
        order = sorts.get(str(f.get("sort") or "updated_desc"), sorts["updated_desc"])
        perpage = max(1, min(200, int(perpage))); page = max(1, min(_PAGE_MAX, int(page)))
        where = " WHERE " + " AND ".join(clauses)
        conn = self._conn()
        total = conn.execute("SELECT COUNT(*) FROM modulus_mods" + where, args).fetchone()[0]
        rows = conn.execute(
            "SELECT id,game,name,character_name,version,author,updated_at,created_at,"
            "updated_ts,created_ts,downloads,is_nsfw,game_version,mod_mode,source_url,image_url,"
            "image_version,"
            "web_url,has_direct,cdn_file_name,cdn_file_size,cdn_sha256,quark_url,pikpak_url,download_url,"
            "substr(description,1,300) AS description_short FROM modulus_mods" + where +
            " ORDER BY " + order + " LIMIT ? OFFSET ?", args + [perpage, (page - 1) * perpage]).fetchall()
        return total, [dict(x) for x in rows]

    def modulus_stats(self, game: str = "wuwa") -> dict:
        conn = self._conn()
        one = lambda sql, *a: conn.execute(sql, a).fetchone()[0]  # noqa: E731
        sfx = "" if game == "wuwa" else ("__" + game)
        return {
            "total_mods": one("SELECT COUNT(*) FROM modulus_mods WHERE game=?", game),
            "char_counts": [dict(r) for r in conn.execute(
                "SELECT CASE WHEN character_name IS NULL OR character_name='' THEN '未分类' "
                "ELSE character_name END AS name, COUNT(*) AS count FROM modulus_mods "
                "WHERE game=? GROUP BY 1 ORDER BY COUNT(*) DESC, name", (game,)).fetchall()],
            "mode_counts": [dict(r) for r in conn.execute(
                "SELECT CASE WHEN mod_mode='' THEN '未标注' ELSE mod_mode END AS name, "
                "COUNT(*) AS count FROM modulus_mods WHERE game=? GROUP BY 1 ORDER BY COUNT(*) DESC",
                (game,)).fetchall()],
            "last_sync_ts": self.meta_int("modulus_last_sync_ts" + sfx),
        }

    def modulus_get(self, mod_id: int, game: str = "wuwa") -> dict | None:
        row = self._conn().execute("SELECT * FROM modulus_mods WHERE id=? AND game=?",
                                   (int(mod_id), game)).fetchone()
        return dict(row) if row else None

    def modulus_image_info(self, mod_id: int, game: str = "wuwa",
                           rendition: str = "preview") -> dict:
        """返回模序图片的原图/预览地址、版本和稳定缓存键。

        原图与预览分字段保存：列表同步可能只带相对预览地址，详情解析出的原图
        不能被下一次同步覆盖；版本进入缓存键，作者换图后旧缓存自然失效。
        rendition 区分 preview / orig，避免卡片预览缓存挡住灯箱原图。
        """
        row = self._conn().execute(
            "SELECT image_url,image_orig_url,image_preview_url,image_version,updated_ts "
            "FROM modulus_mods WHERE id=? AND game=?", (int(mod_id), game)).fetchone()
        rendition = "orig" if rendition == "orig" else "preview"
        if not row:
            return {"orig": "", "preview": "", "version": "",
                    "cache_key": f"modulus:{game}:{int(mod_id)}::{rendition}"}
        legacy = (row["image_url"] or "").strip()
        orig = (row["image_orig_url"] or "").strip()
        prev = (row["image_preview_url"] or "").strip()
        ver = (row["image_version"] or "").strip()
        if not orig and not prev and legacy:
            try:
                from modulus_client import split_modulus_image
                parts = split_modulus_image(legacy, int(mod_id), int(row["updated_ts"] or 0))
                orig, prev, ver = parts["orig"], parts["preview"], parts["version"]
            except Exception:  # noqa: BLE001
                pass
        if not orig and legacy and "/image-preview/" not in legacy and not legacy.startswith("https://modulus.top/api/mods/"):
            orig = legacy
        if not prev and (legacy or orig):
            prev = f"https://modulus.top/api/mods/{int(mod_id)}/image-preview/0"
            if ver:
                prev += "?v=" + urllib.parse.quote(ver, safe="")
        if not ver:
            ver = str(int(row["updated_ts"] or 0))
        cache_key = f"modulus:{game}:{int(mod_id)}:{ver}:{rendition}"
        return {"orig": orig, "preview": prev, "version": ver, "cache_key": cache_key}

    def modulus_image_candidates(self, mod_id: int, game: str = "wuwa",
                                 orig_first: bool = False,
                                 rendition: str | None = None) -> tuple[str, list[str]]:
        if rendition is None:
            rendition = "orig" if orig_first else "preview"
        if rendition == "orig":
            orig_first = True
        info = self.modulus_image_info(mod_id, game, rendition=rendition)
        order = (info["orig"], info["preview"]) if orig_first else (info["preview"], info["orig"])
        cands = []
        for u in order:
            if u and u not in cands:
                cands.append(u)
        return info["cache_key"], cands

    def set_modulus_image_orig(self, mod_id: int, game: str, orig_url: str) -> None:
        u = (orig_url or "").strip()
        if not u:
            return
        conn = self._conn()
        conn.execute("UPDATE modulus_mods SET image_orig_url=? WHERE game=? AND id=?",
                     (u, game, int(mod_id)))
        conn.commit()

    def modulus_image_url(self, mod_id: int, game: str = "wuwa") -> str:
        """兼容旧调用：优先返回预览地址，缺失时回退原图。"""
        info = self.modulus_image_info(mod_id, game)
        return info.get("preview") or info.get("orig") or ""

    # ------------------------------------------------------------------ 链接发布时间
    def link_rows(self, source: str = "all", state: str = "all") -> list[dict]:
        """链接级：链接 + 发布时间（已规范化），按发布时间倒序。"""
        conn = self._conn()
        sql = """
        SELECT * FROM (
            SELECT l.source AS source, l.game AS game, l.mod_id AS mod_id, m.name AS mod_name,
                   m.sub_cat AS category, m.url AS mod_url,
                   l.file_id AS file_id, l.file_name AS file_name, l.url AS url,
                   l.published_ts AS published_ts, l.published_at AS published_at,
                   l.state AS state, l.basis AS basis
            FROM link_published l LEFT JOIN mods m ON m.id = l.mod_id
            WHERE l.source = 'gb'
            UNION ALL
            SELECT l.source, l.game, l.mod_id, n.name, n.category, n.url,
                   l.file_id, l.file_name, l.url, l.published_ts, l.published_at, l.state, l.basis
            FROM link_published l LEFT JOIN nexus_mods n ON n.id = l.mod_id
              AND n.game = COALESCE(NULLIF(l.game, ''),
                                    (SELECT MIN(game) FROM nexus_mods WHERE id = l.mod_id))
            WHERE l.source = 'nexus'
        )
        WHERE (? = 'all' OR source = ?) AND (? = 'all' OR state = ?)
        ORDER BY (published_at IS NULL OR published_at = '') ASC, published_at DESC,
                 mod_id, file_id DESC
        """
        return [dict(r) for r in conn.execute(sql, (source, source, state, state))]

    def link_stats(self) -> dict:
        """链接发布时间覆盖率：按数据源 × 状态统计。"""
        conn = self._conn()
        out = {"gb": {}, "nexus": {}}
        total = {"gb": 0, "nexus": 0}
        for r in conn.execute(
                "SELECT source, state, COUNT(*) n FROM link_published GROUP BY source, state"):
            src = r["source"] if r["source"] in out else "gb"
            out[src][r["state"]] = r["n"]
            total[src] += r["n"]
        for src in ("gb", "nexus"):
            out[src]["total"] = total[src]
            out[src]["coverage"] = round(
                (out[src].get("ok", 0) + out[src].get("estimated", 0)) / total[src], 4
            ) if total[src] else 0.0
        out["mods_with_published"] = conn.execute(
            "SELECT COUNT(*) FROM mods WHERE published_at IS NOT NULL AND published_at!=''"
        ).fetchone()[0]
        return out

    def backfill_published(self, commit_every: int = 200) -> dict:
        """历史数据回填（幂等）：规范化 files_json + 写 link_published + 回写 mods.published_at。"""
        conn = self._conn()
        stat = {"gb_mods": 0, "gb_links": 0, "gb_changed": 0,
                "nx_mods": 0, "nx_links": 0, "nx_changed": 0,
                "ok": 0, "estimated": 0, "unknown": 0}

        def _tally(files):
            for f in files:
                s = f.get("published_state") or "unknown"
                stat[s] = stat.get(s, 0) + 1

        rows = conn.execute(
            "SELECT id, added_ts, files_json, published_at, game FROM mods "
            "WHERE files_json IS NOT NULL AND files_json!='' ORDER BY id").fetchall()
        for i, r in enumerate(rows, 1):
            try:
                files = _files_from_json(r["files_json"])
            except json.JSONDecodeError:
                files = []
            norm = [normalize_published(f, r["added_ts"]) for f in files]
            pub = self._write_links(conn, "gb", r["id"], norm, r["game"] or "")
            stat["gb_mods"] += 1
            stat["gb_links"] += len(norm)
            _tally(norm)
            if norm != files or (r["published_at"] or "") != pub:
                conn.execute("UPDATE mods SET files_json=?, published_at=? WHERE id=?",
                             (json.dumps(norm, ensure_ascii=False), pub, r["id"]))
                stat["gb_changed"] += 1
            if commit_every and i % commit_every == 0:
                conn.commit()

        nrows = conn.execute(
            "SELECT id, created_ts, files_json, game FROM nexus_mods "
            "WHERE files_json IS NOT NULL AND files_json!='' ORDER BY id").fetchall()
        for i, r in enumerate(nrows, 1):
            try:
                files = _files_from_json(r["files_json"])
            except json.JSONDecodeError:
                files = []
            norm = [normalize_published(f, r["created_ts"]) for f in files]
            self._write_links(conn, "nexus", r["id"], norm, r["game"] or "")
            stat["nx_mods"] += 1
            stat["nx_links"] += len(norm)
            _tally(norm)
            if norm != files:
                conn.execute("UPDATE nexus_mods SET files_json=? WHERE id=?",
                             (json.dumps(norm, ensure_ascii=False), r["id"]))
                stat["nx_changed"] += 1
            if commit_every and i % commit_every == 0:
                conn.commit()
        conn.commit()
        return stat

    # ------------------------------------------------------------------ 翻译缓存
    def trans_get(self, key: str) -> tuple[str, str] | None:
        row = self._conn().execute(
            "SELECT v, provider FROM translations WHERE k=?", (key,)).fetchone()
        return (row["v"], row["provider"] or "") if row else None

    def trans_put(self, key: str, value: str, provider: str) -> None:
        conn = self._conn()
        conn.execute(
            "INSERT INTO translations(k, v, provider, ts) VALUES(?,?,?,?) "
            "ON CONFLICT(k) DO UPDATE SET v=excluded.v, provider=excluded.provider, ts=excluded.ts",
            (key, value, provider, int(time.time())))
        conn.commit()

    # ------------------------------------------------------------ 角色中文名缓存
    def char_cn_cache_get(self, game: str, name: str) -> str:
        row = self._conn().execute(
            "SELECT cn_name FROM char_cn_cache WHERE game=? AND name=? AND status='ok'",
            (game, name)).fetchone()
        return (row[0] or "") if row else ""

    def char_cn_cache_tries(self, game: str, name: str) -> int:
        """该 (game,name) 的失败尝试次数（status!='ok' 的行）；没有记录返回 0。"""
        row = self._conn().execute(
            "SELECT tries FROM char_cn_cache WHERE game=? AND name=? AND status != 'ok'",
            (game, name)).fetchone()
        return int(row[0] or 0) if row else 0

    def char_cn_cache_put(self, game: str, name: str, cn_name: str, source: str = "bwiki") -> None:
        conn = self._conn()
        conn.execute(
            "INSERT INTO char_cn_cache(game,name,cn_name,source,status,tries,updated_at) "
            "VALUES(?,?,?,?, 'ok', 1, ?) ON CONFLICT(game,name) DO UPDATE SET "
            "cn_name=excluded.cn_name, source=excluded.source, status='ok', "
            "tries=char_cn_cache.tries+1, updated_at=excluded.updated_at",
            (game, name, cn_name, source, int(time.time())))
        conn.commit()

    def char_cn_cache_miss(self, game: str, name: str) -> None:
        conn = self._conn()
        conn.execute(
            "INSERT INTO char_cn_cache(game,name,cn_name,source,status,tries,updated_at) "
            "VALUES(?,?,'','','missing',1,?) ON CONFLICT(game,name) DO UPDATE SET "
            "tries=char_cn_cache.tries+1, updated_at=excluded.updated_at "
            "WHERE char_cn_cache.status != 'ok'",
            (game, name, int(time.time())))
        conn.commit()

    # ------------------------------------------------------------------ 元数据
    def get_meta(self, k: str, default: str | None = None) -> str | None:
        row = self._conn().execute("SELECT v FROM meta WHERE k=?", (k,)).fetchone()
        return row[0] if row else default

    def meta_int(self, k: str, default: int = 0) -> int:
        """meta 里存数字时安全读取：缺失或写坏（如 "abc"）都回退默认值，别让统计接口 500。"""
        raw = self.get_meta(k)
        if raw in (None, ""):
            return int(default)
        try:
            return int(float(raw))
        except (TypeError, ValueError, OverflowError):
            return int(default)

    def set_meta(self, k: str, v: str) -> None:
        conn = self._conn()
        conn.execute("INSERT INTO meta(k, v) VALUES(?,?) "
                     "ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, str(v)))
        conn.commit()

    # -------------------------------------------------------------- 敏感值（DPAPI 加密）
    def set_secret(self, k: str, value: str) -> None:
        """存敏感值：必须 DPAPI 加密后入库；加密不可用时抛 SecretStorageError，绝不写明文。"""
        v = str(value or "")
        if not v:
            return self.set_meta(k, "")
        try:
            enc = base64.b64encode(_dpapi(v.encode("utf-8"), True)).decode("ascii")
        except Exception as e:  # noqa: BLE001
            raise SecretStorageError(f"DPAPI 加密不可用，拒绝保存敏感值（{type(e).__name__}）") from e
        self.set_meta(k, _SECRET_PREFIX + enc)

    def get_secret(self, k: str) -> str:
        """读敏感值：加密值解不开返回空串；旧明文值尝试一次加密迁移，失败不返回明文。"""
        raw = self.get_meta(k) or ""
        if raw.startswith(_SECRET_PREFIX):
            try:
                return _dpapi(base64.b64decode(raw[len(_SECRET_PREFIX):]), False).decode("utf-8")
            except Exception:  # noqa: BLE001
                return ""
        if not raw:
            return ""
        # 历史明文：尝试迁移为 DPAPI 密文；迁移失败时拒绝返回明文
        try:
            enc = base64.b64encode(_dpapi(raw.encode("utf-8"), True)).decode("ascii")
        except Exception:  # noqa: BLE001
            return ""
        try:
            self.set_meta(k, _SECRET_PREFIX + enc)
        except Exception:  # noqa: BLE001
            return ""
        return raw
