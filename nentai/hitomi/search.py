# Portions ported from Pupil (https://codeberg.org/pupil/Pupil), Copyright 2019 tom5079,
# Apache License 2.0. See NOTICE.
from __future__ import annotations

import hashlib
import json
import re
import struct
from dataclasses import dataclass
from enum import Enum
from urllib.parse import quote

import numpy as np

from .client import LTN, TAG_INDEX, HitomiClient, HitomiResponseError

MAX_NODE_SIZE = 464
B = 16
IDS = np.ndarray


class SortMode(str, Enum):
    DATE_ADDED = "date_added"
    DATE_PUBLISHED = "date_published"
    POPULAR_TODAY = "popular_today"
    POPULAR_WEEK = "popular_week"
    POPULAR_MONTH = "popular_month"
    POPULAR_YEAR = "popular_year"
    RANDOM = "random"

    @property
    def order_by(self) -> str:
        return "popular" if self.value.startswith("popular") else "date"

    @property
    def order_by_key(self) -> str:
        return {
            SortMode.DATE_ADDED: "added",
            SortMode.RANDOM: "added",
            SortMode.DATE_PUBLISHED: "published",
            SortMode.POPULAR_TODAY: "today",
            SortMode.POPULAR_WEEK: "week",
            SortMode.POPULAR_MONTH: "month",
            SortMode.POPULAR_YEAR: "year",
        }[self]

    @property
    def plain(self) -> bool:
        return self in (SortMode.DATE_ADDED, SortMode.RANDOM)


@dataclass(frozen=True)
class SearchArgs:
    area: str
    tag: str
    language: str

    @staticmethod
    def from_term(term: str) -> SearchArgs | None:
        if ":" not in term:
            return None
        left, right = term.split(":", 1)
        if left in ("male", "female"):
            return SearchArgs("tag", term, "all")
        if left == "language":
            return SearchArgs("all", "index", right)
        return SearchArgs(left, right, "all")


def nozomi_url(args: SearchArgs, sort: SortMode) -> str:
    tag = quote(args.tag, safe=":")
    lang = quote(args.language)
    if not sort.plain:
        if args.area == "all":
            return f"{LTN}/n/{sort.order_by}/{sort.order_by_key}-{lang}.nozomi"
        return f"{LTN}/n/{args.area}/{sort.order_by}/{sort.order_by_key}/{tag}-{lang}.nozomi"
    if args.area == "all":
        return f"{LTN}/n/{tag}-{lang}.nozomi"
    return f"{LTN}/n/{args.area}/{tag}-{lang}.nozomi"


def decode_ids(data: bytes) -> IDS:
    return np.frombuffer(data[: len(data) // 4 * 4], dtype=">i4").astype(np.int32)


async def ids_from_nozomi(client: HitomiClient, args: SearchArgs, sort: SortMode) -> IDS:
    return decode_ids(await client.get_bytes(nozomi_url(args, sort)))


async def nozomi_page(
    client: HitomiClient, args: SearchArgs, sort: SortMode, start: int, count: int
) -> tuple[IDS, int]:
    """A slice of a nozomi file without downloading it whole, plus the file's total id count."""
    url = nozomi_url(args, sort)
    resp = await client.get(url, (start * 4, (start + count) * 4 - 1))
    total = 0
    cr = resp.headers.get("Content-Range")
    if cr:
        m = re.search(r"/(\d+)$", cr)
        if m:
            total = int(m.group(1)) // 4
    elif resp.status_code == 200:
        ids = decode_ids(resp.content)
        return ids[start : start + count], len(ids)
    return decode_ids(resp.content), total


def hash_term(term: str) -> bytes:
    return hashlib.sha256(term.encode()).digest()[:4]


@dataclass
class Node:
    keys: list[bytes]
    datas: list[tuple[int, int]]
    sub_node_addresses: list[int]


def decode_node(data: bytes) -> Node:
    pos = 0

    def read(fmt: str) -> int:
        nonlocal pos
        (v,) = struct.unpack_from(fmt, data, pos)
        pos += struct.calcsize(fmt)
        return int(v)

    keys = []
    for _ in range(read(">i")):
        size = read(">i")
        if size == 0 or size > 32:
            raise ValueError("bad key size")
        keys.append(data[pos : pos + size])
        pos += size
    datas = []
    for _ in range(read(">i")):
        offset = read(">q")
        length = read(">i")
        datas.append((offset, length))
    subs = [read(">q") for _ in range(B + 1)]
    return Node(keys, datas, subs)


async def _node_at(client: HitomiClient, field: str, address: int) -> Node:
    version = await client.galleries_index_version.get()
    url = f"{LTN}/galleriesindex/{field}.{version}.index"
    data = await client.get_bytes(url, (address, address + MAX_NODE_SIZE - 1))
    return decode_node(data)


async def _b_search(
    client: HitomiClient, field: str, key: bytes, node: Node
) -> tuple[int, int] | None:
    while True:
        if not node.keys:
            return None
        where = len(node.keys)
        there = False
        for i, k in enumerate(node.keys):
            top = min(len(key), len(k))
            if key[:top] <= k[:top]:
                there = key[:top] == k[:top]
                where = i
                break
        if there:
            return node.datas[where]
        if all(a == 0 for a in node.sub_node_addresses):
            return None
        node = await _node_at(client, field, node.sub_node_addresses[where])


async def _ids_from_data(client: HitomiClient, offset: int, length: int) -> IDS:
    if length <= 0 or length > 100_000_000:
        raise ValueError("bad data length")
    version = await client.galleries_index_version.get()
    url = f"{LTN}/galleriesindex/galleries.{version}.data"
    buf = await client.get_bytes(url, (offset, offset + length - 1))
    (n,) = struct.unpack_from(">i", buf, 0)
    if n <= 0 or n > 10_000_000 or len(buf) != n * 4 + 4:
        raise ValueError("bad gallery id block")
    return decode_ids(buf[4:])


async def ids_for_term(client: HitomiClient, term: str, sort: SortMode) -> IDS:
    """One search term: `namespace:tag` reads a nozomi file, plain words use the title b-tree."""
    term = term.replace("_", " ").strip().lower()
    args = SearchArgs.from_term(term)
    if args is not None:
        try:
            return await ids_from_nozomi(client, args, sort)
        except HitomiResponseError as e:
            if e.status == 404:
                return np.empty(0, dtype=np.int32)
            raise
    key = hash_term(term)
    root = await _node_at(client, "galleries", 0)
    data = await _b_search(client, "galleries", key, root)
    if data is None:
        return np.empty(0, dtype=np.int32)
    return await _ids_from_data(client, *data)


async def all_ids(client: HitomiClient, sort: SortMode, language: str = "all") -> IDS:
    return await ids_from_nozomi(client, SearchArgs("all", "index", language), sort)


def _encode_char(c: str) -> str:
    return {" ": "_", "/": "slash", ".": "dot"}.get(c, c)


async def suggestions(client: HitomiClient, query: str) -> list[dict[str, object]]:
    q = query.replace("_", " ").lower()
    field, term = "global", q
    if ":" in q:
        field, term = q.split(":", 1)
    if not term:
        return []
    path = "/".join(quote(_encode_char(c), safe="") for c in term)
    try:
        raw = json.loads(await client.get_text(f"{TAG_INDEX}/{quote(field)}/{path}.json"))
    except HitomiResponseError as e:
        if e.status == 404:
            return []
        raise
    out: list[dict[str, object]] = []
    for s in raw:
        if len(s) < 3:
            continue
        name, count, ns = str(s[0]), int(s[1] or 0), str(s[2] or "")
        out.append({"tag": name, "count": count, "ns": ns})
    return out
