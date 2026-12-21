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


def test_burst_token_bucket_rejects_then_refills(tmp_path: Path) -> None:
    from datetime import UTC, datetime, timedelta

    store = UserStore(tmp_path / "bot.db")
    now = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)
    kwargs = dict(burst_capacity=2, burst_window_seconds=60.0, now=now)

    assert store.consume_message(1, **kwargs).allowed
    assert store.consume_message(1, **kwargs).allowed
    blocked = store.consume_message(1, **kwargs)
    assert not blocked.allowed
    assert blocked.reason == "burst"
    assert blocked.retry_after_seconds == 30

    later = store.consume_message(
        1,
        burst_capacity=2,
        burst_window_seconds=60.0,
        now=now + timedelta(seconds=31),
    )
    assert later.allowed


def test_daily_and_global_caps_include_consumed_messages(tmp_path: Path) -> None:
    store = UserStore(tmp_path / "bot.db")

    assert store.consume_message(1, daily_cap=2).allowed
    assert store.consume_message(1, daily_cap=2).allowed
    capped = store.consume_message(1, daily_cap=2)
    assert not capped.allowed and capped.reason == "daily"

    assert store.consume_message(2, global_cap=3).allowed
    global_capped = store.consume_message(3, global_cap=3)
    assert not global_capped.allowed and global_capped.reason == "global"
    assert store.stats()["messages_today"] == 3


def test_record_usage_adds_tokens_and_tool_calls(tmp_path: Path) -> None:
    store = UserStore(tmp_path / "bot.db")
    store.record_message(5, day="2026-12-21")
    store.record_usage(5, input_tokens=100, output_tokens=20, tool_calls=2, day="2026-12-21")
    store.record_usage(5, input_tokens=50, output_tokens=10, day="2026-12-21")

    stats = store.stats(day="2026-12-21")
    assert stats["input_tokens_today"] == 150
    assert stats["output_tokens_today"] == 30


def test_concurrent_consume_respects_global_cap(tmp_path: Path) -> None:
    from concurrent.futures import ThreadPoolExecutor

    store = UserStore(tmp_path / "bot.db")

    def consume(user_id: int) -> bool:
        return store.consume_message(user_id, global_cap=10).allowed

    with ThreadPoolExecutor(max_workers=12) as pool:
        results = list(pool.map(consume, range(20)))

    assert sum(results) == 10
    assert store.stats()["messages_total"] == 10


def test_opens_older_database_and_adds_new_rate_limit_state(tmp_path: Path) -> None:
    import sqlite3

    path = tmp_path / "bot.db"
    with sqlite3.connect(path) as conn:
        conn.executescript(
            """
            CREATE TABLE users (
                user_id INTEGER PRIMARY KEY,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                blocked_at TEXT,
                deleted_at TEXT
            );
            CREATE TABLE daily_usage (
                user_id INTEGER NOT NULL,
                day TEXT NOT NULL,
                messages INTEGER NOT NULL DEFAULT 0,
                input_tokens INTEGER NOT NULL DEFAULT 0,
                output_tokens INTEGER NOT NULL DEFAULT 0,
                tool_calls INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (user_id, day)
            );
            INSERT INTO users VALUES (7, '2026-12-21', '2026-12-21', NULL, NULL);
            INSERT INTO daily_usage VALUES (7, '2026-12-21', 2, 10, 5, 1);
            """
        )

    store = UserStore(path)

    assert store.get_user(7) is not None
    assert store.stats(day="2026-12-21")["messages_today"] == 2
    assert store.consume_message(7, burst_capacity=1, burst_window_seconds=60).allowed


def test_block_check_and_quota_charge_are_atomic_in_one_transaction(tmp_path: Path) -> None:
    store = UserStore(tmp_path / "bot.db")
    store.set_blocked(7, True)

    blocked = store.consume_message(7, daily_cap=5)
    assert not blocked.allowed and blocked.reason == "blocked"
    assert store.stats()["messages_today"] == 0

    admin_allowed = store.consume_message(7, daily_cap=5, allow_blocked=True)
    assert admin_allowed.allowed
    assert store.stats()["messages_today"] == 1


def test_quota_decision_is_persisted_per_update_id(tmp_path: Path) -> None:
    store = UserStore(tmp_path / "bot.db")

    first = store.consume_message(1, daily_cap=1, quota_key="1:100")
    replay = store.consume_message(1, daily_cap=1, quota_key="1:100")
    second = store.consume_message(1, daily_cap=1, quota_key="1:101")
    replay_second = store.consume_message(1, daily_cap=1, quota_key="1:101")

    assert first.allowed and replay.allowed
    assert not second.allowed and second.reason == "daily"
    assert not replay_second.allowed and replay_second.reason == "daily"
    assert store.stats()["messages_today"] == 1


def test_delete_cutoff_marks_older_updates_obsolete(tmp_path: Path) -> None:
    store = UserStore(tmp_path / "bot.db")
    store.mark_delete_cutoff(5, 10)

    assert store.is_message_obsolete(5, 9) is True
    assert store.is_message_obsolete(5, 10) is True
    assert store.is_message_obsolete(5, 11) is False
    assert store.is_message_obsolete(6, 9) is False
