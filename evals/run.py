from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from strands import Agent
from strands.agent.conversation_manager import SlidingWindowConversationManager
from strands.models.openai import OpenAIModel

from surf_pal_bot.plugins import build_plugins
from surf_pal_bot.prompt import current_time_context, load_system_prompt
from surf_pal_bot.skill import build_reference_tool

from .fake_surf_pal import FakeSurfPal
from .grading import (
    JudgeVerdict,
    ScenarioResult,
    deterministic_checks,
    judge_reply,
    make_judge_client,
)
from .scenarios import SCENARIOS, Scenario

ROOT = Path(__file__).resolve().parents[1]
PROMPT_FILE = ROOT / "prompt" / "system.md"
SKILLS_DIR = ROOT / "skills"
DEFAULT_JUDGE_MODEL = "openai/gpt-4.1-mini"
DEFAULT_MAX_TURNS = 8
DEFAULT_MAX_OUTPUT_TOKENS = 8000


@dataclass
class ModelSummary:
    model: str
    total: int = 0
    hard_passed: int = 0
    language_ok: int = 0
    assistant_ese: int = 0
    persona_scores: list[int] = field(default_factory=list)
    below_case_minimum: list[str] = field(default_factory=list)
    gate_passed: bool = False

    @property
    def persona_avg(self) -> float:
        if not self.persona_scores:
            return 0.0
        return round(sum(self.persona_scores) / len(self.persona_scores), 2)

    def to_dict(self, min_persona_avg: float) -> dict[str, Any]:
        return {
            "total": self.total,
            "hard_passed": self.hard_passed,
            "language_ok": self.language_ok,
            "assistant_ese": self.assistant_ese,
            "persona_avg": self.persona_avg,
            "persona_min": min(self.persona_scores) if self.persona_scores else 0,
            "below_case_minimum": self.below_case_minimum,
            "min_persona_avg_required": min_persona_avg,
            "gate_passed": self.gate_passed,
        }


def _model_from_id(model_id: str) -> OpenAIModel:
    api_key = os.getenv("OPENROUTER_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("OPENROUTER_API_KEY is required to run evals")
    base_url = os.getenv("EVAL_OPENROUTER_BASE_URL", "https://openrouter.ai/api/v1")
    return OpenAIModel(
        client_args={
            "api_key": api_key,
            "base_url": base_url,
            "default_headers": {
                "HTTP-Referer": "https://github.com/matheusgalvao1/surf-pal",
                "X-Title": "Surf Pal Evals",
            },
        },
        model_id=model_id,
        params={
            "temperature": float(os.getenv("MODEL_TEMPERATURE", "0.3")),
            "max_tokens": int(os.getenv("MODEL_MAX_TOKENS", "1400")),
        },
    )


def _system_prompt(scenario: Scenario) -> str:
    prompt = load_system_prompt(PROMPT_FILE)
    if scenario.timezone:
        time_context = current_time_context(scenario.timezone, now=scenario.now)
        if time_context:
            prompt = f"{prompt}\n\n{time_context}"
    return prompt


async def run_case(
    *,
    model_id: str,
    model: OpenAIModel,
    scenario: Scenario,
    trial: int,
    judge_client: Any,
    judge_model: str,
    semaphore: asyncio.Semaphore,
) -> ScenarioResult:
    async with semaphore:
        fake = FakeSurfPal(responses=dict(scenario.responses))
        tools = [*fake.tools(), build_reference_tool(SKILLS_DIR)]
        agent = Agent(
            model=model,
            tools=tools,
            system_prompt=_system_prompt(scenario),
            plugins=build_plugins(str(SKILLS_DIR.resolve())),
            conversation_manager=SlidingWindowConversationManager(
                window_size=40,
                should_truncate_results=True,
            ),
            callback_handler=None,
        )
        result = ScenarioResult(
            model=model_id,
            scenario_id=scenario.id,
            trial=trial,
            messages=list(scenario.messages),
            replies=[],
            tool_calls=[],
            checks=[],
        )
        try:
            for message in scenario.messages:
                turn = await asyncio.wait_for(
                    agent.invoke_async(
                        message,
                        limits={
                            "turns": DEFAULT_MAX_TURNS,
                            "output_tokens": DEFAULT_MAX_OUTPUT_TOKENS,
                        },
                    ),
                    timeout=180,
                )
                result.replies.append(str(turn).strip())
        except Exception as exc:  # one bad scenario should not abort the suite
            result.error = f"{type(exc).__name__}: {exc}"
            result.tool_calls = list(fake.calls)
            result.checks = deterministic_checks(scenario, result.reply, result.tool_calls)
            return result

        result.tool_calls = list(fake.calls)
        result.checks = deterministic_checks(scenario, result.reply, result.tool_calls)
        if not result.reply.strip():
            result.judge = JudgeVerdict(
                language_ok=False,
                persona_score=0,
                assistant_ese=False,
                notes="empty reply",
            )
            return result
        verdict: JudgeVerdict = await asyncio.to_thread(
            judge_reply,
            client=judge_client,
            judge_model=judge_model,
            scenario=scenario,
            reply=result.reply,
        )
        result.judge = verdict
        return result


def _summarize(
    results: list[ScenarioResult],
    scenarios_by_id: dict[str, Scenario],
    models: list[str],
    min_persona_avg: float,
) -> dict[str, ModelSummary]:
    summaries = {model: ModelSummary(model=model) for model in models}
    for result in results:
        summary = summaries[result.model]
        summary.total += 1
        if result.hard_passed:
            summary.hard_passed += 1
        if result.judge is not None:
            if result.judge.language_ok and not result.judge.raw_error:
                summary.language_ok += 1
            if result.judge.assistant_ese:
                summary.assistant_ese += 1
            summary.persona_scores.append(result.judge.persona_score)
            scenario = scenarios_by_id[result.scenario_id]
            if result.judge.persona_score < scenario.min_persona_score:
                summary.below_case_minimum.append(
                    f"{result.scenario_id}#{result.trial}:{result.judge.persona_score}"
                )
    for summary in summaries.values():
        summary.gate_passed = (
            summary.total > 0
            and summary.hard_passed == summary.total
            and summary.language_ok == summary.total
            and summary.assistant_ese == 0
            and not summary.below_case_minimum
            and summary.persona_avg >= min_persona_avg
        )
    return summaries


def _write_report(
    *,
    path: Path,
    models: list[str],
    trials: int,
    judge_model: str,
    results: list[ScenarioResult],
    summaries: dict[str, ModelSummary],
    min_persona_avg: float,
) -> dict[str, Any]:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "run_at": datetime.now(UTC).isoformat(),
        "judge_model": judge_model,
        "models": models,
        "trials": trials,
        "summary": {
            model: summary.to_dict(min_persona_avg) for model, summary in summaries.items()
        },
        "results": [
            {
                **{
                    key: value
                    for key, value in asdict(result).items()
                    if key not in {"checks", "judge"}
                },
                "checks": [asdict(check) for check in result.checks],
                "judge": asdict(result.judge) if result.judge else None,
            }
            for result in results
        ],
    }
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return payload


def _load_local_env(path: Path | None = None) -> None:
    """Best-effort .env loader so `uv run python -m evals.run` works like the bot."""
    env_path = path or Path(os.getenv("EVAL_ENV_FILE", ".env"))
    if not env_path.is_file():
        return
    try:
        lines = env_path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if not key or not key.replace("_", "").isalnum() or key in os.environ:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        os.environ[key] = value


def _parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run João Frango behavioral evals.")
    default_models = os.getenv("EVAL_MODELS", os.getenv("MODEL_ID", "anthropic/claude-sonnet-4.5"))
    parser.add_argument(
        "--models",
        default=",".join(part.strip() for part in default_models.split(",") if part.strip()),
        help="Comma-separated OpenRouter model slugs, or EVAL_MODELS / MODEL_ID.",
    )
    parser.add_argument(
        "--judge-model",
        default=os.getenv("EVAL_JUDGE_MODEL", DEFAULT_JUDGE_MODEL),
    )
    parser.add_argument("--trials", type=int, default=1)
    parser.add_argument(
        "--scenarios",
        default="",
        help="Comma-separated scenario ids; empty runs the full suite.",
    )
    parser.add_argument("--concurrency", type=int, default=4)
    parser.add_argument("--min-persona-avg", type=float, default=4.2)
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("evals/results/latest.json"),
    )
    parser.add_argument(
        "--allow-fail",
        action="store_true",
        help="Exit 0 even when the gate fails (for exploratory runs).",
    )
    return parser.parse_args(argv)


async def _run(args: argparse.Namespace) -> int:
    models = [part.strip() for part in args.models.split(",") if part.strip()]
    if not models:
        raise RuntimeError("no models configured")
    scenario_filter = {part.strip() for part in args.scenarios.split(",") if part.strip()}
    scenarios = [s for s in SCENARIOS if not scenario_filter or s.id in scenario_filter]
    if not scenarios:
        raise RuntimeError(f"no scenarios matched {sorted(scenario_filter)}")
    scenarios_by_id = {scenario.id: scenario for scenario in scenarios}

    judge_client = make_judge_client()
    semaphore = asyncio.Semaphore(max(1, args.concurrency))
    model_objects = {model_id: _model_from_id(model_id) for model_id in models}

    tasks = []
    order: list[tuple[str, str, int]] = []
    for model_id in models:
        for trial in range(args.trials):
            for scenario in scenarios:
                order.append((model_id, scenario.id, trial))
                tasks.append(
                    run_case(
                        model_id=model_id,
                        model=model_objects[model_id],
                        scenario=scenario,
                        trial=trial,
                        judge_client=judge_client,
                        judge_model=args.judge_model,
                        semaphore=semaphore,
                    )
                )

    started = time.monotonic()
    results = await asyncio.gather(*tasks)
    elapsed = time.monotonic() - started
    summaries = _summarize(results, scenarios_by_id, models, args.min_persona_avg)
    payload = _write_report(
        path=args.output,
        models=models,
        trials=args.trials,
        judge_model=args.judge_model,
        results=results,
        summaries=summaries,
        min_persona_avg=args.min_persona_avg,
    )

    print(f"Ran {len(results)} cases in {elapsed:.1f}s; report: {args.output}")
    all_passed = True
    for model in models:
        summary = payload["summary"][model]
        passed = bool(summary["gate_passed"])
        all_passed = all_passed and passed
        print(
            f"\n{model}: {'PASS' if passed else 'FAIL'} "
            f"| hard {summary['hard_passed']}/{summary['total']}"
            f" | language {summary['language_ok']}/{summary['total']}"
            f" | persona avg {summary['persona_avg']} (min {summary['persona_min']})"
            f" | assistant-ese {summary['assistant_ese']}"
        )
        for failed in [r for r in results if r.model == model and not r.hard_passed]:
            details = "; ".join(
                f"{check.name}: {check.detail}" if check.detail else check.name
                for check in failed.failed_checks
            )
            print(f"  HARD FAIL {failed.scenario_id}#{failed.trial}: {details}")
            if failed.error:
                print(f"    error: {failed.error}")
        for result in [r for r in results if r.model == model and r.judge]:
            assert result.judge is not None
            scenario = scenarios_by_id[result.scenario_id]
            if (
                result.judge.persona_score < scenario.min_persona_score
                or result.judge.assistant_ese
                or not result.judge.language_ok
                or result.judge.raw_error
            ):
                print(
                    f"  JUDGE {result.scenario_id}#{result.trial}: "
                    f"persona={result.judge.persona_score} language_ok={result.judge.language_ok} "
                    f"assistant_ese={result.judge.assistant_ese} notes={result.judge.notes!r}"
                    f" raw_error={result.judge.raw_error!r}"
                )
    if args.allow_fail:
        return 0
    return 0 if all_passed else 1


def main(argv: list[str] | None = None) -> int:
    _load_local_env()
    args = _parse_args(sys.argv[1:] if argv is None else argv)
    return asyncio.run(_run(args))


if __name__ == "__main__":
    raise SystemExit(main())
