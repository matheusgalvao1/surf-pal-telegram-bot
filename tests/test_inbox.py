from __future__ import annotations

import sqlite3
from pathlib import Path

from surf_pal_bot.inbox import PendingInbox


def test_pending_inbox_roundtrip_is_idempotent(tmp_path: Path) -> None:
    inbox = PendingInbox(tmp_path / "bot.db")

    assert inbox.accept(10, '{"update_id": 10}', user_id=1, message_id=10) == "accepted"
    assert inbox.accept(10, '{"update_id": 10}', user_id=1, message_id=10) == "duplicate"
    assert inbox.accept(2, '{"update_id": 2}', user_id=2, message_id=2) == "accepted"
    rows = inbox.pending()
    assert [(row.update_id, row.user_id, row.message_id) for row in rows] == [
        (2, 2, 2),
        (10, 1, 10),
    ]

    inbox.complete(10)
    assert [row.update_id for row in inbox.pending()] == [2]
    assert inbox.accept(10, '{"update_id": 10}', user_id=1, message_id=10) == "duplicate"


def test_pending_inbox_capacity_and_delete_user_are_atomic(tmp_path: Path) -> None:
    inbox = PendingInbox(tmp_path / "bot.db")
    assert inbox.accept(1, "a", user_id=7, message_id=1, max_pending=1) == "accepted"
    assert inbox.accept(2, "b", user_id=7, message_id=2, max_pending=1) == "full"
    assert inbox.accept(3, "c", user_id=8, message_id=3, max_pending=2) == "accepted"
    assert inbox.accept(4, "d", user_id=7, message_id=4, max_pending=3) == "accepted"

    # Strictly older than the /delete message: keeps message 4 and other users.
    assert inbox.delete_user_pending(7, before_message_id=4) == 1
    assert [row.update_id for row in inbox.pending()] == [3, 4]


def test_pending_inbox_prunes_expired_pending_and_completed(tmp_path: Path) -> None:
    inbox = PendingInbox(tmp_path / "bot.db")
    inbox.accept(1, "a", user_id=7, message_id=1)
    inbox.accept(2, "b", user_id=8, message_id=2)
    inbox.complete(2)
    with sqlite3.connect(tmp_path / "bot.db") as conn:
        conn.execute("UPDATE pending_updates SET received_at = '2000-01-01T00:00:00+00:00'")
        conn.execute("UPDATE completed_updates SET completed_at = '2000-01-01T00:00:00+00:00'")

    assert inbox.prune_old(24) == {"pending": 1, "completed": 1}
    assert inbox.pending() == []


def test_pending_inbox_persists_reply_delivery_progress_and_retry(tmp_path: Path) -> None:
    inbox = PendingInbox(tmp_path / "bot.db")
    inbox.accept(5, "p", user_id=7, message_id=5)
    inbox.save_reply(5, "hello")
    inbox.advance_delivery(5, 1)
    assert inbox.delivery_state(5) == ("hello", 1)

    assert inbox.schedule_retry(5, 30, max_attempts=3) is True
    row = inbox.pending()[0]
    assert row.next_attempt_at is not None
    assert inbox.delivery_state(5) == ("hello", 1)


def test_pending_inbox_upgrades_old_table_and_backfills_owners(tmp_path: Path) -> None:
    path = tmp_path / "bot.db"
    payload = (
        '{"update_id": 9, "message": {"message_id": 44, "date": 1700000000, '
        '"chat": {"id": 7, "type": "private"}, '
        '"from": {"id": 7, "is_bot": false, "first_name": "X"}, "text": "hi"}}'
    )
    with sqlite3.connect(path) as conn:
        conn.execute(
            """
            CREATE TABLE pending_updates (
                update_id INTEGER PRIMARY KEY,
                payload TEXT NOT NULL,
                received_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            "INSERT INTO pending_updates VALUES (?, ?, ?)",
            (9, payload, "2026-12-21T00:00:00+00:00"),
        )

    inbox = PendingInbox(path)
    rows = inbox.pending()

    assert len(rows) == 1
    assert rows[0].user_id == 7
    assert rows[0].message_id == 44
    assert inbox.accept(10, payload, user_id=7, message_id=45) == "accepted"
    inbox.complete(9)
    assert [row.update_id for row in inbox.pending()] == [10]
