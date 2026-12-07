from __future__ import annotations

from pathlib import Path

import pytest

from surf_pal_bot.prompt import PromptMissingError, load_system_prompt

PROMPT = Path(__file__).resolve().parents[1] / "prompt" / "system.md"


def test_prompt_ships_with_the_repo_and_loads() -> None:
    text = load_system_prompt(PROMPT)
    assert text.startswith("# Chicken Joe")


def test_guardrails_survive_persona_edits() -> None:
    """If these lines ever go missing, the bot starts inventing forecasts."""
    text = load_system_prompt(PROMPT)
    for rule in (
        "Never answer conditions from memory",
        "activate the `surf-pal` skill first",
        "read_skill_reference",
        "Quote numbers, units and local times exactly",
    ):
        assert rule in text, f"prompt lost a guardrail: {rule}"


def test_persona_keeps_the_answer_shape() -> None:
    text = load_system_prompt(PROMPT)
    for section in ("Verdict", "Best window", "Caveats"):
        assert section in text


def test_missing_prompt_fails_loudly(tmp_path: Path) -> None:
    with pytest.raises(PromptMissingError):
        load_system_prompt(tmp_path / "nope.md")


def test_empty_prompt_fails_loudly(tmp_path: Path) -> None:
    empty = tmp_path / "system.md"
    empty.write_text("   \n", encoding="utf-8")
    with pytest.raises(PromptMissingError):
        load_system_prompt(empty)
