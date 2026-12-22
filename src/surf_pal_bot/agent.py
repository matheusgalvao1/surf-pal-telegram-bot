"""The surf-pal agent: Strands + the shipped skill + the MCP server over stdio."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import shutil
import sys
import tempfile
import threading
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from mcp import StdioServerParameters, stdio_client
from strands import Agent, AgentSkills
from strands.agent.conversation_manager import SlidingWindowConversationManager
from strands.models.openai import OpenAIModel
from strands.session import FileSessionManager
from strands.tools.mcp import MCPClient
from surf_pal.timeutil import timezone_for_coords

from .config import Settings
from .prompt import current_time_context, load_system_prompt
from .retention import prune_sessions
from .scoped_tools import PROFILE_ARGUMENT, ProfileScopedTool
from .skill import build_reference_tool
from .users import LimitDecision, UserStore

logger = logging.getLogger(__name__)


class BusyError(RuntimeError):
    """The bot is at its concurrency/queue limit for this request."""

    def __init__(self, reason: str = "queue") -> None:
        super().__init__(reason)
        self.reason = reason


class TurnRejected(RuntimeError):
    """A pre-turn check (block/quota) rejected a turn that had a slot."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class QuotaExceeded(TurnRejected):
    def __init__(self, decision: LimitDecision) -> None:
        super().__init__("quota")
        self.decision = decision


def resolve_mcp_command(settings: Settings) -> tuple[str, list[str]]:
    """Find the surf-pal binary, preferring the one in this venv."""
    if settings.surf_pal_mcp_command:
        return settings.surf_pal_mcp_command, []
    local = Path(sys.executable).with_name("surf-pal")
    if local.is_file():
        return str(local), []
    return "uvx", ["surf-pal"]


LEGACY_MIGRATION_MARKER = ".legacy-spots-migrated"


def _atomic_text_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=".tmp-", suffix=".json")
    tmp = Path(temporary)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _read_spots_document(
    path: Path,
) -> tuple[str, dict[str, Any], dict[str, dict[str, Any]]] | None:
    """Read a surf-pal spots JSON document and its entries mapping."""
    try:
        raw = path.read_text(encoding="utf-8")
        document = json.loads(raw)
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return None
    if not isinstance(document, dict):
        return None
    if "spots" in document:
        raw_entries = document.get("spots")
        if not isinstance(raw_entries, dict):
            return None
        entries = raw_entries
    else:
        entries = {key: value for key, value in document.items() if isinstance(value, dict)}
    if not all(isinstance(key, str) and isinstance(value, dict) for key, value in entries.items()):
        return None
    return raw, document, entries


def _load_with_surf_pal(path: Path) -> dict[str, Any] | None:
    """Validate a spots document with the real surf-pal loader."""
    try:
        from surf_pal.config import load_spots

        return load_spots(path)
    except Exception:
        return None


def _loader_tokens(loaded: dict[str, Any]) -> dict[str, Any]:
    """The real loader's exact key/alias token mapping (never stripped/names)."""
    return {str(token).lower(): spot for token, spot in loaded.items()}


def _display_name_conflicts(
    documents: list[tuple[dict[str, dict[str, Any]], dict[str, Any]]],
) -> list[str]:
    """Reject names/keys/aliases that resolve ambiguously across documents."""
    seen: dict[str, Any] = {}
    conflicts: set[str] = set()
    for entries, loaded in documents:
        for key, raw in entries.items():
            spot = loaded.get(key.lower())
            if spot is None:
                continue
            tokens: set[str] = {key.lower(), key.strip().lower()}
            name = str(raw.get("name") or key)
            tokens.add(name.lower())
            tokens.add(name.strip().lower())
            aliases = raw.get("aliases") or []
            if isinstance(aliases, str):
                aliases = [aliases]
            if isinstance(aliases, list):
                for alias in aliases:
                    alias_text = str(alias)
                    tokens.add(alias_text.lower())
                    tokens.add(alias_text.strip().lower())
            tokens.discard("")
            for token in tokens:
                existing = seen.get(token)
                if existing is not None and existing != spot:
                    conflicts.add(token)
                seen[token] = spot
    return sorted(conflicts)


def _write_validated_spots(
    target: Path,
    raw: str,
    expected_tokens: dict[str, Any],
    expected_entries: dict[str, dict[str, Any]],
) -> bool:
    """Atomically install a spots document only after surf-pal accepts it."""
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=target.parent, prefix=".migrate-", suffix=".json")
    tmp = Path(temporary)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        loaded = _load_with_surf_pal(tmp)
        if loaded is None:
            logger.error("candidate spots document was rejected by the surf-pal loader")
            return False
        tokens = _loader_tokens(loaded)
        for token, expected in expected_tokens.items():
            if tokens.get(token) != expected:
                logger.error(
                    "candidate spots document does not resolve %r as expected",
                    token,
                )
                return False
        candidate_doc = _read_spots_document(tmp)
        if candidate_doc is None:
            logger.error("candidate spots document could not be parsed back")
            return False
        candidate_entries = candidate_doc[2]
        for key, expected in expected_entries.items():
            if candidate_entries.get(key) != expected:
                logger.error("candidate spots document lost entry %r", key)
                return False
        os.replace(tmp, target)
        return True
    except OSError:
        logger.exception("could not install validated spots document %s", target)
        return False
    finally:
        tmp.unlink(missing_ok=True)


def migrate_legacy_spots(settings: Settings) -> bool:
    """Atomically merge the legacy global spots file into one explicit owner.

    The owner must be configured as TELEGRAM_LEGACY_SPOTS_OWNER_ID; admins are
    never guessed. Existing profile spots are merged with normalized key/name/
    alias conflict checks and validated with the real surf-pal loader before the
    source is retired. A durable marker prevents deleted profiles from being
    resurrected on a later cold start.
    """
    legacy = settings.spots_file
    retired = legacy.with_name(legacy.name + ".migrated")
    marker = settings.profiles_dir / LEGACY_MIGRATION_MARKER
    if marker.exists():
        for leftover in (legacy, retired):
            if leftover.exists() or leftover.is_symlink():
                try:
                    leftover.unlink()
                except OSError:
                    logger.exception("could not finish retiring legacy spots %s", leftover)
        return False
    if not legacy.is_file():
        return False
    owner_id = settings.telegram_legacy_spots_owner_id
    if owner_id is None or owner_id <= 0:
        logger.warning(
            "legacy spots file %s exists but TELEGRAM_LEGACY_SPOTS_OWNER_ID is not "
            "configured; not migrating",
            legacy,
        )
        return False
    legacy_doc = _read_spots_document(legacy)
    legacy_loaded = _load_with_surf_pal(legacy) if legacy_doc is not None else None
    if legacy_doc is None or legacy_loaded is None:
        logger.error("legacy spots file %s is not a valid spots document; not migrating", legacy)
        return False
    legacy_raw, legacy_json, legacy_entries = legacy_doc
    legacy_tokens = _loader_tokens(legacy_loaded)
    target = settings.profiles_dir / str(owner_id) / "spots.json"

    expected_tokens = dict(legacy_tokens)
    expected_entries = dict(legacy_entries)
    if target.exists():
        target_doc = _read_spots_document(target)
        if target_doc is None:
            # Corrupt/partial JSON: replace with the validated legacy document.
            if not _write_validated_spots(target, legacy_raw, expected_tokens, expected_entries):
                return False
        else:
            target_loaded = _load_with_surf_pal(target)
            if target_loaded is None:
                logger.error(
                    "profile spots file %s is not valid for surf-pal; keeping legacy source",
                    target,
                )
                return False
            target_raw, target_json, target_entries = target_doc
            target_tokens = _loader_tokens(target_loaded)
            conflicts = {
                token
                for token in set(legacy_tokens) & set(target_tokens)
                if legacy_tokens[token] != target_tokens[token]
            }
            conflicts.update(
                key
                for key in set(legacy_entries) & set(target_entries)
                if legacy_entries[key] != target_entries[key]
            )
            if conflicts:
                logger.error(
                    "legacy spots migration stopped: conflicting keys/aliases %s exist "
                    "in profile user_id=%s or legacy source; resolve manually",
                    ", ".join(sorted(conflicts)),
                    owner_id,
                )
                return False
            name_conflicts = _display_name_conflicts(
                [(target_entries, target_loaded), (legacy_entries, legacy_loaded)]
            )
            if name_conflicts:
                logger.error(
                    "legacy spots migration stopped: ambiguous display names %s; resolve manually",
                    ", ".join(name_conflicts),
                )
                return False
            expected_tokens = {**target_tokens, **legacy_tokens}
            expected_entries = {**target_entries, **legacy_entries}
            merged_entries = {**target_entries, **legacy_entries}
            merged = dict(target_json)
            merged["spots"] = merged_entries
            default = target_json.get("default")
            if not isinstance(default, str) or not default.strip():
                legacy_default = legacy_json.get("default")
                if isinstance(legacy_default, str) and legacy_default.strip():
                    merged["default"] = legacy_default
            merged_raw = json.dumps(merged, indent=2, ensure_ascii=False) + "\n"
            if (
                merged_entries != target_entries or merged_raw != target_raw
            ) and not _write_validated_spots(target, merged_raw, expected_tokens, expected_entries):
                return False
    else:
        name_conflicts = _display_name_conflicts([(legacy_entries, legacy_loaded)])
        if name_conflicts:
            logger.error(
                "legacy spots migration stopped: ambiguous display names %s",
                ", ".join(name_conflicts),
            )
            return False
        if not _write_validated_spots(target, legacy_raw, expected_tokens, expected_entries):
            return False

    verified_loaded = _load_with_surf_pal(target)
    verified_doc = _read_spots_document(target)
    if verified_loaded is None or verified_doc is None:
        logger.error("installed profile spots file %s is unreadable; keeping source", target)
        return False
    verified_tokens = _loader_tokens(verified_loaded)
    missing = sorted(
        token for token, spot in expected_tokens.items() if verified_tokens.get(token) != spot
    )
    verified_entries = verified_doc[2]
    missing.extend(
        key for key, value in expected_entries.items() if verified_entries.get(key) != value
    )
    if missing:
        logger.error(
            "legacy spots migration verification failed for %s; keeping source",
            ", ".join(sorted(set(missing))),
        )
        return False

    try:
        marker_payload = json.dumps(
            {
                "owner_id": owner_id,
                "source": str(legacy),
                "migrated_at": datetime.now(UTC).isoformat(),
            }
        )
        _atomic_text_write(marker, marker_payload)
        legacy.unlink(missing_ok=True)
        if retired.exists() or retired.is_symlink():
            retired.unlink()
    except OSError:
        logger.exception("could not retire legacy spots after migration")
        return False
    logger.info("migrated legacy spots file to profile user_id=%s", owner_id)
    return True


def _profile_capable_tools(tools: list[Any]) -> None:
    """Fail closed unless every MCP tool advertises the profile_id argument."""
    missing = []
    for tool in tools:
        spec = getattr(tool, "tool_spec", {}) or {}
        schema = spec.get("inputSchema") if isinstance(spec, dict) else None
        json_schema = schema.get("json") if isinstance(schema, dict) else None
        properties = json_schema.get("properties") if isinstance(json_schema, dict) else None
        if not isinstance(properties, dict) or PROFILE_ARGUMENT not in properties:
            missing.append(getattr(tool, "tool_name", "?"))
    if missing:
        raise RuntimeError(
            "Installed surf-pal MCP tools do not support profile_id "
            f"({', '.join(sorted(missing))}); upgrade to surf-pal>=0.3.0. "
            "Refusing to start with shared spot storage."
        )


def _smoke_check_profile_storage(client: MCPClient, settings: Settings) -> None:
    """Confirm list_spots resolves the injected id to a scoped profile file."""
    smoke_id = "0"
    result = client.call_tool_sync(
        tool_use_id="startup-profile-check",
        name="list_spots",
        arguments={PROFILE_ARGUMENT: smoke_id},
    )
    if getattr(result, "isError", False):
        raise RuntimeError("surf-pal list_spots profile smoke check failed")
    content = result.get("content", []) if isinstance(result, dict) else []
    text = "".join(
        block.get("text", "")
        for block in content
        if isinstance(block, dict) and isinstance(block.get("text"), str)
    )
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise RuntimeError("surf-pal list_spots returned an unreadable smoke result") from exc
    expected = settings.profiles_dir / smoke_id / "spots.json"
    file_path = payload.get("file") if isinstance(payload, dict) else None
    try:
        actual = Path(str(file_path)).resolve()
    except (OSError, ValueError):
        actual = None
    if actual != expected.resolve():
        raise RuntimeError(
            "surf-pal ignored profile_id during startup smoke check "
            f"(expected {expected}, got {file_path}); refusing to start."
        )


def default_spot_timezone(settings: Settings, user_id: int) -> str | None:
    """Resolve the IANA timezone of this user's default saved spot, if any."""
    path = settings.profiles_dir / str(int(user_id)) / "spots.json"
    if not path.is_file():
        return None
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return None
    if not isinstance(document, dict):
        return None
    entries = document.get("spots")
    if not isinstance(entries, dict):
        entries = {key: value for key, value in document.items() if isinstance(value, dict)}
    if not entries:
        return None
    by_key = {str(key).strip().lower(): value for key, value in entries.items()}
    default = document.get("default")
    key = str(default).strip().lower() if isinstance(default, str) else ""
    if key not in by_key:
        if len(by_key) != 1:
            return None
        key = next(iter(by_key))
    spot = by_key.get(key)
    if not isinstance(spot, dict):
        return None
    try:
        lat = float(spot["lat"])
        lng = float(spot["lng"])
    except (KeyError, TypeError, ValueError):
        return None
    timezone = timezone_for_coords(lat, lng)
    return timezone.key if timezone is not None else None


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

    def reconcile_reset_trash(self) -> None:
        """Remove detached conversation generations left by interrupted resets."""
        trash_root = self.settings.data_dir / "reset-trash"
        if not trash_root.is_dir():
            return
        for entry in list(trash_root.iterdir()):
            try:
                self._remove_path(entry)
            except OSError:
                logger.exception("could not remove orphaned reset trash %s", entry)

    def start(self) -> None:
        """Spawn the MCP server and cache its tools. Blocking; call in a thread."""
        self.settings.snapshot_dir.mkdir(parents=True, exist_ok=True)
        self.settings.data_dir.mkdir(parents=True, exist_ok=True)
        # Strands warns on every session lookup if this directory is group-readable,
        # and a Fly volume arrives with the wrong mode.
        self.settings.sessions_dir.mkdir(parents=True, exist_ok=True)
        if os.name == "posix":
            os.chmod(self.settings.sessions_dir, 0o700)
        self.settings.profiles_dir.mkdir(parents=True, exist_ok=True)
        if os.name == "posix":
            os.chmod(self.settings.profiles_dir, 0o700)
        prune_sessions(self.settings.sessions_dir, self.settings.session_max_age_days)
        self.reconcile_reset_trash()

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
        try:
            tools = list(client.list_tools_sync())
            _profile_capable_tools(tools)
            _smoke_check_profile_storage(client, self.settings)
        except Exception:
            client.stop(None, None, None)
            raise
        self._client = client
        self._tools = tools
        logger.info("MCP tools ready: %d (profile storage verified)", len(self._tools))
        # Only touch legacy live data after the scoped MCP stack is verified, so
        # a failed startup/rollback never loses the old spots file.
        migrate_legacy_spots(self.settings)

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
        scoped_tools = [ProfileScopedTool(tool, user_id) for tool in self._tools]
        user_timezone = (
            default_spot_timezone(self.settings, user_id) or self.settings.surf_pal_timezone
        )
        return Agent(
            model=self._model,
            tools=[*scoped_tools, self._reference_tool],
            system_prompt=(f"{self._system_prompt}\n\n{current_time_context(user_timezone)}"),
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
            if self.settings.queue_timeout_seconds <= 0:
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

    @staticmethod
    def _usage_from_metrics(metrics: object) -> tuple[int, int, int]:
        usage = getattr(metrics, "accumulated_usage", None) or {}
        tool_metrics = getattr(metrics, "tool_metrics", None) or {}
        tool_calls = sum(
            int(getattr(entry, "call_count", 0) or 0)
            for entry in (tool_metrics.values() if isinstance(tool_metrics, dict) else [])
        )
        return (
            int(usage.get("inputTokens", 0) or 0),
            int(usage.get("outputTokens", 0) or 0),
            tool_calls,
        )

    async def _record_metrics(self, user_id: int, metrics: object) -> None:
        if self._user_store is None:
            return
        input_tokens, output_tokens, tool_calls = self._usage_from_metrics(metrics)
        if input_tokens == 0 and output_tokens == 0 and tool_calls == 0:
            return
        try:
            await asyncio.to_thread(
                self._user_store.record_usage,
                user_id,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                tool_calls=tool_calls,
            )
        except Exception:
            logger.exception("usage accounting failed user_id=%s", user_id)

    async def _record_usage(self, user_id: int, result: object) -> None:
        await self._record_metrics(user_id, getattr(result, "metrics", None))

    async def answer(
        self,
        user_id: int,
        text: str,
        *,
        prepare: Callable[[], Awaitable[None]] | None = None,
    ) -> str:
        lock = self._locks.setdefault(user_id, asyncio.Lock())
        inflight = self._inflight_users.get(user_id, 0)
        if inflight >= self.settings.max_queued_per_user + 1:
            raise BusyError("user")
        self._inflight_users[user_id] = inflight + 1
        try:
            if lock.locked():
                if self.settings.queue_timeout_seconds <= 0:
                    raise BusyError("user")
                try:
                    await asyncio.wait_for(
                        lock.acquire(),
                        timeout=self.settings.queue_timeout_seconds,
                    )
                except TimeoutError:
                    raise BusyError("user") from None
            else:
                await lock.acquire()
            try:
                await self._acquire_global()
                try:
                    if prepare is not None:
                        await prepare()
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
        recorded = False
        try:
            done, _ = await asyncio.wait({task}, timeout=self.settings.request_timeout_seconds)
            if task in done:
                result = task.result()
                # Mark recorded before awaiting: cancelling the await does not
                # stop the SQLite worker thread, and finally must not write twice.
                recorded = True
                await self._record_usage(user_id, result)
                return str(result).strip()

            # Ask the run to stop where it is, rather than yanking the coroutine:
            # Strands executes model and tool calls in threads.
            cancel.set()
            done, _ = await asyncio.wait({task}, timeout=5)
            if task not in done:
                task.cancel()
            if not task.cancelled():
                with contextlib.suppress(BaseException):
                    await task
            raise TimeoutError(f"no answer within {self.settings.request_timeout_seconds}s")
        except asyncio.CancelledError:
            cancel.set()
            if not task.done():
                task.cancel()
            with contextlib.suppress(BaseException):
                await task
            raise
        finally:
            if not task.done():
                cancel.set()
                task.cancel()
                with contextlib.suppress(BaseException):
                    await task
            if not recorded:
                await self._record_metrics(user_id, getattr(agent, "event_loop_metrics", None))
            if task.done() and not task.cancelled():
                with contextlib.suppress(BaseException):
                    task.exception()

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
        if self.settings.telegram_legacy_spots_owner_id == uid:
            self._remove_path(self.settings.spots_file)
            retired = self.settings.spots_file.with_name(
                self.settings.spots_file.name + ".migrated"
            )
            self._remove_path(retired)
        self._remove_path(self.settings.data_dir / "reset-trash" / str(uid))

    def reset(self, user_id: int) -> None:
        """Synchronous compatibility wrapper for clearing one conversation."""
        self._clear_session(user_id)

    def retire_session_generation(self, user_id: int, token: str, retired_path: Path) -> None:
        """Detach the active session directory and remove that retired generation.

        New turns are deferred by the caller while the reset intent is prepared,
        so the active directory is the original generation. Once moved under
        reset-trash it is deleted; a later conversation starts in a fresh path.
        """
        del token
        session_dir = self.settings.sessions_dir / f"session_tg-{int(user_id)}"
        if retired_path.exists() or retired_path.is_symlink():
            self._remove_path(retired_path)
        elif session_dir.is_dir():
            retired_path.parent.mkdir(parents=True, exist_ok=True)
            os.replace(session_dir, retired_path)
        if retired_path.exists() or retired_path.is_symlink():
            self._remove_path(retired_path)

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

    async def prune_sessions(self) -> list[str]:
        """Prune idle sessions without racing a user who just resumed one."""
        sessions_dir = self.settings.sessions_dir
        max_age = self.settings.session_max_age_days
        if max_age <= 0 or not sessions_dir.is_dir():
            return []
        candidates = sorted(
            path.name
            for path in sessions_dir.glob("session_tg-*")
            if path.is_dir() and not path.is_symlink()
        )
        removed: list[str] = []
        for name in candidates:
            try:
                user_id = int(name.removeprefix("session_tg-"))
            except ValueError:
                user_id = None
            if user_id is not None:
                lock = self._locks.setdefault(user_id, asyncio.Lock())
                if lock.locked() or self._inflight_users.get(user_id, 0):
                    continue
                async with lock:
                    removed.extend(
                        await asyncio.to_thread(prune_sessions, sessions_dir, max_age, only={name})
                    )
            else:
                removed.extend(
                    await asyncio.to_thread(prune_sessions, sessions_dir, max_age, only={name})
                )
        return removed
