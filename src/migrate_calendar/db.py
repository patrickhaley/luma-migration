from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

_SCHEMA = """
CREATE TABLE IF NOT EXISTS event_mapping (
    wp_post_id         INTEGER PRIMARY KEY,
    luma_event_api_id  TEXT,
    luma_url           TEXT,
    status             TEXT NOT NULL DEFAULT 'pending',
    last_error         TEXT,
    migrated_at        TEXT
);

CREATE TABLE IF NOT EXISTS rsvp_mapping (
    wp_post_id  INTEGER NOT NULL,
    email       TEXT NOT NULL,
    name        TEXT,
    status      TEXT NOT NULL DEFAULT 'pending',
    last_error  TEXT,
    PRIMARY KEY (wp_post_id, email)
);

CREATE TABLE IF NOT EXISTS meta (
    key    TEXT PRIMARY KEY,
    value  TEXT
);
"""


@dataclass(frozen=True)
class EventRow:
    wp_post_id: int
    luma_event_api_id: Optional[str]
    luma_url: Optional[str]
    status: str
    last_error: Optional[str]
    migrated_at: Optional[str]


@dataclass(frozen=True)
class RsvpRow:
    wp_post_id: int
    email: str
    name: Optional[str]
    status: str
    last_error: Optional[str]


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class MappingDB:
    def __init__(self, path: Path) -> None:
        self._path = Path(path)
        self._conn = sqlite3.connect(self._path)
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(_SCHEMA)
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()

    # ---- events ----

    def upsert_event_pending(self, wp_post_id: int) -> None:
        self._conn.execute(
            """
            INSERT INTO event_mapping (wp_post_id, status)
            VALUES (?, 'pending')
            ON CONFLICT(wp_post_id) DO NOTHING
            """,
            (wp_post_id,),
        )
        self._conn.commit()

    def mark_event_migrated(
        self, wp_post_id: int, luma_event_api_id: str, luma_url: str
    ) -> None:
        self._conn.execute(
            """
            INSERT INTO event_mapping
                (wp_post_id, luma_event_api_id, luma_url, status, migrated_at, last_error)
            VALUES (?, ?, ?, 'migrated', ?, NULL)
            ON CONFLICT(wp_post_id) DO UPDATE SET
                luma_event_api_id = excluded.luma_event_api_id,
                luma_url          = excluded.luma_url,
                status            = 'migrated',
                migrated_at       = excluded.migrated_at,
                last_error        = NULL
            """,
            (wp_post_id, luma_event_api_id, luma_url, _now_iso()),
        )
        self._conn.commit()

    def mark_event_failed(self, wp_post_id: int, error: str) -> None:
        self._conn.execute(
            """
            INSERT INTO event_mapping (wp_post_id, status, last_error)
            VALUES (?, 'failed', ?)
            ON CONFLICT(wp_post_id) DO UPDATE SET
                status     = 'failed',
                last_error = excluded.last_error
            """,
            (wp_post_id, error),
        )
        self._conn.commit()

    def reset_event_to_pending(self, wp_post_id: int) -> None:
        self._conn.execute(
            """
            UPDATE event_mapping
            SET status = 'pending',
                luma_event_api_id = NULL,
                luma_url = NULL,
                migrated_at = NULL,
                last_error = NULL
            WHERE wp_post_id = ?
            """,
            (wp_post_id,),
        )
        self._conn.commit()

    def get_event(self, wp_post_id: int) -> Optional[EventRow]:
        cur = self._conn.execute(
            "SELECT * FROM event_mapping WHERE wp_post_id = ?", (wp_post_id,)
        )
        row = cur.fetchone()
        return _event_from_row(row) if row else None

    def is_migrated(self, wp_post_id: int) -> bool:
        cur = self._conn.execute(
            "SELECT status FROM event_mapping WHERE wp_post_id = ?", (wp_post_id,)
        )
        row = cur.fetchone()
        return bool(row) and row["status"] == "migrated"

    def iter_pending_events(self) -> Iterator[EventRow]:
        cur = self._conn.execute(
            "SELECT * FROM event_mapping WHERE status != 'migrated' ORDER BY wp_post_id"
        )
        for row in cur.fetchall():
            yield _event_from_row(row)

    def iter_migrated_urls(self) -> Iterator[tuple[int, str]]:
        cur = self._conn.execute(
            "SELECT wp_post_id, luma_url FROM event_mapping WHERE status = 'migrated'"
        )
        for row in cur.fetchall():
            yield row["wp_post_id"], row["luma_url"]

    def event_counts(self) -> dict[str, int]:
        cur = self._conn.execute(
            "SELECT status, COUNT(*) AS n FROM event_mapping GROUP BY status"
        )
        return {row["status"]: row["n"] for row in cur.fetchall()}

    # ---- rsvps ----

    def upsert_rsvp_pending(
        self, wp_post_id: int, email: str, name: Optional[str] = None
    ) -> None:
        self._conn.execute(
            """
            INSERT INTO rsvp_mapping (wp_post_id, email, name, status)
            VALUES (?, ?, ?, 'pending')
            ON CONFLICT(wp_post_id, email) DO UPDATE SET
                name = COALESCE(excluded.name, rsvp_mapping.name)
            """,
            (wp_post_id, email, name),
        )
        self._conn.commit()

    def mark_rsvp_added(self, wp_post_id: int, email: str) -> None:
        self._conn.execute(
            """
            UPDATE rsvp_mapping
            SET status = 'added', last_error = NULL
            WHERE wp_post_id = ? AND email = ?
            """,
            (wp_post_id, email),
        )
        self._conn.commit()

    def mark_rsvp_failed(self, wp_post_id: int, email: str, error: str) -> None:
        self._conn.execute(
            """
            UPDATE rsvp_mapping
            SET status = 'failed', last_error = ?
            WHERE wp_post_id = ? AND email = ?
            """,
            (error, wp_post_id, email),
        )
        self._conn.commit()

    def get_rsvp(self, wp_post_id: int, email: str) -> Optional[RsvpRow]:
        cur = self._conn.execute(
            "SELECT * FROM rsvp_mapping WHERE wp_post_id = ? AND email = ?",
            (wp_post_id, email),
        )
        row = cur.fetchone()
        return _rsvp_from_row(row) if row else None

    def iter_pending_rsvps(self, wp_post_id: int) -> Iterator[RsvpRow]:
        cur = self._conn.execute(
            """
            SELECT * FROM rsvp_mapping
            WHERE wp_post_id = ? AND status != 'added'
            """,
            (wp_post_id,),
        )
        for row in cur.fetchall():
            yield _rsvp_from_row(row)

    # ---- smoke test gate ----

    def record_smoke_test_passed(self) -> None:
        self._conn.execute(
            """
            INSERT INTO meta (key, value)
            VALUES ('smoke_test_passed_at', ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """,
            (_now_iso(),),
        )
        self._conn.commit()

    def smoke_test_passed(self) -> bool:
        cur = self._conn.execute(
            "SELECT value FROM meta WHERE key = 'smoke_test_passed_at'"
        )
        row = cur.fetchone()
        return bool(row and row["value"])


def _event_from_row(row: sqlite3.Row) -> EventRow:
    return EventRow(
        wp_post_id=row["wp_post_id"],
        luma_event_api_id=row["luma_event_api_id"],
        luma_url=row["luma_url"],
        status=row["status"],
        last_error=row["last_error"],
        migrated_at=row["migrated_at"],
    )


def _rsvp_from_row(row: sqlite3.Row) -> RsvpRow:
    return RsvpRow(
        wp_post_id=row["wp_post_id"],
        email=row["email"],
        name=row["name"],
        status=row["status"],
        last_error=row["last_error"],
    )
