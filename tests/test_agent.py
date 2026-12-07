from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import FakeModel
from strands import Agent, AgentSkills

SKILLS = Path(__file__).resolve().parents[1] / "skills"
DESCRIPTION_PROBE = "Answer surf questions with the surf-pal MCP server"
BODY_PROBE = "Quota discipline"


@pytest.mark.asyncio
async def test_skill_is_injected_progressively() -> None:
    # The body really is in SKILL.md, so its absence from the prompt means something.
    assert BODY_PROBE in SKILLS.joinpath("surf-pal", "SKILL.md").read_text(encoding="utf-8")

    plugin = AgentSkills(skills=str(SKILLS))
    agent = Agent(
        model=FakeModel("hi"),
        tools=[],
        system_prompt="base",
        plugins=[plugin],
        callback_handler=None,
    )

    result = await agent.invoke_async("hello")
    assert str(result).strip() == "hi"

    prompt = agent.system_prompt or ""
    assert DESCRIPTION_PROBE in prompt
    assert BODY_PROBE not in prompt

    available = plugin.get_available_skills(agent)
    assert [skill.name for skill in available] == ["surf-pal"]


@pytest.mark.asyncio
async def test_activation_returns_full_skill_and_reference_listing() -> None:
    plugin = AgentSkills(skills=str(SKILLS))
    agent = Agent(
        model=FakeModel("ok"),
        tools=[],
        system_prompt="base",
        plugins=[plugin],
        callback_handler=None,
    )
    await agent.invoke_async("boot")

    tool = plugin.tools[0]
    text = await tool._tool_func("surf-pal", tool_context=SimpleNamespace(agent=agent))
    assert BODY_PROBE in text
    assert "references/" in text
    assert "forecast-reading.md" in text
