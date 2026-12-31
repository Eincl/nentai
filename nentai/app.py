from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import os
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
from fastapi import Body, FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from .hitomi.client import HitomiClient, HitomiResponseError
from .hitomi.search import SortMode
from .service import ImageCache, ImageError, Library
from .store import DEFAULT_SETTINGS, Store
from .translate import TranslateConfig, Translator, minor_restricted

log = logging.getLogger("nentai")

STATIC = Path(__file__).resolve().parent.parent / "static"
IMAGE_CACHE_HEADERS = {"Cache-Control": "private, max-age=604800"}
AUTH_TTL = 60.0


class Config:
    def __init__(self) -> None:
        self.data = Path(os.environ.get("NENTAI_DATA", "data"))
        self.cache_max_bytes = int(float(os.environ.get("NENTAI_CACHE_MAX_GB", "5")) * 1024**3)
        self.auth_check_url = os.environ.get("NENTAI_AUTH_CHECK_URL", "")
        self.public_host = os.environ.get("NENTAI_PUBLIC_HOST", "")
        emails = os.environ.get("NENTAI_ALLOWED_EMAILS_FILE", "")
        self.allowed_emails: frozenset[str] | None = None
        if emails:
            lines = (x.strip().lower() for x in Path(emails).read_text().splitlines())
            self.allowed_emails = frozenset(x for x in lines if x and not x.startswith("#"))
        self.upstream_concurrency = int(os.environ.get("NENTAI_UPSTREAM_CONCURRENCY", "8"))
        self.background = os.environ.get("NENTAI_BACKGROUND", "1") == "1"
        # Pages fetched ahead of the reader into the server cache (0 turns readahead off).
        self.readahead_pages = int(os.environ.get("NENTAI_READAHEAD_PAGES", "8"))
        self.readahead_concurrency = int(os.environ.get("NENTAI_READAHEAD_CONCURRENCY", "3"))
        # Pages warmed when a work's detail page is opened, from the saved reading position.
        self.detail_prefetch_pages = int(os.environ.get("NENTAI_DETAIL_PREFETCH_PAGES", "3"))


class AuthGate:
    """Re-checks the oauth2-proxy session on every request, as a second line behind Traefik."""

    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.sessions: dict[str, float] = {}
        self.http = httpx.AsyncClient(timeout=5.0)

    async def check(self, cookie: str) -> int:
        if not self.cfg.auth_check_url:
            return 0
        if not cookie:
            return 401
        key = hashlib.sha256(cookie.encode()).hexdigest()
        now = time.monotonic()
        if self.sessions.get(key, 0) > now:
            return 0
        try:
            r = await self.http.get(
                self.cfg.auth_check_url,
                headers={
                    "Cookie": cookie,
                    "X-Forwarded-Proto": "https",
                    "X-Forwarded-Host": self.cfg.public_host,
                    "X-Forwarded-Uri": "/",
                    "X-Forwarded-Method": "GET",
                },
            )
        except httpx.HTTPError:
            return 503
        if r.status_code in (401, 403):
            return 401
        if r.status_code != 202:
            return 503
        email = (r.headers.get("X-Auth-Request-Email") or "").strip().lower()
        if self.cfg.allowed_emails is not None and email not in self.cfg.allowed_emails:
            return 403
        if len(self.sessions) > 1000:
            self.sessions.clear()
        self.sessions[key] = now + AUTH_TTL
        return 0


async def _watch_loop(lib: Library) -> None:
    while True:
        try:
            hours = float(lib.store.settings().get("watch_interval_hours") or 0)
            if hours > 0:
                due = time.time() - hours * 3600
                for w in lib.store.watches():
                    if w["checked_at"] < due:
                        await lib.check_watch(w["query"])
        except Exception:
            log.exception("watch loop")
        await asyncio.sleep(300)


async def _prune_loop(images: ImageCache) -> None:
    while True:
        try:
            removed, total = await asyncio.to_thread(images.prune)
            if removed:
                log.info("image cache pruned %d files, %d MiB left", removed, total >> 20)
        except Exception:
            log.exception("prune loop")
        await asyncio.sleep(1800)


def versioned_index() -> str:
    """index.html with each asset URL tagged by its content hash, so a deploy is never masked by
    a browser still holding the previous app.js or style.css."""
    html = (STATIC / "index.html").read_text()
    for name in ("app.js", "style.css"):
        digest = hashlib.sha256((STATIC / name).read_bytes()).hexdigest()[:12]
        html = html.replace(f'/static/{name}"', f'/static/{name}?v={digest}"')
    return html


def create_app(
    cfg: Config | None = None,
    client: HitomiClient | None = None,
    translate_cfg: TranslateConfig | None = None,
) -> FastAPI:
    cfg = cfg or Config()
    translate_cfg = translate_cfg or TranslateConfig()

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        store = Store(cfg.data / "nentai.sqlite3")
        hc = client or HitomiClient()
        images = ImageCache(cfg.data / "cache", cfg.cache_max_bytes)
        lib = Library(hc, store, images, cfg.upstream_concurrency, cfg.readahead_concurrency)
        app.state.lib = lib
        app.state.auth = AuthGate(cfg)
        translator = Translator(lib, translate_cfg)
        app.state.translator = translator
        tasks = []
        if cfg.background:
            tasks = [
                asyncio.create_task(_watch_loop(lib)),
                asyncio.create_task(_prune_loop(images)),
            ]
            if translator.cfg.enabled:
                translator.start()
        try:
            yield
        finally:
            for t in tasks:
                t.cancel()
            await translator.aclose()
            await lib.aclose()
            await app.state.auth.http.aclose()
            if client is None:
                await hc.aclose()
            store.close()

    app = FastAPI(
        title="nentai", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None
    )

    @app.middleware("http")
    async def auth(request: Request, call_next: Any) -> Response:
        if request.url.path == "/healthz":
            return await call_next(request)
        status = await request.app.state.auth.check(request.headers.get("cookie", ""))
        if status:
            return JSONResponse({"detail": "unauthorized"}, status_code=status)
        response: Response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        if request.url.path.startswith("/static/"):
            response.headers["Cache-Control"] = (
                "private, max-age=31536000, immutable"
                if request.query_params.get("v")
                else "no-cache"
            )
        else:
            response.headers.setdefault("Cache-Control", "no-cache")
        return response

    def lib(request: Request) -> Library:
        return request.app.state.lib  # type: ignore[no-any-return]

    def upstream_error(e: Exception) -> HTTPException:
        if isinstance(e, HitomiResponseError):
            if e.status == 404:
                return HTTPException(404, "not found upstream")
            return HTTPException(502, f"upstream status {e.status}")
        if isinstance(e, ImageError):
            if e.status in (403, 404):
                return HTTPException(404, "image not found upstream")
            return HTTPException(502, f"upstream status {e.status}")
        if isinstance(e, httpx.HTTPError):
            return HTTPException(504, "upstream unreachable")
        raise e

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    def decorate(request: Request, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        store = lib(request).store
        favs = set(store.favorite_ids())
        for it in items:
            it["favorite"] = it["id"] in favs
            it["progress"] = store.progress(it["id"])
        return items

    @app.get("/api/search")
    async def search(
        request: Request,
        q: str = "",
        sort: SortMode = SortMode.DATE_ADDED,
        page: int = Query(1, ge=1, le=100000),
        per_page: int = Query(24, ge=1, le=100),
        defaults: bool = True,
        refresh: bool = False,
    ) -> dict[str, Any]:
        library = lib(request)
        try:
            result = await library.search(
                q, sort, (page - 1) * per_page, per_page, use_defaults=defaults, refresh=refresh
            )
        except Exception as e:
            raise upstream_error(e) from e
        if q.strip() and page == 1:
            library.store.record_search(q)
        items = decorate(request, await library.summaries(result.ids))
        return {
            "items": items,
            "total": result.total,
            "page": page,
            "per_page": per_page,
            "query": result.query,
        }

    @app.get("/api/suggest")
    async def suggest(request: Request, q: str = Query("", max_length=200)) -> list[dict[str, Any]]:
        if not q.strip():
            return []
        try:
            return await lib(request).suggest(q.strip())
        except Exception as e:
            raise upstream_error(e) from e

    @app.get("/api/galleries")
    async def galleries(
        request: Request, ids: str = Query(max_length=2000)
    ) -> list[dict[str, Any]]:
        try:
            wanted = [int(x) for x in ids.split(",") if x.strip()][:50]
        except ValueError as e:
            raise HTTPException(400, "ids must be integers") from e
        return decorate(request, await lib(request).summaries(wanted))

    @app.get("/api/galleries/{gid}")
    async def gallery(request: Request, gid: int) -> dict[str, Any]:
        library = lib(request)
        try:
            g = await library.gallery(gid)
        except Exception as e:
            raise upstream_error(e) from e
        d = g.summary()
        d["languages"] = g.languages
        d["related"] = g.related[:30]
        d["files"] = [{"w": f.width, "h": f.height} for f in g.files]
        d["favorite"] = library.store.is_favorite(gid)
        d["progress"] = library.store.progress(gid)
        if cfg.detail_prefetch_pages > 0:
            # Same rule as the detail page's "continue reading" button.
            page = (d["progress"] or {}).get("page") or 0
            at = page if 0 < page < len(g.files) - 1 else 0
            library.readahead(g, at, cfg.detail_prefetch_pages)
        return d

    async def image_response(coro: Any) -> Response:
        try:
            data = await coro
        except IndexError as e:
            raise HTTPException(404, "no such page") from e
        except Exception as e:
            raise upstream_error(e) from e
        return Response(data, media_type="image/webp", headers=IMAGE_CACHE_HEADERS)

    @app.get("/api/galleries/{gid}/thumb")
    async def cover(request: Request, gid: int) -> Response:
        return await image_response(lib(request).thumbnail(gid, 0, big=True))

    @app.get("/api/galleries/{gid}/pages/{index}")
    async def page_image(request: Request, gid: int, index: int) -> Response:
        return await image_response(
            lib(request).page_image(gid, index, ahead=max(0, cfg.readahead_pages))
        )

    @app.get("/api/galleries/{gid}/pages/{index}/thumb")
    async def page_thumb(request: Request, gid: int, index: int) -> Response:
        return await image_response(lib(request).thumbnail(gid, index, big=False))

    @app.put("/api/galleries/{gid}/progress")
    async def progress(
        request: Request, gid: int, page: int = Body(ge=0), pages: int = Body(ge=0)
    ) -> dict[str, bool]:
        lib(request).store.record_read(gid, page, pages)
        return {"ok": True}

    def translator(request: Request) -> Translator:
        return request.app.state.translator  # type: ignore[no-any-return]

    async def translation_view(request: Request, gid: int, items: bool) -> dict[str, Any]:
        tr = translator(request)
        try:
            g = await lib(request).gallery(gid)
        except Exception as e:
            raise upstream_error(e) from e
        out: dict[str, Any] = {
            "enabled": tr.cfg.enabled,
            "restricted": minor_restricted(g.tags),
            "job": tr.status(gid),
        }
        if items and out["job"]:
            pages: dict[str, list[dict[str, Any]]] = {}
            for i, p in tr.store.translation_pages(gid).items():
                if not p["translated"] or not p["w"] or not p["h"]:
                    continue
                w, h = p["w"], p["h"]
                pages[str(i)] = [
                    {
                        "box": [
                            round(it["box"][0] / w, 4),
                            round(it["box"][1] / h, 4),
                            round(it["box"][2] / w, 4),
                            round(it["box"][3] / h, 4),
                        ],
                        "text": it["text"],
                        "ko": it.get("ko") or "",
                    }
                    for it in p["items"]
                ]
            out["pages"] = pages
        return out

    @app.get("/api/galleries/{gid}/translation")
    async def get_translation(request: Request, gid: int, items: bool = False) -> dict[str, Any]:
        return await translation_view(request, gid, items)

    @app.post("/api/galleries/{gid}/translation")
    async def start_translation(
        request: Request, gid: int, redo: bool = Body(False, embed=True)
    ) -> dict[str, Any]:
        tr = translator(request)
        if not tr.cfg.enabled:
            raise HTTPException(503, "번역 기능이 설정되지 않았습니다")
        try:
            g = await lib(request).gallery(gid)
        except Exception as e:
            raise upstream_error(e) from e
        if minor_restricted(g.tags):
            raise HTTPException(403, "번역할 수 없는 작품입니다")
        tr.enqueue(gid, redo=redo)
        return await translation_view(request, gid, False)

    @app.delete("/api/galleries/{gid}/translation")
    async def delete_translation(request: Request, gid: int) -> dict[str, Any]:
        translator(request).delete(gid)
        return await translation_view(request, gid, False)

    async def listing(request: Request, ids: list[int], page: int, per_page: int) -> dict[str, Any]:
        chunk = ids[(page - 1) * per_page : page * per_page]
        items = decorate(request, await lib(request).summaries(chunk))
        return {"items": items, "total": len(ids), "page": page, "per_page": per_page}

    @app.get("/api/favorites")
    async def favorites(
        request: Request, page: int = Query(1, ge=1), per_page: int = Query(24, ge=1, le=100)
    ) -> dict[str, Any]:
        return await listing(request, lib(request).store.favorite_ids(), page, per_page)

    @app.put("/api/favorites/{gid}")
    async def add_favorite(request: Request, gid: int) -> dict[str, bool]:
        lib(request).store.set_favorite(gid, True)
        return {"favorite": True}

    @app.delete("/api/favorites/{gid}")
    async def remove_favorite(request: Request, gid: int) -> dict[str, bool]:
        lib(request).store.set_favorite(gid, False)
        return {"favorite": False}

    @app.get("/api/favorite-tags")
    async def favorite_tags(request: Request) -> list[str]:
        return lib(request).store.favorite_tags()

    @app.put("/api/favorite-tags")
    async def add_favorite_tag(
        request: Request, tag: str = Body(embed=True, max_length=200)
    ) -> list[str]:
        lib(request).store.set_favorite_tag(tag.strip().lower(), True)
        return lib(request).store.favorite_tags()

    @app.delete("/api/favorite-tags")
    async def remove_favorite_tag(request: Request, tag: str = Query(max_length=200)) -> list[str]:
        lib(request).store.set_favorite_tag(tag, False)
        return lib(request).store.favorite_tags()

    @app.get("/api/history")
    async def history(
        request: Request, page: int = Query(1, ge=1), per_page: int = Query(24, ge=1, le=100)
    ) -> dict[str, Any]:
        rows, total = lib(request).store.history((page - 1) * per_page, per_page)
        items = decorate(request, await lib(request).summaries([r["gallery_id"] for r in rows]))
        return {"items": items, "total": total, "page": page, "per_page": per_page}

    @app.delete("/api/history")
    async def clear_history(request: Request, gid: int | None = None) -> dict[str, bool]:
        lib(request).store.delete_history(gid)
        return {"ok": True}

    @app.get("/api/search-history")
    async def search_history(request: Request) -> list[str]:
        return lib(request).store.search_history()

    @app.delete("/api/search-history")
    async def clear_search_history(request: Request) -> dict[str, bool]:
        lib(request).store.clear_search_history()
        return {"ok": True}

    def watch_view(w: dict[str, Any]) -> dict[str, Any]:
        return {
            "query": w["query"],
            "created_at": w["created_at"],
            "checked_at": w["checked_at"],
            "new_count": len(w["new_ids"]),
            "error": w["error"],
        }

    @app.get("/api/watches")
    async def watches(request: Request) -> list[dict[str, Any]]:
        return [watch_view(w) for w in lib(request).store.watches()]

    @app.post("/api/watches")
    async def add_watch(
        request: Request, query: str = Body(embed=True, max_length=500)
    ) -> list[dict[str, Any]]:
        text = query.strip()
        if not text:
            raise HTTPException(400, "empty query")
        library = lib(request)
        library.store.add_watch(text)
        await library.check_watch(text)
        return [watch_view(w) for w in library.store.watches()]

    @app.delete("/api/watches")
    async def remove_watch(
        request: Request, query: str = Query(max_length=500)
    ) -> list[dict[str, Any]]:
        lib(request).store.remove_watch(query)
        return [watch_view(w) for w in lib(request).store.watches()]

    @app.post("/api/watches/check")
    async def check_watches(
        request: Request, query: str | None = Body(None, embed=True)
    ) -> list[dict[str, Any]]:
        library = lib(request)
        if query:
            await library.check_watch(query)
        else:
            await library.check_all_watches()
        return [watch_view(w) for w in library.store.watches()]

    @app.get("/api/watches/new")
    async def watch_new(
        request: Request,
        query: str = Query(max_length=500),
        page: int = Query(1, ge=1),
        per_page: int = Query(24, ge=1, le=100),
    ) -> dict[str, Any]:
        w = lib(request).store.watch(query)
        if w is None:
            raise HTTPException(404, "no such watch")
        return await listing(request, w["new_ids"], page, per_page)

    @app.post("/api/watches/seen")
    async def watch_seen(
        request: Request, query: str = Body(embed=True, max_length=500)
    ) -> dict[str, bool]:
        lib(request).store.mark_watch_seen(query)
        return {"ok": True}

    @app.get("/api/settings")
    async def get_settings(request: Request) -> dict[str, Any]:
        return lib(request).store.settings()

    @app.put("/api/settings")
    async def put_settings(request: Request, values: dict[str, Any] = Body()) -> dict[str, Any]:  # noqa: B008
        clean: dict[str, Any] = {}
        for k, v in values.items():
            if k not in DEFAULT_SETTINGS:
                continue
            default = DEFAULT_SETTINGS[k]
            if isinstance(default, list):
                if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
                    raise HTTPException(400, f"{k} must be a list of strings")
                v = [x.strip().lower() for x in v if x.strip()][:200]
            elif isinstance(default, bool):
                v = bool(v)
            elif isinstance(default, int):
                try:
                    v = int(v)
                except (TypeError, ValueError) as e:
                    raise HTTPException(400, f"{k} must be a number") from e
            elif isinstance(default, str):
                v = str(v)[:40]
            clean[k] = v
        library = lib(request)
        result = library.store.update_settings(clean)
        return result

    index_html = versioned_index()

    @app.get("/")
    async def index() -> HTMLResponse:
        return HTMLResponse(index_html, headers={"Cache-Control": "no-cache"})

    app.mount("/static", StaticFiles(directory=STATIC), name="static")
    return app


def main() -> None:
    import uvicorn

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    uvicorn.run(
        create_app(),
        host=os.environ.get("NENTAI_HOST", "127.0.0.1"),
        port=int(os.environ.get("NENTAI_PORT", "8780")),
        proxy_headers=True,
        access_log=False,
    )


if __name__ == "__main__":
    main()
