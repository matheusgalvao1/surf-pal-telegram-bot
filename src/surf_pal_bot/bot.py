"""Telegram front end: open access, one agent turn per message.

Delivery is a webhook on Fly (so the machine can stop between messages) and long
polling locally, where there is no public URL to post to.
"""

from __future__ import annotations

import asyncio
import contextlib
import faulthandler
import logging
import os
import signal
import time
from collections.abc import Awaitable, Callable
from typing import Any

from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ChatAction, ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandStart
from aiogram.types import BotCommand, Message, TelegramObject

from .agent import AgentRuntime
from .config import Settings
from .formatting import chunk_markdown, to_telegram_html
from .users import UserRecord, UserStore
from .webhook import WEBHOOK_PATH, run_webhook

logger = logging.getLogger(__name__)

#: A start-up that wedges (a DNS lookup with no timeout, a stuck MCP spawn) used
#: to look like a dead machine: no logs, no port, no crash. After this long,
#: Python dumps every thread's stack and exits, naming the culprit.
BOOT_TIMEOUT_SECONDS = 120.0
#: Telegram calls retry forever inside aiohttp, so a bad minute on the network
#: can hold boot hostage. Bound them so we fail loudly and get restarted.
TELEGRAM_CALL_TIMEOUT_SECONDS = 30.0

RESET_MESSAGE = "🫧 All clear. New swell, new conversation."
DELETE_MESSAGE = (
    "Deleted your conversation history and saved breaks. Usage counters are kept "
    "for abuse and cost control. Send a message whenever you want to start again."
)

WELCOME = (
    "<b>Surf Pal</b>\n\n"
    "Ask me about a break and I'll tell you whether it's worth paddling out.\n\n"
    "• <i>How's the surf today?</i>\n"
    "• <i>Is Praia do Rosa worth it on Saturday?</i>\n"
    "• <i>What's the tide doing this afternoon?</i>\n\n"
    "/reset starts the conversation over. /delete removes your history and saved "
    "breaks. /privacy explains what is stored."
)


def privacy_message(settings: Settings) -> str:
    sessions = (
        f"Conversations untouched for {settings.session_max_age_days} days are pruned."
        if settings.session_max_age_days > 0
        else "Conversations are kept until you clear them."
    )
    data = (
        f"Usage counters and inactive user records expire after "
        f"{settings.data_retention_days} days; blocked accounts are retained for moderation."
        if settings.data_retention_days > 0
        else "Usage counters and user records are kept for abuse and cost control."
    )
    return (
        "<b>Privacy</b>\n\n"
        "Surf Pal stores your Telegram user id, saved surf spots and conversation "
        "history on its server so it can answer you. Conversations are sent to "
        "OpenRouter and the configured model provider to generate replies. Forecast "
        "data comes from Open-Meteo and place lookups from OpenStreetMap/Nominatim.\n\n"
        f"{sessions} {data}\n\n"
        "/reset clears the current conversation; /delete removes your history and "
        "saved spots. Shared forecast and place caches contain no conversation "
        "history; place-search cache keys are hashed. Server volume backups may "
        "retain data according to the hosting snapshot retention."
    )


ABOUT_MESSAGE = (
    "<b>About</b>\n\n"
    "Surf Pal uses the surf-pal MCP server. Weather and marine data by "
    "Open-Meteo (CC BY 4.0); place data © OpenStreetMap contributors."
)


class PrivateChatMiddleware(BaseMiddleware):
    """Only private chats are served; group chatter must not spend quota."""

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        chat = getattr(event, "chat", None)
        if getattr(chat, "type", None) != "private":
            logger.info(
                "ignored non-private chat_id=%s type=%s",
                getattr(chat, "id", None),
                getattr(chat, "type", None),
            )
            return None
        return await handler(event, data)


async def admit_user(
    message: Message,
    settings: Settings,
    store: UserStore,
) -> UserRecord | None:
    """Allow or deny a private-chat sender and provision them on first contact."""
    user = message.from_user
    if user is None or getattr(message.chat, "type", None) != "private":
        return None

    if not settings.allows(user.id):
        logger.warning("rejected user_id=%s username=%s", user.id, user.username)
        await message.answer(
            f"This bot is private. Your Telegram user id is <code>{user.id}</code>."
        )
        return None

    record = await asyncio.to_thread(store.ensure_user, user.id)
    if record.blocked and not settings.is_admin(user.id):
        logger.warning("blocked user_id=%s", user.id)
        await message.answer("This bot isn't available for your account.")
        return None
    return record


def private_sender_id(message: Message) -> int | None:
    """Authenticated Telegram sender for private-chat-only self-service commands."""
    user = message.from_user
    if user is None or getattr(message.chat, "type", None) != "private":
        return None
    return user.id


def parse_user_id_arg(text: str | None) -> int | None:
    parts = (text or "").split()
    if len(parts) != 2:
        return None
    raw = parts[1]
    if not raw.isascii() or not raw.isdigit():
        return None
    value = int(raw)
    if value <= 0 or value > 2**63 - 1:
        return None
    return value


async def _keep_typing(bot: Bot, chat_id: int) -> None:
    with contextlib.suppress(asyncio.CancelledError):
        while True:
            with contextlib.suppress(TelegramBadRequest):
                await bot.send_chat_action(chat_id, ChatAction.TYPING)
            await asyncio.sleep(4)


async def _send_answer(message: Message, answer: str) -> None:
    """Send the answer as one or more messages, newest last."""
    chunks = chunk_markdown(answer) or ["I don't have an answer for that."]
    for chunk in chunks:
        try:
            await message.answer(to_telegram_html(chunk))
        except TelegramBadRequest as exc:
            # Almost always markup the model invented; plain text beats dropping it.
            logger.warning("HTML send failed (%s), falling back to plain text", exc)
            await message.answer(chunk, parse_mode=None)


def build_dispatcher(
    settings: Settings,
    runtime: AgentRuntime,
    store: UserStore,
) -> Dispatcher:
    dispatcher = Dispatcher()
    dispatcher.message.outer_middleware(PrivateChatMiddleware())
    router = Router(name="surf-pal")

    @router.message(CommandStart())
    async def start(message: Message) -> None:
        if await admit_user(message, settings, store) is None:
            return
        await message.answer(WELCOME)

    @router.message(Command("help"))
    async def help_command(message: Message) -> None:
        if await admit_user(message, settings, store) is None:
            return
        await message.answer(WELCOME)

    @router.message(Command("whoami"))
    async def whoami(message: Message) -> None:
        if await admit_user(message, settings, store) is None:
            return
        assert message.from_user is not None
        await message.answer(f"Your Telegram user id is <code>{message.from_user.id}</code>.")

    @router.message(Command("reset"))
    async def reset(message: Message) -> None:
        record = await admit_user(message, settings, store)
        if record is None:
            return
        logger.info("command=reset user_id=%s", record.user_id)
        try:
            await runtime.reset_user(record.user_id)
        except Exception:
            logger.exception("reset failed user_id=%s", record.user_id)
            await message.answer("Couldn't clear that one — try again?")
            return
        await message.answer(RESET_MESSAGE)

    @router.message(Command("delete"))
    async def delete(message: Message) -> None:
        user_id = private_sender_id(message)
        if user_id is None:
            return
        logger.info("command=delete user_id=%s", user_id)
        try:
            await runtime.delete_user_data(user_id)
            await asyncio.to_thread(store.mark_deleted, user_id)
        except Exception:
            logger.exception("delete failed user_id=%s", user_id)
            await message.answer("Couldn't delete that data — try again?")
            return
        await message.answer(DELETE_MESSAGE)

    @router.message(Command("privacy"))
    async def privacy(message: Message) -> None:
        if private_sender_id(message) is None:
            return
        await message.answer(privacy_message(settings))

    @router.message(Command("about"))
    async def about(message: Message) -> None:
        if await admit_user(message, settings, store) is None:
            return
        await message.answer(ABOUT_MESSAGE)

    @router.message(Command("stats"))
    async def stats(message: Message) -> None:
        record = await admit_user(message, settings, store)
        if record is None:
            return
        if not settings.is_admin(record.user_id):
            await message.answer("Admin only.")
            return
        values = await asyncio.to_thread(store.stats)
        await message.answer(
            "<b>Stats</b>\n"
            f"Users: {values['users_total']} total, {values['users_active_today']} active today, "
            f"{values['users_blocked']} blocked\n"
            f"Messages: {values['messages_today']} today, {values['messages_total']} total"
        )

    async def set_blocked(message: Message, *, blocked: bool) -> None:
        record = await admit_user(message, settings, store)
        if record is None:
            return
        if not settings.is_admin(record.user_id):
            await message.answer("Admin only.")
            return
        target = parse_user_id_arg(message.text)
        if target is None:
            await message.answer("Usage: /block &lt;telegram_user_id&gt;")
            return
        if blocked and (settings.is_admin(target) or target == record.user_id):
            await message.answer("Can't block an admin.")
            return
        await asyncio.to_thread(store.set_blocked, target, blocked)
        logger.info(
            "command=%s admin_id=%s target_id=%s",
            "block" if blocked else "unblock",
            record.user_id,
            target,
        )
        state = "blocked" if blocked else "unblocked"
        await message.answer(f"User <code>{target}</code> is now {state}.")

    @router.message(Command("block"))
    async def block(message: Message) -> None:
        await set_blocked(message, blocked=True)

    @router.message(Command("unblock"))
    async def unblock(message: Message) -> None:
        await set_blocked(message, blocked=False)

    @router.message(F.text)
    async def on_text(message: Message, bot: Bot) -> None:
        record = await admit_user(message, settings, store)
        if record is None:
            return
        assert message.from_user is not None
        await asyncio.to_thread(store.record_message, record.user_id)
        logger.info("message user_id=%s chars=%d", record.user_id, len(message.text or ""))
        typing = asyncio.create_task(_keep_typing(bot, message.chat.id))
        try:
            answer = await runtime.answer(record.user_id, message.text)
        except TimeoutError:
            logger.warning("agent timed out user_id=%s", record.user_id)
            answer = "That one timed out. Try again, or ask a narrower question."
        except Exception:
            logger.exception("agent failed user_id=%s", record.user_id)
            answer = "Something broke on my side. Try again in a moment."
        finally:
            typing.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await typing

        if not answer:
            answer = "I couldn't put an answer together from that. Try rephrasing?"
        await _send_answer(message, answer)

    @router.message()
    async def on_other(message: Message) -> None:
        logger.info("unhandled update chat_id=%s type=%s", message.chat.id, message.content_type)
        if await admit_user(message, settings, store) is None:
            return
        await message.answer("Send me a text question about a surf break.")

    dispatcher.include_router(router)
    return dispatcher


def resolve_webhook_url(settings: Settings) -> str | None:
    """Where Telegram should post, or None to keep long polling.

    Polling and Fly's autostop cannot coexist: fly.toml exposes an HTTP service
    with ``min_machines_running = 0``, so an idle machine with nothing to wake it
    would be stopped mid-poll and never come back. A missing secret on Fly is
    therefore a configuration error, not something to fall back from.
    """
    if settings.webhook_secret is None:
        if os.getenv("FLY_APP_NAME"):
            raise SystemExit(
                "Refusing to long-poll on Fly: fly.toml runs an autostopping HTTP "
                "service, so the machine would stop itself and stay dead. Set "
                "WEBHOOK_SECRET=`openssl rand -hex 32` with `fly secrets set`."
            )
        return None
    base = settings.public_base_url
    if base is None:
        raise SystemExit(
            "WEBHOOK_SECRET is set but the public URL is unknown: set "
            "WEBHOOK_BASE_URL, or run on Fly where FLY_APP_NAME is provided."
        )
    return f"{base}{WEBHOOK_PATH}"


def ensure_open_access_supported(settings: Settings) -> None:
    """Refuse multi-user startup while spots still share one legacy file."""
    if settings.telegram_access_mode == "open":
        raise SystemExit(
            "Refusing open access: this revision still uses the shared single-user "
            "spots file. Deploy the profile-scoped bot build or set "
            "TELEGRAM_ACCESS_MODE=allowlist."
        )
    authorized = settings.admins | settings.allowlist
    if len(authorized) > 1:
        raise SystemExit(
            "Refusing allowlist mode with multiple authorized users: this revision "
            "still shares one spots file. Authorize only one account (set the same "
            "allowlist id as owner or only one admin), or deploy the profile-scoped "
            "bot build."
        )


async def run(settings: Settings) -> None:
    started = time.monotonic()

    def boot_complete() -> None:
        faulthandler.cancel_dump_traceback_later()
        logger.info("boot complete in %.1fs", time.monotonic() - started)

    ensure_open_access_supported(settings)

    if (
        settings.telegram_access_mode == "allowlist"
        and not settings.allowlist
        and not settings.admins
        and os.getenv("FLY_APP_NAME")
    ):
        raise SystemExit(
            "Refusing to run allowlist mode on Fly without TELEGRAM_ALLOWED_USER_IDS "
            "or TELEGRAM_ADMIN_USER_IDS: set one with `fly secrets set`, or use "
            "TELEGRAM_ACCESS_MODE=open."
        )
    if settings.telegram_access_mode == "open":
        logger.warning("access_mode=open: any private-chat Telegram user will be auto-provisioned")
    else:
        logger.info(
            "access_mode=allowlist allowed=%d admins=%d",
            len(settings.allowlist),
            len(settings.admins),
        )

    webhook_url = resolve_webhook_url(settings)
    logger.info("starting delivery=%s", "webhook" if webhook_url else "long polling")

    store = UserStore(settings.db_path)
    pruned = await asyncio.to_thread(store.prune_data, settings.data_retention_days)
    if pruned["usage_rows"] or pruned["users"]:
        logger.info(
            "pruned expired data usage_rows=%d users=%d",
            pruned["usage_rows"],
            pruned["users"],
        )
    runtime = AgentRuntime(settings)
    await asyncio.to_thread(runtime.start)
    logger.info("agent runtime ready")

    bot = Bot(
        settings.telegram_bot_token.get_secret_value(),
        default=DefaultBotProperties(
            parse_mode=ParseMode.HTML,
            link_preview_is_disabled=True,
        ),
    )
    dispatcher = build_dispatcher(settings, runtime, store)

    async def register_commands() -> None:
        await asyncio.wait_for(
            bot.set_my_commands(
                [
                    BotCommand(command="start", description="What this bot does"),
                    BotCommand(command="reset", description="Start the conversation over"),
                    BotCommand(command="delete", description="Delete history and saved spots"),
                    BotCommand(command="privacy", description="What data is stored"),
                    BotCommand(command="about", description="Data sources and attribution"),
                    BotCommand(command="whoami", description="Show your Telegram user id"),
                ]
            ),
            TELEGRAM_CALL_TIMEOUT_SECONDS,
        )

    stop = asyncio.Event()

    def handle_signal() -> None:
        stop.set()
        if webhook_url is None:
            asyncio.create_task(dispatcher.stop_polling())

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, handle_signal)

    try:
        if webhook_url is None:
            await register_commands()
            boot_complete()
            await dispatcher.start_polling(bot, allowed_updates=["message"])
        else:
            await run_webhook(
                bot,
                dispatcher,
                url=webhook_url,
                secret=settings.webhook_secret.get_secret_value(),
                stop=stop,
                port=settings.port,
                on_listening=register_commands,
                on_ready=boot_complete,
            )
    finally:
        await bot.session.close()
        await asyncio.to_thread(runtime.stop)


def setup_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    logging.getLogger("aiogram.event").setLevel(logging.WARNING)
