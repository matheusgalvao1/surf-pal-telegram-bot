from __future__ import annotations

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
