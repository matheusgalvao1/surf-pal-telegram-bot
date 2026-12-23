from __future__ import annotations

from pathlib import Path

import pytest
from conftest import FakeModel
from strands import Agent

from surf_pal_bot.plugins import REMINDER_MARKER, build_plugins, detect_language

SKILLS = Path(__file__).resolve().parents[1] / "skills"


def _blocks(agent: Agent) -> list[dict[str, object]]:
    content = agent.system_prompt_content
    if content is not None:
        return [block for block in content if isinstance(block, dict)]
    prompt = agent.system_prompt
    if isinstance(prompt, list):
        return [block for block in prompt if isinstance(block, dict)]
    return [{"text": prompt or ""}]


@pytest.mark.asyncio
async def test_final_reminder_stays_last_after_skills_xml_and_is_not_duplicated() -> None:
    agent = Agent(
        model=FakeModel("ok"),
        tools=[],
        system_prompt="base persona",
        plugins=build_plugins(str(SKILLS)),
        callback_handler=None,
    )

    await agent.invoke_async("first")
    blocks = _blocks(agent)
    texts = [str(block.get("text", "")) for block in blocks]
    assert any("available_skills" in text for text in texts)
    assert texts[-1].startswith(REMINDER_MARKER)
    assert texts[-1].count(REMINDER_MARKER) == 1

    await agent.invoke_async("second")
    texts = [str(block.get("text", "")) for block in _blocks(agent)]
    assert sum(text.count(REMINDER_MARKER) for text in texts) == 1
    assert texts[-1].startswith(REMINDER_MARKER)


def test_language_detection_is_conservative() -> None:
    assert detect_language("What time is it?") == "en"
    assert detect_language("is it worth paddling out today?") == "en"
    assert detect_language("que horas são?") == "pt-BR"
    assert detect_language("como tá a maré hoje?") == "pt-BR"
    assert detect_language("...") is None


@pytest.mark.asyncio
async def test_reminder_adds_per_turn_language_hint_and_current_time_hint() -> None:
    agent = Agent(
        model=FakeModel("ok"),
        tools=[],
        system_prompt="base persona\n\n## Current time\n\nnow",
        plugins=build_plugins(str(SKILLS)),
        callback_handler=None,
    )

    await agent.invoke_async("What time is it?")
    last = str(_blocks(agent)[-1].get("text", ""))
    assert "last message is in English" in last
    assert "saved default spot already exists" in last

    await agent.invoke_async("que horas são?")
    texts = [str(block.get("text", "")) for block in _blocks(agent)]
    assert sum(text.count(REMINDER_MARKER) for text in texts) == 1
    last = texts[-1]
    assert "Brazilian Portuguese" in last
    assert "last message is in English" not in last
