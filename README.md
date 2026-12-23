# Surf Pal on Telegram

<p align="center">
  <img src="docs/chicken-joe.jpg" alt="Chicken Joe, a rooster, surfing a wave" width="460">
</p>

A Telegram bot for surf forecasts, built on [Strands Agents](https://strandsagents.com)
and the [`surf-pal`](https://pypi.org/project/surf-pal/) MCP server. Runs on Fly.io
behind a webhook, so the machine sleeps between messages instead of polling
around the clock.

**Try it on Telegram:** [@surf_pal_bot](https://t.me/surf_pal_bot)

## Run locally

Requires [uv](https://docs.astral.sh/uv/) and Python 3.12+.

```sh
cp .env.example .env    # fill in the required values
uv sync
uv run surf-pal-bot
```

| Variable | Required? | Where to get it |
| --- | --- | --- |
| `TELEGRAM_BOT_TOKEN` | yes | [@BotFather](https://t.me/BotFather) → `/newbot` |
| `TELEGRAM_ACCESS_MODE` | optional; default `open` | `open` auto-provisions private chats; `allowlist` is an emergency lockdown |
| `TELEGRAM_ADMIN_USER_IDS` | recommended | comma-separated ids allowed to use `/stats`, `/block`, `/unblock` |
| `TELEGRAM_ALLOWED_USER_IDS` | only in `allowlist` mode | message the bot; if denied, the reply shows your id |
| `OPENROUTER_API_KEY` | yes | <https://openrouter.ai/keys> |
| `SURF_PAL_PROVIDER` | optional; default `stormglass` | set `openmeteo` for keyless forecasts |
| `STORMGLASS_API_KEY` | only for Stormglass | <https://stormglass.io> (free tier) |
| `SURF_PAL_UNITS` | optional; Telegram default `metric` | `metric`, `imperial` or `surf` |
| `SURF_PAL_CONTACT_EMAIL` | recommended for OSM | contact address appended to the geocoder User-Agent |
| `SURF_PAL_DAILY_CALL_BUDGET` | optional; default `9000` quota units | daily local Open-Meteo reservation cap; `0` disables |

`MODEL_ID` is any slug from <https://openrouter.ai/models>. With
`SURF_PAL_PROVIDER=openmeteo`, no forecast API key is needed; Surf Pal uses
Open-Meteo's keyless 10,000 quota units/day tier with a 7-day horizon, with
local reservations capped by `SURF_PAL_DAILY_CALL_BUDGET` (default 9000).
Telegram replies default to metric units (m, m/s, °C) and derive each break's
local timezone from its coordinates. There is no global default timezone: a new
user has no local clock or `Current time` block until they name and save a spot.
If they ask the time or surf before that, the bot asks where they are interested
in first.

## Deploy

```sh
fly launch --no-deploy --copy-config --name surf-pal-bot
fly volumes create surf_pal_data --size 1 --region gru
fly secrets set \
  TELEGRAM_BOT_TOKEN=... \
  TELEGRAM_ACCESS_MODE=open \
  TELEGRAM_ADMIN_USER_IDS=... \
  OPENROUTER_API_KEY=... \
  WEBHOOK_SECRET=$(openssl rand -hex 32) \
  SURF_PAL_PROVIDER=openmeteo \
  SURF_PAL_UNITS=metric
# For Stormglass instead, set SURF_PAL_PROVIDER=stormglass and add STORMGLASS_API_KEY=...
fly deploy
```

`WEBHOOK_SECRET` is what switches the bot from long polling to a webhook, and it
is the only thing guarding the public `/tg` route: Telegram echoes it back on
every call, and anything else gets a 403. Leave it unset locally and the bot
polls, which needs no public URL — but on Fly it refuses to boot without one,
because an autostopping machine cannot poll.

The volume at `/data` holds forecast snapshots, saved breaks, SQLite user/usage
state and chat history. Without it, every deploy re-spends a forecast request
per spot. Open mode auto-provisions any private-chat Telegram user; commands
like `/start`, `/reset`, `/delete`, `/privacy`, `/about` and the admin commands
`/stats`, `/block`, `/unblock` are covered by the same admission check. Group
chats are ignored. If abuse appears, switch `TELEGRAM_ACCESS_MODE=allowlist` and
set `TELEGRAM_ALLOWED_USER_IDS`. Bot replies and the Telegram command menu are
in Brazilian Portuguese; the model defaults to Brazilian Portuguese and replies
in other languages when the user writes in them.

## Cost

`min_machines_running = 0` keeps the machine stopped whenever the proxy has seen
no traffic for a while, and Fly starts it again when Telegram posts an update.
Idle cost is the 1 GB volume and the image — a few cents a month; you pay for the
minutes you spend talking to it.

Measured on this app: it stops about **4–5 minutes** after the last request, and
the first message after that takes around **20 seconds** to show signs of life —
~2 s to boot (spawning the MCP server) plus the proxy retrying while the port
comes up. That is the price of sleeping; a machine kept running answers in ~2 s.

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
- One conversation per Telegram user, pruned at startup and every 12 hours
  while the machine is warm once it has been idle for `SESSION_MAX_AGE_DAYS`
  (7). The model sees the last `CONTEXT_WINDOW_MESSAGES` messages (40 ≈ 10
  exchanges by default, to keep open-access costs bounded).
- The per-turn clock is computed from the user's default saved spot coordinates;
  profiles without a spot get no clock and are prompted to ask where the user is
  interested in. A profile-scoped `get_local_time` tool can resolve the clock
  after a spot is saved in the same turn. No global fallback timezone is passed
  to the bot or the MCP subprocess.
- Open-access safeguards: per-user burst token bucket, per-user and whole-bot
  daily message caps, input-length limit, one active plus bounded queued turn
  per user, a bounded global concurrency queue, and a durable `pending_updates`
  inbox. Accepted private updates are persisted before the 200 ack, processed
  by one bounded consumer, and replayed after a crash or transient Telegram
  failure; `/tg` returns 503 when the backlog is full or during shutdown.
  Completed update ids are retained for the redelivery window and `/delete`
  purges that user's pending updates and invalidates older turns. Open-Meteo
  usage is reserved in local quota units against `SURF_PAL_DAILY_CALL_BUDGET`
  at the provider boundary. All are environment-tunable (see `.env.example`);
  `/stats` for admins shows today's messages and tokens.
- One machine only — file-based sessions, SQLite state and a single volume
  don't scale sideways.

## Quota and providers

`SURF_PAL_PROVIDER` selects the forecast backend:

- **Open-Meteo** (`openmeteo`, keyless): 10,000 quota units/day on the free
  tier, 7-day horizon. A normal uncached forecast makes two HTTP requests
  (marine + weather) but reserves three local quota units because the marine
  request has more than 10 variables; `SURF_PAL_DAILY_CALL_BUDGET=9000` reserves
  local units below the allowance and serves cache hits even when exhausted.
  Supports forecasts, modelled sea level, derived tide extremes, sunrise/sunset
  and land elevation; no `fetch_point_data`, tide stations or moon phases.
- **Stormglass** (`stormglass`, default): 10 requests/day on the free tier and a
  15-day horizon. Supports station tides, raw point data, moon phases and
  bathymetry.

Surf Pal caches each spot snapshot for 3 hours (with a 48-hour stale fallback),
so repeat questions about the same break are free. Saved spots and default
breaks are scoped per Telegram user under `/data/profiles/<user_id>/spots.json`;
the bot injects the authenticated user id and never lets the model choose a
profile. Legacy `/data/spots.json` is merged atomically once into the explicit
`TELEGRAM_LEGACY_SPOTS_OWNER_ID` profile (conflicting keys stop the migration
rather than overwrite), then removed after verification; a durable marker
prevents deleted spots from being restored. Forecast data comes from the selected provider
(Open-Meteo data is CC BY 4.0); place lookups use OpenStreetMap/Nominatim.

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
to pick up changes. [`src/surf_pal_bot/plugins.py`](src/surf_pal_bot/plugins.py)
keeps the final language/persona reminder after the skill-list block that
`AgentSkills` appends at invocation time.

### Behavioral evals

Character and tool-use behavior is evaluated separately from unit tests, through
the real Strands agent plus fake surf-pal tools (no forecast provider or OSM
calls) and an LLM judge. Use them before changing the persona prompt, the skill,
tool schemas or `MODEL_ID`:

```sh
uv run python -m evals.run --models deepseek/deepseek-v4.1-flash-1017 \
  --judge-model openai/gpt-4.1-mini --trials 2
```

The runner prints per-model pass/fail, writes full replies and judgments to
`evals/results/latest.json` (git-ignored), and exits non-zero unless every hard
check passes, every reply matches the expected language, no assistant-ese is
flagged, each scenario meets its persona minimum and the average persona score is
≥ 4.2. It also enforces a **$2/1M-token ceiling** for candidate and judge models
before any paid request; a more expensive model requires the user's explicit
approval and `--approve-expensive-models`. See [`AGENTS.md`](AGENTS.md) and
[`evals/README.md`](evals/README.md) for details.

`/reset` clears a conversation. The skill is vendored from the surf-pal repo
because the container must be self-contained.
