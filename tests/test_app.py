"""API tests against a fake hitomi served through httpx.MockTransport."""

import json
import struct
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from nentai.app import Config, create_app
from nentai.hitomi.client import HitomiClient

HASH = "0" * 61 + "e31"
GG_JS = "var o = 0;\nswitch (g) {\ncase 483:\no = 1; break;\n}\nb: '1700000000/'\n"


def nozomi(*xs: int) -> bytes:
    return struct.pack(f">{len(xs)}i", *xs)


INDEX = nozomi(30, 29, 28, 27, 26, 25)
TAGS = {
    "/n/tag/female:glasses-all.nozomi": nozomi(30, 28, 26),
    "/n/tag/male:yaoi-all.nozomi": nozomi(28),
    "/n/index-all.nozomi": INDEX,
}


def gallery_js(gid: int) -> str:
    return "var galleryinfo = " + json.dumps(
        {
            "title": f"Gallery {gid}",
            "type": "manga",
            "language": "korean",
            "date": "2026-01-01 00:00:00-05",
            "tags": [{"tag": "glasses", "female": "1", "male": ""}],
            "files": [{"hash": HASH, "name": "1.jpg", "width": 800, "height": 1200}] * 3,
            "related": [],
        }
    )


class Upstream:
    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        host, path = request.url.host, request.url.path
        if request.headers.get("Host") == "tagindex.hitomi.la":
            # reached through the LTN host, never by connecting to *.hitomi.la
            assert host == "ltn.gold-usergeneratedcontent.net"
            return httpx.Response(200, json=[["glasses", 10, "female"], ["bad"]])
        if host == "ltn.gold-usergeneratedcontent.net":
            if path == "/gg.js":
                return httpx.Response(200, text=GG_JS)
            if path.startswith("/galleries/"):
                gid = int(path.split("/")[-1].removesuffix(".js"))
                if gid == 404:
                    return httpx.Response(404)
                return httpx.Response(200, text=gallery_js(gid))
            if path in TAGS:
                body = TAGS[path]
                rng = request.headers.get("Range")
                if rng:
                    start, end = (int(x) for x in rng.removeprefix("bytes=").split("-"))
                    if start >= len(body):
                        return httpx.Response(416)
                    part = body[start : end + 1]
                    return httpx.Response(
                        206,
                        content=part,
                        headers={
                            "Content-Range": f"bytes {start}-{start + len(part) - 1}/{len(body)}"
                        },
                    )
                return httpx.Response(200, content=body)
            return httpx.Response(404)
        if host.endswith("gold-usergeneratedcontent.net"):
            if not request.headers.get("Referer", "").startswith("https://hitomi.la/reader/"):
                return httpx.Response(403)
            return httpx.Response(
                200, content=b"RIFFxxxxWEBP", headers={"Content-Type": "image/webp"}
            )
        return httpx.Response(404)


@pytest.fixture
def upstream() -> Upstream:
    return Upstream()


@pytest.fixture
def client(
    tmp_path: Path, upstream: Upstream, monkeypatch: pytest.MonkeyPatch
) -> Iterator[TestClient]:
    monkeypatch.setenv("NENTAI_DATA", str(tmp_path))
    monkeypatch.setenv("NENTAI_BACKGROUND", "0")
    hc = HitomiClient(httpx.AsyncClient(transport=httpx.MockTransport(upstream)))
    with TestClient(create_app(Config(), hc)) as c:
        yield c


def test_browse_pages_index_by_range(client: TestClient, upstream: Upstream) -> None:
    r = client.get("/api/search", params={"per_page": 2, "page": 2}).json()
    assert r["total"] == 6
    assert [i["id"] for i in r["items"]] == [28, 27]
    nozomi_reqs = [x for x in upstream.requests if x.url.path.endswith(".nozomi")]
    assert nozomi_reqs[0].headers["Range"] == "bytes=8-15"
    assert nozomi_reqs[0].headers["Accept-Encoding"] == "identity"


def test_past_the_end_reports_total(client: TestClient) -> None:
    r = client.get("/api/search", params={"per_page": 24, "page": 9}).json()
    assert r["items"] == [] and r["total"] == 6


def test_search_and_not(client: TestClient) -> None:
    r = client.get("/api/search", params={"q": "female:glasses -male:yaoi"}).json()
    assert [i["id"] for i in r["items"]] == [30, 26]
    assert r["query"] == "female:glasses -male:yaoi"
    assert client.get("/api/search-history").json() == ["female:glasses -male:yaoi"]


def test_defaults_apply_banned_tags(client: TestClient) -> None:
    client.put("/api/settings", json={"banned_tags": ["male:yaoi"]})
    r = client.get("/api/search", params={"q": "female:glasses"}).json()
    assert [i["id"] for i in r["items"]] == [30, 26]
    r = client.get("/api/search", params={"q": "female:glasses", "defaults": "false"}).json()
    assert [i["id"] for i in r["items"]] == [30, 28, 26]


def test_unknown_tag_is_empty(client: TestClient) -> None:
    r = client.get("/api/search", params={"q": "female:nothing"}).json()
    assert r["total"] == 0 and r["items"] == []


def test_image_proxy_sends_reader_referer_and_caches(
    client: TestClient, upstream: Upstream
) -> None:
    r = client.get("/api/galleries/30/pages/1")
    assert r.status_code == 200 and r.headers["content-type"] == "image/webp"
    img = [x for x in upstream.requests if x.url.host.startswith("w")]
    assert img and img[0].headers["Referer"] == "https://hitomi.la/reader/30.html"
    assert (
        str(img[0].url)
        == f"https://w2.gold-usergeneratedcontent.net/1700000000/{int('1e3', 16)}/{HASH}.webp"
    )
    before = len(upstream.requests)
    assert client.get("/api/galleries/30/pages/1").status_code == 200
    assert len(upstream.requests) == before
    assert client.get("/api/galleries/30/pages/3").status_code == 404
    client.get("/api/galleries/30/thumb")
    t = [x for x in upstream.requests if x.url.host.startswith("btn.")]
    assert str(t[0].url) == f"https://btn.gold-usergeneratedcontent.net/webpbigtn/1/e3/{HASH}.webp"


def test_missing_gallery_is_404(client: TestClient) -> None:
    assert client.get("/api/galleries/404").status_code == 404


def test_favorites_history_and_watch(client: TestClient) -> None:
    assert client.put("/api/favorites/30").json() == {"favorite": True}
    client.put("/api/galleries/30/progress", json={"page": 1, "pages": 3})
    favs = client.get("/api/favorites").json()
    assert favs["total"] == 1 and favs["items"][0]["progress"]["page"] == 1
    assert client.get("/api/history").json()["items"][0]["id"] == 30
    w = client.post("/api/watches", json={"query": "female:glasses"}).json()
    assert w[0]["new_count"] == 0 and w[0]["checked_at"] > 0
    TAGS["/n/tag/female:glasses-all.nozomi"] = nozomi(31, 30, 28, 26)
    try:
        w = client.post("/api/watches/check", json={}).json()
        assert w[0]["new_count"] == 1
        new = client.get("/api/watches/new", params={"query": "female:glasses"}).json()
        assert [i["id"] for i in new["items"]] == [31]
        client.post("/api/watches/seen", json={"query": "female:glasses"})
        assert client.get("/api/watches").json()[0]["new_count"] == 0
    finally:
        TAGS["/n/tag/female:glasses-all.nozomi"] = nozomi(30, 28, 26)


def test_settings_validation(client: TestClient) -> None:
    r = client.put(
        "/api/settings", json={"languages": ["Korean ", ""], "per_page": "30", "x": 1}
    ).json()
    assert r["languages"] == ["korean"] and r["per_page"] == 30 and "x" not in r
    assert client.put("/api/settings", json={"languages": "korean"}).status_code == 400


def test_suggest(client: TestClient) -> None:
    assert client.get("/api/suggest", params={"q": "female:gla"}).json() == [
        {"tag": "glasses", "count": 10, "ns": "female"}
    ]


def test_auth_gate(tmp_path: Path, upstream: Upstream, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NENTAI_DATA", str(tmp_path))
    monkeypatch.setenv("NENTAI_BACKGROUND", "0")
    monkeypatch.setenv("NENTAI_AUTH_CHECK_URL", "http://oauth2.invalid/oauth2/auth")
    emails = tmp_path / "emails"
    emails.write_text("me@example.com\n")
    monkeypatch.setenv("NENTAI_ALLOWED_EMAILS_FILE", str(emails))
    hc = HitomiClient(httpx.AsyncClient(transport=httpx.MockTransport(upstream)))
    app = create_app(Config(), hc)

    def auth_handler(request: httpx.Request) -> httpx.Response:
        cookie = request.headers.get("Cookie", "")
        if "good" in cookie:
            return httpx.Response(202, headers={"X-Auth-Request-Email": "Me@Example.com"})
        if "other" in cookie:
            return httpx.Response(202, headers={"X-Auth-Request-Email": "x@example.com"})
        return httpx.Response(401)

    with TestClient(app) as c:
        c.app.state.auth.http = httpx.AsyncClient(transport=httpx.MockTransport(auth_handler))  # type: ignore[attr-defined]
        assert c.get("/healthz").status_code == 200
        assert c.get("/api/settings").status_code == 401
        assert c.get("/api/settings", headers={"Cookie": "_oauth2_proxy=bad"}).status_code == 401
        assert c.get("/api/settings", headers={"Cookie": "_oauth2_proxy=other"}).status_code == 403
        assert c.get("/api/settings", headers={"Cookie": "_oauth2_proxy=good"}).status_code == 200
        assert c.get("/", headers={"Cookie": "_oauth2_proxy=good"}).status_code == 200


def test_assets_are_versioned_and_cache_headers(client: TestClient) -> None:
    import re

    r = client.get("/")
    assert r.headers["cache-control"] == "no-cache"
    m = re.search(r'/static/app\.js\?v=([0-9a-f]{12})"', r.text)
    assert m and re.search(r'/static/style\.css\?v=[0-9a-f]{12}"', r.text)
    v = client.get(f"/static/app.js?v={m.group(1)}")
    assert v.status_code == 200 and "immutable" in v.headers["cache-control"]
    assert client.get("/static/app.js").headers["cache-control"] == "no-cache"
    assert client.get("/api/settings").headers["cache-control"] == "no-cache"
    assert "max-age=604800" in client.get("/api/galleries/30/thumb").headers["cache-control"]
