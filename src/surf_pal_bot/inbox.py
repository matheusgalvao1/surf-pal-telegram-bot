"""Durable inbox for accepted Telegram updates.

The webhook acknowledges updates as soon as they are persisted here, then
processes them in the background. If the machine stops mid-turn, the update is
still pending and is replayed after the next cold start instead of being lost.
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS pending_updates (
    update_id INTEGER PRIMARY KEY,
    payload TEXT NOT NULL,
    received_at TEXT NOT NULL
);
"""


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

    def add(self, update_id: int, payload: str) -> bool:
        """Persist an update; return False if it was already pending."""
        with self._connect() as conn:
            cursor = conn.execute(
                """
                INSERT OR IGNORE INTO pending_updates (update_id, payload, received_at)
                VALUES (?, ?, ?)
                """,
                (update_id, payload, datetime.now(UTC).isoformat()),
            )
            return cursor.rowcount > 0

    def remove(self, update_id: int) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM pending_updates WHERE update_id = ?", (update_id,))

    def pending(self) -> list[tuple[int, str]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT update_id, payload FROM pending_updates ORDER BY update_id"
            ).fetchall()
        return [(int(row[0]), str(row[1])) for row in rows]
