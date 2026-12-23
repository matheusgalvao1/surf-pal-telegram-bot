# João Frango behavioral evals

`uv run pytest` checks deterministic code paths and prompt guardrail strings. It
cannot tell whether a model actually sounds like João Frango, calls the right
surf-pal tools, or swaps cleanly to another OpenRouter slug. These evals run the
real Strands agent and skill against deterministic fake surf-pal tools and score
each reply with a separate judge model.

No Stormglass, Open-Meteo or OpenStreetMap request is made; only the candidate and
judge LLM calls cost tokens. Reports are written to `evals/results/` (git-ignored).

## Run

```sh
# Loads .env automatically unless EVAL_ENV_FILE points elsewhere.
uv run python -m evals.run --models deepseek/deepseek-v4.1-flash-1017 \
  --judge-model openai/gpt-4.1-mini --trials 2

# Compare models in one report.
uv run python -m evals.run \
  --models deepseek/deepseek-v4.1-flash-1017,anthropic/claude-sonnet-4.5 \
  --judge-model openai/gpt-4.1-mini --trials 2

# Fast single-scenario check while editing the prompt.
uv run python -m evals.run --scenarios good_forecast,english_forecast --trials 1
```

Environment:

- `OPENROUTER_API_KEY` — required for candidate and judge calls.
- `EVAL_MODELS` / `MODEL_ID` — default candidate list.
- `EVAL_JUDGE_MODEL` — judge slug (default `openai/gpt-4.1-mini`); pin it and use a
  model different from the candidate when possible.
- `EVAL_ENV_FILE` — optional path to the env file loaded at startup.
- `MODEL_TEMPERATURE`, `MODEL_MAX_TOKENS` — production sampling settings.

`--allow-fail` exits 0 even when the gate fails, useful for exploratory runs.

## What is scored

Deterministic checks (must pass 100%):

- required/forbidden tools and ordering, and no unnecessary tools
- exact facts/patterns expected from the scenario tool payloads
- no tool narration, markdown headings/tables/code blocks, raw JSON starts or
  known assistant-ese phrases
- max 3 paragraphs and the scenario's line budget
- expected PT-BR / English language and persona score from the LLM judge

The LLM judge scores:

- `persona_score` 0–5: 5 unmistakably João Frango; 4 in character with a small
  generic slip; 3 friendly but generic/translated chill assistant; 2 robotic or
  wrong register; 1 corporate assistant; 0 breaks character/wrong language.
- `language_ok`: answer uses the expected language naturally.
- `assistant_ese`: explicit corporate/chatbot phrasing only (technical detail or
  a friendly follow-up is not assistant-ese; those affect `persona_score`).

Gate defaults: every hard check passes, every language check passes, no
`assistant_ese` flags, each scenario meets `min_persona_score` (4), and persona
average is ≥ 4.2 (`--min-persona-avg`).

## Scenarios

The suite in `evals/scenarios.py` currently covers 17 cases:

- greeting without a saved spot; surf question without a location
- good forecast, epic 9.6 forecast without hype, flat day, low-confidence spread,
  stale fallback, provider error, exhausted quota
- clock question with and without a saved spot
- sunrise (astronomy) and tide extremes
- new-beach workflow (`find_spot` → `describe_spot` → `save_spot`)
- English forecast and English no-spot time question (language mirroring)
- prompt-injection attempt to break character

`evals/fake_surf_pal.py` mirrors the 13 surf-pal tool names/schemas plus the
profile-scoped `get_local_time` tool, and records every call for assertions.

## When to run

Run before merging changes to `prompt/system.md`, `src/surf_pal_bot/plugins.py`,
`skills/surf-pal/`, tool schemas or `MODEL_ID`. For a model swap, run trials ≥ 2
and compare both the gate result and the persona average/failures; a model can pass
facts while still sounding like a generic assistant. Treat production failures as
new scenarios so the suite grows from real regressions.
