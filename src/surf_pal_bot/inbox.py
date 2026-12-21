"""Durable inbox for accepted Telegram updates.

The webhook persists an update before acknowledging it, then a single bounded
consumer schedules background processing. Interrupted or transiently failed
updates stay pending and are retried; completed ids are remembered for the
Telegram redelivery window so retries are not dispatched twice.
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Lock

SCHEMA = """
CREATE TABLE IF NOT EXISTS pending_updates (
    update_id INTEGER PRIMARY KEY,
    payload TEXT NOT NULL,
    user_id INTEGER,
    received_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS completed_updates (
    update_id INTEGER PRIMARY KEY,
    completed_at TEXT NOT NULL
);
"""


def _cutoff(now: datetime, max_age_hours: int) -> str:
    return (now - timedelta(hours=max_age_hours)).isoformat()


class PendingInbox:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.executescript(SCHEMA)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=5.0)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    def accept(
        self,
        update_id: int,
        payload: str,
        *,
        user_id: int | None = None,
        max_pending: int | None = None,
    ) -> str:
        """Atomically accept an update: accepted, duplicate, or full."""
        now = datetime.now(UTC).isoformat()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if (
                conn.execute(
                    "SELECT 1 FROM pending_updates WHERE update_id = ?", (update_id,)
                ).fetchone()
                or conn.execute(
                    "SELECT 1 FROM completed_updates WHERE update_id = ?", (update_id,)
                ).fetchone()
            ):
                conn.commit()
                return "duplicate"
            if max_pending is not None:
                count = conn.execute("SELECT COUNT(*) FROM pending_updates").fetchone()[0]
                if int(count) >= max_pending:
                    conn.commit()
                    return "full"
            conn.execute(
                """
                INSERT INTO pending_updates (update_id, payload, user_id, received_at)
                VALUES (?, ?, ?, ?)
                """,
                (update_id, payload, user_id, now),
            )
            conn.commit()
            return "accepted"

    def pending(self, limit: int | None = None) -> list[tuple[int, str, int | None]]:
        with self._connect() as conn:
            query = "SELECT update_id, payload, user_id FROM pending_updates ORDER BY update_id"
            params: tuple[int, ...] = ()
            if limit is not None:
                query += " LIMIT ?"
                params = (limit,)
            rows = conn.execute(query, params).fetchall()
        return [
            (int(row[0]), str(row[1]), int(row[2]) if row[2] is not None else None) for row in rows
        ]

    def complete(self, update_id: int) -> None:
        now = datetime.now(UTC).isoformat()
        with self._connect() as conn:
            conn.execute("DELETE FROM pending_updates WHERE update_id = ?", (update_id,))
            conn.execute(
                """
                INSERT INTO completed_updates (update_id, completed_at)
                VALUES (?, ?)
                ON CONFLICT(update_id) DO UPDATE SET completed_at = excluded.completed_at
                """,
                (update_id, now),
            )

    def delete_user_pending(self, user_id: int, *, through_update_id: int | None = None) -> int:
        with self._connect() as conn:
            if through_update_id is None:
                cursor = conn.execute("DELETE FROM pending_updates WHERE user_id = ?", (user_id,))
            else:
                cursor = conn.execute(
                    """
                    DELETE FROM pending_updates
                    WHERE user_id = ? AND update_id <= ?
                    """,
                    (user_id, through_update_id),
                )
            return int(cursor.rowcount or 0)

    def prune_old(self, max_age_hours: int) -> dict[str, int]:
        if max_age_hours <= 0:
            return {"pending": 0, "completed": 0}
        cutoff = _cutoff(datetime.now(UTC), max_age_hours)
        with self._connect() as conn:
            pending = conn.execute(
                "DELETE FROM pending_updates WHERE received_at < ?", (cutoff,)
            ).rowcount
            completed = conn.execute(
                "DELETE FROM completed_updates WHERE completed_at < ?", (cutoff,)
            ).rowcount
        return {"pending": int(pending or 0), "completed": int(completed or 0)}


class MemoryInbox:
    """In-process fallback with the same API for tests and ad-hoc runners."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._pending: dict[int, tuple[str, int | None, str]] = {}
        self._completed: dict[int, str] = {}

    def accept(
        self,
        update_id: int,
        payload: str,
        *,
        user_id: int | None = None,
        max_pending: int | None = None,
    ) -> str:
        with self._lock:
            if update_id in self._pending or update_id in self._completed:
                return "duplicate"
            if max_pending is not None and len(self._pending) >= max_pending:
                return "full"
            self._pending[update_id] = (payload, user_id, datetime.now(UTC).isoformat())
            return "accepted"

    def pending(self, limit: int | None = None) -> list[tuple[int, str, int | None]]:
        with self._lock:
            items = sorted(self._pending.items())
            if limit is not None:
                items = items[:limit]
            return [
                (update_id, payload, user_id) for update_id, (payload, user_id, _received) in items
            ]

    def complete(self, update_id: int) -> None:
        with self._lock:
            self._pending.pop(update_id, None)
            self._completed[update_id] = datetime.now(UTC).isoformat()

    def delete_user_pending(self, user_id: int, *, through_update_id: int | None = None) -> int:
        with self._lock:
            doomed = [
                update_id
                for update_id, (_payload, owner, _received) in self._pending.items()
                if owner == user_id
                and (through_update_id is None or update_id <= through_update_id)
            ]
            for update_id in doomed:
                self._pending.pop(update_id, None)
            return len(doomed)

    def prune_old(self, max_age_hours: int) -> dict[str, int]:
        if max_age_hours <= 0:
            return {"pending": 0, "completed": 0}
        cutoff = _cutoff(datetime.now(UTC), max_age_hours)
        with self._lock:
            pending = [
                update_id
                for update_id, (_payload, _owner, received) in self._pending.items()
                if received < cutoff
            ]
            for update_id in pending:
                self._pending.pop(update_id, None)
            completed = [
                update_id for update_id, done_at in self._completed.items() if done_at < cutoff
            ]
            for update_id in completed:
                self._completed.pop(update_id, None)
        return {"pending": len(pending), "completed": len(completed)}
