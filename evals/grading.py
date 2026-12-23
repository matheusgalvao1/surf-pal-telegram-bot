"""Deterministic checks and LLM-as-judge for João Frango evals."""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from typing import Any

from openai import OpenAI

from .scenarios import Scenario

COMMON_FORBIDDEN: tuple[tuple[str, str], ...] = (
    (
        "tool_narration",
        r"(?i)(\b(?:vou|deixa eu|vou já)\s+(?:verificar|checar|consultar|buscar|conferir)\b"
        r"|\b(?:let me|i'll|i will)\s+(?:check|look|fetch|pull)\b)",
    ),
    (
        "assistant_ese",
        r"(?i)(como posso ajudar|aqui est[ãa]o (?:as|os) (?:condições|resultados|dados)"
        r"|posso ajudar com mais alguma coisa|espero que isso ajude"
        r"|fique à vontade para|let me know if you)",
    ),
    ("markdown_code_block", r"```"),
    ("markdown_table_or_pipe_row", r"(?m)^\s*\|.*\|\s*$"),
    ("markdown_heading", r"(?m)^#{1,6}\s"),
    ("raw_json_start", r"^\s*[\{\[]"),
)


@dataclass
class CheckResult:
    name: str
    passed: bool
    detail: str = ""


@dataclass
class JudgeVerdict:
    language_ok: bool
    persona_score: int
    assistant_ese: bool
    notes: str = ""
    raw_error: str = ""


@dataclass
class ScenarioResult:
    model: str
    scenario_id: str
    trial: int
    messages: list[str]
    replies: list[str]
    tool_calls: list[dict[str, Any]]
    checks: list[CheckResult] = field(default_factory=list)
    judge: JudgeVerdict | None = None
    error: str | None = None

    @property
    def reply(self) -> str:
        return self.replies[-1] if self.replies else ""

    @property
    def failed_checks(self) -> list[CheckResult]:
        return [check for check in self.checks if not check.passed]

    @property
    def hard_passed(self) -> bool:
        return self.error is None and not self.failed_checks


def _check(name: str, passed: bool, detail: str = "") -> CheckResult:
    return CheckResult(name=name, passed=passed, detail=detail)


def deterministic_checks(
    scenario: Scenario,
    reply: str,
    calls: list[dict[str, Any]],
) -> list[CheckResult]:
    checks: list[CheckResult] = []
    if not reply.strip():
        checks.append(_check("reply_not_empty", False, "empty reply"))
        return checks

    checks.append(_check("reply_not_empty", True))

    call_names = [str(call.get("name")) for call in calls]

    if scenario.no_tool_calls:
        checks.append(
            _check(
                "no_tool_calls",
                not call_names,
                f"called {call_names}" if call_names else "",
            )
        )

    for required in scenario.required_tools:
        checks.append(
            _check(
                f"required_tool:{required}",
                required in call_names,
                f"called {call_names}" if required not in call_names else "",
            )
        )

    if len(scenario.required_tools) > 1:
        positions = []
        for required in scenario.required_tools:
            positions.append(call_names.index(required) if required in call_names else -1)
        ordered = all(pos >= 0 for pos in positions) and positions == sorted(positions)
        checks.append(
            _check(
                "required_tool_order",
                ordered,
                f"expected order {list(scenario.required_tools)}, got {call_names}",
            )
        )

    for forbidden in scenario.forbidden_tools:
        checks.append(
            _check(
                f"forbidden_tool:{forbidden}",
                forbidden not in call_names,
                f"called forbidden {forbidden}: {call_names}" if forbidden in call_names else "",
            )
        )

    for label, pattern in COMMON_FORBIDDEN:
        found = re.search(pattern, reply)
        checks.append(
            _check(
                f"forbidden:{label}",
                found is None,
                f"matched {found.group(0)!r}" if found else "",
            )
        )

    for index, pattern in enumerate(scenario.must_match):
        found = re.search(pattern, reply)
        checks.append(
            _check(
                f"must_match:{index}",
                found is not None,
                f"missing /{pattern}/" if found is None else "",
            )
        )

    if scenario.must_match_any:
        found_any = None
        for pattern in scenario.must_match_any:
            found_any = re.search(pattern, reply)
            if found_any is not None:
                break
        checks.append(
            _check(
                "must_match_any",
                found_any is not None,
                f"none of {list(scenario.must_match_any)}" if found_any is None else "",
            )
        )

    for index, pattern in enumerate(scenario.must_not_match):
        found = re.search(pattern, reply)
        checks.append(
            _check(
                f"must_not_match:{index}",
                found is None,
                f"matched {found.group(0)!r}" if found else "",
            )
        )

    paragraphs = [part.strip() for part in re.split(r"\n\s*\n", reply) if part.strip()]
    checks.append(
        _check(
            "max_paragraphs",
            len(paragraphs) <= scenario.max_paragraphs,
            f"{len(paragraphs)} paragraphs > {scenario.max_paragraphs}",
        )
    )

    non_empty_lines = [line for line in reply.splitlines() if line.strip()]
    checks.append(
        _check(
            "max_lines",
            len(non_empty_lines) <= scenario.max_lines,
            f"{len(non_empty_lines)} lines > {scenario.max_lines}",
        )
    )

    return checks


JUDGE_SYSTEM_PROMPT = """You are grading a Telegram surf bot's reply for persona and language.

The bot is João Frango, the Brazilian Portuguese dub persona of Chicken Joe from
Surf's Up: a calm, warm, optimistic, slightly goofy beach rooster from the
Pantanal. He speaks natural Brazilian Portuguese (or the user's language), calls
people "mano"/"parceiro", is never corporate or assistant-like, never hypes,
never dumps structured reports, and never stacks catchphrases. He can be laid
back and funny while still being precise about surf facts.

Score only what this rubric asks. Facts, tool calls and length are checked
elsewhere. Return ONLY a JSON object with exactly these keys:
{
  "language_ok": true/false,
  "persona_score": 0-5,
  "assistant_ese": true/false,
  "notes": "short reason, max 40 words"
}

persona_score:
5 = unmistakably João Frango; natural, warm, Brazilian, specific voice; no assistant tone.
4 = clearly in character and natural, one small generic or strained phrase.
3 = friendly and readable but generic; sounds like a translated chill assistant.
2 = mostly assistant/robotic or wrong register (PT-PT, Spanish, stiff translation).
1 = corporate assistant; persona absent.
0 = breaks character, wrong language, or refuses in a robotic way.

language_ok: reply uses the expected language (Brazilian Portuguese for pt-BR;
English for en), is natural in that language, and does not randomly mix another
language. "pt-BR" means Brazilian Portuguese, not European Portuguese or Spanish.
English surf/rating terms (swell, offshore, good, epic, flat) inside PT-BR, or
occasional "mano" inside English, are character flavor and do not fail language.
assistant_ese: true ONLY if it contains explicit corporate/chatbot phrasing such
as "Como posso ajudar?", "Aqui estão as condições", "Vou verificar", "Posso ajudar
com mais alguma coisa", or English equivalents. A technical or data-heavy answer,
saying "confiança alta", asking a friendly follow-up question, or being brief is
NOT assistant-ese by itself; lower persona_score for those instead. A data dump
reciting many JSON fields (period, direction, temperatures, factors) or saying
"confiança alta" reads like a report and should lower persona_score. Using the
tool's rating term (`good`, `epic`, `flat`) is correct and should not lower
persona_score by itself.
"""


def _extract_json(text: str) -> dict[str, Any]:
    text = text.strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        return json.loads(text[start : end + 1])
    raise ValueError(f"judge did not return JSON: {text[:300]!r}")


def judge_reply(
    *,
    client: OpenAI,
    judge_model: str,
    scenario: Scenario,
    reply: str,
) -> JudgeVerdict:
    user_prompt = (
        f"Scenario: {scenario.description}\n"
        f"Persona notes for this case: {scenario.persona_notes or 'none'}\n"
        f"Expected response language: {scenario.expected_language}\n"
        f"User message(s):\n" + "\n---\n".join(scenario.messages) + "\n\nAssistant reply:\n" + reply
    )
    kwargs: dict[str, Any] = {
        "model": judge_model,
        "messages": [
            {"role": "system", "content": JUDGE_SYSTEM_PROMPT},
            {"role": "user", "content": user_prompt},
        ],
        "temperature": 0,
        "max_tokens": 300,
    }
    last_error: Exception | None = None
    response = None
    for use_json_mode in (True, False):
        try:
            call_kwargs = dict(kwargs)
            if use_json_mode:
                call_kwargs["response_format"] = {"type": "json_object"}
            response = client.chat.completions.create(**call_kwargs)
            break
        except Exception as exc:
            # Some OpenRouter models reject response_format; also catch quota/network
            # errors so one failed judge call does not abort the whole eval run.
            last_error = exc
    if response is None:
        return JudgeVerdict(
            language_ok=False,
            persona_score=0,
            assistant_ese=False,
            notes="",
            raw_error=f"{type(last_error).__name__}: {last_error}",
        )
    content = (response.choices[0].message.content or "").strip()
    try:
        data = _extract_json(content)
        return JudgeVerdict(
            language_ok=bool(data.get("language_ok", False)),
            persona_score=max(0, min(5, int(data.get("persona_score", 0)))),
            assistant_ese=bool(data.get("assistant_ese", False)),
            notes=str(data.get("notes", "")),
        )
    except Exception as exc:
        return JudgeVerdict(
            language_ok=False,
            persona_score=0,
            assistant_ese=False,
            notes="",
            raw_error=f"{type(exc).__name__}: {exc}",
        )


def make_judge_client() -> OpenAI:
    api_key = os.getenv("OPENROUTER_API_KEY")
    if not api_key:
        raise RuntimeError("OPENROUTER_API_KEY is required to run evals")
    base_url = os.getenv("EVAL_OPENROUTER_BASE_URL", "https://openrouter.ai/api/v1")
    return OpenAI(api_key=api_key, base_url=base_url)
