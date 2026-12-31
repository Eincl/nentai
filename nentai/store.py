# Watch check semantics adapted from Pupil (https://codeberg.org/pupil/Pupil)
# util/Watchlist.kt, GPL-3.0. See NOTICE.
"""SQLite state: settings, favorites, reading history, search history, watches, gallery cache."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

DEFAULT_SETTINGS: dict[str, Any] = {
    "languages": [],
    "banned_tags": [],
    "japanese_titles": False,
    "reader_mode": "vertical",
    "reader_direction": "ltr",
    "reader_fit": "width",
    "list_style": "grid",
    "per_page": 24,
    "watch_interval_hours": 6,
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS favorites (gallery_id INTEGER PRIMARY KEY, added_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS favorite_tags (tag TEXT PRIMARY KEY, added_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS history (
  gallery_id INTEGER PRIMARY KEY, read_at REAL NOT NULL, page INTEGER NOT NULL, pages INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS search_history (query TEXT PRIMARY KEY, used_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS watches (
  query TEXT PRIMARY KEY, created_at REAL NOT NULL, checked_at REAL NOT NULL DEFAULT 0,
  seen TEXT NOT NULL DEFAULT '[]', new_ids TEXT NOT NULL DEFAULT '[]', error TEXT
);
CREATE TABLE IF NOT EXISTS galleries (id INTEGER PRIMARY KEY, data TEXT NOT NULL, fetched_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS translations (
  gallery_id INTEGER PRIMARY KEY, status TEXT NOT NULL, model TEXT NOT NULL DEFAULT '',
  pages INTEGER NOT NULL DEFAULT 0, error TEXT, created_at REAL NOT NULL, updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS translation_pages (
  gallery_id INTEGER NOT NULL, page INTEGER NOT NULL, w INTEGER NOT NULL, h INTEGER NOT NULL,
  items TEXT NOT NULL, translated INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (gallery_id, page)
);
"""

WATCH_SEEN_LIMIT = 100
WATCH_NEW_LIMIT = 500
SEARCH_HISTORY_LIMIT = 50


class Store:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock:
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.execute("PRAGMA synchronous=NORMAL")
            self._db.executescript(SCHEMA)

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def _all(self, sql: str, args: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._db.execute(sql, args).fetchall()

    def _one(self, sql: str, args: tuple[Any, ...] = ()) -> sqlite3.Row | None:
        with self._lock:
            return self._db.execute(sql, args).fetchone()

    def _exec(self, sql: str, args: tuple[Any, ...] = ()) -> None:
        with self._lock:
            self._db.execute(sql, args)

    # settings
    def settings(self) -> dict[str, Any]:
        out = dict(DEFAULT_SETTINGS)
        for row in self._all("SELECT key, value FROM settings"):
            if row["key"] in out:
                out[row["key"]] = json.loads(row["value"])
        return out

    def update_settings(self, values: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            self._db.execute("BEGIN")
            for k, v in values.items():
                if k in DEFAULT_SETTINGS:
                    self._db.execute(
                        "INSERT INTO settings(key, value) VALUES(?, ?) "
                        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                        (k, json.dumps(v)),
                    )
            self._db.execute("COMMIT")
        return self.settings()

    # favorites
    def favorite_ids(self) -> list[int]:
        return [r[0] for r in self._all("SELECT gallery_id FROM favorites ORDER BY added_at DESC")]

    def is_favorite(self, gid: int) -> bool:
        return self._one("SELECT 1 FROM favorites WHERE gallery_id=?", (gid,)) is not None

    def set_favorite(self, gid: int, on: bool) -> None:
        if on:
            self._exec(
                "INSERT OR IGNORE INTO favorites(gallery_id, added_at) VALUES(?, ?)",
                (gid, time.time()),
            )
        else:
            self._exec("DELETE FROM favorites WHERE gallery_id=?", (gid,))

    def favorite_tags(self) -> list[str]:
        return [r[0] for r in self._all("SELECT tag FROM favorite_tags ORDER BY added_at DESC")]

    def set_favorite_tag(self, tag: str, on: bool) -> None:
        if on:
            self._exec(
                "INSERT OR IGNORE INTO favorite_tags(tag, added_at) VALUES(?, ?)",
                (tag, time.time()),
            )
        else:
            self._exec("DELETE FROM favorite_tags WHERE tag=?", (tag,))

    # reading history
    def record_read(self, gid: int, page: int, pages: int) -> None:
        self._exec(
            "INSERT INTO history(gallery_id, read_at, page, pages) VALUES(?, ?, ?, ?) "
            "ON CONFLICT(gallery_id) DO UPDATE SET read_at=excluded.read_at, page=excluded.page, "
            "pages=excluded.pages",
            (gid, time.time(), page, pages),
        )

    def history(self, offset: int, limit: int) -> tuple[list[dict[str, Any]], int]:
        rows = self._all(
            "SELECT gallery_id, read_at, page, pages FROM history ORDER BY read_at DESC LIMIT ? OFFSET ?",
            (limit, offset),
        )
        total = self._one("SELECT COUNT(*) FROM history")
        return [dict(r) for r in rows], int(total[0]) if total else 0

    def progress(self, gid: int) -> dict[str, Any] | None:
        r = self._one("SELECT page, pages, read_at FROM history WHERE gallery_id=?", (gid,))
        return dict(r) if r else None

    def delete_history(self, gid: int | None) -> None:
        if gid is None:
            self._exec("DELETE FROM history")
        else:
            self._exec("DELETE FROM history WHERE gallery_id=?", (gid,))

    # search history
    def record_search(self, query: str) -> None:
        if not query.strip():
            return
        with self._lock:
            self._db.execute(
                "INSERT INTO search_history(query, used_at) VALUES(?, ?) "
                "ON CONFLICT(query) DO UPDATE SET used_at=excluded.used_at",
                (query.strip(), time.time()),
            )
            self._db.execute(
                "DELETE FROM search_history WHERE query NOT IN "
                "(SELECT query FROM search_history ORDER BY used_at DESC LIMIT ?)",
                (SEARCH_HISTORY_LIMIT,),
            )

    def search_history(self) -> list[str]:
        return [r[0] for r in self._all("SELECT query FROM search_history ORDER BY used_at DESC")]

    def clear_search_history(self) -> None:
        self._exec("DELETE FROM search_history")

    # watches
    def watches(self) -> list[dict[str, Any]]:
        out = []
        for r in self._all("SELECT * FROM watches ORDER BY created_at"):
            d = dict(r)
            d["seen"] = json.loads(d["seen"])
            d["new_ids"] = json.loads(d["new_ids"])
            out.append(d)
        return out

    def watch(self, query: str) -> dict[str, Any] | None:
        return next((w for w in self.watches() if w["query"] == query), None)

    def add_watch(self, query: str) -> None:
        self._exec(
            "INSERT OR IGNORE INTO watches(query, created_at) VALUES(?, ?)", (query, time.time())
        )

    def remove_watch(self, query: str) -> None:
        self._exec("DELETE FROM watches WHERE query=?", (query,))

    def watch_checked(self, query: str, ids: list[int], error: str | None = None) -> list[int]:
        """Record a check. The first check only remembers what exists; later ones report additions."""
        w = self.watch(query)
        if w is None:
            return []
        if error is not None:
            self._exec(
                "UPDATE watches SET checked_at=?, error=? WHERE query=?",
                (time.time(), error, query),
            )
            return []
        head = ids[:WATCH_SEEN_LIMIT]
        seen = set(w["seen"])
        new = [] if not w["seen"] else [i for i in head if i not in seen]
        pending = list(dict.fromkeys(new + w["new_ids"]))[:WATCH_NEW_LIMIT]
        self._exec(
            "UPDATE watches SET checked_at=?, seen=?, new_ids=?, error=NULL WHERE query=?",
            (time.time(), json.dumps(head), json.dumps(pending), query),
        )
        return new

    def mark_watch_seen(self, query: str) -> None:
        self._exec("UPDATE watches SET new_ids='[]' WHERE query=?", (query,))

    # gallery info cache
    def cached_gallery(self, gid: int, max_age: float) -> dict[str, Any] | None:
        r = self._one("SELECT data, fetched_at FROM galleries WHERE id=?", (gid,))
        if r is None or time.time() - r["fetched_at"] > max_age:
            return None
        return json.loads(r["data"])

    def stale_gallery(self, gid: int) -> dict[str, Any] | None:
        r = self._one("SELECT data FROM galleries WHERE id=?", (gid,))
        return json.loads(r["data"]) if r else None

    def put_gallery(self, gid: int, data: dict[str, Any]) -> None:
        self._exec(
            "INSERT INTO galleries(id, data, fetched_at) VALUES(?, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET data=excluded.data, fetched_at=excluded.fetched_at",
            (gid, json.dumps(data, ensure_ascii=False), time.time()),
        )

    # translations
    def translation(self, gid: int) -> dict[str, Any] | None:
        r = self._one("SELECT * FROM translations WHERE gallery_id=?", (gid,))
        if r is None:
            return None
        d = dict(r)
        c = self._one(
            "SELECT COUNT(*), COALESCE(SUM(translated), 0) FROM translation_pages WHERE gallery_id=?",
            (gid,),
        )
        d["ocr_done"], d["tr_done"] = (int(c[0]), int(c[1])) if c else (0, 0)
        return d

    def translations_with_status(self, *statuses: str) -> list[int]:
        marks = ",".join("?" * len(statuses))
        rows = self._all(
            f"SELECT gallery_id FROM translations WHERE status IN ({marks}) ORDER BY created_at",
            statuses,
        )
        return [r[0] for r in rows]

    def set_translation(self, gid: int, status: str, **fields: Any) -> None:
        now = time.time()
        cols = {"status": status, "updated_at": now, **fields}
        with self._lock:
            self._db.execute(
                "INSERT OR IGNORE INTO translations(gallery_id, status, created_at, updated_at) "
                "VALUES(?, ?, ?, ?)",
                (gid, status, now, now),
            )
            assigns = ", ".join(f"{k}=?" for k in cols)
            self._db.execute(
                f"UPDATE translations SET {assigns} WHERE gallery_id=?", (*cols.values(), gid)
            )

    def requeue_translation(self, gid: int) -> None:
        """Queue again at the back, keeping finished pages."""
        now = time.time()
        self._exec(
            "UPDATE translations SET status='queued', error=NULL, created_at=?, updated_at=? "
            "WHERE gallery_id=?",
            (now, now, gid),
        )

    def delete_translation(self, gid: int) -> None:
        with self._lock:
            self._db.execute("DELETE FROM translation_pages WHERE gallery_id=?", (gid,))
            self._db.execute("DELETE FROM translations WHERE gallery_id=?", (gid,))

    def reset_translated(self, gid: int) -> None:
        """Forget translations but keep OCR results, so a redo only calls the translator."""
        rows = self.translation_pages(gid)
        with self._lock:
            for page, p in rows.items():
                items = [{**it, "ko": None} for it in p["items"]]
                self._db.execute(
                    "UPDATE translation_pages SET items=?, translated=0 WHERE gallery_id=? AND page=?",
                    (json.dumps(items, ensure_ascii=False), gid, page),
                )

    def translation_pages(self, gid: int) -> dict[int, dict[str, Any]]:
        out = {}
        for r in self._all(
            "SELECT page, w, h, items, translated FROM translation_pages WHERE gallery_id=?", (gid,)
        ):
            out[r["page"]] = {
                "w": r["w"],
                "h": r["h"],
                "items": json.loads(r["items"]),
                "translated": bool(r["translated"]),
            }
        return out

    def put_translation_page(
        self, gid: int, page: int, w: int, h: int, items: list[dict[str, Any]], translated: bool
    ) -> None:
        self._exec(
            "INSERT INTO translation_pages(gallery_id, page, w, h, items, translated) "
            "VALUES(?, ?, ?, ?, ?, ?) ON CONFLICT(gallery_id, page) DO UPDATE SET w=excluded.w, "
            "h=excluded.h, items=excluded.items, translated=excluded.translated",
            (gid, page, w, h, json.dumps(items, ensure_ascii=False), int(translated)),
        )
