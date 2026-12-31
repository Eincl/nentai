# Portions ported from Pupil (https://codeberg.org/pupil/Pupil), Copyright 2019 tom5079,
# Apache License 2.0. See NOTICE.
from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from typing import Any

from .client import LTN, HitomiClient

IMAGE_HOST = "gold-usergeneratedcontent.net"


@dataclass(frozen=True)
class GalleryFile:
    hash: str
    name: str
    width: int
    height: int
    haswebp: int = 0
    hasavif: int = 0


@dataclass
class Gallery:
    id: int
    title: str
    japanese_title: str | None
    type: str
    language: str | None
    date: str
    artists: list[str] = field(default_factory=list)
    groups: list[str] = field(default_factory=list)
    series: list[str] = field(default_factory=list)
    characters: list[str] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)
    languages: list[dict[str, str]] = field(default_factory=list)
    related: list[int] = field(default_factory=list)
    files: list[GalleryFile] = field(default_factory=list)
    blocked: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> Gallery:
        d = dict(d)
        d["files"] = [GalleryFile(**f) for f in d.get("files", [])]
        return cls(**d)

    def summary(self) -> dict[str, Any]:
        first = self.files[0] if self.files else None
        return {
            "id": self.id,
            "title": self.title,
            "japanese_title": self.japanese_title,
            "type": self.type,
            "language": self.language,
            "date": self.date,
            "artists": self.artists,
            "groups": self.groups,
            "series": self.series,
            "characters": self.characters,
            "tags": self.tags,
            "pages": len(self.files),
            "cover_ratio": (first.width / first.height) if first and first.height else 0.7,
            "blocked": self.blocked,
        }


def _tag_name(t: dict[str, Any]) -> str:
    prefix = ""
    if t.get("female") not in (None, "", 0, "0"):
        prefix = "female:"
    elif t.get("male") not in (None, "", 0, "0"):
        prefix = "male:"
    return prefix + t["tag"]


def parse_gallery_info(gallery_id: int, js: str) -> Gallery:
    info = json.loads(re.sub(r"^\s*var galleryinfo\s*=\s*", "", js).rstrip().rstrip(";"))

    def names(key: str, sub: str) -> list[str]:
        return [x[sub] for x in (info.get(key) or [])]

    return Gallery(
        id=gallery_id,
        title=info.get("title") or "",
        japanese_title=info.get("japanese_title"),
        type=info.get("type") or "",
        language=info.get("language"),
        date=info.get("date") or "",
        artists=names("artists", "artist"),
        groups=names("groups", "group"),
        series=names("parodys", "parody"),
        characters=names("characters", "character"),
        tags=[_tag_name(t) for t in (info.get("tags") or [])],
        languages=[
            {"name": x.get("name", ""), "id": str(x.get("galleryid", ""))}
            for x in (info.get("languages") or [])
        ],
        related=[int(x) for x in (info.get("related") or [])],
        files=[
            GalleryFile(
                hash=f["hash"],
                name=f.get("name", ""),
                width=int(f.get("width") or 0),
                height=int(f.get("height") or 0),
                haswebp=int(f.get("haswebp") or 0),
                hasavif=int(f.get("hasavif") or 0),
            )
            for f in (info.get("files") or [])
        ],
        blocked=bool(info.get("blocked")),
    )


async def fetch_gallery(client: HitomiClient, gallery_id: int) -> Gallery:
    js = await client.get_text(f"{LTN}/galleries/{gallery_id}.js")
    return parse_gallery_info(gallery_id, js)


_HASH_TAIL = re.compile(r"/[0-9a-f]{61}([0-9a-f]{2})([0-9a-f])")


async def _subdomain_from_url(
    client: HitomiClient, url: str, base: str | None, dir_: str | None
) -> str:
    retval = ""
    if not base:
        if dir_ == "webp":
            retval = "w"
        elif dir_ == "avif":
            retval = "a"
    m = _HASH_TAIL.search(url)
    if not m:
        return ""
    g = int(m.group(2) + m.group(1), 16)
    if not base:
        return retval + str(1 + await client.gg.m(g))
    return chr(97 + await client.gg.m(g)) + base


async def _url_from_url(
    client: HitomiClient, url: str, base: str | None = None, dir_: str | None = None
) -> str:
    sub = await _subdomain_from_url(client, url, base, dir_)
    return re.sub(
        r"//..?\.(?:gold-usergeneratedcontent\.net|hitomi\.la)/",
        f"//{sub}.{IMAGE_HOST}/",
        url,
        count=1,
    )


def real_full_path_from_hash(h: str) -> str:
    return re.sub(r"^.*(..)(.)$", lambda m: f"{m.group(2)}/{m.group(1)}/{h}", h)


async def image_url(client: HitomiClient, f: GalleryFile) -> str:
    """Full-size webp, as Pupil requests it."""
    path = f"{await client.gg.b()}{client.gg.s(f.hash)}/{f.hash}"
    url = f"https://a.{IMAGE_HOST}/{path}.webp"
    return await _url_from_url(client, url, None, "webp")


async def thumbnail_url(client: HitomiClient, f: GalleryFile, big: bool = True) -> str:
    dir_ = "webpbigtn" if big else "webpsmalltn"
    url = f"https://a.{IMAGE_HOST}/{dir_}/{real_full_path_from_hash(f.hash)}.webp"
    return await _url_from_url(client, url, "tn")


def reader_referer(gallery_id: int) -> str:
    return f"https://hitomi.la/reader/{gallery_id}.html"
