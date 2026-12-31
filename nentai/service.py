"""Search, gallery info and image fetching on top of the hitomi client, with caching."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import time
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

from . import query as q
from .hitomi.client import HitomiClient, HitomiResponseError
from .hitomi.gallery import Gallery, fetch_gallery, image_url, reader_referer, thumbnail_url
from .hitomi.search import (
    IDS,
    SearchArgs,
    SortMode,
    all_ids,
    ids_for_term,
    nozomi_page,
    suggestions,
)
from .store import Store

log = logging.getLogger(__name__)

GALLERY_TTL = 30 * 86400
SEARCH_TTL = 600.0
TERM_TTL = 600.0


class TTLCache[K, V]:
    def __init__(self, maxsize: int, ttl: float) -> None:
        self.maxsize = maxsize
        self.ttl = ttl
        self._d: OrderedDict[K, tuple[float, V]] = OrderedDict()

    def get(self, key: K) -> V | None:
        item = self._d.get(key)
        if item is None:
            return None
        at, value = item
        if time.monotonic() - at > self.ttl:
            del self._d[key]
            return None
        self._d.move_to_end(key)
        return value

    def put(self, key: K, value: V) -> None:
        self._d[key] = (time.monotonic(), value)
        self._d.move_to_end(key)
        while len(self._d) > self.maxsize:
            self._d.popitem(last=False)

    def pop(self, key: K) -> None:
        self._d.pop(key, None)

    def clear(self) -> None:
        self._d.clear()


class Coalesce[K, V]:
    """Concurrent requests for the same key share one in-flight fetch."""

    def __init__(self) -> None:
        self._inflight: dict[K, asyncio.Future[V]] = {}

    async def run(self, key: K, factory: Any) -> V:
        fut = self._inflight.get(key)
        if fut is not None:
            return await asyncio.shield(fut)
        fut = asyncio.get_running_loop().create_future()
        self._inflight[key] = fut
        try:
            value = await factory()
            fut.set_result(value)
            return value
        except BaseException as e:
            fut.set_exception(e)
            fut.exception()  # mark retrieved
            raise
        finally:
            del self._inflight[key]


@dataclass
class Page:
    ids: list[int]
    total: int
    query: str


class ImageError(Exception):
    def __init__(self, status: int) -> None:
        super().__init__(f"upstream {status}")
        self.status = status


class ImageCache:
    def __init__(self, root: Path, max_bytes: int) -> None:
        self.root = root
        self.max_bytes = max_bytes
        root.mkdir(parents=True, exist_ok=True)

    def path(self, kind: str, key: str) -> Path:
        h = hashlib.sha256(f"{kind}:{key}".encode()).hexdigest()
        return self.root / h[:2] / f"{h}.webp"

    def read(self, p: Path) -> bytes | None:
        try:
            data = p.read_bytes()
        except FileNotFoundError:
            return None
        try:
            os.utime(p)
        except OSError:
            pass
        return data

    def write(self, p: Path, data: bytes) -> None:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(f".{os.getpid()}.{time.monotonic_ns()}.tmp")
        tmp.write_bytes(data)
        tmp.replace(p)

    def prune(self) -> tuple[int, int]:
        """Drop least recently used files until the cache fits. Returns (files removed, bytes now)."""
        files = []
        total = 0
        for p in self.root.glob("*/*"):
            try:
                st = p.stat()
            except FileNotFoundError:
                continue
            if p.suffix == ".tmp" and time.time() - st.st_mtime > 3600:
                p.unlink(missing_ok=True)
                continue
            files.append((st.st_mtime, st.st_size, p))
            total += st.st_size
        removed = 0
        if total > self.max_bytes:
            files.sort()
            target = int(self.max_bytes * 0.9)
            for _, size, p in files:
                if total <= target:
                    break
                p.unlink(missing_ok=True)
                total -= size
                removed += 1
        return removed, total


class Library:
    def __init__(
        self,
        client: HitomiClient,
        store: Store,
        images: ImageCache,
        upstream_concurrency: int = 8,
        readahead_concurrency: int = 3,
    ) -> None:
        self.client = client
        self.store = store
        self.images = images
        self._galleries: TTLCache[int, Gallery] = TTLCache(4000, 3600)
        self._searches: TTLCache[tuple[str, str], IDS] = TTLCache(24, SEARCH_TTL)
        self._terms: TTLCache[tuple[str, str], IDS] = TTLCache(64, TERM_TTL)
        self._gallery_fetch: Coalesce[int, Gallery] = Coalesce()
        self._search_fetch: Coalesce[tuple[str, str], IDS] = Coalesce()
        self._term_fetch: Coalesce[tuple[str, str], IDS] = Coalesce()
        self._image_fetch: Coalesce[str, bytes] = Coalesce()
        self._upstream = asyncio.Semaphore(upstream_concurrency)
        # Readahead gets its own, smaller limit so pages the reader is waiting for still find
        # free upstream slots.
        self._ahead_slots = asyncio.Semaphore(max(1, readahead_concurrency))
        self._ahead_tasks: set[asyncio.Task[None]] = set()
        self._ahead_keys: set[str] = set()
        self._ahead_window: dict[int, tuple[int, int]] = {}

    # galleries
    async def gallery(self, gid: int) -> Gallery:
        g = self._galleries.get(gid)
        if g is not None:
            return g
        cached = self.store.cached_gallery(gid, GALLERY_TTL)
        if cached is not None:
            g = Gallery.from_dict(cached)
            self._galleries.put(gid, g)
            return g

        async def load() -> Gallery:
            try:
                g = await fetch_gallery(self.client, gid)
            except HitomiResponseError:
                stale = self.store.stale_gallery(gid)
                if stale is None:
                    raise
                return Gallery.from_dict(stale)
            self.store.put_gallery(gid, g.to_dict())
            return g

        g = await self._gallery_fetch.run(gid, load)
        self._galleries.put(gid, g)
        return g

    async def summaries(self, ids: list[int]) -> list[dict[str, Any]]:
        async def one(gid: int) -> dict[str, Any]:
            try:
                return (await self.gallery(gid)).summary()
            except Exception as e:  # noqa: BLE001
                log.warning("gallery %s unavailable: %s", gid, e)
                return {"id": gid, "error": True}

        return list(await asyncio.gather(*(one(i) for i in ids)))

    # search
    def effective_query(self, text: str, use_defaults: bool = True) -> q.Query | None:
        parsed = q.parse(text)
        if not use_defaults:
            return parsed
        s = self.store.settings()
        return q.apply_defaults(parsed, s["languages"], s["banned_tags"])

    async def _term(self, tag: q.Tag, sort: SortMode, fresh: bool = False) -> IDS:
        key = (str(tag), sort.value)
        hit = None if fresh else self._terms.get(key)
        if hit is not None:
            return hit

        async def load() -> IDS:
            return await ids_for_term(self.client, str(tag), sort)

        ids = await self._term_fetch.run(key, load)
        self._terms.put(key, ids)
        return ids

    async def _all(self, sort: SortMode, fresh: bool = False) -> IDS:
        key = ("*", sort.value)
        hit = None if fresh else self._terms.get(key)
        if hit is not None:
            return hit

        async def load() -> IDS:
            return await all_ids(self.client, sort)

        ids = await self._term_fetch.run(key, load)
        self._terms.put(key, ids)
        return ids

    async def evaluate(self, query: q.Query | None, sort: SortMode, fresh: bool = False) -> IDS:
        """fresh skips the per-term cache, for a watch check that must see what arrived since."""
        if query is None:
            ids = await self._all(sort, fresh)
        else:
            lookup_sort = SortMode.DATE_ADDED if sort == SortMode.RANDOM else sort
            ids = await q.evaluate(
                query,
                lambda t: self._term(t, lookup_sort, fresh),
                lambda: self._all(lookup_sort, fresh),
            )
            if ids.size and sort != SortMode.RANDOM and q.needs_ranking(query):
                ids = q.ranked_by(ids, await self._all(sort, fresh))
        if sort == SortMode.RANDOM:
            ids = ids.copy()
            np.random.default_rng().shuffle(ids)
        return ids

    @staticmethod
    def _direct_nozomi(query: q.Query | None) -> SearchArgs | None:
        """A query that is one nozomi list as-is can be paged with range requests."""
        if query is None:
            return SearchArgs("all", "index", "all")
        if isinstance(query, q.Tag) and query.namespace:
            return SearchArgs.from_term(f"{query.namespace}:{query.tag}")
        return None

    async def search(
        self,
        text: str,
        sort: SortMode,
        offset: int,
        limit: int,
        use_defaults: bool = True,
        refresh: bool = False,
    ) -> Page:
        query = self.effective_query(text, use_defaults)
        qtext = q.to_text(query)
        direct = self._direct_nozomi(query)
        if direct is not None and sort != SortMode.RANDOM:
            try:
                ids, total = await nozomi_page(self.client, direct, sort, offset, limit)
            except HitomiResponseError as e:
                if e.status == 404:
                    return Page([], 0, qtext)
                if e.status != 416:
                    raise
                _, total = await nozomi_page(self.client, direct, sort, 0, 1)
                return Page([], total, qtext)
            return Page([int(i) for i in ids], total, qtext)

        key = (qtext, sort.value)
        if refresh:
            self._searches.pop(key)
        hit = self._searches.get(key)
        if hit is None:

            async def load() -> IDS:
                return await self.evaluate(query, sort)

            hit = await self._search_fetch.run(key, load)
            self._searches.put(key, hit)
        return Page([int(i) for i in hit[offset : offset + limit]], int(hit.size), qtext)

    async def suggest(self, text: str) -> list[dict[str, Any]]:
        return await suggestions(self.client, text)

    # images
    async def _fetch_image(self, url: str, referer: str) -> bytes:
        last = 0
        for attempt in range(3):
            async with self._upstream:
                try:
                    resp = await self.client.get_image(url, referer)
                    return resp.content
                except HitomiResponseError as e:
                    last = e.status
                    if e.status not in (429, 500, 502, 503, 504):
                        break
                except Exception as e:  # noqa: BLE001
                    log.info("image fetch failed: %s", type(e).__name__)
                    last = 502
            await asyncio.sleep(0.5 * (2**attempt))
        raise ImageError(last or 502)

    async def _cached_image(self, kind: str, gid: int, file_hash: str, url_factory: Any) -> bytes:
        path = self.images.path(kind, file_hash)
        data = self.images.read(path)
        if data is not None:
            return data

        async def load() -> bytes:
            url = await url_factory()
            data = await self._fetch_image(url, reader_referer(gid))
            self.images.write(path, data)
            return data

        return await self._image_fetch.run(f"{kind}:{file_hash}", load)

    async def page_image(self, gid: int, index: int, ahead: int = 0) -> bytes:
        g = await self.gallery(gid)
        if not 0 <= index < len(g.files):
            raise IndexError(index)
        if ahead:
            self.readahead(g, index + 1, ahead)
        f = g.files[index]
        return await self._cached_image("img", gid, f.hash, lambda: image_url(self.client, f))

    def readahead(self, g: Gallery, start: int, count: int) -> None:
        """Fetch pages start..start+count-1 into the image cache in the background.

        Only the latest window per gallery is kept: a queued page that falls outside it by the
        time a slot frees up (the reader jumped elsewhere) is skipped.
        """
        start = max(0, start)
        end = min(len(g.files), start + count)
        if start >= end:
            return
        self._ahead_window[g.id] = (start, end)
        if len(self._ahead_window) > 64:
            self._ahead_window.pop(next(iter(self._ahead_window)))
        for i in range(start, end):
            f = g.files[i]
            key = f"img:{f.hash}"
            if key in self._ahead_keys or self.images.path("img", f.hash).exists():
                continue
            self._ahead_keys.add(key)
            task = asyncio.create_task(self._ahead_one(g.id, i, f.hash, key))
            self._ahead_tasks.add(task)
            task.add_done_callback(self._ahead_tasks.discard)

    async def _ahead_one(self, gid: int, index: int, file_hash: str, key: str) -> None:
        try:
            async with self._ahead_slots:
                lo, hi = self._ahead_window.get(gid, (0, 0))
                if not lo <= index < hi:
                    return
                g = await self.gallery(gid)
                f = g.files[index]
                await self._cached_image("img", gid, file_hash, lambda: image_url(self.client, f))
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 - readahead is best effort
            log.debug("readahead %d/%d failed: %s", gid, index, type(e).__name__)
        finally:
            self._ahead_keys.discard(key)

    async def aclose(self) -> None:
        for t in list(self._ahead_tasks):
            t.cancel()
        await asyncio.gather(*self._ahead_tasks, return_exceptions=True)

    async def thumbnail(self, gid: int, index: int = 0, big: bool = True) -> bytes:
        g = await self.gallery(gid)
        if not 0 <= index < len(g.files):
            raise IndexError(index)
        f = g.files[index]
        kind = "tnb" if big else "tns"
        return await self._cached_image(
            kind, gid, f.hash, lambda: thumbnail_url(self.client, f, big)
        )

    # watches
    async def check_watch(self, query_text: str) -> list[int]:
        try:
            query = self.effective_query(query_text)
            ids = await self.evaluate(query, SortMode.DATE_ADDED, fresh=True)
        except Exception as e:  # noqa: BLE001
            log.warning("watch check failed: %s", type(e).__name__)
            self.store.watch_checked(query_text, [], error=type(e).__name__)
            return []
        return self.store.watch_checked(query_text, [int(i) for i in ids[:100]])

    async def check_all_watches(self) -> int:
        found = 0
        for w in self.store.watches():
            found += len(await self.check_watch(w["query"]))
        return found
