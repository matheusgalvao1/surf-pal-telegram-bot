"""Durable inbox for accepted Telegram updates.

The webhook persists an update before acknowledging it, then a single bounded
consumer schedules background processing. Interrupted or transiently failed
updates stay pending and are retried, while persisted replies and per-chunk
delivery progress prevent rerunning a completed model turn when a Telegram send
fails.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Lock
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS pending_updates (
    update_id INTEGER PRIMARY KEY,
    payload TEXT NOT NULL,
    user_id INTEGER,
    message_id INTEGER,
    reply TEXT,
    delivery_index INTEGER NOT NULL DEFAULT 0,
    attempts INTEGER NOT NULL DEFAULT 0,
    terminal INTEGER NOT NULL DEFAULT 0,
    next_attempt_at TEXT,
    received_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS completed_updates (
    update_id INTEGER PRIMARY KEY,
    completed_at TEXT NOT NULL
);
"""


class InboxPersistenceError(RuntimeError):
    """Inbox persistence could not be completed durably."""


@dataclass(frozen=True)
class PendingUpdate:
    update_id: int
    payload: str
    user_id: int | None
    message_id: int | None
    next_attempt_at: str | None
    terminal: bool = False


def _cutoff(now: datetime, max_age_hours: int) -> str:
    return (now - timedelta(hours=max_age_hours)).isoformat()


def _owner_from_payload(payload: str) -> tuple[int | None, int | None]:
    try:
        document = json.loads(payload)
        message = document.get("message") if isinstance(document, dict) else None
        if not isinstance(message, dict):
            return None, None
        chat = message.get("chat") if isinstance(message.get("chat"), dict) else {}
        sender = message.get("from") if isinstance(message.get("from"), dict) else {}
        owner = sender.get("id", chat.get("id"))
        message_id = message.get("message_id")
        return (
            int(owner) if isinstance(owner, int) else None,
            int(message_id) if isinstance(message_id, int) else None,
        )
    except (json.JSONDecodeError, TypeError, ValueError):
        return None, None


class PendingInbox:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.executescript(SCHEMA)
            self._upgrade_schema(conn)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    @staticmethod
    def _upgrade_schema(conn: sqlite3.Connection) -> None:
        """Upgrade an inbox table created by an earlier revision in place."""
        conn.execute("BEGIN IMMEDIATE")
        try:
            columns = {str(row[1]) for row in conn.execute("PRAGMA table_info(pending_updates)")}
            additions = {
                "user_id": "INTEGER",
                "message_id": "INTEGER",
                "reply": "TEXT",
                "delivery_index": "INTEGER NOT NULL DEFAULT 0",
                "attempts": "INTEGER NOT NULL DEFAULT 0",
                "terminal": "INTEGER NOT NULL DEFAULT 0",
                "next_attempt_at": "TEXT",
            }
            for column, ddl in additions.items():
                if column not in columns:
                    conn.execute(f"ALTER TABLE pending_updates ADD COLUMN {column} {ddl}")
            if "received_at" not in columns:
                conn.execute("ALTER TABLE pending_updates ADD COLUMN received_at TEXT")
                conn.execute(
                    "UPDATE pending_updates SET received_at = ? WHERE received_at IS NULL",
                    (datetime.now(UTC).isoformat(),),
                )
            rows = conn.execute(
                "SELECT update_id, payload FROM pending_updates "
                "WHERE user_id IS NULL OR message_id IS NULL"
            ).fetchall()
            for update_id, payload in rows:
                owner, message_id = _owner_from_payload(str(payload))
                conn.execute(
                    "UPDATE pending_updates SET user_id = COALESCE(user_id, ?), "
                    "message_id = COALESCE(message_id, ?) WHERE update_id = ?",
                    (owner, message_id, int(update_id)),
                )
            # Preserve quota decisions made by the previous update_id-keyed
            # schema for rows that are still pending across the upgrade.
            old_quota_table = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'update_quotas'"
            ).fetchone()
            if old_quota_table is not None:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS turn_quotas (
                        quota_key TEXT PRIMARY KEY,
                        user_id INTEGER NOT NULL,
                        day TEXT NOT NULL,
                        allowed INTEGER NOT NULL,
                        reason TEXT,
                        retry_after_seconds INTEGER NOT NULL DEFAULT 0,
                        created_at TEXT NOT NULL
                    )
                    """
                )
                migrated = conn.execute(
                    """
                    SELECT p.user_id AS pending_user_id, p.message_id AS pending_message_id,
                           q.day, q.allowed, q.reason, q.retry_after_seconds, q.created_at
                    FROM pending_updates p
                    JOIN update_quotas q ON q.update_id = p.update_id
                    WHERE p.user_id IS NOT NULL AND p.message_id IS NOT NULL
                    """
                ).fetchall()
                for row in migrated:
                    quota_key = f"{int(row[0])}:{int(row[1])}"
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO turn_quotas
                            (quota_key, user_id, day, allowed, reason,
                             retry_after_seconds, created_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            quota_key,
                            int(row[0]),
                            row[2],
                            int(row[3]),
                            row[4],
                            int(row[5]),
                            row[6],
                        ),
                    )
            conn.commit()
        except Exception:
            conn.rollback()
            raise

    def accept(
        self,
        update_id: int,
        payload: str,
        *,
        user_id: int | None = None,
        message_id: int | None = None,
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
                INSERT INTO pending_updates
                    (update_id, payload, user_id, message_id, received_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (update_id, payload, user_id, message_id, now),
            )
            conn.commit()
            return "accepted"

    def pending(self, limit: int | None = None) -> list[PendingUpdate]:
        with self._connect() as conn:
            query = (
                "SELECT update_id, payload, user_id, message_id, next_attempt_at, terminal "
                "FROM pending_updates ORDER BY update_id"
            )
            params: tuple[int, ...] = ()
            if limit is not None:
                query += " LIMIT ?"
                params = (limit,)
            rows = conn.execute(query, params).fetchall()
        return [
            PendingUpdate(
                update_id=int(row[0]),
                payload=str(row[1]),
                user_id=int(row[2]) if row[2] is not None else None,
                message_id=int(row[3]) if row[3] is not None else None,
                next_attempt_at=str(row[4]) if row[4] is not None else None,
                terminal=bool(int(row[5] or 0)),
            )
            for row in rows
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

    def save_reply(self, update_id: int, reply: str) -> None:
        """Persist a generated reply once; retries reuse it instead of the model."""
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE pending_updates
                SET reply = COALESCE(reply, ?)
                WHERE update_id = ?
                """,
                (reply, update_id),
            )

    def delivery_state(self, update_id: int) -> tuple[str | None, int]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT reply, delivery_index FROM pending_updates WHERE update_id = ?",
                (update_id,),
            ).fetchone()
        if row is None:
            return None, 0
        return (str(row[0]) if row[0] is not None else None, int(row[1] or 0))

    def advance_delivery(self, update_id: int, next_index: int) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE pending_updates SET delivery_index = MAX(delivery_index, ?) "
                "WHERE update_id = ?",
                (next_index, update_id),
            )

    def schedule_retry(self, update_id: int, delay_seconds: float, max_attempts: int) -> bool:
        """Persist a retry deadline; return False when attempts are exhausted."""
        now = datetime.now(UTC)
        due = (now + timedelta(seconds=max(0.0, delay_seconds))).isoformat()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT attempts FROM pending_updates WHERE update_id = ?", (update_id,)
            ).fetchone()
            if row is None:
                conn.commit()
                return False
            attempts = int(row["attempts"] or 0) + 1
            if max_attempts > 0 and attempts >= max_attempts:
                conn.execute(
                    "UPDATE pending_updates SET attempts = ?, terminal = 1, "
                    "next_attempt_at = NULL WHERE update_id = ?",
                    (attempts, update_id),
                )
                conn.commit()
                return False
            conn.execute(
                "UPDATE pending_updates SET attempts = ?, next_attempt_at = ? WHERE update_id = ?",
                (attempts, due, update_id),
            )
            conn.commit()
            return True

    def defer(self, update_id: int, delay_seconds: float) -> bool:
        """Defer a storage-failed row without spending Telegram delivery attempts."""
        due = (datetime.now(UTC) + timedelta(seconds=max(0.0, delay_seconds))).isoformat()
        with self._connect() as conn:
            cursor = conn.execute(
                "UPDATE pending_updates SET next_attempt_at = ? WHERE update_id = ?",
                (due, update_id),
            )
            return bool(cursor.rowcount)

    def delete_user_pending(
        self,
        user_id: int,
        *,
        before_message_id: int | None = None,
    ) -> int:
        with self._connect() as conn:
            if before_message_id is None:
                cursor = conn.execute("DELETE FROM pending_updates WHERE user_id = ?", (user_id,))
            else:
                cursor = conn.execute(
                    """
                    DELETE FROM pending_updates
                    WHERE user_id = ?
                      AND (message_id IS NULL OR message_id < ?)
                    """,
                    (user_id, before_message_id),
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
        self._pending: dict[int, dict[str, Any]] = {}
        self._completed: dict[int, str] = {}

    def accept(
        self,
        update_id: int,
        payload: str,
        *,
        user_id: int | None = None,
        message_id: int | None = None,
        max_pending: int | None = None,
    ) -> str:
        with self._lock:
            if update_id in self._pending or update_id in self._completed:
                return "duplicate"
            if max_pending is not None and len(self._pending) >= max_pending:
                return "full"
            self._pending[update_id] = {
                "payload": payload,
                "user_id": user_id,
                "message_id": message_id,
                "reply": None,
                "delivery_index": 0,
                "attempts": 0,
                "terminal": False,
                "next_attempt_at": None,
                "received_at": datetime.now(UTC).isoformat(),
            }
            return "accepted"

    def pending(self, limit: int | None = None) -> list[PendingUpdate]:
        with self._lock:
            items = sorted(self._pending.items())
            if limit is not None:
                items = items[:limit]
            return [
                PendingUpdate(
                    update_id=update_id,
                    payload=str(record["payload"]),
                    user_id=record["user_id"],
                    message_id=record["message_id"],
                    next_attempt_at=record["next_attempt_at"],
                    terminal=bool(record.get("terminal", False)),
                )
                for update_id, record in items
            ]

    def complete(self, update_id: int) -> None:
        with self._lock:
            self._pending.pop(update_id, None)
            self._completed[update_id] = datetime.now(UTC).isoformat()

    def save_reply(self, update_id: int, reply: str) -> None:
        with self._lock:
            record = self._pending.get(update_id)
            if record is not None and record["reply"] is None:
                record["reply"] = reply

    def delivery_state(self, update_id: int) -> tuple[str | None, int]:
        with self._lock:
            record = self._pending.get(update_id)
            if record is None:
                return None, 0
            return record["reply"], int(record["delivery_index"])

    def advance_delivery(self, update_id: int, next_index: int) -> None:
        with self._lock:
            record = self._pending.get(update_id)
            if record is not None:
                record["delivery_index"] = max(int(record["delivery_index"]), next_index)

    def schedule_retry(self, update_id: int, delay_seconds: float, max_attempts: int) -> bool:
        with self._lock:
            record = self._pending.get(update_id)
            if record is None:
                return False
            attempts = int(record["attempts"]) + 1
            if max_attempts > 0 and attempts >= max_attempts:
                record["attempts"] = attempts
                record["terminal"] = True
                record["next_attempt_at"] = None
                return False
            record["attempts"] = attempts
            record["next_attempt_at"] = (
                datetime.now(UTC) + timedelta(seconds=max(0.0, delay_seconds))
            ).isoformat()
            return True

    def defer(self, update_id: int, delay_seconds: float) -> bool:
        with self._lock:
            record = self._pending.get(update_id)
            if record is None:
                return False
            record["next_attempt_at"] = (
                datetime.now(UTC) + timedelta(seconds=max(0.0, delay_seconds))
            ).isoformat()
            return True

    def delete_user_pending(
        self,
        user_id: int,
        *,
        before_message_id: int | None = None,
    ) -> int:
        with self._lock:
            doomed = [
                update_id
                for update_id, record in self._pending.items()
                if record["user_id"] == user_id
                and (
                    before_message_id is None
                    or record["message_id"] is None
                    or int(record["message_id"]) < before_message_id
                )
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
                for update_id, record in self._pending.items()
                if str(record["received_at"]) < cutoff
            ]
            for update_id in pending:
                self._pending.pop(update_id, None)
            completed = [
                update_id for update_id, done_at in self._completed.items() if done_at < cutoff
            ]
            for update_id in completed:
                self._completed.pop(update_id, None)
        return {"pending": len(pending), "completed": len(completed)}


class ReplyCache:
    """Small in-process stash of generated replies for storage-outage recovery."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._entries: dict[int, tuple[int, int, str, int]] = {}

    def get(self, update_id: int) -> tuple[str, int] | None:
        with self._lock:
            entry = self._entries.get(update_id)
            if entry is None:
                return None
            return entry[2], entry[3]

    def set(
        self,
        update_id: int,
        user_id: int,
        message_id: int,
        reply: str,
        index: int,
    ) -> None:
        with self._lock:
            self._entries[update_id] = (user_id, message_id, reply, index)

    def pop(self, update_id: int) -> None:
        with self._lock:
            self._entries.pop(update_id, None)

    def evict_before_message(self, user_id: int, message_id: int) -> None:
        with self._lock:
            for update_id in [
                key
                for key, (owner, row_message_id, _reply, _index) in self._entries.items()
                if owner == user_id and row_message_id < message_id
            ]:
                self._entries.pop(update_id, None)

    def retain(self, update_ids: set[int]) -> None:
        with self._lock:
            for update_id in list(self._entries):
                if update_id not in update_ids:
                    self._entries.pop(update_id, None)
