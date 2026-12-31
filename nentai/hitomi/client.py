# Portions ported from Pupil (https://codeberg.org/pupil/Pupil), Copyright 2019 tom5079,
# Apache License 2.0. See NOTICE.
from __future__ import annotations

import asyncio
import re
import time
from collections.abc import Awaitable, Callable
from typing import TypeVar

import httpx

LTN = "https://ltn.gold-usergeneratedcontent.net"
TAG_INDEX = "https://tagindex.hitomi.la"
# TLS connections that name *.hitomi.la are reset on this server's network (SNI filtering seen
# 2026-11-27); the same origin also serves ltn.gold-usergeneratedcontent.net. Tag index requests
# therefore connect (and verify the certificate) as LTN and pick the virtual host with Host.
TAG_INDEX_HOST = "tagindex.hitomi.la"
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/130.0 Safari/537.36"
)

T = TypeVar("T")


class HitomiResponseError(IOError):
    def __init__(self, status: int, url: str) -> None:
        super().__init__(f"HTTP {status}")
        self.status = status
        self.url = url


async def retrying[T](read: Callable[[], Awaitable[T]], attempts: int = 3) -> T:
    """Retry reads cut mid-stream. An HTTP status is the server's answer, so it is not retried."""
    for attempt in range(attempts - 1):
        try:
            return await read()
        except HitomiResponseError:
            raise
        except (httpx.TransportError, httpx.DecodingError):
            await asyncio.sleep(0.2 * (2**attempt))
    return await read()


class Gg:
    """gg.js decides which image subdomain and path prefix a file hash maps to."""

    TTL = 60.0

    def __init__(self, client: HitomiClient) -> None:
        self._client = client
        self._lock = asyncio.Lock()
        self._at = 0.0
        self._default = 0
        self._map: dict[int, int] = {}
        self._b = ""

    @staticmethod
    def parse(js: str) -> tuple[int, dict[int, int], str]:
        default = int(re.search(r"var o = (\d)", js).group(1))  # type: ignore[union-attr]
        value = int(re.search(r"o = (\d); break;", js).group(1))  # type: ignore[union-attr]
        cases = {int(m): value for m in re.findall(r"case (\d+):", js)}
        b = re.search(r"b: '(.+)'", js).group(1)  # type: ignore[union-attr]
        return default, cases, b

    async def _refresh(self) -> None:
        async with self._lock:
            if self._b and time.monotonic() - self._at < self.TTL:
                return
            js = await self._client.get_text(f"{LTN}/gg.js")
            self._default, self._map, self._b = self.parse(js)
            self._at = time.monotonic()

    async def m(self, g: int) -> int:
        await self._refresh()
        return self._map.get(g, self._default)

    async def b(self) -> str:
        await self._refresh()
        return self._b

    @staticmethod
    def s(h: str) -> str:
        m = re.search(r"(..)(.)$", h)
        assert m
        return str(int(m.group(2) + m.group(1), 16))


class IndexVersion:
    """The b-tree index files are republished under a new version; one search must use one."""

    TTL = 600.0

    def __init__(self, client: HitomiClient, name: str) -> None:
        self._client = client
        self._name = name
        self._lock = asyncio.Lock()
        self._value: str | None = None
        self._at = 0.0

    async def get(self) -> str:
        async with self._lock:
            if self._value is None or time.monotonic() - self._at >= self.TTL:
                self._value = (
                    await self._client.get_text(
                        f"{LTN}/{self._name}/version?_={int(time.time() * 1000)}"
                    )
                ).strip()
                self._at = time.monotonic()
            return self._value


class HitomiClient:
    def __init__(self, http: httpx.AsyncClient | None = None) -> None:
        self.http = http or httpx.AsyncClient(
            headers={"User-Agent": USER_AGENT, "Referer": "https://hitomi.la/"},
            timeout=httpx.Timeout(20.0, connect=10.0),
            follow_redirects=True,
            http2=False,
            limits=httpx.Limits(max_connections=32, max_keepalive_connections=16),
        )
        self.gg = Gg(self)
        self.tag_index_version = IndexVersion(self, "tagindex")
        self.galleries_index_version = IndexVersion(self, "galleriesindex")

    async def aclose(self) -> None:
        await self.http.aclose()

    async def get(self, url: str, byte_range: tuple[int, int] | None = None) -> httpx.Response:
        headers = {}
        if url.startswith(TAG_INDEX + "/"):
            url = LTN + url[len(TAG_INDEX) :]
            headers["Host"] = TAG_INDEX_HOST
        if byte_range is not None:
            headers["Range"] = f"bytes={byte_range[0]}-{byte_range[1]}"
            headers["Accept-Encoding"] = "identity"
        resp = await self.http.get(url, headers=headers)
        if not resp.is_success:
            raise HitomiResponseError(resp.status_code, url)
        return resp

    async def get_text(self, url: str) -> str:
        async def read() -> str:
            return (await self.get(url)).text

        return await retrying(read)

    async def get_bytes(self, url: str, byte_range: tuple[int, int] | None = None) -> bytes:
        async def read() -> bytes:
            return (await self.get(url, byte_range)).content

        return await retrying(read)

    async def get_image(self, url: str, referer: str) -> httpx.Response:
        resp = await self.http.get(url, headers={"Referer": referer})
        if not resp.is_success:
            raise HitomiResponseError(resp.status_code, url)
        return resp
