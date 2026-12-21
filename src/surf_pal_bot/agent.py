"""The surf-pal agent: Strands + the shipped skill + the MCP server over stdio."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import shutil
import sys
import threading
from pathlib import Path

from mcp import StdioServerParameters, stdio_client
from strands import Agent, AgentSkills
from strands.agent.conversation_manager import SlidingWindowConversationManager
from strands.models.openai import OpenAIModel
from strands.session import FileSessionManager
from strands.tools.mcp import MCPClient

from .config import Settings
from .prompt import load_system_prompt
from .retention import prune_sessions
from .skill import build_reference_tool
from .users import UserStore

logger = logging.getLogger(__name__)


class BusyError(RuntimeError):
    """The bot is at its concurrency/queue limit for this request."""

    def __init__(self, reason: str = "queue") -> None:
        super().__init__(reason)
        self.reason = reason


def resolve_mcp_command(settings: Settings) -> tuple[str, list[str]]:
    """Find the surf-pal binary, preferring the one in this venv."""
    if settings.surf_pal_mcp_command:
        return settings.surf_pal_mcp_command, []
    local = Path(sys.executable).with_name("surf-pal")
    if local.is_file():
        return str(local), []
    return "uvx", ["surf-pal"]


class AgentRuntime:
    """Owns the long-lived MCP connection and builds a short-lived agent per message.

    One MCP subprocess for the whole process lifetime: a stdio server is a
    conversation, not a per-message command. Conversation history is restored from
    disk by the session manager, so a fresh `Agent` per message is cheap and keeps
    no stale tool state between Telegram users.
    """

    def __init__(self, settings: Settings, user_store: UserStore | None = None) -> None:
        self.settings = settings
        self._user_store = user_store
        self._client: MCPClient | None = None
        self._tools: list = []
        self._system_prompt = load_system_prompt(settings.prompt_file)
        self._model = OpenAIModel(
            client_args={
                "api_key": settings.openrouter_api_key.get_secret_value(),
                "base_url": settings.openrouter_base_url,
                "default_headers": {
                    # OpenRouter uses these for attribution only; harmless to set.
                    "HTTP-Referer": "https://github.com/matheusgalvao1/surf-pal",
                    "X-Title": "Surf Pal Telegram",
                },
            },
            model_id=settings.model_id,
            params={
                "temperature": settings.model_temperature,
                "max_tokens": settings.model_max_tokens,
            },
            context_window_limit=settings.model_context_window,
        )
        self._reference_tool = build_reference_tool(settings.skills_dir)
        self._locks: dict[int, asyncio.Lock] = {}
        self._inflight_users: dict[int, int] = {}
        self._queued = 0
        self._semaphore = asyncio.Semaphore(settings.max_concurrent_turns)

    # -- lifecycle -----------------------------------------------------

    def start(self) -> None:
        """Spawn the MCP server and cache its tools. Blocking; call in a thread."""
        self.settings.snapshot_dir.mkdir(parents=True, exist_ok=True)
        self.settings.data_dir.mkdir(parents=True, exist_ok=True)
        # Strands warns on every session lookup if this directory is group-readable,
        # and a Fly volume arrives with the wrong mode.
        self.settings.sessions_dir.mkdir(parents=True, exist_ok=True)
        if os.name == "posix":
            os.chmod(self.settings.sessions_dir, 0o700)
        if not self.settings.spots_file.exists():
            self.settings.spots_file.write_text('{"spots": {}}\n', encoding="utf-8")
        prune_sessions(self.settings.sessions_dir, self.settings.session_max_age_days)

        command, args = resolve_mcp_command(self.settings)
        logger.info(
            "starting MCP server command=%s args=%s model=%s",
            command,
            args,
            self.settings.model_id,
        )
        params = StdioServerParameters(
            command=command,
            args=args,
            env={**os.environ, **self.settings.mcp_env()},
        )
        client = MCPClient(lambda: stdio_client(params), startup_timeout=60, auto_reconnect=True)
        client.start()
        self._client = client
        self._tools = list(client.list_tools_sync())
        logger.info("MCP tools ready: %d", len(self._tools))

    def stop(self) -> None:
        if self._client is not None:
            self._client.stop(None, None, None)
            self._client = None

    def __enter__(self) -> AgentRuntime:
        self.start()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.stop()

    # -- agent ---------------------------------------------------------

    def build_agent(self, user_id: int) -> Agent:
        return Agent(
            model=self._model,
            tools=[*self._tools, self._reference_tool],
            system_prompt=self._system_prompt,
            plugins=[AgentSkills(skills=str(self.settings.skills_dir.resolve()))],
            session_manager=FileSessionManager(
                session_id=f"tg-{user_id}",
                storage_dir=str(self.settings.sessions_dir.resolve()),
            ),
            conversation_manager=SlidingWindowConversationManager(
                window_size=self.settings.context_window_messages,
                should_truncate_results=True,
            ),
            # No console printer: the default handler writes tool calls to stdout.
            callback_handler=None,
        )

    # -- public API ----------------------------------------------------

    async def _acquire_global(self) -> None:
        """Take one global turn slot, or wait in the bounded queue."""
        if self._semaphore.locked():
            if self._queued >= self.settings.max_queued_turns:
                raise BusyError("queue")
            self._queued += 1
            try:
                try:
                    await asyncio.wait_for(
                        self._semaphore.acquire(),
                        timeout=self.settings.queue_timeout_seconds,
                    )
                except TimeoutError:
                    raise BusyError("queue") from None
            finally:
                self._queued -= 1
        else:
            await self._semaphore.acquire()

    async def _record_usage(self, user_id: int, result: object) -> None:
        if self._user_store is None:
            return
        metrics = getattr(result, "metrics", None)
        usage = getattr(metrics, "accumulated_usage", None) or {}
        tool_metrics = getattr(metrics, "tool_metrics", None) or {}
        try:
            await asyncio.to_thread(
                self._user_store.record_usage,
                user_id,
                input_tokens=int(usage.get("inputTokens", 0) or 0),
                output_tokens=int(usage.get("outputTokens", 0) or 0),
                tool_calls=len(tool_metrics),
            )
        except Exception:
            logger.exception("usage accounting failed user_id=%s", user_id)

    async def answer(self, user_id: int, text: str) -> str:
        lock = self._locks.setdefault(user_id, asyncio.Lock())
        inflight = self._inflight_users.get(user_id, 0)
        if inflight >= self.settings.max_queued_per_user + 1:
            raise BusyError("user")
        self._inflight_users[user_id] = inflight + 1
        try:
            try:
                await asyncio.wait_for(
                    lock.acquire(),
                    timeout=self.settings.queue_timeout_seconds,
                )
            except TimeoutError:
                raise BusyError("user") from None
            try:
                await self._acquire_global()
                try:
                    return await self._run_turn(user_id, text)
                finally:
                    self._semaphore.release()
            finally:
                lock.release()
        finally:
            remaining = self._inflight_users.get(user_id, 1) - 1
            if remaining <= 0:
                self._inflight_users.pop(user_id, None)
            else:
                self._inflight_users[user_id] = remaining

    async def _run_turn(self, user_id: int, text: str) -> str:
        agent = self.build_agent(user_id)
        cancel = threading.Event()
        task = asyncio.create_task(
            agent.invoke_async(
                text,
                cancel_signal=cancel,
                limits={
                    "turns": self.settings.max_agent_turns,
                    "output_tokens": self.settings.max_output_tokens,
                },
            )
        )
        done, _ = await asyncio.wait({task}, timeout=self.settings.request_timeout_seconds)
        if task in done:
            result = task.result()
            await self._record_usage(user_id, result)
            return str(result).strip()

        # Ask the run to stop where it is, rather than yanking the coroutine:
        # Strands executes model and tool calls in threads.
        cancel.set()
        done, _ = await asyncio.wait({task}, timeout=5)
        if task not in done:
            task.cancel()
            with contextlib.suppress(BaseException):
                await task
        raise TimeoutError(f"no answer within {self.settings.request_timeout_seconds}s")

    @staticmethod
    def _remove_path(path: Path) -> None:
        """Remove a file/directory, raising on real failures."""
        if path.is_symlink() or path.is_file():
            path.unlink(missing_ok=True)
        elif path.exists():
            shutil.rmtree(path)

    def _clear_session(self, user_id: int) -> None:
        session_dir = self.settings.sessions_dir / f"session_tg-{int(user_id)}"
        self._remove_path(session_dir)

    def _clear_user_data(self, user_id: int) -> None:
        uid = int(user_id)
        self._clear_session(uid)
        profile_dir = self.settings.profiles_dir / str(uid)
        self._remove_path(profile_dir)
        authorized = self.settings.admins | self.settings.allowlist
        if authorized == {uid}:
            # Standalone single-owner artifact still stores spots in the legacy file.
            self._remove_path(self.settings.spots_file)

    def reset(self, user_id: int) -> None:
        """Synchronous compatibility wrapper for clearing one conversation."""
        self._clear_session(user_id)

    async def reset_user(self, user_id: int) -> None:
        """Forget one user's conversation, serialized against an active turn.

        The per-user lock is kept afterward: siblings waiting on it must not
        observe a new lock object while an old turn still holds the first one.
        """
        lock = self._locks.setdefault(user_id, asyncio.Lock())
        async with lock:
            await asyncio.to_thread(self._clear_session, user_id)

    async def delete_user_data(self, user_id: int) -> None:
        """Delete conversation and spot profile, serialized against active turns."""
        lock = self._locks.setdefault(user_id, asyncio.Lock())
        async with lock:
            await asyncio.to_thread(self._clear_user_data, user_id)
