from __future__ import annotations

import asyncio
import threading
from typing import Any

import pytest
from aiohttp.test_utils import TestClient, TestServer

from surf_pal_bot.inbox import MemoryInbox
from surf_pal_bot.webhook import (
    HEALTH_PATH,
    WEBHOOK_PATH,
    RecentUpdates,
    build_app,
    run_webhook,
)

SECRET = "s3cret"


class FakeDispatcher:
    """Records what the webhook hands to aiogram."""

    def __init__(self) -> None:
        self.updates: list[Any] = []
        self.handled = asyncio.Event()

    async def feed_update(self, bot: Any, update: Any, **kwargs: Any) -> None:
        self.updates.append(update)
        self.handled.set()

    def resolve_used_update_types(self) -> list[str]:
        return ["message"]


class FakeBot:
    def __init__(self) -> None:
        self.webhook: dict[str, Any] | None = None
        self.deleted = False

    async def set_webhook(self, **kwargs: Any) -> bool:
        self.webhook = kwargs
        return True

    async def delete_webhook(self, **kwargs: Any) -> bool:
        self.deleted = True
        return True


def _headers(secret: str = SECRET) -> dict[str, str]:
    return {"X-Telegram-Bot-Api-Secret-Token": secret}


def _payload(update_id: int, *, user_id: int = 1, chat_type: str = "private") -> dict[str, Any]:
    return {
        "update_id": update_id,
        "message": {
            "message_id": update_id,
            "date": 1_700_000_000,
            "chat": {"id": user_id, "type": chat_type},
            "from": {"id": user_id, "is_bot": False, "first_name": "X"},
            "text": "hi",
        },
    }


async def _client(app: Any) -> TestClient:
    client = TestClient(TestServer(app))
    await client.start_server()
    return client


def test_recent_updates_remembers_only_the_first_sighting() -> None:
    seen = RecentUpdates(capacity=2)

    assert seen.first_sighting(1) is True
    assert seen.first_sighting(1) is False
    # Capacity is enforced by evicting the oldest, so a very old id may be
    # handled again — a lost turn is worse than a repeated one.
    assert seen.first_sighting(2) is True
    assert seen.first_sighting(3) is True
    assert seen.first_sighting(1) is True


async def test_health_needs_no_secret() -> None:
    client = await _client(build_app(FakeBot(), FakeDispatcher(), SECRET))
    try:
        response = await client.get(HEALTH_PATH)
        assert response.status == 200
        assert await response.json() == {"ok": True}
    finally:
        await client.close()


async def test_wrong_secret_is_rejected_before_the_update_is_parsed() -> None:
    dispatcher = FakeDispatcher()
    client = await _client(build_app(FakeBot(), dispatcher, SECRET))
    try:
        response = await client.post(WEBHOOK_PATH, json=_payload(1), headers=_headers("no"))
        assert response.status == 403
        assert dispatcher.updates == []
    finally:
        await client.close()


async def test_update_is_acked_then_handled_exactly_once() -> None:
    dispatcher = FakeDispatcher()
    client = await _client(build_app(FakeBot(), dispatcher, SECRET))
    try:
        first = await client.post(WEBHOOK_PATH, json=_payload(42), headers=_headers())
        assert first.status == 200
        await asyncio.wait_for(dispatcher.handled.wait(), timeout=2)
        assert [u.update_id for u in dispatcher.updates] == [42]

        # Telegram re-posts anything it thinks timed out; the retry must not
        # produce a second answer.
        dispatcher.handled.clear()
        retry = await client.post(WEBHOOK_PATH, json=_payload(42), headers=_headers())
        assert retry.status == 200
        await asyncio.sleep(0.05)
        assert [u.update_id for u in dispatcher.updates] == [42]
    finally:
        await client.close()


async def test_malformed_body_is_a_400_not_a_crash() -> None:
    client = await _client(build_app(FakeBot(), FakeDispatcher(), SECRET))
    try:
        response = await client.post(
            WEBHOOK_PATH, data="not json", headers=_headers() | {"Content-Type": "application/json"}
        )
        assert response.status == 400
    finally:
        await client.close()


async def test_unknown_path_is_404() -> None:
    client = await _client(build_app(FakeBot(), FakeDispatcher(), SECRET))
    try:
        response = await client.post("/anything", json=_payload(1), headers=_headers())
        assert response.status == 404
    finally:
        await client.close()


async def test_run_webhook_registers_and_never_deregisters() -> None:
    """A stopped machine is woken by Telegram posting, so the URL must survive.

    Deleting the webhook on shutdown would leave the bot unreachable until the
    next deploy — the opposite of what scale-to-zero needs.
    """
    bot = FakeBot()
    stop = asyncio.Event()
    order: list[str] = []

    async def on_listening() -> None:
        order.append("listening")

    def on_ready() -> None:
        order.append("ready")

    task = asyncio.create_task(
        run_webhook(
            bot,  # type: ignore[arg-type]
            FakeDispatcher(),  # type: ignore[arg-type]
            url=f"https://surf-pal-bot.fly.dev{WEBHOOK_PATH}",
            secret=SECRET,
            stop=stop,
            host="127.0.0.1",
            port=0,
            keep_awake=False,
            on_listening=on_listening,
            on_ready=on_ready,
        )
    )

    for _ in range(200):
        if bot.webhook is not None:
            break
        await asyncio.sleep(0.01)

    assert bot.webhook is not None
    assert bot.webhook["url"] == f"https://surf-pal-bot.fly.dev{WEBHOOK_PATH}"
    # The port is bound before we talk to Telegram, and boot is only "complete"
    # once the webhook is actually registered.
    assert order == ["listening", "ready"]
    assert bot.webhook["secret_token"] == SECRET
    # Dropping the queue can eat the very update that woke the machine.
    assert bot.webhook["drop_pending_updates"] is False

    stop.set()
    await asyncio.wait_for(task, timeout=5)
    assert bot.deleted is False


def test_run_wires_a_webhook_only_when_a_secret_is_set(monkeypatch, tmp_path) -> None:
    from surf_pal_bot.bot import resolve_webhook_url
    from surf_pal_bot.config import Settings

    base = dict(
        _env_file=None,
        telegram_bot_token="1:abc",
        telegram_allowed_user_ids="",
        openrouter_api_key="sk-or-x",
        stormglass_api_key="sg-x",
        data_dir=tmp_path / "data",
    )

    monkeypatch.delenv("FLY_APP_NAME", raising=False)
    assert resolve_webhook_url(Settings(**base)) is None

    monkeypatch.setenv("FLY_APP_NAME", "surf-pal-bot")
    url = resolve_webhook_url(Settings(**base, webhook_secret="shh"))
    assert url == f"https://surf-pal-bot.fly.dev{WEBHOOK_PATH}"

    # Polling under autostop stops the machine for good, so on Fly a missing
    # secret must fail loudly instead of quietly falling back.
    monkeypatch.setenv("FLY_APP_NAME", "surf-pal-bot")
    with pytest.raises(SystemExit):
        resolve_webhook_url(Settings(**base))

    # A secret with no way to know our own hostname is a misconfiguration too.
    monkeypatch.delenv("FLY_APP_NAME")
    with pytest.raises(SystemExit):
        resolve_webhook_url(Settings(**base, webhook_secret="shh"))


async def test_ingress_full_returns_503_and_allows_retry_later() -> None:
    class BlockingDispatcher(FakeDispatcher):
        def __init__(self) -> None:
            super().__init__()
            self.started = asyncio.Event()
            self.release = asyncio.Event()

        async def feed_update(self, bot: Any, update: Any, **kwargs: Any) -> None:
            self.updates.append(update)
            self.started.set()
            await self.release.wait()

    dispatcher = BlockingDispatcher()
    app = build_app(FakeBot(), dispatcher, SECRET, max_pending_updates=1)
    client = await _client(app)
    try:
        first = await client.post(WEBHOOK_PATH, json=_payload(1), headers=_headers())
        assert first.status == 200
        await asyncio.wait_for(dispatcher.started.wait(), timeout=2)

        rejected = await client.post(WEBHOOK_PATH, json=_payload(2), headers=_headers())
        assert rejected.status == 503
        assert rejected.headers["Retry-After"] == "5"

        dispatcher.release.set()
        await asyncio.sleep(0.05)
        retried = await client.post(WEBHOOK_PATH, json=_payload(2), headers=_headers())
        assert retried.status == 200
        await asyncio.sleep(0.05)
        assert [u.update_id for u in dispatcher.updates] == [1, 2]
    finally:
        await client.close()


async def test_shutdown_flag_rejects_new_updates_with_retryable_status() -> None:
    from surf_pal_bot.webhook import ACCEPTING_KEY

    dispatcher = FakeDispatcher()
    app = build_app(FakeBot(), dispatcher, SECRET)
    app[ACCEPTING_KEY][0] = False
    client = await _client(app)
    try:
        response = await client.post(WEBHOOK_PATH, json=_payload(1), headers=_headers())
        assert response.status == 503
        assert response.headers["Retry-After"] == "5"
        assert dispatcher.updates == []
    finally:
        await client.close()


class FakeInbox(MemoryInbox):
    @property
    def pending_rows(self) -> dict[int, str]:
        with self._lock:
            return {uid: str(record["payload"]) for uid, record in self._pending.items()}

    @property
    def completed(self) -> set[int]:
        with self._lock:
            return set(self._completed)


def _update_json(update_id: int) -> str:
    from aiogram.types import Update

    return Update.model_validate(_payload(update_id)).model_dump_json()


async def test_accepted_update_is_persisted_then_removed_after_processing() -> None:
    inbox = FakeInbox()
    dispatcher = FakeDispatcher()
    app = build_app(FakeBot(), dispatcher, SECRET, inbox=inbox)  # type: ignore[arg-type]
    client = await _client(app)
    try:
        response = await client.post(WEBHOOK_PATH, json=_payload(7), headers=_headers())
        assert response.status == 200
        await asyncio.wait_for(dispatcher.handled.wait(), timeout=2)
        await asyncio.sleep(0.05)
        assert inbox.pending_rows == {}
        assert inbox.completed == {7}
    finally:
        await client.close()


async def test_persistence_failure_returns_retryable_503() -> None:
    class BrokenInbox(FakeInbox):
        def accept(self, update_id: int, payload: str, **kwargs: Any) -> str:
            raise OSError("disk full")

    dispatcher = FakeDispatcher()
    app = build_app(FakeBot(), dispatcher, SECRET, inbox=BrokenInbox())  # type: ignore[arg-type]
    client = await _client(app)
    try:
        response = await client.post(WEBHOOK_PATH, json=_payload(8), headers=_headers())
        assert response.status == 503
        assert response.headers["Retry-After"] == "5"
        assert dispatcher.updates == []
    finally:
        await client.close()


async def test_concurrent_redelivery_dispatches_once_when_inserts_finish_reversed() -> None:
    class ReorderedInbox(FakeInbox):
        def __init__(self) -> None:
            super().__init__()
            self.first_entered = threading.Event()
            self.allow_first = threading.Event()
            self.calls = 0

        def accept(self, update_id: int, payload: str, **kwargs: Any) -> str:
            with self._lock:
                self.calls += 1
                call_number = self.calls
            if call_number == 1:
                self.first_entered.set()
                self.allow_first.wait(timeout=2)
            else:
                self.allow_first.set()
            return super().accept(update_id, payload, **kwargs)

    inbox = ReorderedInbox()
    dispatcher = FakeDispatcher()
    app = build_app(FakeBot(), dispatcher, SECRET, inbox=inbox)  # type: ignore[arg-type]
    client = await _client(app)
    try:
        first = asyncio.create_task(
            client.post(WEBHOOK_PATH, json=_payload(51), headers=_headers())
        )
        await asyncio.to_thread(inbox.first_entered.wait, 2)
        second = asyncio.create_task(
            client.post(WEBHOOK_PATH, json=_payload(51), headers=_headers())
        )
        responses = await asyncio.gather(first, second)
        assert [response.status for response in responses] == [200, 200]
        await asyncio.wait_for(dispatcher.handled.wait(), timeout=2)
        await asyncio.sleep(0.05)
        assert [u.update_id for u in dispatcher.updates] == [51]
        assert inbox.completed == {51}
    finally:
        await client.close()


async def test_group_update_is_discarded_before_persistence() -> None:
    inbox = FakeInbox()
    dispatcher = FakeDispatcher()
    app = build_app(FakeBot(), dispatcher, SECRET, inbox=inbox)  # type: ignore[arg-type]
    client = await _client(app)
    try:
        response = await client.post(
            WEBHOOK_PATH,
            json=_payload(12, user_id=-100, chat_type="group"),
            headers=_headers(),
        )
        assert response.status == 200
        await asyncio.sleep(0.05)
        assert inbox.pending_rows == {}
        assert dispatcher.updates == []
    finally:
        await client.close()


async def test_pending_update_is_replayed_on_startup() -> None:
    inbox = FakeInbox()
    inbox.accept(9, _update_json(9), user_id=1, message_id=9)
    dispatcher = FakeDispatcher()
    app = build_app(FakeBot(), dispatcher, SECRET, inbox=inbox)  # type: ignore[arg-type]
    client = await _client(app)
    try:
        await asyncio.wait_for(dispatcher.handled.wait(), timeout=2)
        await asyncio.sleep(0.05)
        assert [u.update_id for u in dispatcher.updates] == [9]
        assert inbox.pending_rows == {}
        assert inbox.completed == {9}
    finally:
        await client.close()


async def test_replay_backlog_is_scheduled_within_capacity() -> None:
    class ControlledDispatcher(FakeDispatcher):
        def __init__(self) -> None:
            super().__init__()
            self.release = asyncio.Event()
            self.active = 0
            self.max_active = 0

        async def feed_update(self, bot: Any, update: Any, **kwargs: Any) -> None:
            self.active += 1
            self.max_active = max(self.max_active, self.active)
            self.updates.append(update)
            self.handled.set()
            await self.release.wait()
            self.active -= 1

    inbox = FakeInbox()
    for update_id in (1, 2, 3):
        inbox.accept(update_id, _update_json(update_id), user_id=1, message_id=update_id)
    dispatcher = ControlledDispatcher()
    app = build_app(
        FakeBot(),
        dispatcher,
        SECRET,
        max_pending_updates=1,
        inbox=inbox,  # type: ignore[arg-type]
    )
    client = await _client(app)
    try:
        await asyncio.wait_for(dispatcher.handled.wait(), timeout=2)
        await asyncio.sleep(0.05)
        assert dispatcher.max_active == 1
        assert [u.update_id for u in dispatcher.updates] == [1]
        dispatcher.release.set()
        for _ in range(100):
            if len(dispatcher.updates) == 3 and not inbox.pending_rows:
                break
            await asyncio.sleep(0.02)
        assert dispatcher.max_active == 1
        assert sorted(u.update_id for u in dispatcher.updates) == [1, 2, 3]
        assert inbox.completed == {1, 2, 3}
    finally:
        await client.close()


async def test_retryable_dispatch_failure_keeps_pending_and_retries(monkeypatch) -> None:
    from aiogram.exceptions import TelegramNetworkError

    import surf_pal_bot.webhook as webhook_module

    monkeypatch.setattr(webhook_module, "RETRY_BACKOFF_SECONDS", 0.01)

    class FlakyDispatcher(FakeDispatcher):
        def __init__(self) -> None:
            super().__init__()
            self.calls = 0

        async def feed_update(self, bot: Any, update: Any, **kwargs: Any) -> None:
            self.calls += 1
            if self.calls == 1:
                raise TelegramNetworkError(SimpleNamespace(), "network down")
            self.updates.append(update)
            self.handled.set()

    from types import SimpleNamespace

    inbox = FakeInbox()
    dispatcher = FlakyDispatcher()
    app = build_app(FakeBot(), dispatcher, SECRET, inbox=inbox)  # type: ignore[arg-type]
    client = await _client(app)
    try:
        response = await client.post(WEBHOOK_PATH, json=_payload(61), headers=_headers())
        assert response.status == 200
        await asyncio.wait_for(dispatcher.handled.wait(), timeout=2)
        await asyncio.sleep(0.05)
        assert dispatcher.calls == 2
        assert inbox.pending_rows == {}
        assert inbox.completed == {61}
    finally:
        await client.close()


async def test_terminal_dispatch_failure_completes_update() -> None:
    class TerminalDispatcher(FakeDispatcher):
        async def feed_update(self, bot: Any, update: Any, **kwargs: Any) -> None:
            raise RuntimeError("bad handler")

    inbox = FakeInbox()
    dispatcher = TerminalDispatcher()
    app = build_app(FakeBot(), dispatcher, SECRET, inbox=inbox)  # type: ignore[arg-type]
    client = await _client(app)
    try:
        response = await client.post(WEBHOOK_PATH, json=_payload(62), headers=_headers())
        assert response.status == 200
        for _ in range(100):
            if inbox.completed:
                break
            await asyncio.sleep(0.02)
        assert inbox.pending_rows == {}
        assert inbox.completed == {62}
    finally:
        await client.close()


async def test_admission_rechecked_after_slow_body_returns_503() -> None:
    from surf_pal_bot.webhook import ACCEPTING_KEY

    async def slow_body():
        await asyncio.sleep(0.2)
        yield b'{"update_id": 11}'

    dispatcher = FakeDispatcher()
    app = build_app(FakeBot(), dispatcher, SECRET)
    client = await _client(app)
    try:
        request = asyncio.create_task(
            client.post(WEBHOOK_PATH, data=slow_body(), headers=_headers())
        )
        await asyncio.sleep(0.05)
        app[ACCEPTING_KEY][0] = False
        response = await request
        assert response.status == 503
        assert dispatcher.updates == []
    finally:
        await client.close()


async def test_shutdown_deadline_cancels_inflight_and_keeps_pending_update(monkeypatch) -> None:
    import socket

    import aiohttp

    import surf_pal_bot.webhook as webhook_module

    monkeypatch.setattr(webhook_module, "SHUTDOWN_GRACE_SECONDS", 0.05)

    class NeverFinishesDispatcher(FakeDispatcher):
        def __init__(self) -> None:
            super().__init__()
            self.started = asyncio.Event()

        async def feed_update(self, bot: Any, update: Any, **kwargs: Any) -> None:
            self.updates.append(update)
            self.started.set()
            await asyncio.sleep(60)

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()

    inbox = FakeInbox()
    dispatcher = NeverFinishesDispatcher()
    bot = FakeBot()
    stop = asyncio.Event()
    server_task = asyncio.create_task(
        run_webhook(
            bot,  # type: ignore[arg-type]
            dispatcher,  # type: ignore[arg-type]
            url="https://surf-pal-bot.fly.dev/tg",
            secret=SECRET,
            stop=stop,
            host="127.0.0.1",
            port=port,
            keep_awake=False,
            inbox=inbox,  # type: ignore[arg-type]
        )
    )
    try:
        for _ in range(200):
            if bot.webhook is not None:
                break
            await asyncio.sleep(0.01)
        assert bot.webhook is not None

        async with aiohttp.ClientSession() as session:
            response = await session.post(
                f"http://127.0.0.1:{port}{WEBHOOK_PATH}",
                json=_payload(321),
                headers=_headers(),
            )
            assert response.status == 200
            await response.read()
        await asyncio.wait_for(dispatcher.started.wait(), timeout=2)
        assert set(inbox.pending_rows) == {321}

        stop.set()
        await asyncio.wait_for(server_task, timeout=5)
        assert set(inbox.pending_rows) == {321}
        assert inbox.completed == set()
    finally:
        if not server_task.done():
            server_task.cancel()
            await asyncio.gather(server_task, return_exceptions=True)


async def test_storage_failure_uses_retry_budget_separately_from_telegram(monkeypatch) -> None:
    import surf_pal_bot.webhook as webhook_module
    from surf_pal_bot.inbox import InboxPersistenceError

    monkeypatch.setattr(webhook_module, "RETRY_BACKOFF_SECONDS", 0.01)

    class StorageFailDispatcher(FakeDispatcher):
        def __init__(self) -> None:
            super().__init__()
            self.calls = 0

        async def feed_update(self, bot: Any, update: Any, **kwargs: Any) -> None:
            self.calls += 1
            if self.calls == 1:
                raise InboxPersistenceError("database is locked")
            self.updates.append(update)
            self.handled.set()

    inbox = FakeInbox()
    dispatcher = StorageFailDispatcher()
    app = build_app(
        FakeBot(),
        dispatcher,
        SECRET,
        max_delivery_attempts=1,
        inbox=inbox,  # type: ignore[arg-type]
    )
    client = await _client(app)
    try:
        response = await client.post(WEBHOOK_PATH, json=_payload(63), headers=_headers())
        assert response.status == 200
        await asyncio.wait_for(dispatcher.handled.wait(), timeout=2)
        await asyncio.sleep(0.05)
        assert dispatcher.calls == 2
        assert inbox.pending_rows == {}
        assert inbox.completed == {63}
    finally:
        await client.close()


async def test_failed_defer_write_uses_bounded_memory_backoff(monkeypatch) -> None:
    import surf_pal_bot.webhook as webhook_module
    from surf_pal_bot.inbox import InboxPersistenceError

    monkeypatch.setattr(webhook_module, "RETRY_BACKOFF_SECONDS", 0.05)

    class BrokenDeferInbox(FakeInbox):
        def defer(self, update_id: int, delay_seconds: float) -> bool:
            raise OSError("disk locked")

    class StorageFailDispatcher(FakeDispatcher):
        def __init__(self) -> None:
            super().__init__()
            self.calls = 0

        async def feed_update(self, bot: Any, update: Any, **kwargs: Any) -> None:
            self.calls += 1
            raise InboxPersistenceError("database is locked")

    inbox = BrokenDeferInbox()
    dispatcher = StorageFailDispatcher()
    app = build_app(
        FakeBot(),
        dispatcher,
        SECRET,
        max_delivery_attempts=1,
        inbox=inbox,  # type: ignore[arg-type]
    )
    client = await _client(app)
    try:
        response = await client.post(WEBHOOK_PATH, json=_payload(64), headers=_headers())
        assert response.status == 200
        await asyncio.sleep(0.1)
        # Bounded in-memory backoff: only a handful of retries, not a spin.
        assert 1 <= dispatcher.calls <= 3
        assert set(inbox.pending_rows) == {64}
    finally:
        await client.close()


async def test_retry_write_failure_honors_telegram_deadline_without_spin(monkeypatch) -> None:
    from types import SimpleNamespace

    from aiogram.exceptions import TelegramRetryAfter

    class BrokenScheduleInbox(FakeInbox):
        def schedule_retry(self, update_id: int, delay_seconds: float, max_attempts: int) -> bool:
            raise OSError("disk locked")

    class FloodDispatcher(FakeDispatcher):
        def __init__(self) -> None:
            super().__init__()
            self.calls = 0

        async def feed_update(self, bot: Any, update: Any, **kwargs: Any) -> None:
            self.calls += 1
            raise TelegramRetryAfter(SimpleNamespace(), "flood", retry_after=60)

    inbox = BrokenScheduleInbox()
    dispatcher = FloodDispatcher()
    app = build_app(
        FakeBot(),
        dispatcher,
        SECRET,
        max_delivery_attempts=2,
        inbox=inbox,  # type: ignore[arg-type]
    )
    client = await _client(app)
    try:
        response = await client.post(WEBHOOK_PATH, json=_payload(65), headers=_headers())
        assert response.status == 200
        await asyncio.sleep(0.075)
        assert dispatcher.calls == 1
        assert set(inbox.pending_rows) == {65}
    finally:
        await client.close()


async def test_failed_inbox_read_does_not_evict_reply_cache() -> None:
    from surf_pal_bot.inbox import ReplyCache

    class FailingReadInbox(FakeInbox):
        def __init__(self) -> None:
            super().__init__()
            self.read_failed = asyncio.Event()
            self.fail_reads = True

        def pending(self, limit: int | None = None):
            if self.fail_reads:
                self.fail_reads = False
                self.read_failed.set()
                raise OSError("database is locked")
            return super().pending(limit)

    cache = ReplyCache()
    cache.set(77, 5, 70, "saved reply", 0)
    inbox = FailingReadInbox()
    app = build_app(FakeBot(), FakeDispatcher(), SECRET, inbox=inbox, reply_cache=cache)  # type: ignore[arg-type]
    client = await _client(app)
    try:
        await asyncio.wait_for(inbox.read_failed.wait(), timeout=2)
        await asyncio.sleep(0.02)
        assert cache.get(77) == ("saved reply", 0)
    finally:
        await client.close()


async def test_completion_write_failure_retries_without_redispatching() -> None:
    class FlakyCompleteInbox(FakeInbox):
        def __init__(self) -> None:
            super().__init__()
            self.complete_failures = 1

        def complete(self, update_id: int) -> None:
            if self.complete_failures:
                self.complete_failures -= 1
                raise OSError("database is locked")
            super().complete(update_id)

    inbox = FlakyCompleteInbox()
    dispatcher = FakeDispatcher()
    app = build_app(FakeBot(), dispatcher, SECRET, inbox=inbox)  # type: ignore[arg-type]
    client = await _client(app)
    try:
        response = await client.post(WEBHOOK_PATH, json=_payload(66), headers=_headers())
        assert response.status == 200
        await asyncio.wait_for(dispatcher.handled.wait(), timeout=2)
        for _ in range(100):
            if 66 in inbox.completed:
                break
            await asyncio.sleep(0.02)
        assert dispatcher.updates and [u.update_id for u in dispatcher.updates] == [66]
        assert inbox.completed == {66}
    finally:
        await client.close()


async def test_pruned_deferred_row_reconciles_cache_and_retry_flag() -> None:
    from surf_pal_bot.inbox import ReplyCache
    from surf_pal_bot.webhook import RETRY_PENDING_KEY

    inbox = FakeInbox()
    inbox.accept(67, _payload(67), user_id=1, message_id=67)
    inbox.defer(67, 60)
    cache = ReplyCache()
    cache.set(67, 1, 67, "saved", 0)
    app = build_app(
        FakeBot(),
        FakeDispatcher(),
        SECRET,
        inbox=inbox,  # type: ignore[arg-type]
        reply_cache=cache,
    )
    client = await _client(app)
    try:
        for _ in range(100):
            if app[RETRY_PENDING_KEY][0]:
                break
            await asyncio.sleep(0.02)
        assert app[RETRY_PENDING_KEY][0] is True

        inbox.complete(67)  # simulate pruning removing the pending row
        for _ in range(100):
            if cache.get(67) is None and app[RETRY_PENDING_KEY][0] is False:
                break
            await asyncio.sleep(0.02)
        assert cache.get(67) is None
        assert app[RETRY_PENDING_KEY][0] is False
    finally:
        await client.close()


async def test_exhausted_retry_completion_failure_uses_completion_only_retry(monkeypatch) -> None:
    from types import SimpleNamespace

    from aiogram.exceptions import TelegramRetryAfter

    monkeypatch.setattr("surf_pal_bot.webhook.RETRY_BACKOFF_SECONDS", 0.01)

    class FlakyCompleteInbox(FakeInbox):
        def __init__(self) -> None:
            super().__init__()
            self.complete_failures = 1

        def complete(self, update_id: int) -> None:
            if self.complete_failures:
                self.complete_failures -= 1
                raise OSError("database is locked")
            super().complete(update_id)

    class DispatchCountDispatcher(FakeDispatcher):
        def __init__(self) -> None:
            super().__init__()
            self.calls = 0

        async def feed_update(self, bot: Any, update: Any, **kwargs: Any) -> None:
            self.calls += 1
            raise TelegramRetryAfter(SimpleNamespace(), "flood", retry_after=60)

    inbox = FlakyCompleteInbox()
    dispatcher = DispatchCountDispatcher()
    app = build_app(
        FakeBot(),
        dispatcher,
        SECRET,
        max_delivery_attempts=1,
        inbox=inbox,  # type: ignore[arg-type]
    )
    client = await _client(app)
    try:
        response = await client.post(WEBHOOK_PATH, json=_payload(68), headers=_headers())
        assert response.status == 200
        for _ in range(100):
            if 68 in inbox.completed:
                break
            await asyncio.sleep(0.02)
        assert dispatcher.calls == 1
        assert inbox.completed == {68}
    finally:
        await client.close()


async def test_terminal_pending_update_finalizes_after_restart_without_dispatch(
    tmp_path,
) -> None:
    from surf_pal_bot.inbox import PendingInbox

    inbox = PendingInbox(tmp_path / "bot.db")
    inbox.accept(69, _update_json(69), user_id=1, message_id=69)
    assert inbox.schedule_retry(69, 60, max_attempts=1) is False
    assert inbox.pending()[0].terminal is True

    dispatcher = FakeDispatcher()
    app = build_app(FakeBot(), dispatcher, SECRET, inbox=inbox)  # type: ignore[arg-type]
    client = await _client(app)
    try:
        for _ in range(100):
            if not inbox.pending():
                break
            await asyncio.sleep(0.02)
        assert inbox.pending() == []
        assert dispatcher.updates == []
        assert inbox.accept(69, _update_json(69), user_id=1, message_id=69) == "duplicate"
    finally:
        await client.close()
