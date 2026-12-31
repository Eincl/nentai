# Query model and evaluation adapted from Pupil (https://codeberg.org/pupil/Pupil)
# hitomi/SearchQuery.kt and hitomi/IdSet.kt, GPL-3.0. See NOTICE.
"""Search query text.

Terms are separated by spaces and ANDed. `-term` excludes, `a|b` matches either,
`namespace:tag` targets a namespace (female, male, artist, group, character, series,
type, language, tag), and underscores stand for spaces inside a tag.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

import numpy as np

from .hitomi.search import IDS

NAMESPACES = (
    "female",
    "male",
    "artist",
    "group",
    "character",
    "series",
    "type",
    "language",
    "tag",
)


@dataclass(frozen=True)
class Tag:
    namespace: str | None
    tag: str

    def __str__(self) -> str:
        t = self.tag.replace(" ", "_")
        return f"{self.namespace}:{t}" if self.namespace else t


@dataclass(frozen=True)
class And:
    items: tuple[Query, ...]


@dataclass(frozen=True)
class Or:
    items: tuple[Query, ...]


@dataclass(frozen=True)
class Not:
    item: Query


Query = Tag | And | Or | Not


def parse_tag(token: str) -> Tag | None:
    token = token.strip().lower()
    ns: str | None = None
    if ":" in token:
        left, right = token.split(":", 1)
        if left in NAMESPACES:
            ns, token = left, right
    tag = token.replace("_", " ").strip()
    if not tag:
        return None
    return Tag(ns, tag)


def parse(text: str) -> Query | None:
    items: list[Query] = []
    for token in text.split():
        negative = token.startswith("-")
        if negative:
            token = token[1:]
        alts = [t for t in (parse_tag(x) for x in token.split("|")) if t is not None]
        if not alts:
            continue
        q: Query = alts[0] if len(alts) == 1 else Or(tuple(alts))
        items.append(Not(q) if negative else q)
    return combine(items)


def combine(items: list[Query]) -> Query | None:
    flat: list[Query] = []
    for q in items:
        if isinstance(q, And):
            flat.extend(q.items)
        else:
            flat.append(q)
    deduped = list(dict.fromkeys(flat))
    if not deduped:
        return None
    if len(deduped) == 1:
        return deduped[0]
    return And(tuple(deduped))


def to_text(q: Query | None) -> str:
    if q is None:
        return ""
    if isinstance(q, Tag):
        return str(q)
    if isinstance(q, Or):
        return "|".join(to_text(x) for x in q.items)
    if isinstance(q, Not):
        return "-" + to_text(q.item)
    return " ".join(to_text(x) for x in q.items)


def apply_defaults(q: Query | None, languages: list[str], banned: list[str]) -> Query | None:
    items: list[Query] = [] if q is None else [q]
    langs = [Tag("language", lang.lower()) for lang in languages if lang]
    if langs and not _mentions_namespace(q, "language"):
        items.append(langs[0] if len(langs) == 1 else Or(tuple(langs)))
    for b in banned:
        t = parse_tag(b)
        if t is not None:
            items.append(Not(t))
    return combine(items)


def _mentions_namespace(q: Query | None, ns: str) -> bool:
    if q is None:
        return False
    if isinstance(q, Tag):
        return q.namespace == ns
    if isinstance(q, Not):
        return _mentions_namespace(q.item, ns)
    return any(_mentions_namespace(x, ns) for x in q.items)


def needs_ranking(q: Query) -> bool:
    """Whether the evaluated ids may come back out of the requested sort order.

    Nozomi lists arrive sorted; title-word lookups, unions and intersections led by a
    title-word list do not.
    """
    if isinstance(q, Tag):
        return q.namespace is None
    if isinstance(q, Or):
        return True
    if isinstance(q, Not):
        return needs_ranking(q.item)
    return any(needs_ranking(x) for x in q.items)


EMPTY = np.empty(0, dtype=np.int32)


def intersect(a: IDS, b: IDS) -> IDS:
    if a.size == 0 or b.size == 0:
        return EMPTY
    return a[np.isin(a, b)]


def subtract(a: IDS, b: IDS) -> IDS:
    if a.size == 0 or b.size == 0:
        return a
    return a[~np.isin(a, b)]


def union(parts: list[IDS]) -> IDS:
    if len(parts) == 1:
        return parts[0]
    c = np.concatenate(parts) if parts else EMPTY
    if c.size == 0:
        return c
    _, idx = np.unique(c, return_index=True)
    return c[np.sort(idx)]


def ranked_by(ids: IDS, order: IDS) -> IDS:
    head = order[np.isin(order, ids)]
    tail = ids[~np.isin(ids, head)]
    return np.concatenate([head, tail]) if tail.size else head


Lookup = Callable[[Tag], Awaitable[IDS]]
All = Callable[[], Awaitable[IDS]]


async def evaluate(q: Query, lookup: Lookup, all_ids: All) -> IDS:
    """Everything q matches. The whole index is only fetched when a query says nothing to include."""

    async def match(q: Query) -> IDS:
        if isinstance(q, Tag):
            return await lookup(q)
        if isinstance(q, Or):
            return union(list(await asyncio.gather(*(match(x) for x in q.items))))
        if isinstance(q, Not):
            everything, excluded = await asyncio.gather(all_ids(), match(q.item))
            return subtract(everything, excluded)
        negative = [x.item for x in q.items if isinstance(x, Not)]
        positive = [x for x in q.items if not isinstance(x, Not)]
        inc_task = asyncio.gather(*(match(x) for x in positive)) if positive else None
        exc_task = asyncio.gather(*(match(x) for x in negative))
        included = list(await inc_task) if inc_task else [await all_ids()]
        excluded = list(await exc_task)
        included.sort(key=lambda a: a.size)
        result = included[0]
        for other in included[1:]:
            result = intersect(result, other)
        for ex in excluded:
            result = subtract(result, ex)
        return result

    return await match(q)
