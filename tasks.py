# -*- coding: utf-8 -*-
"""后台任务管理：同步 mod 列表 / 批量抓取下载链接。

- 单工作线程串行执行，同一时刻仅允许一个任务。
- 支持停止、进度上报、失败不中断（逐条记录 last_error）。
"""
from __future__ import annotations

import json
import queue as _queue
import threading
import time

from gb_client import GBError, GameBananaClient, GAME_IDS, GAME_ID, GAME_LABELS
from nexus_client import GAME_DOMAINS
from modulus_client import GAME_IDS as MODULUS_GAME_IDS, fetch_mods_state as modulus_fetch_mods_state
from store import Store

PAGE_SIZE = 50


class TaskBusy(Exception):
    """已有任务在运行。"""


class TaskManager:
    def __init__(self, store: Store, client: GameBananaClient, nexus_factory=None):
        self.store = store
        self.client = client
        # nexus_factory: 无参可调用对象 → NexusClient（按当前配置的 API Key 懒创建）
        self.nexus_factory = nexus_factory
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        # 排队：已有任务在跑时，新任务进队，等当前任务结束后自动接着跑
        self._queue: list[tuple[str, str, object]] = []
        self._task: dict = {"state": "idle", "message": "", "total": 0, "done": 0,
                            "ok": 0, "fail": 0, "kind": "", "label": "", "started_at": 0}

    # ------------------------------------------------------------------ 状态
    def status(self) -> dict:
        with self._lock:
            t = dict(self._task)
            t["queued"] = len(self._queue)
        if t.get("state") == "running":
            elapsed = max(0.001, time.time() - t["started_at"])
            done = int(t.get("done") or 0)
            total = int(t.get("total") or 0)
            pages_total = int(t.get("pages_total") or 0)
            pages_done = int(t.get("pages_done") or 0)
            if pages_total and pages_done < pages_total:
                # 分页同步：按“页”估算更贴近真实进度；按条数会把最后几页重试显示成 0 秒。
                # page_rate 由同步循环提供最近一个采样周期的页速率；为 0 表示正在重试/等网络。
                page_rate = t.get("page_rate")
                if page_rate is None:
                    page_rate = pages_done / elapsed if elapsed > 0 else 0
                page_rate = max(0.0, float(page_rate))
                remain_pages = pages_total - pages_done
                t["eta_seconds"] = int(remain_pages / page_rate + 0.999) if page_rate > 0 else None
                t["rate"] = round(done / elapsed, 2) if elapsed > 0 else 0
            else:
                rate = done / elapsed if elapsed > 0 and done else 0
                remain = max(0, total - done)
                if pages_total and pages_done >= pages_total and remain > 0:
                    # 分页已取完，剩余是失败页重试/线程收尾，不再显示“预计剩余 0 秒”
                    t["eta_seconds"] = None
                else:
                    t["eta_seconds"] = int(remain / rate + 0.999) if rate > 0 else None
                t["rate"] = round(rate, 2)
        return t

    def _set(self, **kw) -> None:
        with self._lock:
            self._task.update(kw)

    def _begin(self, kind: str, label: str, worker) -> None:
        with self._lock:
            self._task = {"state": "running", "kind": kind, "label": label,
                          "total": 0, "done": 0, "ok": 0, "fail": 0,
                          "started_at": time.time(), "message": "准备中…", "current": ""}
        self._stop.clear()
        self._thread = threading.Thread(target=self._guard, args=(worker,), daemon=True)
        self._thread.start()

    def _start(self, kind: str, label: str, worker) -> bool:
        """启动任务；已有任务在跑时进队排队（返回 False 表示已排队）。"""
        with self._lock:
            if self._task.get("state") == "running":
                self._queue.append((kind, label, worker))
                return False
        self._begin(kind, label, worker)
        return True

    def queued(self) -> int:
        with self._lock:
            return len(self._queue)

    def _start_next(self) -> bool:
        with self._lock:
            if self._task.get("state") == "running":
                return False
            if not self._queue:
                return False
            kind, label, worker = self._queue.pop(0)
        self._begin(kind, label, worker)
        return True

    def _guard(self, worker) -> None:
        try:
            worker()
            if self._stop.is_set():
                self._set(state="stopped", message="已手动停止（已抓取的进度已保存）")
            else:
                cur = (self._task.get("message") or "").strip()
                if cur in ("", "准备中…"):
                    self._set(state="done", message="任务完成")
                else:
                    self._set(state="done")       # 保留 worker 写的具体结果
        except Exception as e:  # noqa: BLE001 —— 任务级兜底，避免线程静默死亡
            self._set(state="failed", message=f"任务失败：{e}")
        finally:
            self._set(finished_at=time.time())
            self._stop.clear()
            self._start_next()          # 有排队任务就自动接着跑

    def stop(self) -> None:
        if self._task.get("state") == "running":
            self._stop.set()
            self._set(message="正在停止…")
        with self._lock:
            self._queue.clear()         # 「停止」也清掉排队中的任务

    # ------------------------------------------------------------------ 任务
    def start_sync(self, game: str = "wuwa") -> None:
        if game not in GAME_IDS:
            game = "wuwa"
        self._start("sync", f"同步 {GAME_LABELS.get(game, game)} Mod 列表",
                    lambda: self._sync_worker(game))

    def start_sync_all(self, games: list[str] | None = None) -> None:
        """四个游戏的 GameBanana Mod 列表并行同步（各游戏一个子 TaskManager）。"""
        seq = [g for g in (games or list(GAME_IDS)) if g in GAME_IDS] or list(GAME_IDS)
        self._start("sync_all", "同步所选游戏 Mod 列表（并行）",
                    lambda: self._sync_all_worker(seq))

    def _sync_all_worker(self, games: list[str]) -> None:
        subs = {}
        for game in games:
            sub = TaskManager(self.store,
                              GameBananaClient(min_interval=self.client.min_interval),
                              self.nexus_factory)
            subs[game] = sub
        for game in games:
            subs[game].start_sync(game)
        while True:
            if self._stop.is_set():
                for sub in subs.values():
                    sub.stop()
            states = {g: s.status() for g, s in subs.items()}
            total = sum(int(st.get("total") or 0) for st in states.values())
            done = sum(int(st.get("done") or 0) for st in states.values())
            pages_total = sum(int(st.get("pages_total") or 0) for st in states.values())
            pages_done = sum(int(st.get("pages_done") or 0) for st in states.values())
            page_rate = sum(float(st.get("page_rate") or 0) for st in states.values()
                            if st.get("state") == "running")
            parts = []
            for g in games:
                st = states[g]
                sdone, stotal = int(st.get("done") or 0), int(st.get("total") or 0)
                item = f"{GAME_LABELS.get(g, g)} {sdone}/{stotal}"
                if st.get("pages_total") and sdone < stotal:
                    item += f"（页 {int(st.get('pages_done') or 0)}/{int(st.get('pages_total') or 0)}）"
                parts.append(item)
            self._set(total=total, done=done, pages_total=pages_total, pages_done=pages_done,
                      page_rate=page_rate,
                      message="所选游戏同步中：" + " · ".join(parts))
            if all(st.get("state") != "running" for st in states.values()):
                break
            time.sleep(1)
        ok = sum(1 for st in states.values() if st.get("state") == "done")
        fail = len(games) - ok
        if not self._stop.is_set():
            latest = sum(1 for st in states.values() if "已是最新" in str(st.get("message") or ""))
            if ok == len(games) and latest == len(games):
                self._set(total=len(games), done=len(games), ok=ok, fail=fail,
                          message=f"所选游戏已是最新（{len(games)}/{len(games)}），没有新增或变更")
            else:
                extra = f"，其中 {latest} 个已是最新" if latest else ""
                self._set(total=len(games), done=len(games), ok=ok, fail=fail,
                          message=f"所选游戏同步完成：成功 {ok}/{len(games)}" + (f"，失败 {fail}" if fail else "") + extra)

    def start_daily_sync(self, gb_games: list[str], nx_games: list[str],
                         md_games: list[str] | None = None) -> None:
        """每日自动同步：所选游戏的 Mod 列表 + Nexus 列表 + 模序列表全部并行。"""
        gb = [g for g in (gb_games or []) if g in GAME_IDS]
        nx = [g for g in (nx_games or []) if g in GAME_DOMAINS]
        md = [g for g in (md_games or []) if g in MODULUS_GAME_IDS]
        if not gb and not nx and not md:
            return
        self._start("daily_sync", "每日自动同步（全部游戏并行）",
                    lambda: self._daily_sync_worker(gb, nx, md))

    def _daily_sync_worker(self, gb: list[str], nx: list[str], md: list[str] | None = None) -> None:
        subs: list[tuple[str, "TaskManager"]] = []
        for g in gb:
            t = TaskManager(self.store,
                            GameBananaClient(min_interval=self.client.min_interval),
                            self.nexus_factory)
            t.start_sync(g)
            subs.append((f"{GAME_LABELS.get(g, g)} Mod", t))
        for g in nx:
            t = TaskManager(self.store, self.client, self.nexus_factory)
            t.start_nexus_sync(g)
            subs.append((f"{GAME_LABELS.get(g, g)} Nexus", t))
        if md:
            t = TaskManager(self.store, self.client, self.nexus_factory)
            t.start_modulus_sync(md)
            subs.append((f"模序（{len(md)} 个游戏）", t))
        while True:
            if self._stop.is_set():
                for _, t in subs:
                    t.stop()
            states = [(lab, t.status()) for lab, t in subs]
            total = sum(int(st.get("total") or 0) for _, st in states)
            done = sum(int(st.get("done") or 0) for _, st in states)
            parts = []
            for lab, st in states:
                item = f"{lab} {int(st.get('done') or 0)}/{int(st.get('total') or 0)}"
                if st.get("pages_total") and int(st.get("done") or 0) < int(st.get("total") or 0):
                    item += f"（页 {int(st.get('pages_done') or 0)}/{int(st.get('pages_total') or 0)}）"
                parts.append(item)
            self._set(total=total, done=done, message="每日自动同步中：" + " · ".join(parts))
            if all(st.get("state") != "running" for _, st in states):
                break
            time.sleep(1)
        ok = sum(1 for _, st in states if st.get("state") == "done")
        fail = len(states) - ok
        if not self._stop.is_set():
            self._set(total=len(states), done=len(states), ok=ok, fail=fail,
                      message=f"每日自动同步完成：成功 {ok}/{len(states)}" + (f"，失败 {fail}" if fail else ""))

    def start_links_all(self, ids_by_game: dict[str, list[int]]) -> None:
        """全部游戏的 GameBanana 下载链接同时并行抓取（每游戏一个子 TaskManager）。"""
        seq = [(g, ids) for g, ids in ids_by_game.items() if ids]
        if not seq:
            return
        self._start("links_all", f"抓取所选游戏下载链接（{len(seq)} 个游戏，并行）",
                    lambda: self._links_all_worker(seq))

    def _links_all_worker(self, seq: list[tuple[str, list[int]]]) -> None:
        subs = {}
        for game, ids in seq:
            sub = TaskManager(self.store,
                              GameBananaClient(min_interval=self.client.min_interval),
                              self.nexus_factory)
            subs[game] = (sub, ids)
        for game, (sub, ids) in subs.items():
            sub.start_links(ids)
        while True:
            if self._stop.is_set():
                for sub, _ in subs.values():
                    sub.stop()
            states = {g: s.status() for g, (s, _) in subs.items()}
            total = sum(int(st.get("total") or 0) for st in states.values())
            done = sum(int(st.get("done") or 0) for st in states.values())
            ok = sum(int(st.get("ok") or 0) for st in states.values())
            fail = sum(int(st.get("fail") or 0) for st in states.values())
            parts = [f"{GAME_LABELS.get(g, g)} {states[g].get('done', 0)}/{states[g].get('total', 0)}"
                     for g in states]
            self._set(total=total, done=done, ok=ok, fail=fail,
                      message="所选游戏抓取中：" + " · ".join(parts))
            if all(st.get("state") != "running" for st in states.values()):
                break
            time.sleep(1)
        if not self._stop.is_set():
            self._set(total=total, done=done, ok=ok, fail=fail,
                      message=f"所选游戏抓取完成：成功 {ok}/{total}" + (f"，失败 {fail}" if fail else ""))

    def start_links(self, ids: list[int]) -> None:
        self._start("links", f"抓取 {len(ids)} 个 Mod 的下载链接",
                    lambda: self._links_worker(ids))

    def _fetch_threads(self) -> int:
        """0=自动探测最优线程数；1-10=手动固定。"""
        try:
            v = int(float(self.store.get_meta("fetch_threads") or 0))
        except (TypeError, ValueError, OverflowError):
            v = 0
        return max(0, min(10, v))

    def _sync_worker(self, game: str = "wuwa") -> None:
        """并行分页同步：线程数自动探测（起步 2，每连接吞吐仍高则增至 6）或手动固定。

        增量优化：先只拉第 1 页。若本地已有上次同步时间，且第 1 页最晚的
        `updated_ts` 都没有超过它，说明全站没有新增/变更 —— 直接结束，
        省掉后面几十页的网络请求（每日自动同步最常见的情况）。
        """
        setting = self._fetch_threads()
        auto = setting == 0
        start_n, cap = (2, 6) if auto else (max(1, min(6, setting)), min(6, setting))
        gid = GAME_IDS.get(game, GAME_ID)
        _sfx = "" if game == "wuwa" else ("__" + game)
        recs, total = self.client.list_mods(1, PAGE_SIZE, game_id=gid)
        if recs:
            self.store.upsert_mods(recs, game)
        done = len(recs)
        self._set(total=total, done=done, message=f"共 {total} 条，开始同步…")
        pages_total = (total + PAGE_SIZE - 1) // PAGE_SIZE
        self._set(pages_total=pages_total, pages_done=1, page_rate=0)

        # ---------- 增量判定：第 1 页是否全为旧数据 ----------
        try:
            last_sync = int(float(self.store.get_meta("last_sync_ts" + _sfx) or 0))
        except (TypeError, ValueError, OverflowError):
            last_sync = 0
        try:
            local_count = self.store.count_mods(game)
        except Exception:  # noqa: BLE001
            local_count = 0
        if last_sync and recs and not self._stop.is_set():
            newest = max(int(r.get("updated_ts") or 0) for r in recs)
            if newest <= last_sync and local_count >= total:
                self.store.set_meta("last_sync_ts" + _sfx, str(int(time.time())))
                self.store.set_meta("total_count" + _sfx, str(total))
                self._set(done=done, pages_done=pages_total, message=(
                    f"已是最新：站点 {total} 条、本地 {local_count} 条，没有新增或变更"
                    f"（上次同步 {time.strftime('%m-%d %H:%M', time.localtime(last_sync))}）"))
                return

        if self._stop.is_set() or done >= total or pages_total <= 1:
            if not self._stop.is_set():
                self.store.set_meta("last_sync_ts" + _sfx, str(int(time.time())))
                self.store.set_meta("total_count" + _sfx, str(total))
            self._set(done=done, pages_done=pages_total, message=f"已同步 {done}/{total} 条")
            return
        q: "_queue.Queue[int]" = _queue.Queue()
        for pg in range(2, pages_total + 1):
            q.put(pg)
        lock = threading.Lock()
        counters = {"recs": done, "pages": 0}
        threads: list[threading.Thread] = []

        def work() -> None:
            # 同步分页请求缩短超时/重试：站点偶发 5xx 时，最后几页不应把整个任务拖住几分钟。
            client = GameBananaClient(min_interval=max(0.5, self.client.min_interval),
                                      timeout=15.0, max_retries=1)
            while not self._stop.is_set():
                try:
                    pg = q.get_nowait()
                except _queue.Empty:
                    return
                try:
                    recs, _ = client.list_mods(pg, PAGE_SIZE, game_id=gid)
                    if recs:
                        self.store.upsert_mods(recs, game)
                    with lock:
                        counters["recs"] += len(recs)
                except Exception:  # noqa: BLE001  单页失败不中断，用户重跑同步可补
                    with lock:
                        counters["fail_pages"] = counters.get("fail_pages", 0) + 1
                finally:
                    with lock:
                        counters["pages"] += 1
                    q.task_done()

        def spawn() -> None:
            t = threading.Thread(target=work, daemon=True)
            threads.append(t)
            t.start()

        for _ in range(start_n):
            spawn()
        expected = pages_total - 1
        last_t, last_pages = time.time(), 0
        growing = True
        rate_before_growth = None
        ticks_since_growth = 99
        while True:
            time.sleep(4.0 if auto else 1.0)
            if self._stop.is_set():
                break
            with lock:
                done, pages = counters["recs"], counters["pages"]
            alive = sum(1 for t in threads if t.is_alive())
            rate = (pages - last_pages) / max(0.1, time.time() - last_t)
            # 自动探测：每 4 秒评判——速率没有暴跌（<60%）就继续铺线程，真饱和才停止
            if auto and growing:
                ticks_since_growth += 1
                if alive < cap and q.unfinished_tasks > 0:
                    if ticks_since_growth >= 1:
                        if rate_before_growth is None or rate >= rate_before_growth * 0.6:
                            step = 2 if (rate_before_growth is not None and rate >= rate_before_growth * 1.3) else 1
                            rate_before_growth = rate
                            ticks_since_growth = 0
                            for _ in range(min(step, cap - alive)):
                                if q.unfinished_tasks > 0:
                                    spawn(); alive += 1
                        else:
                            growing = False
            last_t, last_pages = time.time(), pages
            pages_done = min(pages_total, 1 + pages)
            self._set(done=done, pages_done=pages_done, page_rate=rate,
                      message=(f"已同步 {done}/{total} 条（页 {pages_done}/{pages_total}，"
                               f"{alive} 个分页线程{'·自动' if auto else ''}）"))
            if pages >= expected or done >= total:
                break
        if not self._stop.is_set():
            with lock:
                pages_done = min(pages_total, 1 + counters["pages"])
            if pages_done >= pages_total and done < total:
                self._set(pages_done=pages_total,
                          message=(f"分页已取完（{pages_total}/{pages_total} 页），"
                                   f"正在重试失败页：{done}/{total} 条"))
        for t in threads:
            t.join(timeout=5)
        with lock:
            done = counters["recs"]
        if not self._stop.is_set() and done >= total:
            self.store.set_meta("last_sync_ts" + _sfx, str(int(time.time())))
            self.store.set_meta("total_count" + _sfx, str(total))
        bad = counters.get("fail_pages", 0)
        if bad:
            self._set(done=done, message=(
                f"同步了 {done}/{total} 条，但有 {bad} 页失败（网络或站点限流），"
                f"已同步的部分已保存，可稍后重试补齐"))
        else:
            self._set(done=done, message=f"同步完成：{done}/{total} 条")

    # ------------------------------------------------------------------ Nexus
    def start_nexus_sync(self, game: str = "wuwa") -> None:
        self._start("nexus_sync", f"同步 {GAME_LABELS.get(game, game)} Nexus Mod 列表",
                    lambda: self._nexus_sync_worker(game))

    def start_nexus_files(self, ids: list[int], game: str = "wuwa") -> None:
        self._start("nexus_files", f"抓取 {len(ids)} 个 Nexus Mod 的文件信息",
                    lambda: self._nexus_files_worker(ids, game))

    def _nexus(self, game: str = "wuwa"):
        if self.nexus_factory is None:
            raise RuntimeError("Nexus 模块未启用")
        return self.nexus_factory(game)

    def start_nexus_sync_all(self, games: list[str] | None = None) -> None:
        """所选游戏的 Nexus Mod 列表并行同步。"""
        valid = [g for g in GAME_IDS if g in GAME_DOMAINS]
        seq = [g for g in (games or valid) if g in valid] or valid
        self._start("nexus_sync_all", f"同步所选游戏 Nexus 列表（{len(seq)} 个，并行）",
                    lambda: self._nexus_sync_all_worker(seq))

    def _nexus_sync_all_worker(self, games: list[str]) -> None:
        subs = {g: TaskManager(self.store, self.client, self.nexus_factory) for g in games}
        for g in games:
            subs[g].start_nexus_sync(g)
        while True:
            if self._stop.is_set():
                for sub in subs.values():
                    sub.stop()
            states = {g: s.status() for g, s in subs.items()}
            total = sum(int(st.get("total") or 0) for st in states.values())
            done = sum(int(st.get("done") or 0) for st in states.values())
            parts = [f"{GAME_LABELS.get(g, g)} {states[g].get('done', 0)}/{states[g].get('total', 0)}"
                     for g in games]
            self._set(total=total, done=done, message="所选游戏 Nexus 同步中：" + " · ".join(parts))
            if all(st.get("state") != "running" for st in states.values()):
                break
            time.sleep(1)
        ok = sum(1 for st in states.values() if st.get("state") == "done")
        fail = len(games) - ok
        if not self._stop.is_set():
            self._set(total=len(games), done=len(games), ok=ok, fail=fail,
                      message=f"所选游戏 Nexus 同步完成：成功 {ok}/{len(games)}" + (f"，失败 {fail}" if fail else ""))

    def start_nexus_files_all(self, ids_by_game: dict[str, list[int]]) -> None:
        """所选游戏的 Nexus 文件信息同时并行抓取。"""
        seq = [(g, ids) for g, ids in ids_by_game.items() if ids and g in GAME_DOMAINS]
        if not seq:
            return
        self._start("nexus_files_all", f"抓取所选游戏 Nexus 文件信息（{len(seq)} 个，并行）",
                    lambda: self._nexus_files_all_worker(seq))

    def _nexus_files_all_worker(self, seq: list[tuple[str, list[int]]]) -> None:
        subs = {}
        for game, ids in seq:
            sub = TaskManager(self.store, self.client, self.nexus_factory)
            subs[game] = (sub, ids)
        for game, (sub, ids) in subs.items():
            sub.start_nexus_files(ids, game)
        while True:
            if self._stop.is_set():
                for sub, _ in subs.values():
                    sub.stop()
            states = {g: s.status() for g, (s, _) in subs.items()}
            total = sum(int(st.get("total") or 0) for st in states.values())
            done = sum(int(st.get("done") or 0) for st in states.values())
            ok = sum(int(st.get("ok") or 0) for st in states.values())
            fail = sum(int(st.get("fail") or 0) for st in states.values())
            parts = [f"{GAME_LABELS.get(g, g)} {states[g].get('done', 0)}/{states[g].get('total', 0)}"
                     for g in states]
            self._set(total=total, done=done, ok=ok, fail=fail,
                      message="所选游戏 Nexus 文件信息抓取中：" + " · ".join(parts))
            if all(st.get("state") != "running" for st in states.values()):
                break
            time.sleep(1)
        if not self._stop.is_set():
            self._set(total=total, done=done, ok=ok, fail=fail,
                      message=f"所选游戏 Nexus 文件信息抓取完成：成功 {ok}/{total}" + (f"，失败 {fail}" if fail else ""))

    def _nexus_sync_worker(self, game: str = "wuwa") -> None:
        nx = self._nexus(game)
        self._set(message="正在读取 Nexus 列表…", total=0)
        recs, total = nx.list_mods()
        if self._stop.is_set():
            return
        self._set(total=max(total, len(recs)), message=f"共 {total} 个，写入本地…")
        self.store.nexus_upsert(recs, game)
        self._set(done=len(recs), message=f"已同步 {len(recs)}/{total} 个 Mod")
        if not self._stop.is_set():
            self.store.set_meta("nexus_last_sync" + ("" if game == "wuwa" else "__" + game), str(int(time.time())))
            info = getattr(nx, "rate_info", {})
            if info:
                self.store.set_meta("nexus_rate_info", json.dumps(info, ensure_ascii=False))

    def _nexus_files_worker(self, ids: list[int], game: str = "wuwa") -> None:
        nx = self._nexus(game)
        total, ok, fail = len(ids), 0, 0
        self._set(total=total, message=f"共 {total} 个，开始抓取…")
        for i, mid in enumerate(ids, 1):
            if self._stop.is_set():
                break
            try:
                files = nx.mod_files(mid)
                self.store.nexus_set_files(mid, files, game)
                ok += 1
            except Exception as e:  # noqa: BLE001 —— 逐条记录失败，不中断整体
                self.store.nexus_set_error(mid, str(e), game)
                fail += 1
            self._set(done=i, ok=ok, fail=fail, current=str(mid),
                      message=f"已处理 {i}/{total}（成功 {ok}，失败 {fail}）")

    def _links_worker(self, ids: list[int]) -> None:
        """多线程抓取：线程数自动探测（起步 2，每连接吞吐仍高则增至 8）或手动固定（1-10）。"""
        total = len(ids)
        setting = self._fetch_threads()
        auto = setting == 0 and total >= 10
        if (not auto and setting <= 1) or total < 10:
            self._links_worker_single(ids)
            return
        cap = 8 if auto else min(10, setting)
        start_n = 2 if auto else min(setting, total)
        q: "_queue.Queue[int]" = _queue.Queue()
        for mid in ids:
            q.put(mid)
        counters = {"done": 0, "ok": 0, "fail": 0}
        failed_ids: list[int] = []
        lock = threading.Lock()

        def fetch_one(client, mid) -> bool:
            """抓单个 Mod 的文件信息：轻量接口优先，空/异常退回完整详情。"""
            try:
                try:
                    detail = client.mod_files(mid)      # 轻量接口（1KB）
                    if not (detail.get("files") or []):
                        detail = client.mod_detail(mid)  # 空结果退回完整详情
                except Exception:  # noqa: BLE001
                    detail = client.mod_detail(mid)      # 轻量接口不可用退回
                self.store.set_detail(detail)
                return True
            except Exception as e:  # noqa: BLE001  GBError 与其它异常一视同仁
                self.store.set_error(mid, str(e))
                return False

        def work() -> None:
            client = GameBananaClient(min_interval=self.client.min_interval)
            while not self._stop.is_set():
                try:
                    mid = q.get_nowait()
                except _queue.Empty:
                    return
                ok = fetch_one(client, mid)
                with lock:
                    counters["done"] += 1
                    counters["ok" if ok else "fail"] += 1
                    if not ok:
                        failed_ids.append(mid)

        threads: list[threading.Thread] = []

        def spawn() -> None:
            t = threading.Thread(target=work, daemon=True)
            threads.append(t)
            t.start()

        for _ in range(start_n):
            spawn()
        mode = "自动探测" if auto else "手动"
        self._set(total=total, message=f"共 {total} 个，{start_n} 线程抓取（{mode}）…")
        last_t, last_done = time.time(), 0
        peak = start_n
        rate_before_growth = None      # 上次加线程时的速率（用于对比加线程是否有效）
        ticks_since_growth = 99
        growing = True                 # 加线程不再提速后停止增长
        window = 3.0 if auto else 1.0
        while True:
            time.sleep(window)
            if self._stop.is_set():
                break
            with lock:
                d = dict(counters)
            alive = sum(1 for t in threads if t.is_alive())
            rate = (d["done"] - last_done) / max(0.1, time.time() - last_t)
            # 自动探测：每 3 秒评判——速率没有暴跌（<60%）就继续铺线程（明显提速一次加 2），
            # 只有加线程导致速率真饱和（暴跌）才停止
            if auto and growing:
                ticks_since_growth += 1
                if alive < cap and q.unfinished_tasks > 0:
                    if ticks_since_growth >= 1:
                        if rate_before_growth is None or rate >= rate_before_growth * 0.6:
                            step = 2 if (rate_before_growth is not None and rate >= rate_before_growth * 1.3) else 1
                            rate_before_growth = rate
                            ticks_since_growth = 0
                            for _ in range(min(step, cap - alive)):
                                if q.unfinished_tasks > 0:
                                    spawn(); alive += 1; peak = max(peak, alive)
                        else:
                            growing = False
            peak = max(peak, alive)
            self._set(done=d["done"], ok=d["ok"], fail=d["fail"], current=str(d["done"]),
                      message=f"已处理 {d['done']}/{total}（成功 {d['ok']}，失败 {d['fail']}，{alive} 线程·{mode}）")
            last_t, last_done = time.time(), d["done"]
            if d["done"] >= total or (q.unfinished_tasks == 0 and alive == 0):
                break
        for t in threads:
            t.join(timeout=3)
        with lock:
            d = dict(counters)
            retry_list = list(failed_ids)

        # ---------- 失败重试一轮（网络抖动/临时 5xx 很常见，隔 1.5s 再试一次即可救回） ----------
        if retry_list and not self._stop.is_set():
            self._set(done=d["done"], ok=d["ok"], fail=d["fail"],
                      message=f"重试 {len(retry_list)} 个失败项…")
            client = GameBananaClient(min_interval=self.client.min_interval)
            recovered = 0
            for i, mid in enumerate(retry_list, 1):
                if self._stop.is_set():
                    break
                time.sleep(1.5)
                if fetch_one(client, mid):
                    recovered += 1
                self._set(message=f"重试中 {i}/{len(retry_list)}（已救回 {recovered}）")
            if recovered:
                with lock:
                    counters["ok"] += recovered
                    counters["fail"] = max(0, counters["fail"] - recovered)
                d = dict(counters)

        self._set(done=d["done"], ok=d["ok"], fail=d["fail"],
                  message=f"抓取结束（成功 {d['ok']}，失败 {d['fail']}，峰值 {peak} 线程）")

    def _links_worker_single(self, ids: list[int]) -> None:
        total, ok, fail = len(ids), 0, 0
        failed: list[int] = []
        self._set(total=total, message=f"共 {total} 个，开始抓取…")
        for i, mid in enumerate(ids, 1):
            if self._stop.is_set():
                break
            try:
                detail = self.client.mod_detail(mid)
                self.store.set_detail(detail)
                ok += 1
            except GBError as e:
                self.store.set_error(mid, str(e))
                fail += 1
                failed.append(mid)
            except Exception as e:  # noqa: BLE001
                self.store.set_error(mid, str(e))
                fail += 1
                failed.append(mid)
            self._set(done=i, ok=ok, fail=fail, current=str(mid),
                      message=f"已处理 {i}/{total}（成功 {ok}，失败 {fail}）")
        # 失败重试一轮
        if failed and not self._stop.is_set():
            self._set(message=f"重试 {len(failed)} 个失败项…")
            for mid in list(failed):
                if self._stop.is_set():
                    break
                time.sleep(1.5)
                try:
                    self.store.set_detail(self.client.mod_detail(mid))
                    ok += 1
                    fail = max(0, fail - 1)
                except Exception as e:  # noqa: BLE001
                    self.store.set_error(mid, str(e))
            self._set(ok=ok, fail=fail)

    # ------------------------------------------------------------------ 模序 Modulus
    def start_modulus_sync(self, games: list[str] | None = None) -> None:
        """同步模序 Modulus 的 Mod 列表（按游戏）。"""
        seq = [g for g in (games or list(MODULUS_GAME_IDS)) if g in MODULUS_GAME_IDS] or list(MODULUS_GAME_IDS)
        self._start("modulus_sync", "同步模序 Mod 列表", lambda: self._modulus_sync_worker(seq))

    def _modulus_sync_worker(self, games: list[str]) -> None:
        """并发抓取模序：支持增量拉取，结果按完成顺序写库。"""
        from concurrent.futures import ThreadPoolExecutor, as_completed
        n_ok = n_fail = rows = 0
        total = len(games)
        done = 0
        self._set(total=total, done=0, message=f"正在并发同步模序：{total} 个游戏…")
        if not games:
            self._set(done=0, message="没有可同步的游戏")
            return
        workers = max(1, min(5, total))
        futures = {}
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="modulus") as ex:
            for g in games:
                sfx = "" if g == "wuwa" else ("__" + g)
                iso = self.store.get_meta("modulus_last_sync_iso" + sfx) or ""
                rev = self.store.get_meta("modulus_last_revision" + sfx) or ""
                since = ""
                if iso and rev:
                    try:
                        from datetime import datetime, timezone
                        dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
                        if dt.tzinfo is None:
                            dt = dt.replace(tzinfo=timezone.utc)
                        if time.time() - dt.timestamp() < 7 * 24 * 3600:
                            since = iso
                    except Exception:  # noqa: BLE001
                        since = ""
                futures[ex.submit(modulus_fetch_mods_state, g, since)] = (g, sfx, iso, rev)
            for fut in as_completed(futures):
                g, sfx, prev_iso, prev_rev = futures[fut]
                if self._stop.is_set():
                    fut.cancel()
                    continue
                try:
                    st = fut.result()
                    incremental = bool(st.get("incremental")) and bool(prev_rev) and                                   st.get("revision") == prev_rev and bool(prev_iso)
                    if incremental:
                        self.store.modulus_apply_delta(g, st["recs"], st["deleted_ids"])
                        rows += len(st["recs"])
                    else:
                        recs = st["recs"]
                        self.store.modulus_replace(g, recs)
                        rows += len(recs)
                    self.store.set_meta("modulus_last_sync_ts" + sfx, str(int(time.time())))
                    if st.get("sync_ts"):
                        self.store.set_meta("modulus_last_sync_iso" + sfx, st["sync_ts"])
                    if st.get("revision"):
                        self.store.set_meta("modulus_last_revision" + sfx, st["revision"])
                    n_ok += 1
                except Exception:  # noqa: BLE001
                    n_fail += 1
                done += 1
                self._set(done=done, ok=n_ok, fail=n_fail,
                          message=f"模序同步中 {done}/{total}：{GAME_LABELS.get(g, g)}")
        self._set(total=total, done=done, ok=n_ok, fail=n_fail,
                  message=f"模序同步完成：成功 {n_ok}/{total}" + (f"，失败 {n_fail}" if n_fail else "")
                          + f"，共 {rows} 条")
