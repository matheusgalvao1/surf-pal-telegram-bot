# Surf Pal on Telegram

<p align="center">
  <img src="docs/chicken-joe.jpg" alt="Chicken Joe, a rooster, surfing a wave" width="780">
</p>

A Telegram bot for surf forecasts, built on [Strands Agents](https://strandsagents.com)
and the [`surf-pal`](https://pypi.org/project/surf-pal/) MCP server. Runs on Fly.io
as one always-on machine using long polling.

```
you: is it worth paddling out at itacoatiara this afternoon?
bot: 7.4/10, good. Best window 15:00–18:00: 3–4 ft, 11 s from the SSE, light
     offshore. Confidence is medium, so the size could land either side of that.
```

## Run locally

Requires [uv](https://docs.astral.sh/uv/) and Python 3.12+.

```sh
cp .env.example .env    # fill in the four required values
uv sync
uv run surf-pal-bot
```

| Variable | Where to get it |
| --- | --- |
| `TELEGRAM_BOT_TOKEN` | [@BotFather](https://t.me/BotFather) → `/newbot` |
| `TELEGRAM_ALLOWED_USER_IDS` | send `/whoami` to your bot |
| `OPENROUTER_API_KEY` | <https://openrouter.ai/keys> |
| `STORMGLASS_API_KEY` | <https://stormglass.io> (free tier) |

`MODEL_ID` is any slug from <https://openrouter.ai/models>.

## Deploy

```sh
fly launch --no-deploy --copy-config --name surf-pal-bot
fly volumes create surf_pal_data --size 1 --region gru
fly secrets set \
  TELEGRAM_BOT_TOKEN=... \
  TELEGRAM_ALLOWED_USER_IDS=... \
  OPENROUTER_API_KEY=... \
  STORMGLASS_API_KEY=...
fly deploy
```

The volume at `/data` holds forecast snapshots, saved breaks and chat history.
Without it, every deploy re-spends a Stormglass credit per spot. The bot refuses
to boot on Fly with an empty allowlist.

## How it works

```
Telegram ──long poll──▶ aiogram ──▶ Strands agent
                                     ├── AgentSkills("./skills")     surf-pal skill, loaded on demand
                                     ├── read_skill_reference()      references/*.md, nothing else
                                     ├── MCPClient(surf-pal)         13 tools over stdio
                                     └── FileSessionManager          per-user history
```

- One MCP subprocess for the process lifetime; a fresh agent per message, with
  history restored from disk.
- One conversation per Telegram user, pruned at startup once it has been idle
  for `SESSION_MAX_AGE_DAYS` (7). The model sees the last
  `CONTEXT_WINDOW_MESSAGES` messages (100 ≈ 25 exchanges).
- No `[http_service]`: outbound polling only, nothing publicly reachable.
- One machine only — file-based sessions and long polling don't scale sideways.

## Quota

Stormglass free tier is 10 requests/day for the *whole bot*. Surf Pal fetches 240
hours at once and reuses the snapshot for 3 hours, so a normal day costs one or
two requests per break. This is a single-user bot by design.

## Development

```sh
uv run pytest
uv run ruff check .
./scripts/sync-skill.sh    # re-copy the skill from a local surf-pal checkout
```

The persona and house rules live in [`prompt/system.md`](prompt/system.md) —
edit markdown, not Python. It is read once at startup, so restart (or redeploy)
to pick up changes.

`/reset` clears a conversation. The skill is vendored from the surf-pal repo
because the container must be self-contained.
