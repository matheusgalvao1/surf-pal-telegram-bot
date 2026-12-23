# AGENTS.md — surf-pal-telegram-bot

## What this repo is

A Telegram bot built on Strands Agents, the vendored `surf-pal` skill and the
`surf-pal` MCP server. Persona/house rules live in `prompt/system.md`; runtime
glue is in `src/surf_pal_bot/`. `evals/` is a separate behavioral eval harness
that uses fake surf-pal tools plus an LLM judge (real model calls cost money).

## Commands

```sh
uv run pytest -q
uvx ruff check .
uvx ruff format --check .
uv run python -m evals.run --help
```

## Model cost policy (mandatory — applies to evals, judges, subagents, any paid call)

- **Before any paid LLM/model API request, look up current pricing and estimate
  the worst-case run cost.** Include candidate, judge, retry and subagent models.
- **Hard ceiling: $2.00 USD per 1,000,000 tokens** (input or output). If a model
  is priced higher, stop and ask the user for explicit approval in the current
  conversation before making requests. Never self-approve an expensive model;
  use the cheapest model that meets the task.
- `evals/run.py` fetches OpenRouter `/models` pricing before creating clients
  and refuses models above the ceiling (default `--max-price-per-million 2.0`).
  Only pass `--approve-expensive-models` after the user explicitly approves the
  cost in this conversation. Never bypass the check.
- Prefer cheap models and small scenario/trial subsets first; report the
  estimated cost before running a large sweep. If pricing lookup fails, stop
  unless the user explicitly approved the expensive models.
- If a provider key/quota limit is hit, stop and report it; do not silently
  switch keys or providers.

## Behavior and documentation

- `prompt/system.md` defines the João Frango persona and non-negotiable rules.
- `src/surf_pal_bot/plugins.py` keeps the final language/persona reminder after
  `AgentSkills` injects the skill listing.
- When changing persona, skill, tool schemas or `MODEL_ID`, run the evals in
  `evals/README.md` on a cheap model first and update tests/docs in the same
  change.
- The shipped `skills/surf-pal/` directory is vendored from the surf-pal repo via
  `scripts/sync-skill.sh`; do not hand-edit it without syncing the source.
