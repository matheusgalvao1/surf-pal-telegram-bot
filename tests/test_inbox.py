from __future__ import annotations

from pathlib import Path

from surf_pal_bot.inbox import PendingInbox


def test_pending_inbox_roundtrip_is_idempotent(tmp_path: Path) -> None:
    inbox = PendingInbox(tmp_path / "bot.db")

    assert inbox.add(10, '{"update_id": 10}') is True
    assert inbox.add(10, '{"update_id": 10}') is False
    assert inbox.add(2, '{"update_id": 2}') is True
    assert inbox.pending() == [(2, '{"update_id": 2}'), (10, '{"update_id": 10}')]

    inbox.remove(10)
    assert inbox.pending() == [(2, '{"update_id": 2}')]
