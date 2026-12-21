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
from datetime import UTC, datetime
from typing import Any

from aiogram import Bot, Dispatcher
from aiogram.exceptions import TelegramNetworkError, TelegramRetryAfter, TelegramServerError
from aiogram.types import Update
from aiohttp import ClientSession, ClientTimeout, web

from .inbox import InboxPersistenceError, MemoryInbox, PendingInbox, ReplyCache

logger = logging.getLogger(__name__)

#: Telegram posts updates here. Anything else is a 404.
WEBHOOK_PATH = "/tg"
#: Anything can use this to see whether the machine came up.
HEALTH_PATH = "/health"
#: Update ids remembered for in-memory de-duplication helpers/tests.
DEDUPE_CAPACITY = 1000
#: A turn runs after we have already answered Telegram, so the proxy sees an
#: idle machine and would stop it mid-answer. Ping ourselves to stay alive.
KEEP_AWAKE_SECONDS = 20.0
#: How often to look for in-flight turns while there are none.
IDLE_TICK_SECONDS = 2.0
#: How long a redeploy waits for a turn already being written. fly.toml gives
#: the process 130 s before SIGKILL. Pending inbox rows survive a forced stop.
SHUTDOWN_GRACE_SECONDS = 115.0
#: Registering the webhook is a Telegram call; never let it hold boot hostage.
TELEGRAM_CALL_TIMEOUT_SECONDS = 30.0
#: Backoff before retrying a pending update after a transient delivery error.
RETRY_BACKOFF_SECONDS = 5.0


class DeliveryDeferred(RuntimeError):
    """Delivery could not proceed yet; retry later without spending a model turn."""


TASKS_KEY: web.AppKey[set[asyncio.Task[Any]]] = web.AppKey("tasks", set)
ACCEPTING_KEY: web.AppKey[list[bool]] = web.AppKey("accepting", list)
RETRY_PENDING_KEY: web.AppKey[list[bool]] = web.AppKey("retry_pending", list)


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


def private_message_context(update: Update) -> tuple[int, int] | None:
    """Return (owner/chat id, message id) for a private update, else None."""
    message = update.message
    if message is None:
        return None
    chat = message.chat
    if getattr(chat, "type", None) != "private":
        return None
    user = message.from_user
    owner = getattr(user, "id", None) if user is not None else None
    if owner is None:
        owner = getattr(chat, "id", None)
    message_id = getattr(message, "message_id", None)
    if owner is None or message_id is None:
        return None
    return int(owner), int(message_id)


def build_app(
    bot: Bot,
    dispatcher: Dispatcher,
    secret: str,
    *,
    max_pending_updates: int = 1000,
    max_delivery_attempts: int = 5,
    inbox: PendingInbox | MemoryInbox | None = None,
    reply_cache: ReplyCache | None = None,
) -> web.Application:
    """An aiohttp app backed by one bounded inbox consumer."""
    queue: PendingInbox | MemoryInbox = inbox or MemoryInbox()
    tasks: set[asyncio.Task[Any]] = set()
    accepting = [True]
    retry_pending = [False]
    wake = asyncio.Event()
    inflight: dict[int, asyncio.Task[None]] = {}
    fallback_until: dict[int, float] = {}
    consumer_task: asyncio.Task[None] | None = None

    async def health(_request: web.Request) -> web.Response:
        return web.json_response({"ok": True})

    async def dispatch_update(update: Update) -> tuple[str, float]:
        try:
            await dispatcher.feed_update(bot, update, update_id=update.update_id)
        except asyncio.CancelledError:
            raise
        except TelegramRetryAfter as exc:
            logger.warning(
                "retryable Telegram flood control update_id=%s retry_after=%ss",
                update.update_id,
                exc.retry_after,
            )
            return "retry", max(1.0, float(exc.retry_after))
        except (TelegramNetworkError, TelegramServerError) as exc:
            logger.warning("retryable Telegram error update_id=%s: %s", update.update_id, exc)
            return "retry", RETRY_BACKOFF_SECONDS
        except (InboxPersistenceError, DeliveryDeferred) as exc:
            logger.warning("deferred delivery update_id=%s: %s", update.update_id, exc)
            return "defer", RETRY_BACKOFF_SECONDS
        except Exception:
            logger.exception("failed to handle update_id=%s", update.update_id)
            return "done", 0.0
        return "done", 0.0

    async def finalize_completion(update_id: int) -> None:
        # The handler already ran (or its retry budget is exhausted); retry only
        # the completion write, never redispatch it.
        completion_delay = 0.1
        while True:
            try:
                await asyncio.to_thread(queue.complete, update_id)
                if reply_cache is not None:
                    reply_cache.pop(update_id)
                return
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception(
                    "could not complete pending update_id=%s; retrying",
                    update_id,
                )
                await asyncio.sleep(completion_delay)
                completion_delay = min(completion_delay * 2, 2.0)

    async def run_finalize(update_id: int) -> None:
        try:
            await finalize_completion(update_id)
        finally:
            inflight.pop(update_id, None)
            if accepting[0]:
                wake.set()

    async def run_one(update_id: int, update: Update) -> None:
        outcome = "done"
        delay = 0.0
        try:
            outcome, delay = await dispatch_update(update)
            if outcome == "done":
                await finalize_completion(update_id)
            elif outcome == "defer":
                try:
                    deferred = await asyncio.to_thread(queue.defer, update_id, delay)
                except Exception:
                    logger.exception("could not persist retry deadline update_id=%s", update_id)
                    deferred = False
                if deferred:
                    fallback_until.pop(update_id, None)
                else:
                    fallback_until[update_id] = asyncio.get_running_loop().time() + max(
                        delay, RETRY_BACKOFF_SECONDS
                    )
            else:
                try:
                    scheduled = await asyncio.to_thread(
                        queue.schedule_retry, update_id, delay, max_delivery_attempts
                    )
                except Exception:
                    logger.exception("could not persist retry deadline update_id=%s", update_id)
                    fallback_until[update_id] = asyncio.get_running_loop().time() + delay
                else:
                    if scheduled:
                        fallback_until.pop(update_id, None)
                    else:
                        logger.error(
                            "update_id=%s exhausted delivery attempts or vanished; dropping",
                            update_id,
                        )
                        await finalize_completion(update_id)
        finally:
            inflight.pop(update_id, None)
            if accepting[0]:
                wake.set()

    async def consume_pending() -> None:
        while accepting[0]:
            wake.clear()
            read_ok = True
            try:
                items = await asyncio.to_thread(queue.pending)
            except Exception:
                logger.exception("could not read pending inbox")
                items = []
                read_ok = False
            now = datetime.now(UTC)
            loop_now = asyncio.get_running_loop().time()
            if read_ok:
                pending_ids = {item.update_id for item in items}
                if reply_cache is not None:
                    reply_cache.retain(pending_ids)
                for stale_id in list(fallback_until):
                    if stale_id not in pending_ids:
                        fallback_until.pop(stale_id, None)
            future_wait: float | None = None
            for item in items:
                if len(inflight) >= max_pending_updates:
                    break
                if item.update_id in inflight:
                    continue
                if item.terminal:
                    task = asyncio.create_task(run_finalize(item.update_id))
                    inflight[item.update_id] = task
                    tasks.add(task)
                    task.add_done_callback(tasks.discard)
                    continue
                memory_due = fallback_until.get(item.update_id, 0.0)
                if memory_due > loop_now:
                    memory_wait = memory_due - loop_now
                    future_wait = (
                        memory_wait if future_wait is None else min(future_wait, memory_wait)
                    )
                    continue
                if item.next_attempt_at is not None:
                    try:
                        due = datetime.fromisoformat(item.next_attempt_at)
                    except ValueError:
                        due = None
                    if due is not None:
                        wait_seconds = (due - now).total_seconds()
                        if wait_seconds > 0:
                            future_wait = (
                                wait_seconds
                                if future_wait is None
                                else min(future_wait, wait_seconds)
                            )
                            continue
                try:
                    update = Update.model_validate_json(item.payload)
                except ValueError:
                    logger.error("dropping unreadable pending update_id=%s", item.update_id)
                    with contextlib.suppress(Exception):
                        await asyncio.to_thread(queue.complete, item.update_id)
                    continue
                if update.update_id != item.update_id or private_message_context(update) is None:
                    with contextlib.suppress(Exception):
                        await asyncio.to_thread(queue.complete, item.update_id)
                    continue
                task = asyncio.create_task(run_one(item.update_id, update))
                inflight[item.update_id] = task
                tasks.add(task)
                task.add_done_callback(tasks.discard)

            retry_pending[0] = future_wait is not None and accepting[0]
            timeout = 1.0 if future_wait is None else max(0.0, min(1.0, future_wait))
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(wake.wait(), timeout=timeout)

    async def start_consumer(_app: web.Application) -> None:
        nonlocal consumer_task
        consumer_task = asyncio.create_task(consume_pending())

    async def stop_consumer(_app: web.Application) -> None:
        if consumer_task is not None:
            consumer_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await consumer_task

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
        # immediately before persistence/acknowledgement.
        if not accepting[0]:
            return web.Response(status=503, headers={"Retry-After": "5"})

        context = private_message_context(update)
        if context is None:
            logger.info("ignored non-private/unsupported update_id=%s", update.update_id)
            return web.json_response({"ok": True})
        owner, message_id = context
        try:
            outcome = await asyncio.to_thread(
                queue.accept,
                update.update_id,
                update.model_dump_json(),
                user_id=owner,
                message_id=message_id,
                max_pending=max_pending_updates,
            )
        except Exception:
            logger.exception("could not persist update_id=%s", update.update_id)
            return web.Response(status=503, headers={"Retry-After": "5"})
        if outcome == "full":
            logger.warning("ingress full update_id=%s", update.update_id)
            return web.Response(status=503, headers={"Retry-After": "5"})
        if outcome == "duplicate":
            logger.info("duplicate update_id=%s ignored", update.update_id)
            return web.json_response({"ok": True})
        wake.set()
        return web.json_response({"ok": True})

    app = web.Application()
    app.router.add_get(HEALTH_PATH, health)
    app.router.add_post(WEBHOOK_PATH, handle)
    app[TASKS_KEY] = tasks
    app[ACCEPTING_KEY] = accepting
    app[RETRY_PENDING_KEY] = retry_pending
    app.on_startup.append(start_consumer)
    app.on_cleanup.append(stop_consumer)
    return app


async def _keep_awake(
    url: str,
    tasks: set[asyncio.Task[Any]],
    retry_pending: list[bool] | None = None,
) -> None:
    """Hit our own health endpoint while a turn or retry is pending.

    Fly decides a machine is idle from proxy traffic, and the reply is being
    written after the proxy already got its 200. One request per
    ``KEEP_AWAKE_SECONDS`` keeps the machine from being stopped mid-turn.
    """
    async with ClientSession(timeout=ClientTimeout(total=5)) as session:
        while True:
            waiting_retry = bool(retry_pending and retry_pending[0])
            if not tasks and not waiting_retry:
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
    max_delivery_attempts: int = 5,
    inbox: PendingInbox | MemoryInbox | None = None,
    reply_cache: ReplyCache | None = None,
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
        max_delivery_attempts=max_delivery_attempts,
        inbox=inbox,
        reply_cache=reply_cache,
    )
    tasks = app[TASKS_KEY]
    accepting = app[ACCEPTING_KEY]
    retry_pending = app[RETRY_PENDING_KEY]
    pinger = (
        asyncio.create_task(
            _keep_awake(
                f"{url.removesuffix(WEBHOOK_PATH)}{HEALTH_PATH}",
                tasks,
                retry_pending,
            )
        )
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
        # Stop accepting new updates and let Telegram retry them while we drain
        # everything already acknowledged. Anything still pending stays durable
        # in the inbox for replay after the next start.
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
