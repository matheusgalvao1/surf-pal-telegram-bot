"""Telegram front end: allowlist, one agent turn per message.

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

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ChatAction, ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandStart
from aiogram.types import BotCommand, Message

from .agent import AgentRuntime
from .config import Settings
from .formatting import chunk_markdown, to_telegram_html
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

WELCOME = (
    "<b>Surf Pal</b>\n\n"
    "Ask me about a break and I'll tell you whether it's worth paddling out.\n\n"
    "• <i>How's the surf today?</i>\n"
    "• <i>Is Praia do Rosa worth it on Saturday?</i>\n"
    "• <i>What's the tide doing this afternoon?</i>\n\n"
    "/reset starts the conversation over. Your saved breaks and the forecast "
    "cache are kept."
)


def _is_allowed(user_id: int, allowed: frozenset[int]) -> bool:
    return not allowed or user_id in allowed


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


def build_dispatcher(settings: Settings, runtime: AgentRuntime) -> Dispatcher:
    dispatcher = Dispatcher()
    router = Router(name="surf-pal")

    @router.message(CommandStart())
    async def start(message: Message) -> None:
        await message.answer(WELCOME)

    @router.message(Command("help"))
    async def help_command(message: Message) -> None:
        await message.answer(WELCOME)

    @router.message(Command("whoami"))
    async def whoami(message: Message) -> None:
        await message.answer(f"Your Telegram user id is <code>{message.from_user.id}</code>.")

    @router.message(Command("reset"))
    async def reset(message: Message) -> None:
        user_id = message.from_user.id if message.from_user else None
        logger.info("command=reset user_id=%s", user_id)
        try:
            if user_id is None:
                raise ValueError("no user on the update")
            await asyncio.to_thread(runtime.reset, user_id)
        except Exception:
            logger.exception("reset failed user_id=%s", user_id)
            await message.answer("Couldn't clear that one — try again?")
            return
        await message.answer(RESET_MESSAGE)

    @router.message(F.text)
    async def on_text(message: Message, bot: Bot) -> None:
        user = message.from_user
        if user is None or not _is_allowed(user.id, settings.allowlist):
            logger.warning(
                "rejected user_id=%s username=%s",
                getattr(user, "id", None),
                getattr(user, "username", None),
            )
            await message.answer(
                f"This bot is private. Your Telegram user id is "
                f"<code>{getattr(user, 'id', 'unknown')}</code>."
            )
            return

        logger.info("message user_id=%s chars=%d", user.id, len(message.text or ""))
        typing = asyncio.create_task(_keep_typing(bot, message.chat.id))
        try:
            answer = await runtime.answer(message.from_user.id, message.text)
        except TimeoutError:
            logger.warning("agent timed out user_id=%s", message.from_user.id)
            answer = "That one timed out. Try again, or ask a narrower question."
        except Exception:
            logger.exception("agent failed user_id=%s", message.from_user.id)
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
        if message.from_user and _is_allowed(message.from_user.id, settings.allowlist):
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


async def run(settings: Settings) -> None:
    started = time.monotonic()

    def boot_complete() -> None:
        faulthandler.cancel_dump_traceback_later()
        logger.info("boot complete in %.1fs", time.monotonic() - started)

    if not settings.allowlist and os.getenv("FLY_APP_NAME"):
        raise SystemExit(
            "Refusing to run on Fly without TELEGRAM_ALLOWED_USER_IDS: this bot "
            "spends a shared forecast-provider quota. Set it with `fly secrets set`."
        )

    webhook_url = resolve_webhook_url(settings)
    logger.info("starting delivery=%s", "webhook" if webhook_url else "long polling")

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
    dispatcher = build_dispatcher(settings, runtime)

    async def register_commands() -> None:
        await asyncio.wait_for(
            bot.set_my_commands(
                [
                    BotCommand(command="start", description="What this bot does"),
                    BotCommand(command="reset", description="Start the conversation over"),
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
