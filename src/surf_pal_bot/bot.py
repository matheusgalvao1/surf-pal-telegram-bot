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
import sqlite3
import time
import uuid
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ChatAction, ParseMode
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.filters import Command, CommandStart
from aiogram.types import BotCommand, Message, TelegramObject

from .agent import AgentRuntime, BusyError, QuotaExceeded, TurnRejected
from .config import Settings
from .formatting import chunk_markdown, to_telegram_html
from .inbox import InboxPersistenceError, PendingInbox, ReplyCache
from .users import LimitDecision, UserRecord, UserStore
from .webhook import WEBHOOK_PATH, DeliveryDeferred, run_webhook

logger = logging.getLogger(__name__)

#: A start-up that wedges (a DNS lookup with no timeout, a stuck MCP spawn) used
#: to look like a dead machine: no logs, no port, no crash. After this long,
#: Python dumps every thread's stack and exits, naming the culprit.
BOOT_TIMEOUT_SECONDS = 120.0
#: Telegram calls retry forever inside aiohttp, so a bad minute on the network
#: can hold boot hostage. Bound them so we fail loudly and get restarted.
TELEGRAM_CALL_TIMEOUT_SECONDS = 30.0
#: Total time we will wait out Telegram flood-control responses for one message.
TELEGRAM_RETRY_BUDGET_SECONDS = 120.0

RESET_MESSAGE = "🫧 Tudo limpo. Mar novo, conversa nova."
DELETE_MESSAGE = (
    "Apaguei seu histórico de conversa e seus picos salvos. Os contadores de uso "
    "ficam guardados para controle de abuso e custo. Manda uma mensagem quando "
    "quiser começar de novo."
)

WELCOME = (
    "<b>Surf Pal</b>\n\n"
    "Me pergunta sobre um pico e eu te falo se vale a pena cair na água.\n\n"
    "• <i>Como tá o surf hoje?</i>\n"
    "• <i>Vale a pena Praia do Rosa no sábado?</i>\n"
    "• <i>Como tá a maré essa tarde?</i>\n\n"
    "/reset começa a conversa do zero. /delete apaga seu histórico e seus picos "
    "salvos. /privacy explica o que é guardado."
)


def privacy_message(settings: Settings) -> str:
    sessions = (
        f"Conversas sem atividade há mais de {settings.session_max_age_days} dias são apagadas."
        if settings.session_max_age_days > 0
        else "As conversas ficam guardadas até você limpá-las."
    )
    data = (
        f"Contadores de uso e cadastros inativos expiram depois de "
        f"{settings.data_retention_days} dias; contas bloqueadas ficam retidas para moderação."
        if settings.data_retention_days > 0
        else "Contadores de uso e cadastros ficam guardados para controle de abuso e custo."
    )
    return (
        "<b>Privacidade</b>\n\n"
        "O Surf Pal guarda no servidor seu id de usuário do Telegram, seus picos "
        "salvos e o histórico de conversa para conseguir te responder. As conversas "
        "são enviadas ao OpenRouter e ao provedor de modelo configurado para gerar as "
        "respostas. Os dados de previsão vêm do Open-Meteo e as buscas de lugares do "
        "OpenStreetMap/Nominatim.\n\n"
        f"{sessions} {data}\n\n"
        "/reset limpa a conversa atual; /delete apaga seu histórico e seus picos "
        "salvos. Os caches compartilhados de previsão e lugares não contêm histórico "
        "de conversa; as chaves de cache de busca de lugares usam hash. Backups do "
        "volume do servidor podem reter dados conforme a retenção de snapshots da "
        "hospedagem."
    )


ABOUT_MESSAGE = (
    "<b>Sobre</b>\n\n"
    "O Surf Pal usa o servidor MCP surf-pal. Dados de clima e mar por "
    "Open-Meteo (CC BY 4.0); dados de lugares © colaboradores do OpenStreetMap."
)

#: Telegram command-menu entries, in Brazilian Portuguese.
BOT_COMMANDS = (
    ("start", "O que este bot faz"),
    ("reset", "Começar a conversa do zero"),
    ("delete", "Apagar histórico e picos salvos"),
    ("privacy", "Quais dados são guardados"),
    ("about", "Fontes dos dados e atribuição"),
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
        await _reply(
            message, f"Este bot é privado. Seu id de usuário do Telegram é <code>{user.id}</code>."
        )
        return None

    record = await asyncio.to_thread(store.ensure_user, user.id)
    if record.blocked and not settings.is_admin(user.id):
        logger.warning("blocked user_id=%s", user.id)
        await _reply(message, "Este bot não está disponível para a sua conta.")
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
    """Best-effort typing indicator; never let it fail a turn."""
    with contextlib.suppress(asyncio.CancelledError):
        while True:
            try:
                await bot.send_chat_action(chat_id, ChatAction.TYPING)
            except TelegramBadRequest:
                pass
            except TelegramRetryAfter as exc:
                await asyncio.sleep(max(1, int(exc.retry_after)))
                continue
            except Exception as exc:
                logger.warning("typing indicator failed chat_id=%s: %s", chat_id, exc)
                return
            await asyncio.sleep(4)


async def _send_with_retry(call: Callable[[], Awaitable[Any]]) -> Any:
    """Wait out Telegram flood-control responses if they fit the send budget."""
    started = time.monotonic()
    for attempt in range(3):
        try:
            return await call()
        except TelegramRetryAfter as exc:
            if attempt == 2:
                raise
            delay = max(0, int(exc.retry_after))
            elapsed = time.monotonic() - started
            if elapsed + delay > TELEGRAM_RETRY_BUDGET_SECONDS:
                raise
            logger.warning("telegram flood control retry_after=%ss attempt=%d", delay, attempt + 1)
            if delay:
                await asyncio.sleep(delay)
    raise AssertionError("unreachable")


async def _persist_inbox(call: Callable[[], object]) -> object:
    """Retry transient SQLite lock errors; fail loudly if persistence still fails."""
    for attempt in range(8):
        try:
            return await asyncio.to_thread(call)
        except sqlite3.OperationalError as exc:
            message = str(exc).lower()
            if "locked" not in message and "busy" not in message:
                raise InboxPersistenceError(str(exc)) from exc
            if attempt == 7:
                raise InboxPersistenceError(str(exc)) from exc
            await asyncio.sleep(min(0.05 * (2**attempt), 0.25))
    raise AssertionError("unreachable")


async def _reply(message: Message, text: str, **kwargs: Any) -> Any:
    return await _send_with_retry(lambda: message.answer(text, **kwargs))


async def _send_answer(
    message: Message,
    answer: str,
    *,
    start_index: int = 0,
    progress: Callable[[int], Awaitable[None]] | None = None,
) -> None:
    """Send the answer as one or more messages, resuming after saved chunks."""
    chunks = chunk_markdown(answer) or ["Não tenho uma resposta para isso."]
    for index in range(max(0, start_index), len(chunks)):
        chunk = chunks[index]
        try:
            await _send_with_retry(lambda chunk=chunk: message.answer(to_telegram_html(chunk)))
        except TelegramBadRequest as exc:
            # Almost always markup the model invented; plain text beats dropping it.
            logger.warning("HTML send failed (%s), falling back to plain text", exc)
            await _send_with_retry(lambda chunk=chunk: message.answer(chunk, parse_mode=None))
        if progress is not None:
            await progress(index + 1)


def limit_message(decision: LimitDecision, settings: Settings) -> str:
    """Human reply for a rate/daily quota rejection."""
    if decision.reason == "daily":
        return "Você atingiu o limite de mensagens de hoje. Tenta de novo amanhã."
    if decision.reason == "global":
        return (
            "O Surf Pal atingiu o limite compartilhado de mensagens de hoje. Tenta de novo amanhã."
        )
    if decision.reason == "burst":
        seconds = max(1, decision.retry_after_seconds)
        unit = "segundo" if seconds == 1 else "segundos"
        return f"Opa, devagar aí — tenta de novo em {seconds} {unit}."
    return "Não consigo pegar essa mensagem agora — tenta de novo daqui a pouco."


def build_dispatcher(
    settings: Settings,
    runtime: AgentRuntime,
    store: UserStore,
    inbox: PendingInbox | None = None,
    reply_cache: ReplyCache | None = None,
) -> Dispatcher:
    dispatcher = Dispatcher()
    dispatcher.message.outer_middleware(PrivateChatMiddleware())
    router = Router(name="surf-pal")
    turn_locks: dict[int, asyncio.Lock] = {}
    turn_inflight: dict[int, int] = {}
    replies = reply_cache or ReplyCache()

    def turn_lock(user_id: int) -> asyncio.Lock:
        return turn_locks.setdefault(user_id, asyncio.Lock())

    @contextlib.asynccontextmanager
    async def turn_slot(user_id: int):
        inflight = turn_inflight.get(user_id, 0)
        if inflight >= settings.max_queued_per_user + 1:
            raise BusyError("user")
        turn_inflight[user_id] = inflight + 1
        lock = turn_lock(user_id)
        try:
            if lock.locked():
                if settings.queue_timeout_seconds <= 0:
                    raise BusyError("user")
                try:
                    await asyncio.wait_for(lock.acquire(), timeout=settings.queue_timeout_seconds)
                except TimeoutError:
                    raise BusyError("user") from None
            else:
                await lock.acquire()
            try:
                yield
            finally:
                lock.release()
        finally:
            remaining = turn_inflight.get(user_id, 1) - 1
            if remaining <= 0:
                turn_inflight.pop(user_id, None)
            else:
                turn_inflight[user_id] = remaining

    @router.message(CommandStart())
    async def start(message: Message) -> None:
        if await admit_user(message, settings, store) is None:
            return
        await _reply(message, WELCOME)

    @router.message(Command("help"))
    async def help_command(message: Message) -> None:
        if await admit_user(message, settings, store) is None:
            return
        await _reply(message, WELCOME)

    @router.message(Command("reset"))
    async def reset(message: Message) -> None:
        record = await admit_user(message, settings, store)
        if record is None:
            return
        chat_id = int(message.chat.id)
        message_id = int(message.message_id)
        logger.info("command=reset user_id=%s", record.user_id)
        async with turn_lock(record.user_id):
            try:
                already_reset = await _persist_inbox(
                    lambda: store.reset_already_completed(chat_id, message_id)
                )
                if not already_reset:
                    if await _persist_inbox(lambda: store.is_message_obsolete(chat_id, message_id)):
                        logger.info(
                            "ignoring obsolete reset user_id=%s message_id=%s",
                            record.user_id,
                            message_id,
                        )
                        return
                    intent = await _persist_inbox(
                        lambda: store.get_reset_intent(chat_id, message_id)
                    )
                    if intent is None:
                        token = uuid.uuid4().hex
                        retired = str(
                            settings.data_dir
                            / "reset-trash"
                            / str(record.user_id)
                            / f"session_tg-{token}"
                        )
                        await _persist_inbox(
                            lambda: store.save_reset_intent(chat_id, message_id, token, retired)
                        )
                        state = "prepared"
                    else:
                        token, retired, state = intent
                    if state == "aborted":
                        logger.info(
                            "reset intent %s aborted earlier; not clearing session",
                            message_id,
                        )
                        await _reply(message, "Não consegui limpar isso — tenta de novo?")
                        return
                    if state == "prepared":
                        try:
                            await asyncio.to_thread(
                                runtime.retire_session_generation,
                                record.user_id,
                                token,
                                Path(retired),
                            )
                        except Exception:
                            await _persist_inbox(
                                lambda: store.set_reset_intent_state(chat_id, message_id, "aborted")
                            )
                            raise
                        await _persist_inbox(
                            lambda: store.set_reset_intent_state(chat_id, message_id, "completed")
                        )
                    await _persist_inbox(lambda: store.record_reset_completed(chat_id, message_id))
            except InboxPersistenceError:
                raise
            except Exception:
                logger.exception("reset failed user_id=%s", record.user_id)
                await _reply(message, "Não consegui limpar isso — tenta de novo?")
                return
            await _reply(message, RESET_MESSAGE)

    @router.message(Command("delete"))
    async def delete(message: Message) -> None:
        user_id = private_sender_id(message)
        if user_id is None:
            return
        chat_id = int(message.chat.id)
        message_id = int(message.message_id)
        logger.info("command=delete user_id=%s", user_id)
        async with turn_lock(user_id):
            try:
                already_deleted = await asyncio.to_thread(
                    store.delete_already_completed, chat_id, message_id
                )
                if not already_deleted:
                    if await asyncio.to_thread(store.is_delete_superseded, chat_id, message_id):
                        logger.info(
                            "ignoring superseded delete user_id=%s message_id=%s",
                            user_id,
                            message_id,
                        )
                        return
                    replies.evict_before_message(user_id, message_id)
                    if inbox is not None:
                        await asyncio.to_thread(
                            inbox.delete_user_pending,
                            user_id,
                            before_message_id=message_id,
                        )
                    await asyncio.to_thread(
                        store.clear_reset_state,
                        chat_id,
                        before_message_id=message_id,
                    )
                    await asyncio.to_thread(store.mark_delete_cutoff, chat_id, message_id)
                    await runtime.delete_user_data(user_id)
                    await asyncio.to_thread(store.mark_deleted, user_id)
                    await asyncio.to_thread(store.record_delete_completed, chat_id, message_id)
            except InboxPersistenceError:
                raise
            except Exception:
                logger.exception("delete failed user_id=%s", user_id)
                await _reply(message, "Não consegui apagar esses dados — tenta de novo?")
                return
            await _reply(message, DELETE_MESSAGE)

    @router.message(Command("privacy"))
    async def privacy(message: Message) -> None:
        if private_sender_id(message) is None:
            return
        await _reply(message, privacy_message(settings))

    @router.message(Command("about"))
    async def about(message: Message) -> None:
        if await admit_user(message, settings, store) is None:
            return
        await _reply(message, ABOUT_MESSAGE)

    @router.message(Command("stats"))
    async def stats(message: Message) -> None:
        record = await admit_user(message, settings, store)
        if record is None:
            return
        if not settings.is_admin(record.user_id):
            await _reply(message, "Só para admins.")
            return
        values = await asyncio.to_thread(store.stats)
        await _reply(
            message,
            "<b>Estatísticas</b>\n"
            f"Usuários: {values['users_total']} no total, "
            f"{values['users_active_today']} ativos hoje, "
            f"{values['users_blocked']} bloqueados\n"
            f"Mensagens: {values['messages_today']} hoje / "
            f"limite {settings.global_daily_messages or '∞'}, "
            f"{values['messages_total']} no total\n"
            f"Tokens hoje: {values['input_tokens_today']} entrada / "
            f"{values['output_tokens_today']} saída",
        )

    async def set_blocked(message: Message, *, blocked: bool) -> None:
        record = await admit_user(message, settings, store)
        if record is None:
            return
        if not settings.is_admin(record.user_id):
            await _reply(message, "Só para admins.")
            return
        target = parse_user_id_arg(message.text)
        if target is None:
            await _reply(message, "Uso: /block &lt;telegram_user_id&gt;")
            return
        if blocked and (settings.is_admin(target) or target == record.user_id):
            await _reply(message, "Não dá para bloquear um admin.")
            return
        await asyncio.to_thread(store.set_blocked, target, blocked)
        logger.info(
            "command=%s admin_id=%s target_id=%s",
            "block" if blocked else "unblock",
            record.user_id,
            target,
        )
        action = "bloqueado" if blocked else "desbloqueado"
        await _reply(message, f"Usuário <code>{target}</code> foi {action}.")

    @router.message(Command("block"))
    async def block(message: Message) -> None:
        await set_blocked(message, blocked=True)

    @router.message(Command("unblock"))
    async def unblock(message: Message) -> None:
        await set_blocked(message, blocked=False)

    async def process_turn(
        record: UserRecord,
        message: Message,
        bot: Bot,
        update_id: int | None,
    ) -> None:
        chat_id = int(message.chat.id)
        message_id = int(message.message_id)
        if await asyncio.to_thread(store.has_prepared_reset, chat_id):
            raise DeliveryDeferred("reset pending")
        if await asyncio.to_thread(store.is_message_obsolete, chat_id, message_id):
            logger.info(
                "dropping obsolete message user_id=%s message_id=%s",
                record.user_id,
                message_id,
            )
            return

        saved_reply: str | None = None
        next_chunk = 0
        cached = replies.get(update_id) if update_id is not None else None
        if cached is not None:
            saved_reply, next_chunk = cached
        elif inbox is not None and update_id is not None:
            saved_reply, next_chunk = await _persist_inbox(lambda: inbox.delivery_state(update_id))
            if saved_reply is not None:
                replies.set(update_id, record.user_id, message_id, saved_reply, next_chunk)
        if saved_reply is not None and inbox is not None and update_id is not None:
            await _persist_inbox(lambda: inbox.save_reply(update_id, saved_reply))
            # Commit any progress recovered from in-process memory before resuming.
            await _persist_inbox(lambda: inbox.advance_delivery(update_id, next_chunk))

        text = message.text or ""

        async def prepare_turn() -> None:
            # Re-check block and charge quota atomically once a turn slot exists.
            if await asyncio.to_thread(store.is_message_obsolete, chat_id, message_id):
                raise TurnRejected("deleted")
            decision = await asyncio.to_thread(
                store.consume_message,
                record.user_id,
                daily_cap=settings.user_daily_messages,
                global_cap=settings.global_daily_messages,
                burst_capacity=settings.user_burst_messages,
                burst_window_seconds=settings.user_burst_window_seconds,
                allow_blocked=settings.is_admin(record.user_id),
                quota_key=f"{chat_id}:{message_id}",
            )
            if not decision.allowed:
                if decision.reason == "blocked":
                    raise TurnRejected("blocked")
                raise QuotaExceeded(decision)

        if saved_reply is not None:
            logger.info(
                "resuming delivery user_id=%s update_id=%s chunk=%d",
                record.user_id,
                update_id,
                next_chunk,
            )
            answer = saved_reply
        else:
            logger.info("message user_id=%s chars=%d", record.user_id, len(text))
            typing = asyncio.create_task(_keep_typing(bot, message.chat.id))
            try:
                answer = await runtime.answer(record.user_id, text, prepare=prepare_turn)
            except QuotaExceeded as exc:
                logger.info(
                    "quota_rejected user_id=%s reason=%s retry_after=%s",
                    record.user_id,
                    exc.decision.reason,
                    exc.decision.retry_after_seconds,
                )
                answer = limit_message(exc.decision, settings)
            except TurnRejected as exc:
                logger.info("turn rejected user_id=%s reason=%s", record.user_id, exc.reason)
                if exc.reason == "deleted":
                    return
                if exc.reason == "blocked":
                    answer = "Este bot não está disponível para a sua conta."
                else:
                    answer = "Não consegui começar a responder agora — tenta de novo daqui a pouco."
            except BusyError as exc:
                logger.info("agent busy user_id=%s reason=%s", record.user_id, exc.reason)
                if exc.reason == "user":
                    answer = (
                        "Ainda tô terminando sua pergunta anterior — me dá um instante "
                        "e tenta de novo."
                    )
                else:
                    answer = "A fila tá cheia agora — tenta de novo em um minuto."
            except TimeoutError:
                logger.warning("agent timed out user_id=%s", record.user_id)
                answer = (
                    "Essa resposta demorou demais e expirou. Tenta de novo, ou faz uma "
                    "pergunta mais específica."
                )
            except Exception:
                logger.exception("agent failed user_id=%s", record.user_id)
                answer = "Algo deu errado do meu lado. Tenta de novo em um instante."
            finally:
                typing.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await typing

            if not answer:
                answer = "Não consegui montar uma resposta com isso. Tenta reformular?"
            if update_id is not None:
                replies.set(update_id, record.user_id, message_id, answer, 0)
            if inbox is not None and update_id is not None:
                await _persist_inbox(lambda: inbox.save_reply(update_id, answer))
                next_chunk = 0

        async def mark_chunk_sent(index: int) -> None:
            if update_id is not None:
                replies.set(update_id, record.user_id, message_id, answer, index)
            if inbox is not None and update_id is not None:
                await _persist_inbox(lambda: inbox.advance_delivery(update_id, index))

        await _send_answer(
            message,
            answer,
            start_index=next_chunk,
            progress=mark_chunk_sent,
        )
        if update_id is not None:
            replies.pop(update_id)

    @router.message(F.text)
    async def on_text(message: Message, bot: Bot, update_id: int | None = None) -> None:
        record = await admit_user(message, settings, store)
        if record is None:
            return
        text = message.text or ""
        if settings.max_input_chars and len(text) > settings.max_input_chars:
            await _reply(
                message,
                "Essa mensagem ficou um pouco longa — deixa com até "
                f"{settings.max_input_chars} caracteres.",
            )
            return
        has_saved_reply = False
        if update_id is not None:
            if replies.get(update_id) is not None:
                has_saved_reply = True
            elif inbox is not None:
                persisted_reply, _ = await _persist_inbox(lambda: inbox.delivery_state(update_id))
                has_saved_reply = persisted_reply is not None
        try:
            async with turn_slot(record.user_id):
                await process_turn(record, message, bot, update_id)
        except BusyError as exc:
            if has_saved_reply:
                logger.info(
                    "deferring saved reply delivery user_id=%s update_id=%s",
                    record.user_id,
                    update_id,
                )
                raise DeliveryDeferred("user busy") from None
            logger.info("agent busy user_id=%s reason=%s", record.user_id, exc.reason)
            if exc.reason == "user":
                answer = (
                    "Ainda tô terminando sua pergunta anterior — me dá um instante e tenta de novo."
                )
            else:
                answer = "A fila tá cheia agora — tenta de novo em um minuto."
            await _send_answer(message, answer)

    @router.message()
    async def on_other(message: Message) -> None:
        logger.info("unhandled update chat_id=%s type=%s", message.chat.id, message.content_type)
        if await admit_user(message, settings, store) is None:
            return
        await _reply(message, "Me manda uma pergunta em texto sobre um pico de surf.")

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


MAINTENANCE_INTERVAL_SECONDS = 12 * 3600


async def _reconcile_prepared_resets(store: UserStore, inbox: PendingInbox) -> None:
    rows = await asyncio.to_thread(inbox.pending)
    pairs = {
        (row.user_id, row.message_id)
        for row in rows
        if row.user_id is not None and row.message_id is not None
    }
    orphans = await asyncio.to_thread(store.reconcile_prepared_resets, pairs)
    if orphans:
        logger.warning("aborted orphaned prepared reset intents: %s", orphans)


async def _maintenance_loop(
    settings: Settings,
    runtime: AgentRuntime,
    store: UserStore,
    inbox: PendingInbox,
) -> None:
    """Prune idle sessions/data while a busy machine stays warm."""
    while True:
        await asyncio.sleep(MAINTENANCE_INTERVAL_SECONDS)
        try:
            removed = await runtime.prune_sessions()
            if removed:
                logger.info("periodic session prune removed=%d", len(removed))
        except Exception:
            logger.exception("periodic session pruning failed")
        try:
            pruned = await asyncio.to_thread(store.prune_data, settings.data_retention_days)
            if pruned["usage_rows"] or pruned["users"]:
                logger.info(
                    "periodic data prune usage_rows=%d users=%d",
                    pruned["usage_rows"],
                    pruned["users"],
                )
        except Exception:
            logger.exception("periodic data pruning failed")
        try:
            pruned_inbox = await asyncio.to_thread(inbox.prune_old, settings.inbox_retention_hours)
            if pruned_inbox["pending"] or pruned_inbox["completed"]:
                logger.info(
                    "periodic inbox prune pending=%d completed=%d",
                    pruned_inbox["pending"],
                    pruned_inbox["completed"],
                )
        except Exception:
            logger.exception("periodic inbox pruning failed")
        try:
            await _reconcile_prepared_resets(store, inbox)
        except Exception:
            logger.exception("prepared reset reconciliation failed")


async def run(settings: Settings) -> None:
    started = time.monotonic()

    def boot_complete() -> None:
        faulthandler.cancel_dump_traceback_later()
        logger.info("boot complete in %.1fs", time.monotonic() - started)

    # Open access is safe here only because AgentRuntime.start() verifies that
    # the installed surf-pal supports profile-scoped storage before serving.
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
    inbox = PendingInbox(settings.db_path)
    await asyncio.to_thread(inbox.prune_old, settings.inbox_retention_hours)
    await _reconcile_prepared_resets(store, inbox)
    pruned = await asyncio.to_thread(store.prune_data, settings.data_retention_days)
    if pruned["usage_rows"] or pruned["users"]:
        logger.info(
            "pruned expired data usage_rows=%d users=%d",
            pruned["usage_rows"],
            pruned["users"],
        )
    runtime = AgentRuntime(settings, user_store=store)
    await asyncio.to_thread(runtime.start)
    maintenance = asyncio.create_task(_maintenance_loop(settings, runtime, store, inbox))
    logger.info("agent runtime ready")

    bot = Bot(
        settings.telegram_bot_token.get_secret_value(),
        default=DefaultBotProperties(
            parse_mode=ParseMode.HTML,
            link_preview_is_disabled=True,
        ),
    )
    reply_cache = ReplyCache()
    dispatcher = build_dispatcher(
        settings,
        runtime,
        store,
        inbox=inbox,
        reply_cache=reply_cache,
    )

    async def register_commands() -> None:
        await asyncio.wait_for(
            bot.set_my_commands(
                [
                    BotCommand(command=name, description=description)
                    for name, description in BOT_COMMANDS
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
                max_pending_updates=settings.max_pending_updates,
                max_delivery_attempts=settings.max_update_delivery_attempts,
                inbox=inbox,
                reply_cache=reply_cache,
                on_listening=register_commands,
                on_ready=boot_complete,
            )
    finally:
        maintenance.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await maintenance
        await bot.session.close()
        await asyncio.to_thread(runtime.stop)


def setup_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    logging.getLogger("aiogram.event").setLevel(logging.WARNING)
