# -*- coding: utf-8 -*-
"""缩略图本地缓存。

背景：GB 图床（images.gamebanana.com）跨境单张 100px 缩略图要 5~14 秒，
且响应头没有 Cache-Control（只有 ETag/Last-Modified），浏览器每次翻页都要重新请求。

做法：
- 命中：本机返回，<10ms；
- 未命中：接口 302 到原图（用户不为服务端等待买单），同时入队后台预热；
- 预取：列表接口拿到某一页后，把该页 + 下一页的缩略图入队，翻页时已是本地命中；
- 文件名带 URL 哈希，作者换图自动失效。
"""
from __future__ import annotations

import hashlib
import os
import queue
import re
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path

USER_AGENT = "MODXZ-thumbcache/1.0 (personal local tool)"
# 只主动要我们能落盘、资源管理器也能显示的格式。AVIF 虽然能识别，但 Windows 默认没解码器，
# 存成 preview.avif 用户反而看不到图，所以不主动协商 avif。
ACCEPT_IMAGE = "image/webp,image/jpeg,image/png,image/gif;q=0.9,*/*;q=0.5"

# 服务端代理抓图只允许这些 HTTPS 主机；重定向每一跳都要重新校验。
IMAGE_HOSTS = {
    "images.gamebanana.com",
    "staticdelivery.nexusmods.com",
    "modulus.top",
    "pic.imgdd.cc",
    "pic1.imgdd.cc",
    "i.ibb.co",
}
MAX_REDIRECTS = 4
MAX_IMAGE_BYTES = 5 * 1024 * 1024
GB_PROXY_DEFAULT = ""  # 公开版不写死代理地址
CLOUD_PROXY_ENABLED = False  # 公开构建关闭云端代理；本地专用构建单独开启
THUMB_SIZE = 220  # 列表/补预览默认档：公开版 220，本地私有构建 530
_CLOUD_PREFIX = {
    "images.gamebanana.com": "/gb",
    "staticdelivery.nexusmods.com": "/nx",
    "modulus.top": "/md",
    "i.ibb.co": "/ib",
}
_PROXY_HOSTS: set[str] = set()
_PROXY_LOCK = threading.Lock()


def allow_image_proxy(base_url: str) -> str:
    """登记自建图片代理地址；返回规范化 base（不含尾 /），非法返回空串。"""
    if not CLOUD_PROXY_ENABLED:
        return ""
    b = str(base_url or "").strip().rstrip("/")
    if not b:
        return ""
    try:
        p = urllib.parse.urlsplit(b)
        host = (p.hostname or "").lower()
        if (p.scheme in ("http", "https") and host and p.username is None
                and p.password is None):
            with _PROXY_LOCK:
                _PROXY_HOSTS.add(host)
            return b
    except Exception:  # noqa: BLE001
        pass
    return ""


def _cloud_origin(base_url: str) -> str:
    b = allow_image_proxy(base_url)
    for suf in ("/gb", "/nx", "/md", "/ib", "/pi", "/pj"):
        if b.endswith(suf):
            return b[:-len(suf)]
    return b


def cloud_candidates(base_url: str, url: str) -> list[str]:
    """所有图床 → 云端固定路径代理优先，直连兜底；缓存键仍用原始 url。"""
    origin = _cloud_origin(base_url)
    if not origin:
        return [url] if url else []
    try:
        p = urllib.parse.urlsplit(str(url or ""))
        host = (p.hostname or "").lower()
        prefix = _CLOUD_PREFIX.get(host)
        if not prefix:
            return [url] if url else []
        cand = origin + prefix + p.path
        if p.query:
            cand += "?" + p.query
        if not _valid_image_url(cand):
            return [url] if url else []
        return [cand, url] if cand != url else ([url] if url else [])
    except Exception:  # noqa: BLE001
        return [url] if url else []


def gb_proxy_url(base_url: str, url: str) -> str:
    """把 GB 图片 URL 映射到代理地址；非 GB 图片或代理非法返回空串。"""
    base = allow_image_proxy(base_url)
    if not base:
        return ""
    try:
        p = urllib.parse.urlsplit(str(url or ""))
        if (p.hostname or "").lower() != "images.gamebanana.com":
            return ""
        if not p.path.startswith("/img/"):
            return ""
        origin = _cloud_origin(base)
        cand = origin + "/gb" + p.path
        return cand if _valid_image_url(cand) else ""
    except Exception:  # noqa: BLE001
        return ""


def gb_candidates(base_url: str, url: str) -> list[str]:
    """候选顺序：代理优先，直连兜底；缓存键仍用原始 url。"""
    proxy = gb_proxy_url(base_url, url)
    return [proxy, url] if proxy and proxy != url else ([url] if url else [])


_TLS = threading.local()


def _get_session():
    """每个线程一个 requests.Session：worker 持久复用连接，避免每张图重新 TLS 握手。

    代理沿用系统/环境代理（与原先 urllib opener 行为一致）；Session 只在当前线程用，
    不跨线程共享。
    """
    s = getattr(_TLS, "session", None)
    if s is not None:
        return s
    import requests
    s = requests.Session()
    try:
        proxies = urllib.request.getproxies()
    except Exception:  # noqa: BLE001
        proxies = {}
    proxies = {k: v for k, v in proxies.items() if k in ("http", "https") and v}
    s.trust_env = False              # 代理已显式从 getproxies() 读取（含 Windows 注册表）
    if proxies:
        s.proxies.update(proxies)
    s.headers.update({"User-Agent": USER_AGENT, "Accept": ACCEPT_IMAGE})
    adapter = requests.adapters.HTTPAdapter(pool_connections=8, pool_maxsize=16, max_retries=0)
    s.mount("https://", adapter)
    s.mount("http://", adapter)
    _TLS.session = s
    return s


def image_mime(data: bytes) -> str:
    """从图片内容识别 MIME；HTML/JSON 错误页返回空串。"""
    b = data or b""
    if b[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if b[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if len(b) >= 12 and b[:4] == b"RIFF" and b[8:12] == b"WEBP":
        return "image/webp"
    if b[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if b[:2] == b"BM" and len(b) >= 18:
        # BMP 要核到 DIB 头长度：随便一个以 "BM" 开头的文本文件不能当图片
        if b[6:8] == b"\x00\x00":
            dib = int.from_bytes(b[14:18], "little")
            if dib in (12, 40, 52, 56, 64, 108, 124):
                return "image/bmp"
    # HEIF/AVIF：ftyp 盒 + 品牌。图床按 Accept 协商时可能直接回 AVIF
    if len(b) >= 12 and b[4:8] == b"ftyp" and b[8:12] in (
            b"avif", b"avis", b"heic", b"heix", b"heim", b"heis", b"mif1", b"msf1"):
        return "image/avif"
    return ""


def _valid_image_url(url: str) -> bool:
    try:
        p = urllib.parse.urlsplit(str(url or ""))
        host = (p.hostname or "").lower()
        if host in _PROXY_HOSTS:
            return (p.scheme in ("http", "https") and p.username is None
                    and p.password is None)
        return (p.scheme == "https" and host in IMAGE_HOSTS
                and p.username is None and p.password is None and p.port in (None, 443))
    except Exception:  # noqa: BLE001
        return False

_GB_SIZE = re.compile(r"/\d{2,4}-90_")


def size_url(url: str, size=100) -> str:
    """GB 图床的任意 n-90 档换成指定档。

    size: 100（列表）/ 220 / 530（简介预览）/ "orig"（原图，简介大图用）。
    其他域名原样返回。
    """
    if "images.gamebanana.com" not in (url or ""):
        return url
    if size == "orig":
        return _GB_SIZE.sub("/", url)          # 去掉尺寸前缀 = 原图
    if size in (100, 220, 530):
        return _GB_SIZE.sub(f"/{size}-90_", url)
    return url


def small_url(url: str) -> str:
    return size_url(url, 100)


class ThumbCache:
    def __init__(self, root: str | Path, workers: int = 40, timeout: float = 25.0,
                 cap_bytes: int = 0):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.timeout = timeout
        self.cap_bytes = max(0, int(cap_bytes or 0))
        self._q: queue.PriorityQueue = queue.PriorityQueue(maxsize=8000)
        self._pending: set[tuple[int, str]] = set()
        self._bad_until: dict[str, float] = {}
        self._key_locks: dict[tuple[int, str], threading.Lock] = {}
        self._lock = threading.Lock()
        self._seq = 0
        self._seq_lock = threading.Lock()
        self.hits = 0
        self.misses = 0
        self.stored = 0
        self.failed = 0
        self.evicted = 0
        for _ in range(max(1, int(workers))):
            threading.Thread(target=self._worker, daemon=True).start()
        if self.cap_bytes > 0:
            threading.Thread(target=self._cap_loop, daemon=True).start()

    # ------------------------------------------------------------------ 路径
    def _rel_name(self, mod_id, url: str) -> str:
        h = hashlib.sha1((url or "").encode("utf-8")).hexdigest()[:8]
        return f"{int(mod_id)}-{h}.jpg"

    def path_for(self, mod_id, url: str, key: str | None = None) -> Path:
        """分桶存放：thumbs/ab/123-hash.jpg。

        单目录堆几千个文件时，Windows 资源管理器与另存/删除都会变慢，
        按哈希前两位分 256 个子目录即可把单目录文件数降到几十个。
        key 用于多候选共享缓存：同一 Mod 的不同候选 URL 使用同一稳定键。
        """
        name = self._rel_name(mod_id, key if key is not None else url)
        return self.root / name[:2] / name

    def _legacy_path(self, mod_id, url: str) -> Path:
        return self.root / self._rel_name(mod_id, url)

    def get(self, mod_id, url: str, key: str | None = None) -> bytes | None:
        """url 必须是调用方已按目标档位转换的（size_url），缓存键即该 URL 的哈希。"""
        p = self.path_for(mod_id, url, key)
        try:
            if p.exists():
                self.hits += 1
                return p.read_bytes()
        except OSError:
            pass
        # 旧版平铺布局：命中就顺手迁移到分桶目录（一次性，无破坏）
        lp = self._legacy_path(mod_id, url)
        try:
            if lp.exists():
                data = lp.read_bytes()
                try:
                    p.parent.mkdir(parents=True, exist_ok=True)
                    lp.replace(p)
                except OSError:
                    pass
                self.hits += 1
                return data
        except OSError:
            pass
        self.misses += 1
        return None

    def get_by_key(self, mod_id, cache_key: str) -> bytes | None:
        return self.get(mod_id, cache_key, cache_key)

    # ------------------------------------------------------------------ 预热
    def _enqueue_one(self, mid: int, key: str, candidates: list[str], rank: int) -> bool:
        if not candidates:
            return False
        if self.path_for(mid, key, key).exists():
            return False
        pk = (mid, key)
        with self._lock:
            if pk in self._pending:
                return False
            self._pending.add(pk)
        with self._seq_lock:
            self._seq += 1
            seq = self._seq
        try:
            self._q.put_nowait((rank, seq, (mid, key, tuple(candidates))))
            return True
        except queue.Full:
            with self._lock:
                self._pending.discard(pk)
            return False

    def enqueue(self, items, urgent: bool = False) -> int:
        """items: [(mod_id, url)] 或 [(mod_id, cache_key, [url,...])]。"""
        rank = 0 if urgent else 1
        added = 0
        for pair in items or []:
            try:
                if len(pair) >= 3:
                    mid, key = int(pair[0]), str(pair[1] or "")
                    cands = [str(u) for u in (pair[2] or []) if str(u or "").strip()]
                else:
                    mid = int(pair[0]); url = str(pair[1] or "")
                    key, cands = url, ([url] if url else [])
            except (TypeError, ValueError, IndexError):
                continue
            if not key or not cands:
                continue
            if self._enqueue_one(mid, key, cands, rank):
                added += 1
        return added

    def enqueue_candidates(self, items, urgent: bool = False) -> int:
        return self.enqueue(items, urgent=urgent)

    @staticmethod
    def _fetch(url: str, conns: dict, timeout: float, deadline: float | None = None,
               attempts: int = 3) -> bytes | None:
        """抓单张图。每线程 requests.Session 复用连接；重定向逐跳校验白名单。"""
        session = _get_session()
        for attempt in range(max(1, int(attempts))):
            if not _valid_image_url(url):
                return None
            try:
                cur = url
                for _hop in range(MAX_REDIRECTS + 1):
                    if not _valid_image_url(cur):
                        raise OSError("redirect host not allowed")
                    with session.get(cur, timeout=timeout, allow_redirects=False, stream=True) as r:
                        if r.status_code in (301, 302, 303, 307, 308):
                            loc = r.headers.get("Location") or ""
                            nxt = urllib.parse.urljoin(cur, loc)
                            if not _valid_image_url(nxt):
                                raise OSError("redirect host not allowed")
                            cur = nxt
                            continue
                        if r.status_code != 200:
                            raise OSError(f"http {r.status_code}")
                        cl = r.headers.get("Content-Length")
                        if cl and str(cl).isdigit() and int(cl) > MAX_IMAGE_BYTES:
                            raise OSError("image too large")
                        chunks: list[bytes] = []
                        total = 0
                        for chunk in r.iter_content(64 * 1024):
                            if not chunk:
                                continue
                            total += len(chunk)
                            if total > MAX_IMAGE_BYTES:
                                raise OSError("image too large")
                            chunks.append(chunk)
                            if deadline and time.time() > deadline:
                                raise TimeoutError("exceeds per-task deadline")
                        data = b"".join(chunks)
                    if not image_mime(data):
                        raise OSError("response is not an image")
                    return data
                raise OSError("too many redirects")
            except Exception:  # noqa: BLE001  换下一次重试
                if attempt + 1 < max(1, int(attempts)):
                    time.sleep(0.4 * (attempt + 1))
        return None

    def _is_bad(self, url: str) -> bool:
        with self._lock:
            return self._bad_until.get(url, 0) > time.time()

    def _key_lock(self, mod_id, key: str) -> threading.Lock:
        k = (int(mod_id), str(key))
        with self._lock:
            lk = self._key_locks.get(k)
            if lk is None:
                lk = threading.Lock()
                self._key_locks[k] = lk
            return lk

    def _mark_bad(self, url: str, seconds: float = 60) -> None:
        with self._lock:
            self._bad_until[url] = time.time() + seconds

    def _fetch_candidates(self, candidates, conns: dict, timeout: float,
                          deadline: float | None = None, attempts: int = 3,
                          force: bool = False, use_bad_cache: bool = True) -> bytes | None:
        for url in candidates or []:
            if not _valid_image_url(url):
                continue
            if use_bad_cache and not force and self._is_bad(url):
                continue
            data = self._fetch(url, conns, timeout, deadline, attempts=attempts)
            if data:
                if use_bad_cache:
                    with self._lock:
                        self._bad_until.pop(url, None)
                return data
            if use_bad_cache:
                self._mark_bad(url)
        return None

    def fetch_bytes(self, candidates, timeout: float = 15.0, attempts: int = 2) -> bytes | None:
        """临时抓取图片字节，不写缩略图缓存，也不读写共享负缓存。"""
        deadline = time.time() + max(1.0, float(timeout) * max(1, len(candidates or [])))
        return self._fetch_candidates(candidates, {}, timeout, deadline,
                                      attempts=attempts, use_bad_cache=False)

    def fetch_now(self, mod_id, cache_key: str, candidates, timeout: float = 5.0,
                  attempts: int = 1, force: bool = False) -> bytes | None:
        """同步尝试候选图片（用于首次显示回退），成功后写入同一稳定缓存键。

        按缓存键 single-flight：后台预热与前台请求不会同时抓同一张图。
        force=True 供前端一次受限重试使用，可绕过负缓存尝试已失败的候选。
        """
        p = self.path_for(mod_id, cache_key, cache_key)
        try:
            if p.exists():
                return p.read_bytes()
        except OSError:
            pass
        lk = self._key_lock(mod_id, cache_key)
        if not lk.acquire(timeout=12.0):
            return None
        try:
            try:
                if p.exists():
                    return p.read_bytes()
            except OSError:
                pass
            deadline = time.time() + max(1.0, float(timeout) * max(1, len(candidates or [])))
            data = self._fetch_candidates(candidates, {}, timeout, deadline,
                                          attempts=attempts, force=force)
            if not data:
                return None
            try:
                tmp = p.with_suffix(".part")
                p.parent.mkdir(parents=True, exist_ok=True)
                tmp.write_bytes(data)
                os.replace(tmp, p)
                self.stored += 1
            except OSError:
                pass
            return data
        finally:
            lk.release()

    def _worker(self) -> None:
        conns: dict = {}                      # 每个 worker 独占自己的连接池
        while True:
            _rank, _seq, (mid, key, candidates) = self._q.get()
            try:
                p = self.path_for(mid, key, key)
                if p.exists():
                    continue
                lk = self._key_lock(mid, key)
                if not lk.acquire(timeout=90):
                    continue
                try:
                    if p.exists():
                        continue
                    deadline = time.time() + 90   # 单任务总时限 90s，防止慢速大图卡死 worker
                    data = self._fetch_candidates(candidates, conns, self.timeout, deadline, attempts=2)
                    if not data:
                        self.failed += 1
                        continue
                    tmp = p.with_suffix(".part")
                    p.parent.mkdir(parents=True, exist_ok=True)
                    tmp.write_bytes(data)
                    os.replace(tmp, p)            # 原子落盘，避免半张图被读到
                    self.stored += 1
                    if self.cap_bytes > 0 and self.stored % 200 == 0:
                        threading.Thread(target=self.enforce_cap, daemon=True).start()
                finally:
                    lk.release()
            except Exception:                 # noqa: BLE001
                self.failed += 1
            finally:
                with self._lock:
                    self._pending.discard((mid, key))
                self._q.task_done()

    def backlog(self) -> int:
        """待处理队列长度（全量预热时用来控节奏，避免堆积）。"""
        return self._q.qsize()

    # ------------------------------------------------------------------ 容量控制
    def set_cap(self, cap_bytes: int) -> None:
        self.cap_bytes = max(0, int(cap_bytes or 0))

    def _cap_loop(self) -> None:
        while True:
            time.sleep(300)
            try:
                self.enforce_cap()
            except Exception:  # noqa: BLE001
                pass

    def enforce_cap(self) -> int:
        """超过上限时按「最近访问时间」淘汰，直到降到上限的 80%。返回删除张数。"""
        cap = self.cap_bytes
        if cap <= 0:
            return 0
        files = []
        total = 0
        try:
            for sub in self.root.iterdir():
                if sub.is_dir():
                    for f in sub.glob("*.jpg"):
                        try:
                            st = f.stat()
                        except OSError:
                            continue
                        files.append((st.st_atime or st.st_mtime, st.st_size, f))
                        total += st.st_size
                elif sub.suffix.lower() == ".jpg":
                    st = sub.stat()
                    files.append((st.st_atime or st.st_mtime, st.st_size, sub))
                    total += st.st_size
        except OSError:
            return 0
        if total <= cap:
            return 0
        target = int(cap * 0.8)
        files.sort(key=lambda t: t[0])        # 最久未访问的先删
        removed = 0
        for _at, sz, f in files:
            if total <= target:
                break
            try:
                f.unlink()
                total -= sz
                removed += 1
            except OSError:
                pass
        self.evicted += removed
        return removed

    def stats(self) -> dict:
        files = 0
        total = 0
        try:
            for sub in self.root.iterdir():
                if sub.is_dir():
                    for f in sub.glob("*.jpg"):
                        files += 1
                        try:
                            total += f.stat().st_size
                        except OSError:
                            pass
                elif sub.suffix.lower() == ".jpg":
                    files += 1
                    try:
                        total += sub.stat().st_size
                    except OSError:
                        pass
        except OSError:
            files = -1
        return {"hits": self.hits, "misses": self.misses, "stored": self.stored,
                "failed": self.failed, "files": files, "queued": self._q.qsize(),
                "pending": len(self._pending), "mb": round(total / 1048576, 1),
                "cap_mb": round(self.cap_bytes / 1048576, 1) if self.cap_bytes else 0,
                "evicted": self.evicted}
