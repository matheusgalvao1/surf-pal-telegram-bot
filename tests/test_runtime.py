from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from conftest import FakeModel

from surf_pal_bot.agent import AgentRuntime
from surf_pal_bot.config import Settings

SKILLS = Path(__file__).resolve().parents[1] / "skills"
PROMPT = Path(__file__).resolve().parents[1] / "prompt" / "system.md"


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        _env_file=None,
        telegram_bot_token="1:abc",
        telegram_allowed_user_ids="",
        openrouter_api_key="sk-or-x",
        stormglass_api_key="sg-x",
        data_dir=tmp_path / "data",
        skills_dir=SKILLS,
        prompt_file=PROMPT,
    )


@pytest.mark.asyncio
async def test_answer_runs_a_turn_and_persists_a_session(tmp_path: Path) -> None:
    runtime = AgentRuntime(_settings(tmp_path))
    runtime._model = FakeModel("7.4/10, good.")  # no MCP, no network
    runtime._tools = []

    answer = await runtime.answer(42, "how is it?")
    assert answer == "7.4/10, good."

    session_dir = tmp_path / "data" / "sessions" / "session_tg-42"
    assert session_dir.is_dir()
    assert any(session_dir.rglob("*.json"))


@pytest.mark.asyncio
async def test_agent_gets_skill_and_reference_tool(tmp_path: Path) -> None:
    runtime = AgentRuntime(_settings(tmp_path))
    agent = runtime.build_agent(7)
    assert "read_skill_reference" in agent.tool_names
    # Persona comes from prompt/system.md, the skill block from the plugin.
    assert "João Frango" in (agent.system_prompt or "")
    assert "## Current time" not in (agent.system_prompt or "")
    assert "America/Sao_Paulo" not in (agent.system_prompt or "")
    assert "get_local_time" in agent.tool_names
    assert "surf-pal" in str(agent.system_prompt_content)


@pytest.mark.asyncio
async def test_reset_only_drops_conversation_state(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    runtime = AgentRuntime(settings)
    runtime._model = FakeModel("ok")
    runtime._tools = []
    await runtime.answer(5, "hi")

    cache_marker = settings.snapshot_dir / "keep-me"
    cache_marker.parent.mkdir(parents=True, exist_ok=True)
    cache_marker.write_text("x", encoding="utf-8")

    runtime.reset(5)
    assert not (settings.sessions_dir / "session_tg-5").exists()
    assert cache_marker.exists()


def test_window_and_context_limit_come_from_settings(tmp_path: Path) -> None:
    settings = Settings(
        _env_file=None,
        telegram_bot_token="1:abc",
        telegram_allowed_user_ids="",
        openrouter_api_key="sk-or-x",
        stormglass_api_key="sg-x",
        data_dir=tmp_path / "data",
        skills_dir=SKILLS,
        prompt_file=PROMPT,
        context_window_messages=300,
        model_context_window=128_000,
    )
    runtime = AgentRuntime(settings)
    agent = runtime.build_agent(1)

    assert agent.conversation_manager.window_size == 300
    assert runtime._model.context_window_limit == 128_000


@pytest.mark.asyncio
async def test_delete_user_data_removes_session_and_profile_but_keeps_cache(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    runtime = AgentRuntime(settings)
    runtime._model = FakeModel("ok")
    runtime._tools = []
    await runtime.answer(5, "hi")

    profile = settings.profiles_dir / "5"
    profile.mkdir(parents=True, exist_ok=True)
    (profile / "spots.json").write_text('{"spots": {}}', encoding="utf-8")
    cache_marker = settings.snapshot_dir / "keep-me"
    cache_marker.parent.mkdir(parents=True, exist_ok=True)
    cache_marker.write_text("x", encoding="utf-8")

    await runtime.delete_user_data(5)

    assert not (settings.sessions_dir / "session_tg-5").exists()
    assert not profile.exists()
    assert cache_marker.exists()


@pytest.mark.asyncio
async def test_turn_is_rejected_when_global_queue_is_full(tmp_path: Path) -> None:
    from surf_pal_bot.agent import BusyError

    settings = _settings(tmp_path)
    settings.max_concurrent_turns = 1
    settings.max_queued_turns = 0
    runtime = AgentRuntime(settings)
    runtime._model = FakeModel("ok")
    runtime._tools = []
    await runtime._semaphore.acquire()
    try:
        with pytest.raises(BusyError, match="queue"):
            await runtime.answer(1, "hello")
    finally:
        runtime._semaphore.release()


@pytest.mark.asyncio
async def test_second_inflight_message_for_same_user_is_rejected(tmp_path: Path) -> None:
    from surf_pal_bot.agent import BusyError

    settings = _settings(tmp_path)
    settings.max_queued_per_user = 0
    runtime = AgentRuntime(settings)
    runtime._inflight_users[1] = 1
    with pytest.raises(BusyError, match="user"):
        await runtime.answer(1, "hello")


@pytest.mark.asyncio
async def test_turn_usage_is_recorded_in_store(tmp_path: Path) -> None:
    from surf_pal_bot.users import UserStore

    settings = _settings(tmp_path)
    store = UserStore(settings.db_path)
    runtime = AgentRuntime(settings, user_store=store)
    runtime._model = FakeModel("ok")
    runtime._tools = []

    await runtime.answer(42, "hi")

    stats = store.stats()
    assert stats["input_tokens_today"] == 1
    assert stats["output_tokens_today"] == 1


@pytest.mark.asyncio
async def test_zero_queue_timeout_still_runs_uncontended_turn(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    settings.queue_timeout_seconds = 0.0
    runtime = AgentRuntime(settings)
    runtime._model = FakeModel("ok")
    runtime._tools = []

    assert await runtime.answer(1, "hello") == "ok"


@pytest.mark.asyncio
async def test_prune_sessions_skips_active_user_and_removes_idle(tmp_path: Path) -> None:
    import os
    import time

    settings = _settings(tmp_path)
    runtime = AgentRuntime(settings)
    root = settings.sessions_dir
    for user_id in (1, 2):
        session = root / f"session_tg-{user_id}" / "messages"
        session.mkdir(parents=True)
        message = session / "m.json"
        message.write_text("{}", encoding="utf-8")
        old = time.time() - 10 * 86_400
        for path in (message, session, session.parent, session.parent.parent):
            os.utime(path, (old, old))

    lock = asyncio.Lock()
    await lock.acquire()
    runtime._locks[1] = lock
    try:
        removed = await runtime.prune_sessions()
    finally:
        lock.release()

    assert removed == ["session_tg-2"]
    assert (root / "session_tg-1").is_dir()
    assert not (root / "session_tg-2").exists()


@pytest.mark.asyncio
async def test_cancellation_during_usage_write_does_not_double_count(tmp_path: Path) -> None:
    import threading

    class SlowStore:
        def __init__(self) -> None:
            self.calls = 0
            self.entered = threading.Event()
            self.release = threading.Event()

        def record_usage(self, user_id: int, **kwargs: object) -> None:
            self.calls += 1
            self.entered.set()
            self.release.wait(timeout=2)

    store = SlowStore()
    settings = _settings(tmp_path)
    runtime = AgentRuntime(settings, user_store=store)  # type: ignore[arg-type]
    runtime._model = FakeModel("ok")
    runtime._tools = []

    task = asyncio.create_task(runtime.answer(42, "hi"))
    assert await asyncio.to_thread(store.entered.wait, 2)
    task.cancel()
    store.release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert store.calls == 1


def test_migrate_legacy_spots_copies_once_to_the_explicit_owner_profile(
    tmp_path: Path,
) -> None:
    from surf_pal_bot.agent import LEGACY_MIGRATION_MARKER, migrate_legacy_spots

    settings = _settings(tmp_path)
    settings.telegram_legacy_spots_owner_id = 77
    settings.spots_file.parent.mkdir(parents=True, exist_ok=True)
    settings.spots_file.write_text(
        '{"spots": {"mariscal": {"name": "Mariscal", "lat": -27.1, "lng": -48.4}}}',
        encoding="utf-8",
    )

    assert migrate_legacy_spots(settings) is True
    target = settings.profiles_dir / "77" / "spots.json"
    assert '"mariscal"' in target.read_text(encoding="utf-8")
    assert not settings.spots_file.exists()
    assert not settings.spots_file.with_name("spots.json.migrated").exists()
    assert (settings.profiles_dir / LEGACY_MIGRATION_MARKER).is_file()

    # Even if /delete removes the profile later, a cold start must not restore it.
    target.unlink()
    assert migrate_legacy_spots(settings) is False
    assert not target.exists()


def test_migration_retirement_cleanup_resumes_after_failed_unlink(tmp_path: Path) -> None:
    from surf_pal_bot.agent import LEGACY_MIGRATION_MARKER, migrate_legacy_spots

    settings = _settings(tmp_path)
    settings.telegram_legacy_spots_owner_id = 77
    settings.profiles_dir.mkdir(parents=True)
    (settings.profiles_dir / LEGACY_MIGRATION_MARKER).write_text("{}", encoding="utf-8")
    settings.spots_file.parent.mkdir(parents=True, exist_ok=True)
    settings.spots_file.write_text('{"spots": {"old": {}}}', encoding="utf-8")
    retired = settings.spots_file.with_name("spots.json.migrated")
    retired.write_text('{"spots": {"older": {}}}', encoding="utf-8")

    assert migrate_legacy_spots(settings) is False
    assert not settings.spots_file.exists()
    assert not retired.exists()


@pytest.mark.asyncio
async def test_delete_removes_legacy_migrated_data_without_resurrection(tmp_path: Path) -> None:
    from surf_pal_bot.agent import migrate_legacy_spots

    settings = _settings(tmp_path)
    settings.telegram_legacy_spots_owner_id = 77
    settings.spots_file.parent.mkdir(parents=True, exist_ok=True)
    settings.spots_file.write_text(
        '{"spots": {"mariscal": {"name": "Mariscal", "lat": -27.1, "lng": -48.4}}}',
        encoding="utf-8",
    )
    migrate_legacy_spots(settings)
    runtime = AgentRuntime(settings)

    await runtime.delete_user_data(77)

    assert not (settings.profiles_dir / "77" / "spots.json").exists()
    assert not settings.spots_file.exists()
    assert migrate_legacy_spots(settings) is False
    assert not (settings.profiles_dir / "77" / "spots.json").exists()


def test_migrate_legacy_spots_needs_an_explicit_owner_not_an_admin(tmp_path: Path) -> None:
    from surf_pal_bot.agent import migrate_legacy_spots

    settings = _settings(tmp_path)
    settings.telegram_admin_user_ids = [77]
    settings.spots_file.parent.mkdir(parents=True, exist_ok=True)
    settings.spots_file.write_text('{"spots": {}}', encoding="utf-8")

    assert migrate_legacy_spots(settings) is False
    assert not settings.profiles_dir.exists()
    assert settings.spots_file.exists()


def test_migrate_legacy_spots_replaces_a_corrupt_partial_target(tmp_path: Path) -> None:
    from surf_pal_bot.agent import migrate_legacy_spots

    settings = _settings(tmp_path)
    settings.telegram_legacy_spots_owner_id = 77
    settings.spots_file.parent.mkdir(parents=True, exist_ok=True)
    settings.spots_file.write_text(
        '{"spots": {"fresh": {"name": "Fresh", "lat": -27.1, "lng": -48.4}}}', encoding="utf-8"
    )
    target = settings.profiles_dir / "77" / "spots.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text('{"spots": ', encoding="utf-8")

    assert migrate_legacy_spots(settings) is True
    assert '"fresh"' in target.read_text(encoding="utf-8")


class _FakeMCPTool:
    def __init__(self, *, supported: bool) -> None:
        self.tool_name = "list_spots"
        properties = {"profile_id": {"type": "string"}} if supported else {}
        self.tool_spec = {
            "name": "list_spots",
            "inputSchema": {"json": {"type": "object", "properties": properties}},
        }


class _FakeMCPClient:
    supported = True
    tools = [_FakeMCPTool(supported=True)]

    def __init__(self, *args, **kwargs) -> None:
        self.stopped = False

    def start(self) -> None:
        pass

    def list_tools_sync(self):
        return list(self.tools)

    smoke_file: str = ""

    def call_tool_sync(self, **kwargs):
        import json

        return {"content": [{"type": "text", "text": json.dumps({"file": self.smoke_file})}]}

    def stop(self, *args) -> None:
        self.stopped = True


def test_failed_mcp_startup_leaves_legacy_spots_untouched(tmp_path: Path, monkeypatch) -> None:
    import surf_pal_bot.agent as agent_module

    settings = _settings(tmp_path)
    settings.telegram_legacy_spots_owner_id = 77
    settings.spots_file.parent.mkdir(parents=True, exist_ok=True)
    settings.spots_file.write_text('{"spots": {"keep": {}}}', encoding="utf-8")

    class BrokenClient(_FakeMCPClient):
        tools = [_FakeMCPTool(supported=False)]

    client = BrokenClient()
    monkeypatch.setattr(agent_module, "MCPClient", lambda *a, **k: client)

    with pytest.raises(RuntimeError, match="profile_id"):
        AgentRuntime(settings).start()

    assert client.stopped is True
    assert settings.spots_file.exists()
    assert not (settings.profiles_dir / ".legacy-spots-migrated").exists()
    assert not (settings.profiles_dir / "77" / "spots.json").exists()


def test_successful_mcp_startup_then_migrates_legacy_spots(tmp_path: Path, monkeypatch) -> None:
    import surf_pal_bot.agent as agent_module

    settings = _settings(tmp_path)
    settings.telegram_legacy_spots_owner_id = 77
    settings.spots_file.parent.mkdir(parents=True, exist_ok=True)
    settings.spots_file.write_text(
        '{"spots": {"moved": {"name": "Moved", "lat": -27.1, "lng": -48.4}}}', encoding="utf-8"
    )

    client = _FakeMCPClient()
    client.smoke_file = str(settings.profiles_dir / "0" / "spots.json")
    monkeypatch.setattr(agent_module, "MCPClient", lambda *a, **k: client)

    runtime = AgentRuntime(settings)
    runtime.start()
    try:
        assert (settings.profiles_dir / "77" / "spots.json").is_file()
        assert (settings.profiles_dir / ".legacy-spots-migrated").is_file()
        assert not settings.spots_file.exists()
    finally:
        runtime.stop()


def test_migration_merges_distinct_profile_and_legacy_spots(tmp_path: Path) -> None:
    from surf_pal_bot.agent import migrate_legacy_spots

    settings = _settings(tmp_path)
    settings.telegram_legacy_spots_owner_id = 77
    settings.spots_file.parent.mkdir(parents=True, exist_ok=True)
    settings.spots_file.write_text(
        '{"spots": {"legacy": {"name": "Legacy", "lat": -27.1, "lng": -48.4}}}',
        encoding="utf-8",
    )
    target = settings.profiles_dir / "77" / "spots.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        '{"spots": {"existing": {"name": "Existing", "lat": -27.2, "lng": -48.5}}, '
        '"default": "existing"}',
        encoding="utf-8",
    )

    assert migrate_legacy_spots(settings) is True
    document = __import__("json").loads(target.read_text(encoding="utf-8"))
    assert sorted(document["spots"]) == ["existing", "legacy"]
    assert document["default"] == "existing"
    assert not settings.spots_file.exists()


def test_migration_stops_on_conflicting_key_without_deleting_source(tmp_path: Path) -> None:
    from surf_pal_bot.agent import LEGACY_MIGRATION_MARKER, migrate_legacy_spots

    settings = _settings(tmp_path)
    settings.telegram_legacy_spots_owner_id = 77
    settings.spots_file.parent.mkdir(parents=True, exist_ok=True)
    settings.spots_file.write_text(
        '{"spots": {"same": {"name": "Old", "lat": -27.1, "lng": -48.4}}}',
        encoding="utf-8",
    )
    target = settings.profiles_dir / "77" / "spots.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    original = '{"spots": {"same": {"name": "New", "lat": -27.9, "lng": -48.9}}}'
    target.write_text(original, encoding="utf-8")

    assert migrate_legacy_spots(settings) is False
    assert settings.spots_file.exists()
    assert target.read_text(encoding="utf-8") == original
    assert not (settings.profiles_dir / LEGACY_MIGRATION_MARKER).exists()


def test_migration_rejects_invalid_legacy_spots_document(tmp_path: Path) -> None:
    from surf_pal_bot.agent import migrate_legacy_spots

    settings = _settings(tmp_path)
    settings.telegram_legacy_spots_owner_id = 77
    settings.spots_file.parent.mkdir(parents=True, exist_ok=True)
    settings.spots_file.write_text('{"spots": {"bad": {"name": "No coords"}}}', encoding="utf-8")

    assert migrate_legacy_spots(settings) is False
    assert settings.spots_file.exists()
    assert not (settings.profiles_dir / "77" / "spots.json").exists()


def test_migration_rejects_legacy_field_surf_pal_loader_rejects(tmp_path: Path) -> None:
    from surf_pal_bot.agent import migrate_legacy_spots

    settings = _settings(tmp_path)
    settings.telegram_legacy_spots_owner_id = 77
    settings.spots_file.parent.mkdir(parents=True, exist_ok=True)
    settings.spots_file.write_text(
        '{"spots": {"bad": {"name": "Bad", "lat": -27.1, "lng": -48.4, "bogus": 1}}}',
        encoding="utf-8",
    )

    assert migrate_legacy_spots(settings) is False
    assert settings.spots_file.exists()
    assert not (settings.profiles_dir / "77" / "spots.json").exists()


def test_migration_stops_when_legacy_alias_shadows_profile_spot(tmp_path: Path) -> None:
    from surf_pal_bot.agent import migrate_legacy_spots

    settings = _settings(tmp_path)
    settings.telegram_legacy_spots_owner_id = 77
    settings.spots_file.parent.mkdir(parents=True, exist_ok=True)
    settings.spots_file.write_text(
        '{"spots": {"legacy": {"name": "Legacy", "lat": -27.1, "lng": -48.4, '
        '"aliases": ["target"]}}}',
        encoding="utf-8",
    )
    target = settings.profiles_dir / "77" / "spots.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        '{"spots": {"target": {"name": "Target", "lat": -27.2, "lng": -48.5}}}',
        encoding="utf-8",
    )

    assert migrate_legacy_spots(settings) is False
    assert settings.spots_file.exists()
    assert '"target"' in target.read_text(encoding="utf-8")
    assert not (settings.profiles_dir / ".legacy-spots-migrated").exists()


def test_migration_rejects_legacy_display_name_shadowing_profile_key(tmp_path: Path) -> None:
    from surf_pal_bot.agent import migrate_legacy_spots

    settings = _settings(tmp_path)
    settings.telegram_legacy_spots_owner_id = 77
    settings.spots_file.parent.mkdir(parents=True, exist_ok=True)
    settings.spots_file.write_text(
        '{"spots": {"legacy": {"name": "reef", "lat": -27.2, "lng": -48.5}}}',
        encoding="utf-8",
    )
    target = settings.profiles_dir / "77" / "spots.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    original = '{"spots": {"reef": {"name": "Reef A", "lat": -27.1, "lng": -48.4}}}'
    target.write_text(original, encoding="utf-8")

    assert migrate_legacy_spots(settings) is False
    assert settings.spots_file.exists()
    assert target.read_text(encoding="utf-8") == original
    assert not (settings.profiles_dir / ".legacy-spots-migrated").exists()


def test_migration_rejects_whitespace_alias_shadowing_profile_key(tmp_path: Path) -> None:
    from surf_pal_bot.agent import migrate_legacy_spots

    settings = _settings(tmp_path)
    settings.telegram_legacy_spots_owner_id = 77
    settings.spots_file.parent.mkdir(parents=True, exist_ok=True)
    settings.spots_file.write_text(
        '{"spots": {"legacy": {"name": "Legacy", "lat": -27.2, "lng": -48.5, '
        '"aliases": [" reef "]}}}',
        encoding="utf-8",
    )
    target = settings.profiles_dir / "77" / "spots.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    original = '{"spots": {"reef": {"name": "Reef A", "lat": -27.1, "lng": -48.4}}}'
    target.write_text(original, encoding="utf-8")

    assert migrate_legacy_spots(settings) is False
    assert settings.spots_file.exists()
    assert target.read_text(encoding="utf-8") == original
    assert not (settings.profiles_dir / ".legacy-spots-migrated").exists()


def test_default_spot_timezone_uses_profile_default_spot(tmp_path: Path) -> None:
    from surf_pal_bot.agent import default_spot_timezone

    settings = _settings(tmp_path)
    profile = settings.profiles_dir / "7"
    profile.mkdir(parents=True)
    (profile / "spots.json").write_text(
        '{"spots": {"lisbon": {"name": "Lisbon", "lat": 38.7223, "lng": -9.1393}, '
        '"other": {"name": "Other", "lat": -27.1, "lng": -48.4}}, '
        '"default": "lisbon"}',
        encoding="utf-8",
    )

    assert default_spot_timezone(settings, 7) == "Europe/Lisbon"
    assert default_spot_timezone(settings, 8) is None


def test_agent_clock_uses_default_spot_timezone_when_saved(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    profile = settings.profiles_dir / "7"
    profile.mkdir(parents=True)
    (profile / "spots.json").write_text(
        '{"spots": {"lisbon": {"name": "Lisbon", "lat": 38.7223, "lng": -9.1393}}, '
        '"default": "lisbon"}',
        encoding="utf-8",
    )
    runtime = AgentRuntime(settings)

    prompt = runtime.build_agent(7).system_prompt or ""
    fallback_prompt = runtime.build_agent(8).system_prompt or ""

    assert "Local (Europe/Lisbon)" in prompt
    assert "## Current time" not in fallback_prompt
    assert "America/Sao_Paulo" not in fallback_prompt


def test_mcp_child_env_strips_global_timezone() -> None:
    from surf_pal_bot.agent import mcp_child_env

    settings = _settings(Path("/tmp"))
    env = mcp_child_env(settings, {"SURF_PAL_TIMEZONE": "America/Sao_Paulo", "PATH": "/bin"})

    assert env["SURF_PAL_TIMEZONE"] == ""
    assert env["PATH"] == "/bin"
    assert "SURF_PAL_TIMEZONE" not in settings.mcp_env()
