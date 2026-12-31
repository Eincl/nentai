"""Server-side readahead: pages ahead of the reader and from the detail page land in the cache."""

import asyncio
import json
import time
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from test_app import Upstream

from nentai.app import Config, create_app
from nentai.hitomi.client import HitomiClient
from nentai.service import ImageCache, Library
from nentai.store import Store

GID = 50
PAGES = 12


def page_hash(i: int) -> str:
    return f"{i:061x}e31"


def gallery_js() -> str:
    return "var galleryinfo = " + json.dumps(
        {
            "title": "Long work",
            "type": "manga",
            "language": "japanese",
            "date": "2026-01-01 00:00:00-05",
            "tags": [],
            "files": [
                {"hash": page_hash(i), "name": f"{i}.jpg", "width": 800, "height": 1200}
                for i in range(PAGES)
            ],
            "related": [],
        }
    )


class LongUpstream(Upstream):
    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == f"/galleries/{GID}.js":
            self.requests.append(request)
            return httpx.Response(200, text=gallery_js())
        return super().__call__(request)

    def fetched_pages(self) -> list[int]:
        """Page indexes whose full image was requested, in request order."""
        hashes = {page_hash(i): i for i in range(PAGES)}
        return [
            hashes[r.url.path.rsplit("/", 1)[-1].removesuffix(".webp")]
            for r in self.requests
            if r.url.host.startswith("w") and r.url.path.endswith(".webp")
        ]


def wait_pages(up: LongUpstream, want: set[int], timeout: float = 5.0) -> list[int]:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        got = up.fetched_pages()
        if want <= set(got):
            return got
        time.sleep(0.02)
    return up.fetched_pages()


@pytest.fixture
def upstream() -> LongUpstream:
    return LongUpstream()


@pytest.fixture
def client(
    tmp_path: Path, upstream: LongUpstream, monkeypatch: pytest.MonkeyPatch
) -> Iterator[TestClient]:
    monkeypatch.setenv("NENTAI_DATA", str(tmp_path))
    monkeypatch.setenv("NENTAI_BACKGROUND", "0")
    monkeypatch.setenv("NENTAI_READAHEAD_PAGES", "3")
    monkeypatch.setenv("NENTAI_DETAIL_PREFETCH_PAGES", "2")
    hc = HitomiClient(httpx.AsyncClient(transport=httpx.MockTransport(upstream)))
    with TestClient(create_app(Config(), hc)) as c:
        yield c


def test_page_request_reads_ahead(client: TestClient, upstream: LongUpstream) -> None:
    assert client.get(f"/api/galleries/{GID}/pages/0").status_code == 200
    got = wait_pages(upstream, {0, 1, 2, 3})
    assert sorted(got) == [0, 1, 2, 3]

    # the next page is already cached; the window moves on by one
    assert client.get(f"/api/galleries/{GID}/pages/1").status_code == 200
    got = wait_pages(upstream, {4})
    assert sorted(got) == [0, 1, 2, 3, 4]


def test_detail_prefetches_from_reading_position(
    client: TestClient, upstream: LongUpstream
) -> None:
    client.get(f"/api/galleries/{GID}")
    assert sorted(wait_pages(upstream, {0, 1})) == [0, 1]

    client.put(f"/api/galleries/{GID}/progress", json={"page": 6, "pages": PAGES})
    client.get(f"/api/galleries/{GID}")
    assert sorted(wait_pages(upstream, {6, 7})) == [0, 1, 6, 7]


def test_readahead_off(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    up = LongUpstream()
    monkeypatch.setenv("NENTAI_DATA", str(tmp_path))
    monkeypatch.setenv("NENTAI_BACKGROUND", "0")
    monkeypatch.setenv("NENTAI_READAHEAD_PAGES", "0")
    monkeypatch.setenv("NENTAI_DETAIL_PREFETCH_PAGES", "0")
    hc = HitomiClient(httpx.AsyncClient(transport=httpx.MockTransport(up)))
    with TestClient(create_app(Config(), hc)) as c:
        c.get(f"/api/galleries/{GID}")
        assert c.get(f"/api/galleries/{GID}/pages/0").status_code == 200
        time.sleep(0.2)
    assert up.fetched_pages() == [0]


def test_jump_drops_stale_window(tmp_path: Path) -> None:
    up = LongUpstream()

    async def run() -> list[int]:
        hc = HitomiClient(httpx.AsyncClient(transport=httpx.MockTransport(up)))
        store = Store(tmp_path / "db.sqlite3")
        lib = Library(hc, store, ImageCache(tmp_path / "cache", 1 << 30), 8, 1)
        try:
            g = await lib.gallery(GID)
            lib.readahead(g, 0, 5)
            lib.readahead(g, 8, 2)  # the reader jumped before anything was fetched
            await asyncio.gather(*lib._ahead_tasks)
            return up.fetched_pages()
        finally:
            await lib.aclose()
            await hc.aclose()
            store.close()

    assert sorted(asyncio.run(run())) == [8, 9]
