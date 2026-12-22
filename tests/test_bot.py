from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from aiogram.types import Update

from surf_pal_bot.bot import (
    DELETE_MESSAGE,
    RESET_MESSAGE,
    WELCOME,
    PrivateChatMiddleware,
    admit_user,
    build_dispatcher,
)
from surf_pal_bot.config import Settings
from surf_pal_bot.users import UserStore

SKILLS = Path(__file__).resolve().parents[1] / "skills"
PROMPT = Path(__file__).resolve().parents[1] / "prompt" / "system.md"


class FakeBot:
    id = 123

    def __init__(self) -> None:
        self.calls: list[Any] = []

    async def __call__(self, method: Any, request_timeout: int | None = None) -> Any:
        self.calls.append(method)
        return SimpleNamespace(message_id=1, chat=SimpleNamespace(id=1, type="private"))

    @property
    def texts(self) -> list[str]:
        return [getattr(call, "text", "") for call in self.calls]


class FakeRuntime:
    def __init__(self) -> None:
        self.answers: list[tuple[int, str]] = []
        self.reset_calls: list[int] = []
        self.delete_calls: list[int] = []

    async def answer(
        self,
        user_id: int,
        text: str,
        *,
        prepare: Any = None,
    ) -> str:
        if prepare is not None:
            await prepare()
        self.answers.append((user_id, text))
        return "Sweet waves."

    async def reset_user(self, user_id: int) -> None:
        self.reset_calls.append(user_id)

    def prepare_session_generation(self, user_id: int, token: str) -> None:
        return None

    def retire_session_generation(self, user_id: int, token: str, retired_path: Path) -> None:
        self.reset_calls.append(user_id)

    async def delete_user_data(self, user_id: int) -> None:
        self.delete_calls.append(user_id)


def _settings(tmp_path: Path, **overrides: Any) -> Settings:
    return Settings(
        _env_file=None,
        telegram_bot_token="1:abc",
        openrouter_api_key="sk-or-x",
        surf_pal_provider="openmeteo",
        data_dir=tmp_path / "data",
        skills_dir=SKILLS,
        prompt_file=PROMPT,
        **overrides,
    )


def _update(
    update_id: int,
    user_id: int,
    text: str = "hi",
    chat_type: str = "private",
    *,
    message_id: int | None = None,
) -> Update:
    return Update.model_validate(
        {
            "update_id": update_id,
            "message": {
                "message_id": update_id if message_id is None else message_id,
                "date": 1_700_000_000,
                "chat": {"id": user_id, "type": chat_type},
                "from": {"id": user_id, "is_bot": False, "first_name": "Surfer"},
                "text": text,
            },
        }
    )


@pytest.mark.asyncio
async def test_open_access_auto_provisions_and_answers_any_private_user(tmp_path: Path) -> None:
    settings = _settings(tmp_path, telegram_access_mode="open")
    store = UserStore(settings.db_path)
    runtime = FakeRuntime()
    dispatcher = build_dispatcher(settings, runtime, store)  # type: ignore[arg-type]
    bot = FakeBot()

    await dispatcher.feed_update(bot, _update(1, 555, "how's the surf?"))

    assert runtime.answers == [(555, "how's the surf?")]
    assert store.stats()["users_total"] == 1
    assert store.stats()["messages_today"] == 1
    assert bot.texts == ["Sweet waves."]


@pytest.mark.asyncio
async def test_group_chat_messages_are_ignored(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    store = UserStore(settings.db_path)
    runtime = FakeRuntime()
    dispatcher = build_dispatcher(settings, runtime, store)  # type: ignore[arg-type]
    bot = FakeBot()

    await dispatcher.feed_update(bot, _update(1, 555, "hello group", chat_type="group"))

    assert runtime.answers == []
    assert bot.calls == []
    assert store.stats()["users_total"] == 0


@pytest.mark.asyncio
async def test_start_and_whoami_are_open_and_create_profile(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    store = UserStore(settings.db_path)
    runtime = FakeRuntime()
    dispatcher = build_dispatcher(settings, runtime, store)  # type: ignore[arg-type]
    bot = FakeBot()

    await dispatcher.feed_update(bot, _update(1, 42, "/start"))
    await dispatcher.feed_update(bot, _update(2, 42, "/whoami"))

    assert WELCOME in bot.texts
    assert any("42" in text for text in bot.texts)
    assert runtime.answers == []
    assert store.stats()["users_total"] == 1


@pytest.mark.asyncio
async def test_allowlist_mode_rejects_other_users_even_on_commands(tmp_path: Path) -> None:
    settings = _settings(
        tmp_path,
        telegram_access_mode="allowlist",
        telegram_allowed_user_ids="7",
        telegram_admin_user_ids="99",
    )
    store = UserStore(settings.db_path)
    runtime = FakeRuntime()
    dispatcher = build_dispatcher(settings, runtime, store)  # type: ignore[arg-type]
    bot = FakeBot()

    await dispatcher.feed_update(bot, _update(1, 555, "/start"))
    await dispatcher.feed_update(bot, _update(2, 555, "hello"))
    await dispatcher.feed_update(bot, _update(3, 7, "allowed"))
    await dispatcher.feed_update(bot, _update(4, 99, "admin"))

    assert "private" in bot.texts[0].lower()
    assert "555" in bot.texts[0]
    assert runtime.answers == [(7, "allowed"), (99, "admin")]
    assert store.get_user(555) is None


@pytest.mark.asyncio
async def test_blocked_user_is_rejected_without_model_turn(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    store = UserStore(settings.db_path)
    store.set_blocked(12, True)
    runtime = FakeRuntime()
    dispatcher = build_dispatcher(settings, runtime, store)  # type: ignore[arg-type]
    bot = FakeBot()

    await dispatcher.feed_update(bot, _update(1, 12, "hello"))

    assert runtime.answers == []
    assert bot.texts == ["This bot isn't available for your account."]


@pytest.mark.asyncio
async def test_delete_clears_runtime_data_and_marks_user(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    store = UserStore(settings.db_path)
    runtime = FakeRuntime()
    dispatcher = build_dispatcher(settings, runtime, store)  # type: ignore[arg-type]
    bot = FakeBot()

    await dispatcher.feed_update(bot, _update(1, 8, "/delete"))

    assert runtime.delete_calls == [8]
    record = store.get_user(8)
    assert record is not None and record.deleted_at is not None
    assert DELETE_MESSAGE in bot.texts


@pytest.mark.asyncio
async def test_admin_can_block_and_unblock_users(tmp_path: Path) -> None:
    settings = _settings(tmp_path, telegram_admin_user_ids="1")
    store = UserStore(settings.db_path)
    runtime = FakeRuntime()
    dispatcher = build_dispatcher(settings, runtime, store)  # type: ignore[arg-type]
    bot = FakeBot()

    await dispatcher.feed_update(bot, _update(1, 1, "/block 22"))
    assert store.get_user(22).blocked  # type: ignore[union-attr]
    await dispatcher.feed_update(bot, _update(2, 1, "/unblock 22"))
    assert not store.get_user(22).blocked  # type: ignore[union-attr]
    await dispatcher.feed_update(bot, _update(3, 2, "/stats"))
    assert "Admin only." in bot.texts


@pytest.mark.asyncio
async def test_admit_user_denies_allowlist_outsiders(tmp_path: Path) -> None:
    settings = _settings(tmp_path, telegram_access_mode="allowlist")
    store = UserStore(settings.db_path)
    sent: list[str] = []
    message = SimpleNamespace(
        from_user=SimpleNamespace(id=123, username="x"),
        chat=SimpleNamespace(type="private"),
    )

    async def answer(text: str, **kwargs: Any) -> None:
        sent.append(text)

    message.answer = answer  # type: ignore[attr-defined]
    result = await admit_user(message, settings, store)  # type: ignore[arg-type]

    assert result is None
    assert sent and "123" in sent[0]


@pytest.mark.asyncio
async def test_private_chat_middleware_forwards_only_private_chats() -> None:
    middleware = PrivateChatMiddleware()
    seen: list[Any] = []

    async def handler(event: Any, data: Any) -> str:
        seen.append(event)
        return "ok"

    group = SimpleNamespace(chat=SimpleNamespace(id=1, type="group"))
    private = SimpleNamespace(chat=SimpleNamespace(id=2, type="private"))

    assert await middleware(handler, group, {}) is None
    assert await middleware(handler, private, {}) == "ok"
    assert seen == [private]


@pytest.mark.asyncio
async def test_delete_failure_is_reported_and_not_marked(tmp_path: Path) -> None:
    class FailingRuntime(FakeRuntime):
        async def delete_user_data(self, user_id: int) -> None:
            raise OSError("disk full")

    settings = _settings(tmp_path)
    store = UserStore(settings.db_path)
    dispatcher = build_dispatcher(settings, FailingRuntime(), store)  # type: ignore[arg-type]
    bot = FakeBot()

    await dispatcher.feed_update(bot, _update(1, 8, "/delete"))

    assert "Couldn't delete" in bot.texts[-1]
    assert store.get_user(8) is None


@pytest.mark.asyncio
async def test_blocked_user_can_still_delete_and_read_privacy(tmp_path: Path) -> None:
    settings = _settings(tmp_path, session_max_age_days=14, data_retention_days=45)
    store = UserStore(settings.db_path)
    store.set_blocked(12, True)
    runtime = FakeRuntime()
    dispatcher = build_dispatcher(settings, runtime, store)  # type: ignore[arg-type]
    bot = FakeBot()

    await dispatcher.feed_update(bot, _update(1, 12, "/privacy"))
    await dispatcher.feed_update(bot, _update(2, 12, "/delete"))
    await dispatcher.feed_update(bot, _update(3, 12, "hello"))

    assert any("14 days" in text and "45 days" in text for text in bot.texts)
    assert runtime.delete_calls == [12]
    assert runtime.answers == []
    assert any("isn't available" in text for text in bot.texts)


@pytest.mark.asyncio
async def test_allowlist_denied_user_can_delete_their_own_data(tmp_path: Path) -> None:
    settings = _settings(tmp_path, telegram_access_mode="allowlist", telegram_allowed_user_ids="7")
    store = UserStore(settings.db_path)
    runtime = FakeRuntime()
    dispatcher = build_dispatcher(settings, runtime, store)  # type: ignore[arg-type]
    bot = FakeBot()

    await dispatcher.feed_update(bot, _update(1, 555, "/delete"))

    assert runtime.delete_calls == [555]
    assert DELETE_MESSAGE in bot.texts


@pytest.mark.asyncio
async def test_admin_is_not_locked_out_by_an_old_block_and_can_clear_it(tmp_path: Path) -> None:
    settings = _settings(tmp_path, telegram_admin_user_ids="1")
    store = UserStore(settings.db_path)
    store.set_blocked(1, True)
    runtime = FakeRuntime()
    dispatcher = build_dispatcher(settings, runtime, store)  # type: ignore[arg-type]
    bot = FakeBot()

    await dispatcher.feed_update(bot, _update(1, 1, "hello"))
    await dispatcher.feed_update(bot, _update(2, 1, "/unblock 1"))

    assert runtime.answers == [(1, "hello")]
    assert not store.get_user(1).blocked  # type: ignore[union-attr]


@pytest.mark.asyncio
async def test_block_rejects_non_ascii_overflowing_or_missing_ids(tmp_path: Path) -> None:
    settings = _settings(tmp_path, telegram_admin_user_ids="1")
    store = UserStore(settings.db_path)
    runtime = FakeRuntime()
    dispatcher = build_dispatcher(settings, runtime, store)  # type: ignore[arg-type]
    bot = FakeBot()

    for update_id, text in enumerate(
        ["/block", "/block abc", "/block 9223372036854775808", "/block ١٢"],
        start=1,
    ):
        await dispatcher.feed_update(bot, _update(update_id, 1, text))

    assert all("Usage:" in text for text in bot.texts)
    assert store.stats()["users_blocked"] == 0


def test_open_startup_is_refused_until_scoped_storage_exists(tmp_path: Path) -> None:
    from surf_pal_bot.bot import ensure_open_access_supported

    with pytest.raises(SystemExit, match="profile-scoped"):
        ensure_open_access_supported(_settings(tmp_path, telegram_access_mode="open"))
    ensure_open_access_supported(
        _settings(
            tmp_path,
            telegram_access_mode="allowlist",
            telegram_allowed_user_ids="7",
            telegram_admin_user_ids="7",
        )
    )
    with pytest.raises(SystemExit, match="multiple authorized users"):
        ensure_open_access_supported(
            _settings(
                tmp_path,
                telegram_access_mode="allowlist",
                telegram_allowed_user_ids="7, 8",
            )
        )
    with pytest.raises(SystemExit, match="multiple authorized users"):
        ensure_open_access_supported(
            _settings(
                tmp_path,
                telegram_access_mode="allowlist",
                telegram_allowed_user_ids="7",
                telegram_admin_user_ids="8",
            )
        )


@pytest.mark.asyncio
async def test_daily_limit_rejects_without_calling_model(tmp_path: Path) -> None:
    settings = _settings(tmp_path, user_daily_messages=1, user_burst_messages=0)
    store = UserStore(settings.db_path)
    runtime = FakeRuntime()
    dispatcher = build_dispatcher(settings, runtime, store)  # type: ignore[arg-type]
    bot = FakeBot()

    await dispatcher.feed_update(bot, _update(1, 5, "first"))
    await dispatcher.feed_update(bot, _update(2, 5, "second"))

    assert runtime.answers == [(5, "first")]
    assert "today's message limit" in bot.texts[-1]


@pytest.mark.asyncio
async def test_burst_limit_rejects_quick_follow_up(tmp_path: Path) -> None:
    settings = _settings(tmp_path, user_burst_messages=1, user_burst_window_seconds=60)
    store = UserStore(settings.db_path)
    runtime = FakeRuntime()
    dispatcher = build_dispatcher(settings, runtime, store)  # type: ignore[arg-type]
    bot = FakeBot()

    await dispatcher.feed_update(bot, _update(1, 5, "first"))
    await dispatcher.feed_update(bot, _update(2, 5, "second"))

    assert runtime.answers == [(5, "first")]
    assert "slow down" in bot.texts[-1]


@pytest.mark.asyncio
async def test_too_long_message_is_rejected_before_quota(tmp_path: Path) -> None:
    settings = _settings(tmp_path, max_input_chars=5)
    store = UserStore(settings.db_path)
    runtime = FakeRuntime()
    dispatcher = build_dispatcher(settings, runtime, store)  # type: ignore[arg-type]
    bot = FakeBot()

    await dispatcher.feed_update(bot, _update(1, 5, "too long"))

    assert runtime.answers == []
    assert "keep it under 5" in bot.texts[-1]
    assert store.stats()["messages_today"] == 0


@pytest.mark.asyncio
async def test_busy_error_becomes_friendly_reply(tmp_path: Path) -> None:
    from surf_pal_bot.agent import BusyError

    class BusyRuntime(FakeRuntime):
        async def answer(self, user_id: int, text: str, *, prepare: Any = None) -> str:
            raise BusyError("queue")

    settings = _settings(tmp_path)
    store = UserStore(settings.db_path)
    dispatcher = build_dispatcher(settings, BusyRuntime(), store)  # type: ignore[arg-type]
    bot = FakeBot()

    await dispatcher.feed_update(bot, _update(1, 5, "hello"))

    assert "lineup is packed" in bot.texts[-1]
    # Queue rejection happened before prepare/charging.
    assert store.stats()["messages_today"] == 0


@pytest.mark.asyncio
async def test_user_blocked_while_queued_cannot_reach_model_or_spend_quota(
    tmp_path: Path,
) -> None:
    settings = _settings(tmp_path)
    store = UserStore(settings.db_path)

    class BlockingRuntime(FakeRuntime):
        async def answer(self, user_id: int, text: str, *, prepare: Any = None) -> str:
            await asyncio.to_thread(store.set_blocked, user_id, True)
            if prepare is not None:
                await prepare()
            return await super().answer(user_id, text)

    dispatcher = build_dispatcher(settings, BlockingRuntime(), store)  # type: ignore[arg-type]
    bot = FakeBot()

    await dispatcher.feed_update(bot, _update(1, 5, "hello"))

    assert "isn't available" in bot.texts[-1]
    assert store.stats()["messages_today"] == 0


@pytest.mark.asyncio
async def test_typing_failure_does_not_break_answer_delivery(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    store = UserStore(settings.db_path)

    class TypingFailBot(FakeBot):
        async def __call__(self, method: Any, request_timeout: int | None = None) -> Any:
            if type(method).__name__ == "SendChatAction":
                raise RuntimeError("typing endpoint down")
            return await super().__call__(method, request_timeout)

    dispatcher = build_dispatcher(settings, FakeRuntime(), store)  # type: ignore[arg-type]
    bot = TypingFailBot()

    await dispatcher.feed_update(bot, _update(1, 5, "hello"))

    assert "Sweet waves." in bot.texts


@pytest.mark.asyncio
async def test_flood_retry_is_not_shortened_when_it_exceeds_budget(monkeypatch) -> None:
    from aiogram.exceptions import TelegramRetryAfter

    from surf_pal_bot.bot import TELEGRAM_RETRY_BUDGET_SECONDS, _send_with_retry

    attempts = 0

    async def call() -> Any:
        nonlocal attempts
        attempts += 1
        raise TelegramRetryAfter(
            SimpleNamespace(),
            "flood",
            retry_after=int(TELEGRAM_RETRY_BUDGET_SECONDS) + 10,
        )

    with pytest.raises(TelegramRetryAfter):
        await _send_with_retry(call)
    assert attempts == 1


@pytest.mark.asyncio
async def test_send_answer_retries_telegram_flood_control(monkeypatch) -> None:
    from aiogram.exceptions import TelegramRetryAfter

    import surf_pal_bot.bot as bot_module
    from surf_pal_bot.bot import _send_answer

    async def no_sleep(_seconds: float) -> None:
        return None

    monkeypatch.setattr(bot_module.asyncio, "sleep", no_sleep)
    attempts: list[str] = []

    class FloodyMessage:
        async def answer(self, text: str, **kwargs: Any) -> Any:
            attempts.append(text)
            if len(attempts) == 1:
                raise TelegramRetryAfter(SimpleNamespace(), "flood", retry_after=1)
            return SimpleNamespace()

    await _send_answer(FloodyMessage(), "hello")  # type: ignore[arg-type]

    assert len(attempts) == 2


@pytest.mark.asyncio
async def test_webhook_update_id_reaches_quota_charge(tmp_path: Path) -> None:
    settings = _settings(tmp_path, user_daily_messages=1, user_burst_messages=0)
    store = UserStore(settings.db_path)
    runtime = FakeRuntime()
    dispatcher = build_dispatcher(settings, runtime, store)  # type: ignore[arg-type]
    bot = FakeBot()
    update = _update(77, 5, "hello")

    await dispatcher.feed_update(bot, update, update_id=77)
    # Simulate replay of the same persisted update: the stored allowed
    # decision means no second charge and no daily-limit rejection.
    await dispatcher.feed_update(bot, update, update_id=77)

    assert len(runtime.answers) == 2
    assert store.stats()["messages_today"] == 1


@pytest.mark.asyncio
async def test_delete_cutoff_uses_message_id_in_webhook_and_polling(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    store = UserStore(settings.db_path)
    store.mark_delete_cutoff(5, 10)
    runtime = FakeRuntime()
    dispatcher = build_dispatcher(settings, runtime, store)  # type: ignore[arg-type]
    bot = FakeBot()

    # Older queued message (polling path has no update_id): rejected.
    await dispatcher.feed_update(bot, _update(9, 5, "old", message_id=9))
    # Fresh message with a lower update_id (Telegram reset) must still run.
    await dispatcher.feed_update(bot, _update(1, 5, "fresh", message_id=11))

    assert runtime.answers == [(5, "fresh")]
    assert store.stats()["messages_today"] == 1


@pytest.mark.asyncio
async def test_send_failure_resumes_saved_reply_without_rerunning_model(tmp_path: Path) -> None:
    from aiogram.exceptions import TelegramNetworkError

    from surf_pal_bot.inbox import PendingInbox

    class NetworkFailBot(FakeBot):
        def __init__(self) -> None:
            super().__init__()
            self.failures = 1

        async def __call__(self, method: Any, request_timeout: int | None = None) -> Any:
            if type(method).__name__ == "SendMessage" and self.failures:
                self.failures -= 1
                raise TelegramNetworkError(SimpleNamespace(), "network down")
            return await super().__call__(method, request_timeout)

    settings = _settings(tmp_path)
    store = UserStore(settings.db_path)
    inbox = PendingInbox(settings.db_path)
    update = _update(3, 5, "hello", message_id=30)
    inbox.accept(3, update.model_dump_json(), user_id=5, message_id=30)
    runtime = FakeRuntime()
    dispatcher = build_dispatcher(settings, runtime, store, inbox=inbox)  # type: ignore[arg-type]
    bot = NetworkFailBot()

    with pytest.raises(TelegramNetworkError):
        await dispatcher.feed_update(bot, update, update_id=3)
    assert len(runtime.answers) == 1
    assert inbox.delivery_state(3) == ("Sweet waves.", 0)

    await dispatcher.feed_update(bot, update, update_id=3)

    assert len(runtime.answers) == 1
    assert inbox.delivery_state(3) == ("Sweet waves.", 1)
    assert "Sweet waves." in bot.texts


@pytest.mark.asyncio
async def test_send_failure_resumes_remaining_chunks(tmp_path: Path) -> None:
    from aiogram.exceptions import TelegramNetworkError

    from surf_pal_bot.inbox import PendingInbox

    class LongRuntime(FakeRuntime):
        async def answer(self, user_id: int, text: str, *, prepare: Any = None) -> str:
            if prepare is not None:
                await prepare()
            self.answers.append((user_id, text))
            return "a" * 4000

    class FailOnSecondSendBot(FakeBot):
        def __init__(self) -> None:
            super().__init__()
            self.sends = 0

        async def __call__(self, method: Any, request_timeout: int | None = None) -> Any:
            if type(method).__name__ == "SendMessage":
                self.sends += 1
                if self.sends == 2:
                    raise TelegramNetworkError(SimpleNamespace(), "network down")
            return await super().__call__(method, request_timeout)

    settings = _settings(tmp_path)
    store = UserStore(settings.db_path)
    inbox = PendingInbox(settings.db_path)
    update = _update(4, 5, "hello", message_id=40)
    inbox.accept(4, update.model_dump_json(), user_id=5, message_id=40)
    runtime = LongRuntime()
    dispatcher = build_dispatcher(settings, runtime, store, inbox=inbox)  # type: ignore[arg-type]
    bot = FailOnSecondSendBot()

    with pytest.raises(TelegramNetworkError):
        await dispatcher.feed_update(bot, update, update_id=4)
    assert inbox.delivery_state(4) == ("a" * 4000, 1)

    await dispatcher.feed_update(bot, update, update_id=4)

    assert len(runtime.answers) == 1
    assert inbox.delivery_state(4) == ("a" * 4000, 2)
    assert len([text for text in bot.texts if text]) == 2


@pytest.mark.asyncio
async def test_delete_completion_is_separate_from_confirmation_delivery(tmp_path: Path) -> None:
    from aiogram.exceptions import TelegramNetworkError

    class FailOnceBot(FakeBot):
        def __init__(self) -> None:
            super().__init__()
            self.failures = 1

        async def __call__(self, method: Any, request_timeout: int | None = None) -> Any:
            if type(method).__name__ == "SendMessage" and self.failures:
                self.failures -= 1
                raise TelegramNetworkError(SimpleNamespace(), "network down")
            return await super().__call__(method, request_timeout)

    settings = _settings(tmp_path)
    store = UserStore(settings.db_path)
    runtime = FakeRuntime()
    dispatcher = build_dispatcher(settings, runtime, store)  # type: ignore[arg-type]
    bot = FailOnceBot()
    update = _update(10, 5, "/delete", message_id=10)

    with pytest.raises(TelegramNetworkError):
        await dispatcher.feed_update(bot, update)
    assert runtime.delete_calls == [5]
    assert store.delete_already_completed(5, 10) is True

    await dispatcher.feed_update(bot, update)

    assert runtime.delete_calls == [5]
    assert DELETE_MESSAGE in bot.texts


@pytest.mark.asyncio
async def test_delete_purges_only_older_pending_updates(tmp_path: Path) -> None:
    from surf_pal_bot.inbox import PendingInbox

    settings = _settings(tmp_path)
    store = UserStore(settings.db_path)
    inbox = PendingInbox(settings.db_path)
    older = _update(8, 5, "old", message_id=8)
    current = _update(10, 5, "/delete", message_id=10)
    inbox.accept(8, older.model_dump_json(), user_id=5, message_id=8)
    inbox.accept(10, current.model_dump_json(), user_id=5, message_id=10)
    runtime = FakeRuntime()
    dispatcher = build_dispatcher(settings, runtime, store, inbox=inbox)  # type: ignore[arg-type]
    bot = FakeBot()

    await dispatcher.feed_update(bot, current, update_id=10)

    assert [row.update_id for row in inbox.pending()] == [10]
    assert runtime.delete_calls == [5]
    assert store.is_message_obsolete(5, 9) is True
    assert store.is_message_obsolete(5, 11) is False


@pytest.mark.asyncio
async def test_obsolete_delete_cannot_erase_newer_data(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    store = UserStore(settings.db_path)
    store.mark_delete_cutoff(5, 11)
    store.record_delete_completed(5, 11)
    runtime = FakeRuntime()
    dispatcher = build_dispatcher(settings, runtime, store)  # type: ignore[arg-type]
    bot = FakeBot()

    await dispatcher.feed_update(bot, _update(9, 5, "/delete", message_id=9))

    assert runtime.delete_calls == []
    assert DELETE_MESSAGE not in bot.texts


@pytest.mark.asyncio
async def test_inflight_reply_chunks_drain_before_delete_confirmation(tmp_path: Path) -> None:
    class LongRuntime(FakeRuntime):
        async def answer(self, user_id: int, text: str, *, prepare: Any = None) -> str:
            if prepare is not None:
                await prepare()
            self.answers.append((user_id, text))
            return "a" * 4000

    class SlowFirstChunkBot(FakeBot):
        def __init__(self) -> None:
            super().__init__()
            self.first_chunk = asyncio.Event()
            self.release = asyncio.Event()
            self.sends = 0

        async def __call__(self, method: Any, request_timeout: int | None = None) -> Any:
            result = await super().__call__(method, request_timeout)
            if type(method).__name__ == "SendMessage":
                self.sends += 1
                if self.sends == 1:
                    self.first_chunk.set()
                    await self.release.wait()
            return result

    settings = _settings(tmp_path)
    store = UserStore(settings.db_path)
    runtime = LongRuntime()
    dispatcher = build_dispatcher(settings, runtime, store)  # type: ignore[arg-type]
    bot = SlowFirstChunkBot()

    text_task = asyncio.create_task(
        dispatcher.feed_update(bot, _update(10, 5, "hello", message_id=10))
    )
    await asyncio.wait_for(bot.first_chunk.wait(), timeout=2)
    delete_task = asyncio.create_task(
        dispatcher.feed_update(bot, _update(11, 5, "/delete", message_id=11))
    )
    await asyncio.sleep(0.05)
    assert runtime.delete_calls == []
    assert bot.sends == 1

    bot.release.set()
    await asyncio.gather(text_task, delete_task)

    assert runtime.delete_calls == [5]
    nonempty = [text for text in bot.texts if text]
    assert len(nonempty) == 3
    assert nonempty[-1] == DELETE_MESSAGE


@pytest.mark.asyncio
async def test_transient_inbox_write_failure_retries_save_reply(
    tmp_path: Path, monkeypatch
) -> None:
    import sqlite3

    from surf_pal_bot.inbox import PendingInbox

    settings = _settings(tmp_path)
    store = UserStore(settings.db_path)
    inbox = PendingInbox(settings.db_path)
    update = _update(12, 5, "hello", message_id=120)
    inbox.accept(12, update.model_dump_json(), user_id=5, message_id=120)
    original = inbox.save_reply
    attempts = 0

    def flaky_save_reply(update_id: int, reply: str) -> None:
        nonlocal attempts
        attempts += 1
        if attempts <= 4:
            raise sqlite3.OperationalError("database is locked")
        original(update_id, reply)

    monkeypatch.setattr(inbox, "save_reply", flaky_save_reply)
    runtime = FakeRuntime()
    dispatcher = build_dispatcher(settings, runtime, store, inbox=inbox)  # type: ignore[arg-type]
    bot = FakeBot()

    await dispatcher.feed_update(bot, update, update_id=12)

    assert attempts == 5
    assert len(runtime.answers) == 1
    assert "Sweet waves." in bot.texts
    assert inbox.delivery_state(12) == ("Sweet waves.", 1)


@pytest.mark.asyncio
async def test_persistent_inbox_failure_keeps_pending_row(tmp_path: Path, monkeypatch) -> None:
    import sqlite3

    from surf_pal_bot.inbox import InboxPersistenceError, PendingInbox

    settings = _settings(tmp_path)
    store = UserStore(settings.db_path)
    inbox = PendingInbox(settings.db_path)
    update = _update(13, 5, "hello", message_id=130)
    inbox.accept(13, update.model_dump_json(), user_id=5, message_id=130)

    def always_locked(update_id: int, reply: str) -> None:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(inbox, "save_reply", always_locked)
    runtime = FakeRuntime()
    dispatcher = build_dispatcher(settings, runtime, store, inbox=inbox)  # type: ignore[arg-type]
    bot = FakeBot()

    with pytest.raises(InboxPersistenceError):
        await dispatcher.feed_update(bot, update, update_id=13)
    assert [row.update_id for row in inbox.pending()] == [13]


@pytest.mark.asyncio
async def test_saved_reply_resume_respects_delete_cutoff(tmp_path: Path) -> None:
    from surf_pal_bot.inbox import PendingInbox

    settings = _settings(tmp_path)
    store = UserStore(settings.db_path)
    inbox = PendingInbox(settings.db_path)
    update = _update(14, 5, "hello", message_id=90)
    inbox.accept(14, update.model_dump_json(), user_id=5, message_id=90)
    inbox.save_reply(14, "old reply")
    store.mark_delete_cutoff(5, 100)
    runtime = FakeRuntime()
    dispatcher = build_dispatcher(settings, runtime, store, inbox=inbox)  # type: ignore[arg-type]
    bot = FakeBot()

    await dispatcher.feed_update(bot, update, update_id=14)

    assert bot.texts == []
    assert runtime.answers == []


@pytest.mark.asyncio
async def test_interrupted_delete_resumes_at_its_own_cutoff(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    store = UserStore(settings.db_path)
    store.mark_delete_cutoff(5, 10)
    runtime = FakeRuntime()
    dispatcher = build_dispatcher(settings, runtime, store)  # type: ignore[arg-type]
    bot = FakeBot()

    await dispatcher.feed_update(bot, _update(10, 5, "/delete", message_id=10))

    assert runtime.delete_calls == [5]
    assert store.delete_already_completed(5, 10) is True
    assert DELETE_MESSAGE in bot.texts


@pytest.mark.asyncio
async def test_dispatcher_lock_respects_per_user_queue_limit(tmp_path: Path) -> None:
    class BlockingRuntime(FakeRuntime):
        def __init__(self) -> None:
            super().__init__()
            self.started = asyncio.Event()
            self.release = asyncio.Event()

        async def answer(self, user_id: int, text: str, *, prepare: Any = None) -> str:
            if prepare is not None:
                await prepare()
            self.started.set()
            await self.release.wait()
            self.answers.append((user_id, text))
            return "Sweet waves."

    settings = _settings(
        tmp_path,
        max_queued_per_user=0,
        queue_timeout_seconds=0.0,
    )
    store = UserStore(settings.db_path)
    runtime = BlockingRuntime()
    dispatcher = build_dispatcher(settings, runtime, store)  # type: ignore[arg-type]
    bot = FakeBot()

    first = asyncio.create_task(dispatcher.feed_update(bot, _update(1, 5, "first", message_id=1)))
    await asyncio.wait_for(runtime.started.wait(), timeout=2)
    await dispatcher.feed_update(bot, _update(2, 5, "second", message_id=2))
    runtime.release.set()
    await first

    assert len(runtime.answers) == 1
    assert any("previous question" in text for text in bot.texts)


@pytest.mark.asyncio
async def test_recovered_final_chunk_progress_is_persisted_before_resume(tmp_path: Path) -> None:
    from surf_pal_bot.inbox import PendingInbox, ReplyCache

    settings = _settings(tmp_path)
    store = UserStore(settings.db_path)
    inbox = PendingInbox(settings.db_path)
    cache = ReplyCache()
    update = _update(15, 5, "hello", message_id=150)
    inbox.accept(15, update.model_dump_json(), user_id=5, message_id=150)
    answer = "a" * 4000
    inbox.save_reply(15, answer)
    inbox.advance_delivery(15, 1)
    cache.set(15, 5, 150, answer, 2)  # both chunks already sent, progress write had failed
    runtime = FakeRuntime()
    dispatcher = build_dispatcher(
        settings,
        runtime,
        store,
        inbox=inbox,
        reply_cache=cache,
    )
    bot = FakeBot()

    await dispatcher.feed_update(bot, update, update_id=15)

    assert runtime.answers == []
    assert bot.texts == []
    assert inbox.delivery_state(15) == (answer, 2)
    assert cache.get(15) is None


@pytest.mark.asyncio
async def test_saved_reply_defers_instead_of_busy_reply_when_lock_busy(tmp_path: Path) -> None:
    from surf_pal_bot.inbox import PendingInbox, ReplyCache
    from surf_pal_bot.webhook import DeliveryDeferred

    class BlockingRuntime(FakeRuntime):
        def __init__(self) -> None:
            super().__init__()
            self.started = asyncio.Event()
            self.release = asyncio.Event()

        async def answer(self, user_id: int, text: str, *, prepare: Any = None) -> str:
            if prepare is not None:
                await prepare()
            self.started.set()
            await self.release.wait()
            self.answers.append((user_id, text))
            return "ok"

    settings = _settings(tmp_path, queue_timeout_seconds=0.0)
    store = UserStore(settings.db_path)
    inbox = PendingInbox(settings.db_path)
    cache = ReplyCache()
    second = _update(2, 5, "second", message_id=20)
    inbox.accept(2, second.model_dump_json(), user_id=5, message_id=20)
    inbox.save_reply(2, "saved answer")
    runtime = BlockingRuntime()
    dispatcher = build_dispatcher(
        settings,
        runtime,
        store,
        inbox=inbox,
        reply_cache=cache,
    )
    bot = FakeBot()

    first_task = asyncio.create_task(
        dispatcher.feed_update(bot, _update(1, 5, "first", message_id=10))
    )
    await asyncio.wait_for(runtime.started.wait(), timeout=2)
    with pytest.raises(DeliveryDeferred):
        await dispatcher.feed_update(bot, second, update_id=2)
    assert not any("previous question" in text for text in bot.texts)
    assert [row.update_id for row in inbox.pending()] == [2]
    runtime.release.set()
    await first_task


@pytest.mark.asyncio
async def test_delete_evicts_cached_reply(tmp_path: Path) -> None:
    from surf_pal_bot.inbox import ReplyCache

    settings = _settings(tmp_path)
    store = UserStore(settings.db_path)
    cache = ReplyCache()
    cache.set(20, 5, 20, "old failed reply", 1)
    runtime = FakeRuntime()
    dispatcher = build_dispatcher(settings, runtime, store, reply_cache=cache)  # type: ignore[arg-type]
    bot = FakeBot()

    await dispatcher.feed_update(bot, _update(21, 5, "/delete", message_id=21))

    assert cache.get(20) is None


@pytest.mark.asyncio
async def test_delete_evicts_only_older_cached_replies(tmp_path: Path) -> None:
    from surf_pal_bot.inbox import ReplyCache

    settings = _settings(tmp_path)
    store = UserStore(settings.db_path)
    cache = ReplyCache()
    cache.set(20, 5, 20, "old failed reply", 1)
    cache.set(22, 5, 22, "newer pending reply", 0)
    runtime = FakeRuntime()
    dispatcher = build_dispatcher(settings, runtime, store, reply_cache=cache)  # type: ignore[arg-type]
    bot = FakeBot()

    await dispatcher.feed_update(bot, _update(21, 5, "/delete", message_id=21))

    assert cache.get(20) is None
    assert cache.get(22) == ("newer pending reply", 0)


@pytest.mark.asyncio
async def test_reset_replay_does_not_wipe_newer_conversation(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    store = UserStore(settings.db_path)
    runtime = FakeRuntime()
    dispatcher = build_dispatcher(settings, runtime, store)  # type: ignore[arg-type]
    bot = FakeBot()
    update = _update(30, 5, "/reset", message_id=300)

    await dispatcher.feed_update(bot, update)
    await dispatcher.feed_update(bot, update)

    assert runtime.reset_calls == [5]


@pytest.mark.asyncio
async def test_reset_retry_clears_only_original_session_generation(tmp_path: Path) -> None:
    from surf_pal_bot.agent import AgentRuntime

    settings = _settings(tmp_path)
    store = UserStore(settings.db_path)
    runtime = AgentRuntime(settings)
    session_dir = settings.sessions_dir / "session_tg-5"
    session_dir.mkdir(parents=True)
    old_file = session_dir / "session.json"
    old_file.write_text('{"old": true}', encoding="utf-8")
    original_record = store.record_reset_completed

    def fail_once(chat_id: int, message_id: int) -> None:
        store.record_reset_completed = original_record
        raise OSError("disk full")

    store.record_reset_completed = fail_once  # type: ignore[method-assign]
    dispatcher = build_dispatcher(settings, runtime, store)  # type: ignore[arg-type]
    bot = FakeBot()
    update = _update(30, 5, "/reset", message_id=300)

    await dispatcher.feed_update(bot, update)
    assert not old_file.exists()
    assert "Couldn't clear" in bot.texts[-1]

    newer_file = session_dir / "session.json"
    session_dir.mkdir(parents=True, exist_ok=True)
    newer_file.write_text('{"new": true}', encoding="utf-8")
    await dispatcher.feed_update(bot, update)

    assert newer_file.exists()
    assert newer_file.read_text(encoding="utf-8") == '{"new": true}'
    assert "Couldn't clear" not in bot.texts[-1]


@pytest.mark.asyncio
async def test_failed_retirement_does_not_let_reset_replay_erase_new_history(
    tmp_path: Path, monkeypatch
) -> None:
    from surf_pal_bot.agent import AgentRuntime

    settings = _settings(tmp_path)
    store = UserStore(settings.db_path)
    runtime = AgentRuntime(settings)
    session_dir = settings.sessions_dir / "session_tg-5"
    session_dir.mkdir(parents=True)
    old_file = session_dir / "session.json"
    old_file.write_text('{"old": true}', encoding="utf-8")

    def failing_retire(user_id: int, token: str, retired_path: Path) -> None:
        raise OSError("rename failed")

    monkeypatch.setattr(runtime, "retire_session_generation", failing_retire)
    dispatcher = build_dispatcher(settings, runtime, store)  # type: ignore[arg-type]
    bot = FakeBot()
    update = _update(30, 5, "/reset", message_id=300)

    await dispatcher.feed_update(bot, update)
    assert "Couldn't clear" in bot.texts[-1]
    assert old_file.exists()

    newer_file = session_dir / "message_0.json"
    newer_file.write_text('{"new": true}', encoding="utf-8")
    await dispatcher.feed_update(bot, update)

    assert newer_file.exists()
    assert newer_file.read_text(encoding="utf-8") == '{"new": true}'


@pytest.mark.asyncio
async def test_prepared_reset_defers_new_turns(tmp_path: Path) -> None:
    from surf_pal_bot.webhook import DeliveryDeferred

    settings = _settings(tmp_path)
    store = UserStore(settings.db_path)
    store.save_reset_intent(5, 300, "tok", str(settings.data_dir / "reset-trash" / "5" / "old"))
    runtime = FakeRuntime()
    dispatcher = build_dispatcher(settings, runtime, store)  # type: ignore[arg-type]
    bot = FakeBot()

    with pytest.raises(DeliveryDeferred):
        await dispatcher.feed_update(bot, _update(31, 5, "hello", message_id=301))
    assert runtime.answers == []


@pytest.mark.asyncio
async def test_delete_and_startup_remove_retired_reset_trash(tmp_path: Path) -> None:
    from surf_pal_bot.agent import AgentRuntime

    settings = _settings(tmp_path)
    store = UserStore(settings.db_path)
    runtime = AgentRuntime(settings)
    trash = settings.data_dir / "reset-trash" / "5" / "session_tg-old"
    trash.mkdir(parents=True)
    (trash / "session.json").write_text("{}", encoding="utf-8")
    dispatcher = build_dispatcher(settings, runtime, store)  # type: ignore[arg-type]
    bot = FakeBot()

    await dispatcher.feed_update(bot, _update(40, 5, "/delete", message_id=400))
    assert not (settings.data_dir / "reset-trash" / "5").exists()
    assert DELETE_MESSAGE in bot.texts

    orphan = settings.data_dir / "reset-trash" / "6" / "session_tg-old"
    orphan.mkdir(parents=True)
    (orphan / "session.json").write_text("{}", encoding="utf-8")
    runtime.reconcile_reset_trash()
    assert not (settings.data_dir / "reset-trash" / "6").exists()


@pytest.mark.asyncio
async def test_upgrade_from_legacy_reset_intents_does_not_clear_current_session(
    tmp_path: Path,
) -> None:
    import sqlite3

    from surf_pal_bot.agent import AgentRuntime

    settings = _settings(tmp_path)
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(settings.db_path) as conn:
        conn.execute(
            """
            CREATE TABLE reset_intents (
                chat_id INTEGER NOT NULL,
                message_id INTEGER NOT NULL,
                session_files TEXT NOT NULL,
                created_at TEXT NOT NULL,
                PRIMARY KEY (chat_id, message_id)
            )
            """
        )
        conn.execute(
            "INSERT INTO reset_intents VALUES (5, 300, '[\"session.json\"]', '2026-12-21')"
        )
    store = UserStore(settings.db_path)
    intent = store.get_reset_intent(5, 300)
    assert intent is not None and intent[2] == "aborted"

    session_dir = settings.sessions_dir / "session_tg-5"
    session_dir.mkdir(parents=True)
    current = session_dir / "session.json"
    current.write_text('{"current": true}', encoding="utf-8")
    runtime = AgentRuntime(settings)
    dispatcher = build_dispatcher(settings, runtime, store)  # type: ignore[arg-type]
    bot = FakeBot()
    update = _update(30, 5, "/reset", message_id=300)

    await dispatcher.feed_update(bot, update)
    assert current.exists()
    assert "Couldn't clear" in bot.texts[-1]

    # A fresh reset command still works after the schema migration.
    await dispatcher.feed_update(bot, _update(31, 5, "/reset", message_id=301))
    assert not current.exists()
    assert RESET_MESSAGE in bot.texts


@pytest.mark.asyncio
async def test_upgrade_from_intermediate_reset_intents_schema(tmp_path: Path) -> None:
    import sqlite3

    from surf_pal_bot.agent import AgentRuntime

    settings = _settings(tmp_path)
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(settings.db_path) as conn:
        conn.execute(
            """
            CREATE TABLE reset_intents (
                chat_id INTEGER NOT NULL,
                message_id INTEGER NOT NULL,
                token TEXT NOT NULL,
                retired_path TEXT NOT NULL,
                created_at TEXT NOT NULL,
                PRIMARY KEY (chat_id, message_id)
            )
            """
        )
        conn.execute("INSERT INTO reset_intents VALUES (5, 10, 'tok10', '', '2026-12-21')")
        conn.execute("INSERT INTO reset_intents VALUES (5, 11, 'tok11', '', '2026-12-21')")
        conn.execute(
            "CREATE TABLE reset_commands ("
            "chat_id INTEGER, message_id INTEGER, completed_at TEXT, "
            "PRIMARY KEY (chat_id, message_id))"
        )
        conn.execute("INSERT INTO reset_commands VALUES (5, 10, '2026-12-21')")

    store = UserStore(settings.db_path)
    completed = store.get_reset_intent(5, 10)
    unfinished = store.get_reset_intent(5, 11)
    assert completed is not None and completed[2] == "completed"
    assert unfinished is not None and unfinished[2] == "aborted"
    assert store.has_prepared_reset(5) is False

    # Ordinary turns and fresh resets work after the migration.
    session_dir = settings.sessions_dir / "session_tg-5"
    session_dir.mkdir(parents=True)
    current = session_dir / "session.json"
    current.write_text("{}", encoding="utf-8")
    runtime = AgentRuntime(settings)
    dispatcher = build_dispatcher(settings, runtime, store)  # type: ignore[arg-type]
    bot = FakeBot()
    await dispatcher.feed_update(bot, _update(12, 5, "/reset", message_id=12))
    assert not current.exists()
    assert RESET_MESSAGE in bot.texts


@pytest.mark.asyncio
async def test_failed_reset_state_write_keeps_reset_retryable_and_blocks_turns(
    tmp_path: Path, monkeypatch
) -> None:
    import sqlite3

    from surf_pal_bot.inbox import InboxPersistenceError
    from surf_pal_bot.webhook import DeliveryDeferred

    settings = _settings(tmp_path)
    store = UserStore(settings.db_path)
    runtime = FakeRuntime()
    original = store.set_reset_intent_state
    calls = 0

    def flaky_state(chat_id: int, message_id: int, state: str) -> None:
        nonlocal calls
        if state == "completed" and calls == 0:
            calls += 1
            raise sqlite3.OperationalError("disk full")
        original(chat_id, message_id, state)

    monkeypatch.setattr(store, "set_reset_intent_state", flaky_state)
    dispatcher = build_dispatcher(settings, runtime, store)  # type: ignore[arg-type]
    bot = FakeBot()
    reset_update = _update(30, 5, "/reset", message_id=300)
    text_update = _update(31, 5, "hello", message_id=301)

    with pytest.raises(InboxPersistenceError):
        await dispatcher.feed_update(bot, reset_update)
    intent = store.get_reset_intent(5, 300)
    assert intent is not None and intent[2] == "prepared"
    with pytest.raises(DeliveryDeferred):
        await dispatcher.feed_update(bot, text_update)

    await dispatcher.feed_update(bot, reset_update)
    intent = store.get_reset_intent(5, 300)
    assert intent is not None and intent[2] == "completed"
    await dispatcher.feed_update(bot, text_update)
    assert runtime.answers == [(5, "hello")]


@pytest.mark.asyncio
async def test_orphaned_prepared_reset_is_reconciled(tmp_path: Path) -> None:
    from surf_pal_bot.bot import _reconcile_prepared_resets
    from surf_pal_bot.inbox import PendingInbox

    settings = _settings(tmp_path)
    store = UserStore(settings.db_path)
    store.save_reset_intent(5, 300, "tok", str(settings.data_dir / "reset-trash" / "5" / "old"))
    inbox = PendingInbox(settings.db_path)

    await _reconcile_prepared_resets(store, inbox)

    intent = store.get_reset_intent(5, 300)
    assert intent is not None and intent[2] == "aborted"
    assert store.has_prepared_reset(5) is False
