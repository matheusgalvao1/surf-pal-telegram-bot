"""Persistent per-user state: profiles and lightweight daily usage counters.

The bot is fully open, so a Telegram user is provisioned silently the first time
they message it. Everything is keyed by the Telegram user id, which Telegram
supplies on every update and which cannot be spoofed through the webhook.

SQLite lives on the Fly volume next to the sessions and forecast cache. The bot
runs a single machine, so a small local database is simpler and cheaper than a
networked store.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    user_id INTEGER PRIMARY KEY,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    blocked_at TEXT,
    deleted_at TEXT
);

CREATE TABLE IF NOT EXISTS daily_usage (
    user_id INTEGER NOT NULL,
    day TEXT NOT NULL,
    messages INTEGER NOT NULL DEFAULT 0,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    tool_calls INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (user_id, day)
);

CREATE INDEX IF NOT EXISTS idx_daily_usage_day ON daily_usage(day);
"""


@dataclass(frozen=True)
class UserRecord:
    user_id: int
    created_at: str
    updated_at: str
    blocked_at: str | None = None
    deleted_at: str | None = None

    @property
    def blocked(self) -> bool:
        return self.blocked_at is not None


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _today() -> str:
    return datetime.now(UTC).date().isoformat()


class UserStore:
    """Small SQLite-backed store for open signup and admin controls."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.executescript(SCHEMA)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    @staticmethod
    def _record(row: sqlite3.Row | None) -> UserRecord | None:
        if row is None:
            return None
        return UserRecord(
            user_id=int(row["user_id"]),
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
            blocked_at=row["blocked_at"],
            deleted_at=row["deleted_at"],
        )

    def ensure_user(self, user_id: int) -> UserRecord:
        """Create or refresh a user record without touching a block."""
        now = _now()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO users (user_id, created_at, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    updated_at = excluded.updated_at,
                    deleted_at = NULL
                """,
                (user_id, now, now),
            )
            row = conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
        record = self._record(row)
        assert record is not None
        return record

    def get_user(self, user_id: int) -> UserRecord | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
        return self._record(row)

    def set_blocked(self, user_id: int, blocked: bool) -> UserRecord:
        now = _now()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO users (user_id, created_at, updated_at, blocked_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    updated_at = excluded.updated_at,
                    blocked_at = ?
                """,
                (user_id, now, now, now if blocked else None, now if blocked else None),
            )
            row = conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
        record = self._record(row)
        assert record is not None
        return record

    def record_message(self, user_id: int, *, day: str | None = None) -> None:
        """Count an accepted model turn for today's lightweight stats."""
        self.ensure_user(user_id)
        day = day or _today()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO daily_usage (user_id, day, messages)
                VALUES (?, ?, 1)
                ON CONFLICT(user_id, day) DO UPDATE SET
                    messages = messages + 1
                """,
                (user_id, day),
            )

    def mark_deleted(self, user_id: int) -> None:
        """Remember that the user cleared their content; keep usage counters."""
        now = _now()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO users (user_id, created_at, updated_at, deleted_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    updated_at = excluded.updated_at,
                    deleted_at = excluded.deleted_at
                """,
                (user_id, now, now, now),
            )

    def prune_data(
        self,
        max_age_days: int,
        *,
        now: datetime | None = None,
    ) -> dict[str, int]:
        """Expire old usage counters and inactive non-blocked user records.

        Current-day usage and moderation blocks are preserved so quotas and
        bans cannot be reset by waiting for expiry.
        """
        if max_age_days <= 0:
            return {"usage_rows": 0, "users": 0}
        current = now or datetime.now(UTC)
        cutoff_date = (current.date() - timedelta(days=max_age_days)).isoformat()
        cutoff_iso = (current - timedelta(days=max_age_days)).isoformat()
        with self._connect() as conn:
            usage = conn.execute("DELETE FROM daily_usage WHERE day < ?", (cutoff_date,)).rowcount
            users = conn.execute(
                "DELETE FROM users WHERE updated_at < ? AND blocked_at IS NULL",
                (cutoff_iso,),
            ).rowcount
        return {"usage_rows": int(usage or 0), "users": int(users or 0)}

    def stats(self, *, day: str | None = None) -> dict[str, int]:
        day = day or _today()
        with self._connect() as conn:
            total_users = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
            blocked = conn.execute(
                "SELECT COUNT(*) FROM users WHERE blocked_at IS NOT NULL"
            ).fetchone()[0]
            active_today = conn.execute(
                "SELECT COUNT(*) FROM daily_usage WHERE day = ?", (day,)
            ).fetchone()[0]
            messages_today = conn.execute(
                "SELECT COALESCE(SUM(messages), 0) FROM daily_usage WHERE day = ?", (day,)
            ).fetchone()[0]
            messages_total = conn.execute(
                "SELECT COALESCE(SUM(messages), 0) FROM daily_usage"
            ).fetchone()[0]
        return {
            "users_total": int(total_users),
            "users_blocked": int(blocked),
            "users_active_today": int(active_today),
            "messages_today": int(messages_today),
            "messages_total": int(messages_total),
        }
