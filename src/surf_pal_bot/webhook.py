"""Webhook mode: Telegram pushes updates, so Fly can stop the machine when idle.

Long polling needs a process awake 24/7 because *we* hold the connection open.
A webhook inverts that: Telegram posts each update to us, Fly's proxy wakes the
machine on that request, and stops it again once traffic goes quiet. The trade is
a few seconds of cold start on the first message after a quiet spell.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from typing import Any

from aiogram import Bot, Dispatcher
from aiogram.types import Update
from aiohttp import ClientSession, ClientTimeout, web

from .inbox import PendingInbox

logger = logging.getLogger(__name__)

#: Telegram posts updates here. Anything else is a 404.
WEBHOOK_PATH = "/tg"
#: Anything can use this to see whether the machine came up.
HEALTH_PATH = "/health"
#: Update ids remembered for de-duplication. Telegram re-posts an update it did
#: not get a 200 for, and a retry must never be answered twice.
DEDUPE_CAPACITY = 1000
#: A turn runs after we have already answered Telegram, so the proxy sees an
#: idle machine and would stop it mid-answer. Ping ourselves to stay alive.
KEEP_AWAKE_SECONDS = 20.0
#: How often to look for in-flight turns while there are none.
IDLE_TICK_SECONDS = 2.0
#: How long a redeploy waits for a turn already being written. fly.toml gives
#: the process 130 s before SIGKILL.
SHUTDOWN_GRACE_SECONDS = 115.0
#: Registering the webhook is a Telegram call; never let it hold boot hostage.
TELEGRAM_CALL_TIMEOUT_SECONDS = 30.0

TASKS_KEY: web.AppKey[set[asyncio.Task[Any]]] = web.AppKey("tasks", set)
ACCEPTING_KEY: web.AppKey[list[bool]] = web.AppKey("accepting", list)


class RecentUpdates:
    """Bounded set of update ids, oldest evicted first."""

    def __init__(self, capacity: int = DEDUPE_CAPACITY) -> None:
        self._seen: OrderedDict[int, None] = OrderedDict()
        self._capacity = capacity

    def contains(self, update_id: int) -> bool:
        return update_id in self._seen

    def first_sighting(self, update_id: int) -> bool:
        """True the first time an id is seen, False for a retry."""
        if update_id in self._seen:
            return False
        self._seen[update_id] = None
        while len(self._seen) > self._capacity:
            self._seen.popitem(last=False)
        return True


def build_app(
    bot: Bot,
    dispatcher: Dispatcher,
    secret: str,
    *,
    max_pending_updates: int = 1000,
    inbox: PendingInbox | None = None,
) -> web.Application:
    """An aiohttp app that persists, acks and answers accepted updates."""
    seen = RecentUpdates()
    tasks: set[asyncio.Task[None]] = set()
    accepting = [True]

    async def health(_request: web.Request) -> web.Response:
        return web.json_response({"ok": True})

    def mark_done(update_id: int) -> None:
        if inbox is None:
            return
        try:
            inbox.remove(update_id)
        except Exception:
            logger.exception("could not clear pending update_id=%s", update_id)

    async def feed(update: Update) -> None:
        completed = False
        try:
            await dispatcher.feed_update(bot, update)
            completed = True
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("failed to handle update_id=%s", update.update_id)
            completed = True
        if completed:
            mark_done(update.update_id)

    def schedule(update: Update, *, seen_update: bool = False) -> asyncio.Task[None]:
        if not seen_update:
            seen.first_sighting(update.update_id)
        task = asyncio.create_task(feed(update))
        tasks.add(task)
        task.add_done_callback(tasks.discard)
        return task

    async def handle(request: web.Request) -> web.Response:
        # Telegram echoes the secret we gave set_webhook, which is the whole
        # authentication story for a publicly reachable endpoint.
        if request.headers.get("X-Telegram-Bot-Api-Secret-Token") != secret:
            logger.warning("rejected webhook call from %s", request.remote)
            return web.Response(status=403)
        if not accepting[0]:
            return web.Response(status=503, headers={"Retry-After": "5"})
        try:
            update = Update.model_validate(await request.json())
        except ValueError:
            logger.warning("malformed update body from %s", request.remote)
            return web.Response(status=400)
        # Parsing the body yields control to the event loop: re-check admission
        # immediately before dedupe/persistence/acknowledgement.
        if not accepting[0]:
            return web.Response(status=503, headers={"Retry-After": "5"})

        if seen.contains(update.update_id):
            logger.info("duplicate update_id=%s ignored", update.update_id)
            return web.json_response({"ok": True})
        if len(tasks) >= max_pending_updates:
            logger.warning("ingress full pending=%d update_id=%s", len(tasks), update.update_id)
            return web.Response(status=503, headers={"Retry-After": "5"})
        if inbox is not None:
            try:
                inserted = await asyncio.to_thread(
                    inbox.add, update.update_id, update.model_dump_json()
                )
            except Exception:
                logger.exception("could not persist update_id=%s", update.update_id)
                return web.Response(status=503, headers={"Retry-After": "5"})
            if not inserted:
                logger.info("duplicate update_id=%s ignored", update.update_id)
                seen.first_sighting(update.update_id)
                return web.json_response({"ok": True})
        if not seen.first_sighting(update.update_id):
            logger.info("duplicate update_id=%s ignored", update.update_id)
            return web.json_response({"ok": True})

        # Answer Telegram now, not in 40 seconds: the update is persisted and
        # processed in the background; Telegram retries non-200 responses.
        schedule(update, seen_update=True)
        return web.json_response({"ok": True})

    app = web.Application()
    app.router.add_get(HEALTH_PATH, health)
    app.router.add_post(WEBHOOK_PATH, handle)
    app[TASKS_KEY] = tasks
    app[ACCEPTING_KEY] = accepting

    if inbox is not None:
        for update_id, payload in inbox.pending():
            try:
                update = Update.model_validate_json(payload)
            except ValueError:
                logger.error("dropping unreadable pending update_id=%s", update_id)
                mark_done(update_id)
                continue
            if seen.contains(update.update_id):
                mark_done(update_id)
                continue
            seen.first_sighting(update.update_id)
            schedule(update, seen_update=True)
    return app


async def _keep_awake(url: str, tasks: set[asyncio.Task[Any]]) -> None:
    """Hit our own health endpoint while a turn is running.

    Fly decides a machine is idle from proxy traffic, and the reply is being
    written after the proxy already got its 200. One request per
    ``KEEP_AWAKE_SECONDS`` keeps the machine from being stopped mid-turn.
    """
    async with ClientSession(timeout=ClientTimeout(total=5)) as session:
        while True:
            if not tasks:
                await asyncio.sleep(IDLE_TICK_SECONDS)
                continue
            with contextlib.suppress(Exception):
                async with session.get(url) as response:
                    await response.read()
            await asyncio.sleep(KEEP_AWAKE_SECONDS)


async def run_webhook(
    bot: Bot,
    dispatcher: Dispatcher,
    *,
    url: str,
    secret: str,
    stop: asyncio.Event,
    host: str = "0.0.0.0",
    port: int = 8080,
    keep_awake: bool = True,
    max_pending_updates: int = 1000,
    inbox: PendingInbox | None = None,
    on_listening: Callable[[], Awaitable[None]] | None = None,
    on_ready: Callable[[], None] | None = None,
) -> None:
    """Serve updates until ``stop`` is set.

    The webhook registration is deliberately *not* removed on shutdown: a stopped
    machine is woken by Telegram posting to it, so deleting the registration would
    leave the bot unreachable until the next deploy.
    """
    app = build_app(
        bot,
        dispatcher,
        secret,
        max_pending_updates=max_pending_updates,
        inbox=inbox,
    )
    tasks = app[TASKS_KEY]
    accepting = app[ACCEPTING_KEY]
    pinger = (
        asyncio.create_task(_keep_awake(f"{url.removesuffix(WEBHOOK_PATH)}{HEALTH_PATH}", tasks))
        if keep_awake
        else None
    )

    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    await web.TCPSite(runner, host, port).start()
    logger.info("listening on %s:%d, Telegram posts to %s", host, port, url)

    try:
        # Bind first, talk to Telegram second: the machine is reachable and
        # observable even if a Telegram call stalls.
        if on_listening is not None:
            await on_listening()
        await asyncio.wait_for(
            bot.set_webhook(
                url=url,
                secret_token=secret,
                # Never drop the queue: the update that woke this machine may
                # still be on its way, and dropping it is how a message vanishes.
                drop_pending_updates=False,
                allowed_updates=dispatcher.resolve_used_update_types(),
            ),
            TELEGRAM_CALL_TIMEOUT_SECONDS,
        )
        logger.info("webhook registered")
        if on_ready is not None:
            on_ready()
        await stop.wait()
    finally:
        # Stop accepting new updates and let Telegram retry them elsewhere while
        # we drain everything already acknowledged. Re-check the task set in a
        # loop: a done-callback can remove finished tasks while we wait.
        accepting[0] = False
        loop = asyncio.get_running_loop()
        deadline = loop.time() + SHUTDOWN_GRACE_SECONDS
        while tasks:
            remaining = deadline - loop.time()
            if remaining <= 0:
                break
            await asyncio.wait(set(tasks), timeout=min(remaining, 0.5))
        for task in list(tasks):
            task.cancel()
        if tasks:
            await asyncio.gather(*list(tasks), return_exceptions=True)
        if pinger is not None:
            pinger.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await pinger
        await runner.cleanup()
