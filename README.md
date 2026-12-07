# Surf Pal on Telegram

<p align="center">
  <img src="docs/chicken-joe.jpg" alt="Chicken Joe, a rooster, surfing a wave" width="460">
</p>

A Telegram bot for surf forecasts, built on [Strands Agents](https://strandsagents.com)
and the [`surf-pal`](https://pypi.org/project/surf-pal/) MCP server. Runs on Fly.io
behind a webhook, so the machine sleeps between messages instead of polling
around the clock.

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
  STORMGLASS_API_KEY=... \
  WEBHOOK_SECRET=$(openssl rand -hex 32)
fly deploy
```

`WEBHOOK_SECRET` is what switches the bot from long polling to a webhook, and it
is the only thing guarding the public `/tg` route: Telegram echoes it back on
every call, and anything else gets a 403. Leave it unset locally and the bot
polls, which needs no public URL — but on Fly it refuses to boot without one,
because an autostopping machine cannot poll.

The volume at `/data` holds forecast snapshots, saved breaks and chat history.
Without it, every deploy re-spends a Stormglass credit per spot. The bot refuses
to boot on Fly with an empty allowlist.

## Cost

`min_machines_running = 0` keeps the machine stopped whenever the proxy has seen
no traffic for a while, and Fly starts it again when Telegram posts an update.
Idle cost is the 1 GB volume and the image — a few cents a month; you pay for the
minutes you spend talking to it. The trade is a few seconds of cold start on the
first message after a quiet spell, since the MCP server has to spawn again.

## How it works

```
Telegram ──webhook──▶ Fly proxy ──▶ aiohttp ──▶ aiogram ──▶ Strands agent
                                                            ├── AgentSkills("./skills")     surf-pal skill, loaded on demand
                                                            ├── read_skill_reference()      references/*.md, nothing else
                                                            ├── MCPClient(surf-pal)         13 tools over stdio
                                                            └── FileSessionManager          per-user history
```

- One MCP subprocess for the process lifetime; a fresh agent per message, with
  history restored from disk.
- Each update is acked in milliseconds and answered in the background: a turn
  can take a minute, and Telegram re-posts anything it waits too long for.
  Retries are de-duplicated by `update_id`.
- The reply is written after that 200, so the proxy would otherwise consider the
  machine idle and stop it mid-answer. While a turn runs, the bot pings its own
  `/health` to stay awake.
- One conversation per Telegram user, pruned at startup once it has been idle
  for `SESSION_MAX_AGE_DAYS` (7) — under scale-to-zero that runs on every cold
  start, not just on deploys. The model sees the last
  `CONTEXT_WINDOW_MESSAGES` messages (100 ≈ 25 exchanges).
- One machine only — file-based sessions and a single volume don't scale
  sideways.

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

Locally the bot long-polls: `WEBHOOK_SECRET` unset means no public URL is needed.
Set it plus `WEBHOOK_BASE_URL` (or run on Fly, where `FLY_APP_NAME` supplies it)
to exercise the webhook path.

The persona and house rules live in [`prompt/system.md`](prompt/system.md) —
edit markdown, not Python. It is read once at startup, so restart (or redeploy)
to pick up changes.

`/reset` clears a conversation. The skill is vendored from the surf-pal repo
because the container must be self-contained.
