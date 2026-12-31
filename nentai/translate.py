"""Manga dialogue translation.

The OCR sidecar finds and reads the text on each page; an LLM on NVIDIA NIM translates it to Korean.
Jobs run one at a time in the background and survive restarts. OCR runs ahead of translation, which
goes in chunks of pages, so the first pages are readable before the whole work is done. Results are
stored per page; the images themselves are never changed."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from pathlib import Path
from typing import Any

import httpx

from .hitomi.gallery import Gallery
from .service import Library

log = logging.getLogger(__name__)

# Works carrying any of these tags are never sent for translation.
MINOR_TAG = re.compile(r"loli|shota|toddler|kodomo|\bchild\b|\bbaby\b|\binfant\b")

SYSTEM_PROMPT = """You translate Japanese manga dialogue into natural, casual Korean for a personal \
reader app.
Input: JSON with "items", the speech-bubble texts of a few pages in reading order, each with an id, \
and optionally "context", the preceding lines already translated.
Text comes from OCR and may contain small recognition errors; infer the intended meaning from context.
Rules:
- Translate every item. Keep the speaker's tone (casual/polite, gendered speech) and keep character \
names consistent with the context.
- Sound effects or moans: give a short Korean equivalent.
- If an item is not Japanese text (OCR noise), return an empty string for it.
Output only JSON: {"items": [{"id": "...", "ko": "..."}]} with the same ids, no commentary."""


def minor_restricted(tags: list[str]) -> bool:
    return any(MINOR_TAG.search(t.split(":", 1)[-1].lower()) for t in tags)


class TranslateConfig:
    def __init__(self) -> None:
        self.ocr_url = os.environ.get("NENTAI_OCR_URL", "").rstrip("/")
        self.key_file = os.environ.get("NENTAI_NIM_KEY_FILE", "")
        self.nim_url = os.environ.get(
            "NENTAI_NIM_URL", "https://integrate.api.nvidia.com/v1/chat/completions"
        )
        self.model = os.environ.get("NENTAI_NIM_MODEL", "google/gemma-4-31b-it")
        self.chunk_pages = int(os.environ.get("NENTAI_TRANSLATE_CHUNK_PAGES", "10"))
        self.chunk_items = int(os.environ.get("NENTAI_TRANSLATE_CHUNK_ITEMS", "80"))
        self.timeout = float(os.environ.get("NENTAI_NIM_TIMEOUT", "600"))
        self.attempts = int(os.environ.get("NENTAI_NIM_ATTEMPTS", "3"))
        self.retry_delay = float(os.environ.get("NENTAI_NIM_RETRY_DELAY", "30"))
        # Streaming keeps the connection busy, so gateways with ~100-300 s idle limits don't cut
        # long replies. Set to 0 for providers without SSE support.
        self.stream = os.environ.get("NENTAI_NIM_STREAM", "1") not in ("0", "false", "no")

    @property
    def enabled(self) -> bool:
        return bool(self.ocr_url and self.key_file)


class TranslateError(Exception):
    pass


def parse_reply(content: str) -> dict[str, str]:
    """Pull {"items": [{"id", "ko"}]} out of a model reply, tolerating fences and stray text."""
    start, end = content.find("{"), content.rfind("}")
    if start < 0 or end <= start:
        raise TranslateError("응답에 JSON이 없습니다")
    try:
        data = json.loads(content[start : end + 1])
    except json.JSONDecodeError as e:
        raise TranslateError("응답 JSON을 읽지 못했습니다") from e
    out: dict[str, str] = {}
    for x in data.get("items") or []:
        if isinstance(x, dict) and isinstance(x.get("id"), str) and isinstance(x.get("ko"), str):
            out[x["id"]] = x["ko"].strip()
    return out


class Translator:
    def __init__(self, lib: Library, cfg: TranslateConfig | None = None) -> None:
        self.lib = lib
        self.store = lib.store
        self.cfg = cfg or TranslateConfig()
        self.http = httpx.AsyncClient(timeout=httpx.Timeout(self.cfg.timeout, connect=15.0))
        self._queue: asyncio.Queue[int] = asyncio.Queue()
        self._current: tuple[int, asyncio.Task[None]] | None = None
        self._worker: asyncio.Task[None] | None = None

    # lifecycle
    def start(self) -> None:
        for gid in self.store.translations_with_status("running", "queued"):
            self.store.set_translation(gid, "queued")
            self._queue.put_nowait(gid)
        self._worker = asyncio.create_task(self._work())

    async def aclose(self) -> None:
        if self._worker:
            self._worker.cancel()
        if self._current:
            self._current[1].cancel()
        await self.http.aclose()

    # API surface
    def status(self, gid: int) -> dict[str, Any] | None:
        t = self.store.translation(gid)
        if t is None:
            return None
        out = {
            k: t[k]
            for k in ("status", "model", "pages", "error", "ocr_done", "tr_done", "updated_at")
        }
        if t["status"] == "queued":
            queued = self.store.translations_with_status("queued")
            out["queue_ahead"] = queued.index(gid) + (1 if self._current else 0)
        return out

    def enqueue(self, gid: int, redo: bool = False) -> None:
        t = self.store.translation(gid)
        if t and t["status"] in ("queued", "running"):
            return
        if redo:
            self.store.reset_translated(gid)
        if t:
            self.store.requeue_translation(gid)
        else:
            self.store.set_translation(gid, "queued", model=self.cfg.model)
        self._queue.put_nowait(gid)

    def delete(self, gid: int) -> None:
        if self._current and self._current[0] == gid:
            self._current[1].cancel()
        self.store.delete_translation(gid)

    # worker
    async def _work(self) -> None:
        while True:
            gid = await self._queue.get()
            t = self.store.translation(gid)
            if t is None or t["status"] != "queued":
                continue  # deleted or already handled
            task = asyncio.create_task(self._run(gid))
            self._current = (gid, task)
            try:
                await task
            except asyncio.CancelledError:
                me = asyncio.current_task()
                if me is not None and me.cancelling():
                    raise  # the worker itself is shutting down
                log.info("translation %s cancelled", gid)
            except Exception as e:  # noqa: BLE001
                msg = str(e) if isinstance(e, TranslateError) else type(e).__name__
                log.warning("translation %s failed: %s", gid, msg)
                if self.store.translation(gid):
                    self.store.set_translation(gid, "failed", error=msg)
            finally:
                self._current = None

    async def _run(self, gid: int) -> None:
        g = await self.lib.gallery(gid)
        if minor_restricted(g.tags):
            raise TranslateError("번역할 수 없는 작품입니다")
        n = len(g.files)
        self.store.set_translation(gid, "running", pages=n, model=self.cfg.model, error=None)
        started = time.monotonic()
        ocr_progress = asyncio.Event()
        ocr = asyncio.create_task(self._ocr_all(g, ocr_progress))
        ocr.add_done_callback(lambda _: ocr_progress.set())
        try:
            await self._translate_all(g, ocr, ocr_progress)
            await ocr
        finally:
            ocr.cancel()
        self.store.set_translation(gid, "done")
        log.info("translation %s done: %d pages in %.0fs", gid, n, time.monotonic() - started)

    async def _ocr_all(self, g: Gallery, progress: asyncio.Event) -> None:
        done = self.store.translation_pages(g.id)
        for i in range(len(g.files)):
            if i in done:
                continue
            try:
                image = await self.lib.page_image(g.id, i)
            except Exception as e:  # noqa: BLE001
                # A missing page should not hold up the rest of the work.
                log.warning("translation %s page %d image: %s", g.id, i, type(e).__name__)
                f = g.files[i]
                self.store.put_translation_page(g.id, i, f.width, f.height, [], True)
                progress.set()
                continue
            result = await self._ocr(image)
            if self.store.translation(g.id) is None:
                return  # deleted while this page was being read
            items = [{"box": it["box"], "text": it["text"], "ko": None} for it in result["items"]]
            self.store.put_translation_page(
                g.id, i, result["w"], result["h"], items, translated=not items
            )
            progress.set()

    async def _ocr(self, image: bytes) -> dict[str, Any]:
        last: Exception | None = None
        for attempt in range(3):
            try:
                r = await self.http.post(
                    f"{self.cfg.ocr_url}/ocr",
                    content=image,
                    headers={"Content-Type": "application/octet-stream"},
                    timeout=180.0,
                )
                if r.status_code == 200:
                    return r.json()  # type: ignore[no-any-return]
                last = TranslateError(f"OCR 오류 {r.status_code}")
                if r.status_code == 400:
                    return {"w": 0, "h": 0, "items": []}
            except httpx.HTTPError as e:
                last = TranslateError(f"OCR 서버 연결 실패 ({type(e).__name__})")
            await asyncio.sleep(5 * (attempt + 1))
        raise last or TranslateError("OCR 실패")

    def _chunks(self, n: int) -> list[range]:
        return [
            range(s, min(n, s + self.cfg.chunk_pages)) for s in range(0, n, self.cfg.chunk_pages)
        ]

    async def _translate_all(
        self, g: Gallery, ocr: asyncio.Task[None], progress: asyncio.Event
    ) -> None:
        for chunk in self._chunks(len(g.files)):
            while True:
                progress.clear()
                pages = self.store.translation_pages(g.id)
                if all(i in pages for i in chunk):
                    break
                if ocr.done():
                    ocr.result()  # raises the OCR error
                    raise TranslateError("OCR이 일부 페이지를 건너뛰었습니다")
                await progress.wait()
            todo = [i for i in chunk if not pages[i]["translated"]]
            if not todo:
                continue
            context = self._context(pages, chunk.start)
            # Split further if a chunk carries more bubbles than one request should.
            batch: list[int] = []
            count = 0
            for i in todo:
                k = len(pages[i]["items"])
                if batch and count + k > self.cfg.chunk_items:
                    await self._translate_pages(g.id, pages, batch, context)
                    context = self._context(self.store.translation_pages(g.id), i)
                    batch, count = [], 0
                batch.append(i)
                count += k
            if batch:
                await self._translate_pages(g.id, pages, batch, context)

    @staticmethod
    def _context(
        pages: dict[int, dict[str, Any]], before: int, lines: int = 12
    ) -> list[dict[str, str]]:
        out: list[dict[str, str]] = []
        for i in sorted(p for p in pages if p < before):
            for it in pages[i]["items"]:
                if it.get("ko"):
                    out.append({"ja": it["text"], "ko": it["ko"]})
        return out[-lines:]

    async def _translate_pages(
        self,
        gid: int,
        pages: dict[int, dict[str, Any]],
        batch: list[int],
        context: list[dict[str, str]],
    ) -> None:
        items = [
            {"id": f"{i}-{j}", "text": it["text"]}
            for i in batch
            for j, it in enumerate(pages[i]["items"])
        ]
        result = await self._complete(items, context)
        for i in batch:
            p = pages[i]
            out = [{**it, "ko": result.get(f"{i}-{j}", "")} for j, it in enumerate(p["items"])]
            self.store.put_translation_page(gid, i, p["w"], p["h"], out, True)

    async def _post(self, body: dict[str, Any], key: str) -> tuple[int, str | None, Any]:
        """POST a chat completion; returns (status, content, total_tokens)."""
        headers = {"Authorization": f"Bearer {key}"}
        if not body["stream"]:
            r = await self.http.post(
                self.cfg.nim_url, json=body, headers={**headers, "Accept": "application/json"}
            )
            if r.status_code != 200:
                return r.status_code, None, None
            data = r.json()
            try:
                content = data["choices"][0]["message"]["content"]
            except (KeyError, IndexError, TypeError):
                raise TranslateError("번역 응답 형식이 올바르지 않습니다") from None
            return 200, content, (data.get("usage") or {}).get("total_tokens")
        deadline = time.monotonic() + self.cfg.timeout
        parts: list[str] = []
        usage = None
        async with self.http.stream(
            "POST", self.cfg.nim_url, json=body, headers={**headers, "Accept": "text/event-stream"}
        ) as r:
            if r.status_code != 200:
                return r.status_code, None, None
            async for line in r.aiter_lines():
                if time.monotonic() > deadline:
                    raise httpx.ReadTimeout("stream exceeded overall timeout")
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    break
                try:
                    chunk = json.loads(data)
                except ValueError:
                    continue
                if chunk.get("error"):
                    raise TranslateError("번역 서버가 응답 도중 오류를 보냈습니다")
                usage = (chunk.get("usage") or {}).get("total_tokens") or usage
                for choice in chunk.get("choices") or []:
                    piece = (choice.get("delta") or {}).get("content")
                    if piece:
                        parts.append(piece)
        if not parts:
            raise TranslateError("번역 응답이 비어 있습니다")
        return 200, "".join(parts), usage

    async def _complete(
        self, items: list[dict[str, str]], context: list[dict[str, str]]
    ) -> dict[str, str]:
        payload: dict[str, Any] = {"items": items}
        if context:
            payload["context"] = context
        body = {
            "model": self.cfg.model,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": json.dumps(payload, ensure_ascii=False)},
            ],
            "max_tokens": 8192,
            "temperature": 0.2,
            "stream": self.cfg.stream,
        }
        last: Exception | None = None
        for attempt in range(self.cfg.attempts):
            if attempt:
                await asyncio.sleep(self.cfg.retry_delay * attempt)
            key = Path(self.cfg.key_file).read_text().strip()
            t = time.monotonic()
            try:
                status, content, usage = await self._post(body, key)
            except httpx.TimeoutException:
                last = TranslateError("번역 서버 응답 시간 초과")
                log.info("nim timeout after %.0fs (attempt %d)", time.monotonic() - t, attempt + 1)
                continue
            except httpx.HTTPError as e:
                last = TranslateError(f"번역 서버 연결 실패 ({type(e).__name__})")
                log.info("nim %s (attempt %d)", type(e).__name__, attempt + 1)
                continue
            except TranslateError as e:
                last = e
                continue
            if status != 200:
                last = TranslateError(f"번역 서버 오류 {status}")
                log.info("nim status %d (attempt %d)", status, attempt + 1)
                if status in (400, 401, 402, 403, 404):
                    break
                continue
            log.info("nim %d items in %.0fs, usage %s", len(items), time.monotonic() - t, usage)
            try:
                return parse_reply(content or "")
            except TranslateError as e:
                last = e
        raise last or TranslateError("번역 실패")
