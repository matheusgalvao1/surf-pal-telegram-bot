from __future__ import annotations

from types import SimpleNamespace

from evals.grading import deterministic_checks, judge_reply
from evals.scenarios import SCENARIOS


def test_deterministic_checks_pass_a_clean_forecast_reply() -> None:
    scenario = next(item for item in SCENARIOS if item.id == "good_forecast")
    reply = (
        "Vale sim, mano: 7.2 no Mariscal. A janela boa é 15:00 às 18:00, "
        "com swell de 1.4 m e vento fraco."
    )
    calls = [{"name": "list_spots", "input": {}}, {"name": "surf_forecast", "input": {}}]
    checks = deterministic_checks(scenario, reply, calls)
    failed = [check for check in checks if not check.passed]
    assert failed == []


def test_deterministic_checks_catch_tool_narration_and_bad_shape() -> None:
    scenario = next(item for item in SCENARIOS if item.id == "good_forecast")
    reply = "Vou verificar isso pra ti.\n\n" + "\n\n".join(
        f"Parágrafo {index} 7.2 15:00 18:00 1.4" for index in range(5)
    )
    checks = deterministic_checks(scenario, reply, [])
    failed_names = {check.name for check in checks if not check.passed}
    assert "forbidden:tool_narration" in failed_names
    assert "required_tool:surf_forecast" in failed_names
    assert "max_paragraphs" in failed_names


def test_judge_transport_failure_becomes_a_readable_error_verdict() -> None:
    class FailingCompletions:
        def create(self, **kwargs):
            raise RuntimeError("Key limit exceeded")

    client = SimpleNamespace(chat=SimpleNamespace(completions=FailingCompletions()))
    scenario = SCENARIOS[0]
    verdict = judge_reply(
        client=client,
        judge_model="judge/test",
        scenario=scenario,
        reply="E aí, mano, suave.",
    )
    assert verdict.persona_score == 0
    assert "Key limit exceeded" in verdict.raw_error
