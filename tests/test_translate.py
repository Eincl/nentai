"""Translation jobs against a fake OCR sidecar and a fake NIM endpoint."""

import json
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from test_app import Upstream, gallery_js

from nentai.app import Config, create_app
from nentai.hitomi.client import HitomiClient
from nentai.translate import (
    TranslateConfig,
    TranslateError,
    Translator,
    minor_restricted,
    parse_reply,
)

KEY = "test-key-not-real"


class Upstream2(Upstream):
    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/galleries/666.js":
            js = gallery_js(666).replace('"tag": "glasses"', '"tag": "loli"')
            return httpx.Response(200, text=js)
        return super().__call__(request)


class Fakes:
    def __init__(self) -> None:
        self.ocr_calls = 0
        self.nim_bodies: list[dict[str, Any]] = []
        self.nim_headers: list[str] = []
        self.nim_fail = 0
        self.streamed = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == "ocr.test":
            self.ocr_calls += 1
            return httpx.Response(
                200,
                json={
                    "w": 800,
                    "h": 1200,
                    "items": [{"box": [100, 240, 300, 600], "text": "こんにちは", "score": 0.9}],
                },
            )
        if request.url.host == "nim.test":
            self.nim_headers.append(request.headers.get("Authorization", ""))
            if self.nim_fail:
                self.nim_fail -= 1
                return httpx.Response(503)
            body = json.loads(request.content)
            self.nim_bodies.append(body)
            payload = json.loads(body["messages"][1]["content"])
            reply = {
                "items": [{"id": it["id"], "ko": f"안녕 {it['id']}"} for it in payload["items"]]
            }
            content = "```json\n" + json.dumps(reply, ensure_ascii=False) + "\n```"
            if not body.get("stream"):
                return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})
            self.streamed += 1
            pieces = [content[i : i + 7] for i in range(0, len(content), 7)]
            events = [
                {"choices": [{"delta": {"role": "assistant", "content": ""}}]},
                *({"choices": [{"delta": {"content": p}}]} for p in pieces),
                {"choices": [], "usage": {"total_tokens": 42}},
            ]
            sse = "".join(f"data: {json.dumps(e, ensure_ascii=False)}\n\n" for e in events)
            return httpx.Response(
                200,
                text=": keep-alive\n\n" + sse + "data: [DONE]\n\n",
                headers={"Content-Type": "text/event-stream"},
            )
        return httpx.Response(404)


@pytest.fixture
def fakes() -> Fakes:
    return Fakes()


@pytest.fixture
def client(tmp_path: Path, fakes: Fakes, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    key = tmp_path / "key"
    key.write_text(KEY + "\n")
    monkeypatch.setenv("NENTAI_DATA", str(tmp_path / "data"))
    monkeypatch.setenv("NENTAI_BACKGROUND", "0")
    monkeypatch.setenv("NENTAI_OCR_URL", "http://ocr.test")
    monkeypatch.setenv("NENTAI_NIM_KEY_FILE", str(key))
    monkeypatch.setenv("NENTAI_NIM_URL", "http://nim.test/v1/chat/completions")
    monkeypatch.setenv("NENTAI_TRANSLATE_CHUNK_PAGES", "2")
    monkeypatch.setenv("NENTAI_NIM_RETRY_DELAY", "0")
    monkeypatch.setenv("NENTAI_NIM_ATTEMPTS", "2")
    hc = HitomiClient(httpx.AsyncClient(transport=httpx.MockTransport(Upstream2())))
    with TestClient(create_app(Config(), hc, TranslateConfig())) as c:
        tr = c.app.state.translator  # type: ignore[attr-defined]
        tr.http = httpx.AsyncClient(transport=httpx.MockTransport(fakes))
        c.portal.call(tr.start)  # type: ignore[union-attr]
        yield c


def wait_for(client: TestClient, gid: int, status: str) -> dict[str, Any]:
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        t = client.get(f"/api/galleries/{gid}/translation", params={"items": "true"}).json()
        if t["job"] and t["job"]["status"] == status:
            return t  # type: ignore[no-any-return]
        time.sleep(0.05)
    raise AssertionError(f"translation never reached {status}: {t}")


def test_minor_tags() -> None:
    assert minor_restricted(["female:loli"])
    assert minor_restricted(["male:shota", "female:glasses"])
    assert minor_restricted(["female:oppai loli"])
    assert minor_restricted(["child"])
    assert not minor_restricted(["female:childhood friend", "female:glasses", "babysitter"])


def test_parse_reply() -> None:
    assert parse_reply('```json\n{"items": [{"id": "0-0", "ko": " 안녕 "}]}\n```') == {
        "0-0": "안녕"
    }
    assert parse_reply('{"items": [{"id": "0-0"}, {"id": "0-1", "ko": "네"}, 3]}') == {"0-1": "네"}
    with pytest.raises(TranslateError):
        parse_reply("no json here")


def test_translate_flow(client: TestClient, fakes: Fakes) -> None:
    before = client.get("/api/galleries/30/translation").json()
    assert before == {"enabled": True, "restricted": False, "job": None}

    r = client.post("/api/galleries/30/translation", json={"redo": False})
    assert r.status_code == 200
    t = wait_for(client, 30, "done")
    assert t["job"]["pages"] == 3 and t["job"]["ocr_done"] == 3 and t["job"]["tr_done"] == 3
    assert t["pages"]["0"] == [
        {"box": [0.125, 0.2, 0.375, 0.5], "text": "こんにちは", "ko": "안녕 0-0"}
    ]
    assert t["pages"]["2"][0]["ko"] == "안녕 2-0"
    # three pages in chunks of two: two requests, the second with the first chunk as context
    assert len(fakes.nim_bodies) == 2
    first = json.loads(fakes.nim_bodies[0]["messages"][1]["content"])
    second = json.loads(fakes.nim_bodies[1]["messages"][1]["content"])
    assert [i["id"] for i in first["items"]] == ["0-0", "1-0"] and "context" not in first
    assert [i["id"] for i in second["items"]] == ["2-0"]
    assert second["context"][-1] == {"ja": "こんにちは", "ko": "안녕 1-0"}
    assert fakes.nim_headers == [f"Bearer {KEY}"] * 2
    assert fakes.nim_bodies[0]["model"] == "google/gemma-4-31b-it"
    assert fakes.nim_bodies[0]["stream"] is True and fakes.streamed == 2

    # redo keeps the OCR results and only translates again
    client.post("/api/galleries/30/translation", json={"redo": True})
    wait_for(client, 30, "done")
    assert fakes.ocr_calls == 3 and len(fakes.nim_bodies) == 4

    assert client.delete("/api/galleries/30/translation").json()["job"] is None


def test_failure_keeps_progress_and_resumes(client: TestClient, fakes: Fakes) -> None:
    fakes.nim_fail = 2  # both attempts of the first chunk fail
    client.post("/api/galleries/29/translation", json={})
    t = wait_for(client, 29, "failed")
    assert t["job"]["error"] == "번역 서버 오류 503"
    assert t["job"]["tr_done"] == 0
    client.post("/api/galleries/29/translation", json={})
    t = wait_for(client, 29, "done")
    assert t["job"]["tr_done"] == 3
    assert fakes.ocr_calls == 3  # OCR was not repeated


def test_restricted_work_is_refused(client: TestClient, fakes: Fakes) -> None:
    assert client.get("/api/galleries/666/translation").json()["restricted"] is True
    r = client.post("/api/galleries/666/translation", json={})
    assert r.status_code == 403
    assert client.get("/api/galleries/666/translation").json()["job"] is None
    assert fakes.ocr_calls == 0 and not fakes.nim_bodies


def test_disabled_without_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NENTAI_DATA", str(tmp_path))
    monkeypatch.setenv("NENTAI_BACKGROUND", "0")
    monkeypatch.delenv("NENTAI_OCR_URL", raising=False)
    monkeypatch.delenv("NENTAI_NIM_KEY_FILE", raising=False)
    hc = HitomiClient(httpx.AsyncClient(transport=httpx.MockTransport(Upstream())))
    with TestClient(create_app(Config(), hc)) as c:
        assert c.get("/api/galleries/30/translation").json()["enabled"] is False
        assert c.post("/api/galleries/30/translation", json={}).status_code == 503


@pytest.mark.parametrize("stream", ["1", "0"])
def test_complete_streaming_and_plain(
    tmp_path: Path, fakes: Fakes, monkeypatch: pytest.MonkeyPatch, stream: str
) -> None:
    import asyncio

    key = tmp_path / "key"
    key.write_text(KEY)
    monkeypatch.setenv("NENTAI_OCR_URL", "http://ocr.test")
    monkeypatch.setenv("NENTAI_NIM_KEY_FILE", str(key))
    monkeypatch.setenv("NENTAI_NIM_URL", "http://nim.test/v1/chat/completions")
    monkeypatch.setenv("NENTAI_NIM_STREAM", stream)

    async def run() -> dict[str, str]:
        tr = Translator(type("Lib", (), {"store": None})(), TranslateConfig())  # type: ignore[arg-type]
        await tr.http.aclose()
        tr.http = httpx.AsyncClient(transport=httpx.MockTransport(fakes))
        try:
            return await tr._complete([{"id": "0-0", "text": "やあ"}], [])
        finally:
            await tr.http.aclose()

    assert asyncio.run(run()) == {"0-0": "안녕 0-0"}
    assert fakes.nim_bodies[0]["stream"] is (stream == "1")
    assert fakes.streamed == (1 if stream == "1" else 0)
