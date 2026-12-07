# Agent harness research — surf-pal on Telegram, deployed to Fly.io

Date: 2026-12-07

## What we are actually building

Not a generic chatbot. The constraints are narrow and they decide the framework:

| Constraint | Consequence |
| --- | --- |
| `surf-pal` is an MCP server speaking **stdio**, launched as `uvx surf-pal` | The agent must spawn and keep a **long-lived subprocess**, not reconnect per message |
| `surf-pal` ships an **agentskills.io skill** (`SKILL.md` + `references/*.md`) | Ideally the harness loads that skill as-is, not as a hand-pasted prompt |
| Telegram = **multi-turn per chat**, many chats | Need per-chat conversation state that survives a redeploy |
| **Fly.io**, one small always-on machine, long polling | Plain container, no cloud-specific runtime, no ingress needed |
| Stormglass free tier = **10 requests/day**, shared | Quota discipline is a product constraint, not an afterthought |
| The skill's core rule: *never answer conditions from memory* | Model tool-use discipline > model size for this workload |

## Comparison against those constraints

| | OpenAI Agents SDK | Google ADK | Strands Agents |
| --- | --- | --- | --- |
| MCP over stdio | `MCPServerStdio` + `MCPServerManager`, spawn-once | `McpToolset` + `StdioConnectionParams`; must be built **synchronously** in production | `MCPClient(lambda: stdio_client(...))`, context-managed, long-lived |
| Native skill loading | **No** — paste `SKILL.md` into `instructions` | **No** — same, or wrap as an `AgentTool` | **Yes** — `AgentSkills` plugin, agentskills.io spec, progressive disclosure, lists `references/` |
| Per-chat memory | `SQLiteSession` / `SQLAlchemy` / `Redis` / Conversations API | `SessionService` (memory, DB, Vertex) | `SessionManager` (file/S3) + `agent.state` |
| Model freedom | OpenAI-first, others via `base_url` or a LiteLLM adapter | Gemini-first, others via LiteLLM | First-class Bedrock / Anthropic / OpenAI / Google / Ollama / LiteLLM |
| Telegram | none built in — bring `aiogram`/`ptb` | none built in | none built in |
| Fly.io fit | plain container, zero friction | container works, but the paved path is Cloud Run / Agent Engine | plain container, zero friction |
| Observability | tracing dashboard, clean run tree | Cloud Trace, `adk eval`, `adk web` | OpenTelemetry, hooks, evals SDK |
| Ops controls for a chat bot | basic | platform-level | turn limits, token budgets, cancellation, stop reasons built in |
| Ceremony for *this* app | low | highest | low |
| Fit for surf-pal | 4 / 5 | 2 / 5 | 5 / 5 |

## Recommendation: **Strands Agents (Python)**

1. **The skill is already in the format Strands loads natively.** `AgentSkills(skills="./skills/")` injects only `name` + `description` into the system prompt (~100 tokens), then returns the full `SKILL.md` on a tool call, plus a listing of `references/*.md`. That is exactly the progressive disclosure this skill was written for. With the other two you re-implement it by hand and it goes stale.
2. **MCP stdio is a first-class, long-lived client.** One `MCPClient` opened at startup, tools passed to every turn. That matches `uvx surf-pal` and a Fly machine that stays up.
3. **Model freedom is real, not a shim.** The skill's worst failure mode is a confident answer from memory. Model choice matters. You can run Claude Sonnet for tool-use discipline and drop to a cheap model for cost, by changing one env var.
4. **Lifecycle controls are built in** — max turns, token budget, cancellation. A Telegram bot gets spammed; you want a hard stop.
5. **Nothing about it requires AWS.** It is an in-process SDK. Bedrock/AgentCore are optional.

### Why not Google ADK

It is a platform framework: Cloud Run / Agent Engine deployment, `adk web`, `adk eval`, Gemini-first. On Fly.io with a non-Gemini model you carry all the ceremony and use none of the value. The MCP toolset has a production gotcha (must be constructed synchronously in `agent.py`) that costs a debugging session for no benefit here.

### Why not the OpenAI Agents SDK (close second)

Its sessions and MCP manager are the cleanest of the three, and the docs/examples are the best. If you are going to run an OpenAI-compatible model anyway and want the smallest possible codebase, it is a defensible pick — you would just paste the skill into `instructions` and lose progressive disclosure. It falls behind only on native skills and on how strongly it nudges you toward the OpenAI Responses API.

### The fourth option, for completeness

**Claude Agent SDK** has the highest skill fidelity (the skill is Claude-authored, skills and MCP are native). But it drags the Claude Code runtime into the container, is Anthropic-billing-only, and is built for coding agents — too much machinery for a surf bot.

## Target architecture

```
Telegram  ──long poll──▶  aiogram dispatcher
                             │  per-chat asyncio.Lock + global semaphore
                             ▼
                          Strands Agent
                             ├── AgentSkills(skills="./skills/")     ← surf-pal skill
                             ├── read_file tool scoped to ./skills/  ← references/*.md
                             ├── MCPClient(uvx surf-pal)             ← spawned once at boot
                             ├── FileSessionManager("/data/sessions")
                             └── system prompt: tone, brevity, "reply for a phone at the beach"
                             ▼
                          reply (HTML, chunked to Telegram's 4096 chars)
```

### Fly.io shape

- **Long polling**, not webhooks: no public port, no TLS, no proxy config. Outbound only.
- One machine, `min_machines_running = 1`. SQLite sessions + a single volume + polling ⇒ **no horizontal scaling**; `fly scale count 1` is a hard requirement, not a tuning knob.
- One volume mounted at `/data`:
  - `SURF_PAL_CACHE_DIR=/data/cache` — forecast snapshots survive restarts (each restart otherwise burns a Stormglass credit)
  - `SURF_PAL_SPOTS_FILE=/data/spots.json` — saved breaks persist
  - `/data/sessions` — conversation history
- Image installs `surf-pal` at build time (`uv tool install surf-pal`), then spawns the binary. No runtime PyPI fetch, no cold-start network dependency.
- Secrets: `TELEGRAM_BOT_TOKEN`, `STORMGLASS_API_KEY`, model key.

### Decisions that need your call

1. **Single-user or multi-user?** Stormglass free tier is 10 requests/day across the *whole* bot. Single-user (Telegram user allowlist) makes that comfortable. Multi-user needs either a paid Stormglass plan or a hard per-user quota guard built on `check_api_key`.
2. **Model.** Claude Sonnet for tool-use discipline, or a cheaper OpenAI-compatible model to keep cost near zero.
