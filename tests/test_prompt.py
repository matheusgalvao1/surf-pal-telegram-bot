from __future__ import annotations

from pathlib import Path

import pytest

from surf_pal_bot.prompt import PromptMissingError, current_time_context, load_system_prompt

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
        "Use the `Current time` section appended below as the only clock",
        "call the relevant surf-pal tool in this turn",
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


def test_current_time_context_uses_configured_timezone() -> None:
    from datetime import UTC, datetime

    text = current_time_context(
        "America/Sao_Paulo",
        now=datetime(2026, 12, 22, 11, 36, tzinfo=UTC),
    )

    assert "2026-12-22 11:36 UTC" in text
    assert "America/Sao_Paulo" in text
    assert "2026-12-22 08:36" in text
    assert "Never infer the current time" in text


def test_current_time_context_falls_back_to_utc_for_unknown_zone() -> None:
    from datetime import UTC, datetime

    text = current_time_context("Not/AZone", now=datetime(2026, 12, 22, 11, 36, tzinfo=UTC))
    assert "Local (UTC)" in text
