from __future__ import annotations

from types import SimpleNamespace

import pytest

from evals import run as eval_run
from evals.grading import deterministic_checks, judge_reply
from evals.run import (
    ModelPrice,
    PriceLimitExceeded,
    check_model_prices,
    parse_openrouter_pricing,
)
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


def test_parse_openrouter_pricing_converts_per_token_to_per_million() -> None:
    prices = parse_openrouter_pricing(
        {
            "data": [
                {
                    "id": "cheap/model",
                    "pricing": {"prompt": "0.0000001", "completion": "0.0000004"},
                },
                {
                    "id": "no-pricing/model",
                },
            ]
        }
    )
    assert prices["cheap/model"] == ModelPrice("cheap/model", 0.1, 0.4)
    assert "no-pricing/model" not in prices


def test_expensive_model_is_blocked_before_any_request() -> None:
    prices = {
        "cheap/model": ModelPrice("cheap/model", 0.10, 0.40),
        "expensive/model": ModelPrice("expensive/model", 3.00, 15.00),
    }
    assert check_model_prices(["cheap/model"], prices, max_price_per_million=2.0) == [
        prices["cheap/model"]
    ]

    with pytest.raises(PriceLimitExceeded, match=r"\$3\.00/1M.*\$15\.00/1M") as exc_info:
        check_model_prices(["cheap/model", "expensive/model"], prices, max_price_per_million=2.0)
    assert "--approve-expensive-models" in str(exc_info.value)

    approved = check_model_prices(
        ["expensive/model"],
        prices,
        max_price_per_million=2.0,
        approved=True,
    )
    assert approved == [prices["expensive/model"]]


def test_unknown_model_pricing_is_blocked_unless_approved() -> None:
    with pytest.raises(PriceLimitExceeded, match="pricing unavailable"):
        check_model_prices(["unknown/model"], {}, max_price_per_million=2.0)
    assert check_model_prices(["unknown/model"], {}, max_price_per_million=2.0, approved=True) == [
        ModelPrice("unknown/model")
    ]


def test_main_exits_before_creating_clients_when_model_is_too_expensive(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    prices = {
        "cheap/model": ModelPrice("cheap/model", 0.10, 0.40),
        "anthropic/claude-sonnet-4.5": ModelPrice("anthropic/claude-sonnet-4.5", 3.0, 15.0),
    }
    monkeypatch.setattr(eval_run, "fetch_openrouter_pricing", lambda: prices)

    def _should_not_run() -> None:
        raise AssertionError("paid client was created despite price ceiling")

    monkeypatch.setattr(eval_run, "make_judge_client", _should_not_run)
    code = eval_run.main(
        [
            "--models",
            "anthropic/claude-sonnet-4.5",
            "--judge-model",
            "cheap/model",
            "--scenarios",
            "greeting_no_spot",
        ]
    )
    assert code == 2
    captured = capsys.readouterr()
    assert "Refusing to make paid model requests" in captured.err
    assert "$15.00/1M" in captured.err
