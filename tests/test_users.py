from __future__ import annotations

from pathlib import Path

from surf_pal_bot.users import UserStore


def test_ensure_user_is_idempotent_and_provisions_on_first_contact(tmp_path: Path) -> None:
    store = UserStore(tmp_path / "bot.db")

    first = store.ensure_user(42)
    second = store.ensure_user(42)

    assert first.user_id == 42
    assert first.created_at == second.created_at
    assert not first.blocked
    assert store.stats()["users_total"] == 1


def test_block_and_unblock_survive_new_activity(tmp_path: Path) -> None:
    store = UserStore(tmp_path / "bot.db")
    store.ensure_user(7)

    blocked = store.set_blocked(7, True)
    assert blocked.blocked
    # A new message must not silently clear the block.
    assert store.ensure_user(7).blocked
    assert store.stats()["users_blocked"] == 1

    unblocked = store.set_blocked(7, False)
    assert not unblocked.blocked
    assert store.stats()["users_blocked"] == 0


def test_daily_usage_counts_messages_and_keeps_totals(tmp_path: Path) -> None:
    store = UserStore(tmp_path / "bot.db")
    store.record_message(1, day="2026-12-21")
    store.record_message(1, day="2026-12-21")
    store.record_message(2, day="2026-12-21")
    store.record_message(1, day="2026-12-22")

    stats = store.stats(day="2026-12-21")
    assert stats["users_active_today"] == 2
    assert stats["messages_today"] == 3
    assert stats["messages_total"] == 4


def test_mark_deleted_keeps_usage_but_clears_flag_on_next_contact(tmp_path: Path) -> None:
    store = UserStore(tmp_path / "bot.db")
    store.record_message(9, day="2026-12-21")

    store.mark_deleted(9)
    record = store.get_user(9)
    assert record is not None and record.deleted_at is not None
    assert store.stats(day="2026-12-21")["messages_today"] == 1

    refreshed = store.ensure_user(9)
    assert refreshed.deleted_at is None


def test_prune_data_expires_old_usage_and_inactive_users_but_keeps_blocks(
    tmp_path: Path,
) -> None:
    import sqlite3
    from datetime import UTC, datetime

    store = UserStore(tmp_path / "bot.db")
    store.record_message(1, day="2026-11-01")
    store.record_message(1, day="2026-12-21")
    store.record_message(2, day="2026-11-01")
    store.set_blocked(3, True)
    store.record_message(3, day="2026-11-01")

    with sqlite3.connect(tmp_path / "bot.db") as conn:
        conn.execute(
            "UPDATE users SET updated_at = ? WHERE user_id IN (2, 3)",
            ("2026-11-01T00:00:00+00:00",),
        )

    pruned = store.prune_data(30, now=datetime(2026, 12, 21, tzinfo=UTC))

    assert pruned == {"usage_rows": 3, "users": 1}
    stats = store.stats(day="2026-12-21")
    assert stats["users_blocked"] == 1
    assert stats["messages_today"] == 1
    assert store.get_user(1) is not None
    assert store.get_user(2) is None
    blocked = store.get_user(3)
    assert blocked is not None and blocked.blocked
