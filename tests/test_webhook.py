from __future__ import annotations

import asyncio
from typing import Any

import pytest
from aiohttp.test_utils import TestClient, TestServer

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
        response = await client.post(WEBHOOK_PATH, json={"update_id": 1}, headers=_headers("no"))
        assert response.status == 403
        assert dispatcher.updates == []
    finally:
        await client.close()


async def test_update_is_acked_then_handled_exactly_once() -> None:
    dispatcher = FakeDispatcher()
    client = await _client(build_app(FakeBot(), dispatcher, SECRET))
    try:
        first = await client.post(WEBHOOK_PATH, json={"update_id": 42}, headers=_headers())
        assert first.status == 200
        await asyncio.wait_for(dispatcher.handled.wait(), timeout=2)
        assert [u.update_id for u in dispatcher.updates] == [42]

        # Telegram re-posts anything it thinks timed out; the retry must not
        # produce a second answer.
        dispatcher.handled.clear()
        retry = await client.post(WEBHOOK_PATH, json={"update_id": 42}, headers=_headers())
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
        response = await client.post("/anything", json={"update_id": 1}, headers=_headers())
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
        first = await client.post(WEBHOOK_PATH, json={"update_id": 1}, headers=_headers())
        assert first.status == 200
        await asyncio.wait_for(dispatcher.started.wait(), timeout=2)

        rejected = await client.post(WEBHOOK_PATH, json={"update_id": 2}, headers=_headers())
        assert rejected.status == 503
        assert rejected.headers["Retry-After"] == "5"

        dispatcher.release.set()
        await asyncio.sleep(0.05)
        retried = await client.post(WEBHOOK_PATH, json={"update_id": 2}, headers=_headers())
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
        response = await client.post(WEBHOOK_PATH, json={"update_id": 1}, headers=_headers())
        assert response.status == 503
        assert response.headers["Retry-After"] == "5"
        assert dispatcher.updates == []
    finally:
        await client.close()


class FakeInbox:
    def __init__(self) -> None:
        self.items: dict[int, str] = {}

    def add(self, update_id: int, payload: str) -> bool:
        if update_id in self.items:
            return False
        self.items[update_id] = payload
        return True

    def remove(self, update_id: int) -> None:
        self.items.pop(update_id, None)

    def pending(self) -> list[tuple[int, str]]:
        return sorted(self.items.items())


def _update_json(update_id: int) -> str:
    from aiogram.types import Update

    return Update.model_validate(
        {
            "update_id": update_id,
            "message": {
                "message_id": update_id,
                "date": 1_700_000_000,
                "chat": {"id": 1, "type": "private"},
                "from": {"id": 1, "is_bot": False, "first_name": "X"},
                "text": "hi",
            },
        }
    ).model_dump_json()


async def test_accepted_update_is_persisted_then_removed_after_processing() -> None:
    inbox = FakeInbox()
    dispatcher = FakeDispatcher()
    app = build_app(FakeBot(), dispatcher, SECRET, inbox=inbox)  # type: ignore[arg-type]
    client = await _client(app)
    try:
        response = await client.post(WEBHOOK_PATH, json={"update_id": 7}, headers=_headers())
        assert response.status == 200
        await asyncio.wait_for(dispatcher.handled.wait(), timeout=2)
        await asyncio.sleep(0.05)
        assert inbox.items == {}
    finally:
        await client.close()


async def test_persistence_failure_returns_retryable_503() -> None:
    class BrokenInbox(FakeInbox):
        def add(self, update_id: int, payload: str) -> bool:
            raise OSError("disk full")

    dispatcher = FakeDispatcher()
    app = build_app(FakeBot(), dispatcher, SECRET, inbox=BrokenInbox())  # type: ignore[arg-type]
    client = await _client(app)
    try:
        response = await client.post(WEBHOOK_PATH, json={"update_id": 8}, headers=_headers())
        assert response.status == 503
        assert response.headers["Retry-After"] == "5"
        assert dispatcher.updates == []
    finally:
        await client.close()


async def test_pending_update_is_replayed_on_startup() -> None:
    inbox = FakeInbox()
    inbox.items[9] = _update_json(9)
    dispatcher = FakeDispatcher()
    build_app(FakeBot(), dispatcher, SECRET, inbox=inbox)  # type: ignore[arg-type]
    await asyncio.wait_for(dispatcher.handled.wait(), timeout=2)
    await asyncio.sleep(0.05)
    assert [u.update_id for u in dispatcher.updates] == [9]
    assert inbox.items == {}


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
                json={"update_id": 321},
                headers=_headers(),
            )
            assert response.status == 200
            await response.read()
        await asyncio.wait_for(dispatcher.started.wait(), timeout=2)
        assert set(inbox.items) == {321}

        stop.set()
        await asyncio.wait_for(server_task, timeout=5)
        assert set(inbox.items) == {321}
    finally:
        if not server_task.done():
            server_task.cancel()
            await asyncio.gather(server_task, return_exceptions=True)
