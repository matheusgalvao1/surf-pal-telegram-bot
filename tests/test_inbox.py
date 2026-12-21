from __future__ import annotations

from pathlib import Path

from surf_pal_bot.inbox import PendingInbox


def test_pending_inbox_roundtrip_is_idempotent(tmp_path: Path) -> None:
    inbox = PendingInbox(tmp_path / "bot.db")

    assert inbox.accept(10, '{"update_id": 10}', user_id=1) == "accepted"
    assert inbox.accept(10, '{"update_id": 10}', user_id=1) == "duplicate"
    assert inbox.accept(2, '{"update_id": 2}', user_id=2) == "accepted"
    assert inbox.pending() == [
        (2, '{"update_id": 2}', 2),
        (10, '{"update_id": 10}', 1),
    ]

    inbox.complete(10)
    assert inbox.pending() == [(2, '{"update_id": 2}', 2)]
    assert inbox.accept(10, '{"update_id": 10}', user_id=1) == "duplicate"


def test_pending_inbox_capacity_and_delete_user_are_atomic(tmp_path: Path) -> None:
    inbox = PendingInbox(tmp_path / "bot.db")
    assert inbox.accept(1, "a", user_id=7, max_pending=1) == "accepted"
    assert inbox.accept(2, "b", user_id=7, max_pending=1) == "full"
    assert inbox.accept(3, "c", user_id=8, max_pending=2) == "accepted"

    assert inbox.delete_user_pending(7, through_update_id=2) == 1
    assert [row[0] for row in inbox.pending()] == [3]


def test_pending_inbox_prunes_expired_pending_and_completed(tmp_path: Path) -> None:
    import sqlite3

    inbox = PendingInbox(tmp_path / "bot.db")
    inbox.accept(1, "a", user_id=7)
    inbox.accept(2, "b", user_id=8)
    inbox.complete(2)
    with sqlite3.connect(tmp_path / "bot.db") as conn:
        conn.execute("UPDATE pending_updates SET received_at = '2000-01-01T00:00:00+00:00'")
        conn.execute("UPDATE completed_updates SET completed_at = '2000-01-01T00:00:00+00:00'")

    assert inbox.prune_old(24) == {"pending": 1, "completed": 1}
    assert inbox.pending() == []
