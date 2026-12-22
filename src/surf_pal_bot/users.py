"""Persistent per-user state: profiles and lightweight daily usage counters.

The bot is fully open, so a Telegram user is provisioned silently the first time
they message it. Everything is keyed by the Telegram user id, which Telegram
supplies on every update and which cannot be spoofed through the webhook.

SQLite lives on the Fly volume next to the sessions and forecast cache. The bot
runs a single machine, so a small local database is simpler and cheaper than a
networked store.
"""

from __future__ import annotations

import math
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

CREATE TABLE IF NOT EXISTS rate_limits (
    user_id INTEGER PRIMARY KEY,
    tokens REAL NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS turn_quotas (
    quota_key TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL,
    day TEXT NOT NULL,
    allowed INTEGER NOT NULL,
    reason TEXT,
    retry_after_seconds INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS deleted_messages (
    chat_id INTEGER PRIMARY KEY,
    through_message_id INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS delete_commands (
    chat_id INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    completed_at TEXT NOT NULL,
    PRIMARY KEY (chat_id, message_id)
);

CREATE TABLE IF NOT EXISTS reset_commands (
    chat_id INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    completed_at TEXT NOT NULL,
    PRIMARY KEY (chat_id, message_id)
);

CREATE TABLE IF NOT EXISTS reset_intents (
    chat_id INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    token TEXT NOT NULL,
    retired_path TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'prepared',
    created_at TEXT NOT NULL,
    PRIMARY KEY (chat_id, message_id)
);
"""


@dataclass(frozen=True)
class LimitDecision:
    """Result of a per-message quota check."""

    allowed: bool
    reason: str | None = None
    retry_after_seconds: int = 0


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
            self._migrate_schema(conn)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    @staticmethod
    def _migrate_schema(conn: sqlite3.Connection) -> None:
        """Upgrade older reset_intents schemas in place."""
        columns = {str(row[1]) for row in conn.execute("PRAGMA table_info(reset_intents)")}
        expected = {"chat_id", "message_id", "token", "retired_path", "state", "created_at"}
        if not columns or expected <= columns:
            return
        intermediate = {"token", "retired_path", "created_at"} <= columns
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute("ALTER TABLE reset_intents RENAME TO reset_intents_legacy")
            conn.execute(
                """
                CREATE TABLE reset_intents (
                    chat_id INTEGER NOT NULL,
                    message_id INTEGER NOT NULL,
                    token TEXT NOT NULL,
                    retired_path TEXT NOT NULL,
                    state TEXT NOT NULL DEFAULT 'prepared',
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (chat_id, message_id)
                )
                """
            )
            if intermediate:
                # 1771838 added token/retired_path but had no state column.
                # Preserve completed resets; treat unfinished intents as aborted
                # so a replay cannot clear the current session.
                conn.execute(
                    """
                    INSERT INTO reset_intents
                        (chat_id, message_id, token, retired_path, state, created_at)
                    SELECT i.chat_id, i.message_id, i.token, i.retired_path,
                           CASE WHEN c.chat_id IS NOT NULL THEN 'completed' ELSE 'aborted' END,
                           i.created_at
                    FROM reset_intents_legacy i
                    LEFT JOIN reset_commands c
                      ON c.chat_id = i.chat_id AND c.message_id = i.message_id
                    """
                )
            else:
                # cdb2982 stored only a path list, which cannot identify a
                # session generation; mark these intents aborted.
                conn.execute(
                    """
                    INSERT INTO reset_intents
                        (chat_id, message_id, token, retired_path, state, created_at)
                    SELECT chat_id, message_id,
                           'legacy-' || chat_id || '-' || message_id,
                           '', 'aborted', created_at
                    FROM reset_intents_legacy
                    """
                )
            conn.execute("DROP TABLE reset_intents_legacy")
            conn.commit()
        except Exception:
            conn.rollback()
            raise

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

    def record_usage(
        self,
        user_id: int,
        *,
        input_tokens: int = 0,
        output_tokens: int = 0,
        tool_calls: int = 0,
        day: str | None = None,
    ) -> None:
        """Add model/tool usage to today's counters."""
        self.ensure_user(user_id)
        day = day or _today()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO daily_usage (user_id, day, input_tokens, output_tokens, tool_calls)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(user_id, day) DO UPDATE SET
                    input_tokens = input_tokens + excluded.input_tokens,
                    output_tokens = output_tokens + excluded.output_tokens,
                    tool_calls = tool_calls + excluded.tool_calls
                """,
                (user_id, day, max(0, input_tokens), max(0, output_tokens), max(0, tool_calls)),
            )

    def consume_message(
        self,
        user_id: int,
        *,
        daily_cap: int = 0,
        global_cap: int = 0,
        burst_capacity: int = 0,
        burst_window_seconds: float = 60.0,
        now: datetime | None = None,
        allow_blocked: bool = False,
        quota_key: str | None = None,
    ) -> LimitDecision:
        """Atomically check limits and count one accepted message.

        The transaction prevents concurrent webhook tasks from racing past the
        per-user/global daily caps. The token bucket state is stored in SQLite so
        an autostop cold start does not reset a user's burst allowance.
        """
        self.ensure_user(user_id)

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            # Sample the clock after taking the write lock so concurrent
            # transactions cannot store timestamps out of order.
            if not allow_blocked:
                user_row = conn.execute(
                    "SELECT blocked_at FROM users WHERE user_id = ?", (user_id,)
                ).fetchone()
                if user_row is not None and user_row["blocked_at"] is not None:
                    conn.commit()
                    return LimitDecision(False, "blocked")
            current = now or datetime.now(UTC)
            day = current.date().isoformat()
            if quota_key is not None:
                prior = conn.execute(
                    """
                    SELECT allowed, reason, retry_after_seconds
                    FROM turn_quotas WHERE quota_key = ?
                    """,
                    (quota_key,),
                ).fetchone()
                if prior is not None:
                    conn.commit()
                    return LimitDecision(
                        bool(int(prior["allowed"])),
                        prior["reason"],
                        int(prior["retry_after_seconds"]),
                    )

            def remember(decision: LimitDecision) -> None:
                if quota_key is None:
                    return
                conn.execute(
                    """
                    INSERT OR REPLACE INTO turn_quotas
                        (quota_key, user_id, day, allowed, reason, retry_after_seconds, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        quota_key,
                        user_id,
                        day,
                        int(decision.allowed),
                        decision.reason,
                        decision.retry_after_seconds,
                        current.isoformat(),
                    ),
                )

            if daily_cap > 0:
                row = conn.execute(
                    "SELECT messages FROM daily_usage WHERE user_id = ? AND day = ?",
                    (user_id, day),
                ).fetchone()
                if row is not None and int(row["messages"]) >= daily_cap:
                    decision = LimitDecision(False, "daily")
                    remember(decision)
                    conn.commit()
                    return decision
            if global_cap > 0:
                total = conn.execute(
                    "SELECT COALESCE(SUM(messages), 0) FROM daily_usage WHERE day = ?",
                    (day,),
                ).fetchone()[0]
                if int(total) >= global_cap:
                    decision = LimitDecision(False, "global")
                    remember(decision)
                    conn.commit()
                    return decision

            if burst_capacity > 0 and burst_window_seconds > 0:
                refill_rate = burst_capacity / burst_window_seconds
                row = conn.execute(
                    "SELECT tokens, updated_at FROM rate_limits WHERE user_id = ?",
                    (user_id,),
                ).fetchone()
                tokens = float(burst_capacity)
                stamp = current
                if row is not None:
                    previous = datetime.fromisoformat(str(row["updated_at"]))
                    elapsed = max(0.0, (current - previous).total_seconds())
                    tokens = min(
                        float(burst_capacity), float(row["tokens"]) + elapsed * refill_rate
                    )
                    # Never move the bucket clock backward if an older caller
                    # supplies an earlier timestamp.
                    if previous > current:
                        stamp = previous
                if tokens < 1.0:
                    conn.execute(
                        """
                        INSERT INTO rate_limits (user_id, tokens, updated_at)
                        VALUES (?, ?, ?)
                        ON CONFLICT(user_id) DO UPDATE SET
                            tokens = excluded.tokens,
                            updated_at = excluded.updated_at
                        """,
                        (user_id, tokens, stamp.isoformat()),
                    )
                    retry = max(1, math.ceil((1.0 - tokens) / refill_rate))
                    decision = LimitDecision(False, "burst", retry)
                    remember(decision)
                    conn.commit()
                    return decision
                tokens -= 1.0
                conn.execute(
                    """
                    INSERT INTO rate_limits (user_id, tokens, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(user_id) DO UPDATE SET
                        tokens = excluded.tokens,
                        updated_at = excluded.updated_at
                    """,
                    (user_id, tokens, stamp.isoformat()),
                )

            conn.execute(
                """
                INSERT INTO daily_usage (user_id, day, messages)
                VALUES (?, ?, 1)
                ON CONFLICT(user_id, day) DO UPDATE SET
                    messages = messages + 1
                """,
                (user_id, day),
            )
            remember(LimitDecision(True))
            conn.commit()
            return LimitDecision(True)
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def mark_delete_cutoff(self, chat_id: int, through_message_id: int | None) -> None:
        """Invalidate queued turns at or before this /delete message id."""
        if through_message_id is None:
            return
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO deleted_messages (chat_id, through_message_id)
                VALUES (?, ?)
                ON CONFLICT(chat_id) DO UPDATE SET
                    through_message_id = MAX(through_message_id, excluded.through_message_id)
                """,
                (chat_id, through_message_id),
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

    def is_message_obsolete(self, chat_id: int, message_id: int | None) -> bool:
        """True when a message predates this chat's latest /delete."""
        if message_id is None:
            return False
        with self._connect() as conn:
            row = conn.execute(
                "SELECT through_message_id FROM deleted_messages WHERE chat_id = ?",
                (chat_id,),
            ).fetchone()
        return row is not None and message_id <= int(row["through_message_id"])

    def is_delete_superseded(self, chat_id: int, message_id: int) -> bool:
        """True only when a strictly newer /delete has already completed."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT through_message_id FROM deleted_messages WHERE chat_id = ?",
                (chat_id,),
            ).fetchone()
        return row is not None and int(row["through_message_id"]) > message_id

    def delete_already_completed(self, chat_id: int, message_id: int) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM delete_commands WHERE chat_id = ? AND message_id = ?",
                (chat_id, message_id),
            ).fetchone()
        return row is not None

    def record_delete_completed(self, chat_id: int, message_id: int) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO delete_commands (chat_id, message_id, completed_at)
                VALUES (?, ?, ?)
                """,
                (chat_id, message_id, _now()),
            )

    def get_reset_intent(self, chat_id: int, message_id: int) -> tuple[str, str, str] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT token, retired_path, state FROM reset_intents "
                "WHERE chat_id = ? AND message_id = ?",
                (chat_id, message_id),
            ).fetchone()
        if row is None:
            return None
        return str(row["token"]), str(row["retired_path"]), str(row["state"])

    def save_reset_intent(
        self,
        chat_id: int,
        message_id: int,
        token: str,
        retired_path: str,
        *,
        state: str = "prepared",
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO reset_intents
                    (chat_id, message_id, token, retired_path, state, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (chat_id, message_id, token, retired_path, state, _now()),
            )

    def set_reset_intent_state(self, chat_id: int, message_id: int, state: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE reset_intents SET state = ? WHERE chat_id = ? AND message_id = ?",
                (state, chat_id, message_id),
            )

    def has_prepared_reset(self, chat_id: int) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM reset_intents WHERE chat_id = ? AND state = 'prepared'",
                (chat_id,),
            ).fetchone()
        return row is not None

    def reconcile_prepared_resets(
        self, pending_pairs: set[tuple[int, int]]
    ) -> list[tuple[int, int]]:
        """Abort prepared intents whose inbox rows disappeared, unblocking turns."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT chat_id, message_id FROM reset_intents WHERE state = 'prepared'"
            ).fetchall()
            orphans = [
                (int(row["chat_id"]), int(row["message_id"]))
                for row in rows
                if (int(row["chat_id"]), int(row["message_id"])) not in pending_pairs
            ]
            for chat_id, message_id in orphans:
                conn.execute(
                    "UPDATE reset_intents SET state = 'aborted' "
                    "WHERE chat_id = ? AND message_id = ?",
                    (chat_id, message_id),
                )
        return orphans

    def clear_reset_state(self, chat_id: int, *, before_message_id: int | None = None) -> None:
        with self._connect() as conn:
            if before_message_id is None:
                conn.execute("DELETE FROM reset_intents WHERE chat_id = ?", (chat_id,))
                conn.execute("DELETE FROM reset_commands WHERE chat_id = ?", (chat_id,))
            else:
                conn.execute(
                    "DELETE FROM reset_intents WHERE chat_id = ? AND message_id < ?",
                    (chat_id, before_message_id),
                )
                conn.execute(
                    "DELETE FROM reset_commands WHERE chat_id = ? AND message_id < ?",
                    (chat_id, before_message_id),
                )

    def reset_already_completed(self, chat_id: int, message_id: int) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM reset_commands WHERE chat_id = ? AND message_id = ?",
                (chat_id, message_id),
            ).fetchone()
        return row is not None

    def record_reset_completed(self, chat_id: int, message_id: int) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO reset_commands (chat_id, message_id, completed_at)
                VALUES (?, ?, ?)
                """,
                (chat_id, message_id, _now()),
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
            conn.execute("DELETE FROM rate_limits WHERE updated_at < ?", (cutoff_iso,))
            conn.execute("DELETE FROM turn_quotas WHERE created_at < ?", (cutoff_iso,))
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
            input_tokens = conn.execute(
                "SELECT COALESCE(SUM(input_tokens), 0) FROM daily_usage WHERE day = ?", (day,)
            ).fetchone()[0]
            output_tokens = conn.execute(
                "SELECT COALESCE(SUM(output_tokens), 0) FROM daily_usage WHERE day = ?", (day,)
            ).fetchone()[0]
        return {
            "users_total": int(total_users),
            "users_blocked": int(blocked),
            "users_active_today": int(active_today),
            "messages_today": int(messages_today),
            "messages_total": int(messages_total),
            "input_tokens_today": int(input_tokens),
            "output_tokens_today": int(output_tokens),
        }
