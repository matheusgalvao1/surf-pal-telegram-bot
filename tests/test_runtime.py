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
    assert "Chicken Joe" in (agent.system_prompt or "")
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
async def test_standalone_delete_removes_legacy_spots_for_only_authorized_user(
    tmp_path: Path,
) -> None:
    settings = Settings(
        _env_file=None,
        telegram_bot_token="1:abc",
        telegram_access_mode="allowlist",
        telegram_allowed_user_ids="5",
        openrouter_api_key="sk-or-x",
        stormglass_api_key="sg-x",
        data_dir=tmp_path / "data",
        skills_dir=SKILLS,
        prompt_file=PROMPT,
    )
    settings.spots_file.parent.mkdir(parents=True, exist_ok=True)
    settings.spots_file.write_text('{"spots": {"x": {}}}', encoding="utf-8")
    runtime = AgentRuntime(settings)

    await runtime.delete_user_data(5)

    assert not settings.spots_file.exists()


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
