---
name: surf-pal
description: 'Answer surf questions with the surf-pal MCP server: is it worth paddling out, which day and window are best, tide and daylight, and saving a break by name. Use when the user asks about surf conditions, waves, swell, wind, water temperature or tides, including a bare "should I surf?" or a beach name with no coordinates. Never answer conditions from memory.'
license: MIT
compatibility: 'Requires the surf-pal MCP server connected over stdio and either a keyless Open-Meteo endpoint or a Stormglass API key (free tier). Network access is needed for the forecast provider; OpenStreetMap lookups are optional and can be disabled, leaving saved spots usable offline.'
---

# Surf Pal

Turn a surf question into a decision someone can act on. The `surf-pal` MCP server
supplies the data and the score; this skill supplies the workflow and the judgment
about what to trust and how to say it.

## Before answering

- Clients often prefix tool names with the server (`surf_pal_`, `mcp__surf_pal__`).
  Match on the suffix.
- If no surf tools are available, say so and point to the server's README. Do not
  estimate conditions from general knowledge.
- Every number you quote must come from a tool reply in this conversation. Surf
  conditions are not something to recall or infer from a beach's reputation.
- Never invent coordinates. A beach name goes through `find_spot` first.

## References

Read these when the summary here is not enough. Paths are relative to this file.

- `references/forecast-reading.md` — every field, the rating and confidence bands,
  and how to phrase uncertainty.
- `references/quota-and-caching.md` — the exact cost model, stale fallback, and
  what to say when the quota is gone.
- `references/troubleshooting.md` — ambiguous names, inland points, missing
  orientation, failed calls, tides, time and units.

## Choose the entry point

| The user… | Start with |
| --- | --- |
| has a saved break or a default | `list_spots` if you don't know it, then `surf_forecast` |
| names a new beach | `find_spot` → confirm → `describe_spot` → `save_spot` |
| gives coordinates only | `describe_spot`, so the break has a name and orientation |
| asks about tides | `tide_extremes` |
| asks about light or moon | `astronomy` |
| wants a parameter the forecast lacks | `fetch_point_data`, not a guess |

## A new beach takes four steps

1. **Find it.** `find_spot(query)`. If several candidates come back, ask which one
   — the names, regions and kinds are there to disambiguate a beach from a
   neighbourhood. If `found` is false, ask for a nearby town or country; do not
   fall back to remembered coordinates.
2. **Describe it.** `describe_spot(lat, lng, name=<the name the user confirmed>)`.
   It proposes the facing direction and offshore wind from coastline geometry.
   Treat `orientation` as a proposal: when `confidence` is `low` or `medium`, say
   so and ask the user to confirm or correct it. A note about the point being far
   from the coastline means the coordinates may be inland — prefer a beach
   candidate over a district.
3. **Save it.** `save_spot` with that proposal, plus any ideal size the user
   mentions. Pass `make_default=true` only when they want it to be their usual
   break.
4. **Forecast it.** `surf_forecast(spot=<name>)`.

`find_spot` and `describe_spot` use OpenStreetMap and cost no forecast quota.

## Reading the reply

Lead with the decision, then the evidence:

- `score` (0-10) and `rating` are computed for *this* break, from its facing
  direction, wind relation, swell alignment and ideal size. Say them plainly
  ("7.2/10, good") instead of reciting the factor list.
- `summary.best_window` is the honest answer to "when should I go". Give its day,
  local hours and mean score before discussing individual rows.
- `confidence` reflects how much the models disagree; it is absent when the
  provider returns only one model (Open-Meteo). When it is `low`, say the
  forecast is uncertain and quote the range from `model_spread`, not a single
  number.
- Check `data.stale`. If true, the API was unavailable or out of quota and this is
  an older snapshot: say how old (`age_minutes`) and that it is not current. When
  `data.cached` is true and the data is not stale, still say when it was fetched
  ("as of 08:00") — two hours of age matters at dawn.
- If the spot has no `facing_degrees`, the wind and swell judgement is limited.
  Say that rather than asserting "offshore".
- Quote units and local times exactly as returned. Do not silently convert.

## Shape of the answer

Use this order; it survives being read on a phone at the beach:

1. **Verdict** — score/rating and the one-line reason.
2. **Best window** — day, local hours, and what the swell and wind do there.
3. **Caveats** — confidence, stale data, missing orientation, tide if asked.

## Quota discipline

The budget depends on the configured provider: the free Stormglass tier is **10
requests per day**, while keyless Open-Meteo allows **10,000 calls per day** (a
forecast fetch uses 2 calls). Both cache snapshots for 3 hours, so a repeat
question about the same break is free:

- A `surf_forecast` call is free when a snapshot less than 3 hours old covers the
  window. Asking for another day, a tighter window or an hourly interval is local
  slicing, not a new request.
- Unless the host disabled it with `SURF_PAL_ALLOW_REFRESH=0`, `refresh=true`
  spends a request (2 calls on Open-Meteo); use it only when the user asks for the
  newest run and confirm the budget first. When disabled, it is ignored and
  behaves as a normal cache lookup.
- A cached answer may report `quota: null` because the `quota` block comes from
  the API response, and a cache hit made none. On Open-Meteo it is always `null`.
  Call `check_api_key` when you need the real number; it is free.
- `tide_extremes`, `tide_sea_level` and `astronomy` are cached on disk (fresh for
  3 h, 3 h and 24 h respectively; stale fallback up to 48 h or 7 days). A repeat
  call inside those windows costs no request. `get_elevation` is uncached and
  costs one; `fetch_point_data` costs one and is Stormglass-only.
- If `quota.remaining` is 0 on Stormglass, work from the snapshot, mention the
  00:00 UTC reset, and never retry in a loop. On Open-Meteo a 429 is rate limiting:
  the client retries with bounded backoff, honors `Retry-After`, then cools down
  and uses stale cache; do not retry in a hot loop either. A host-configured
  `SURF_PAL_DAILY_CALL_BUDGET` exhaustion means cached results still work but
  upstream calls wait for the 00:00 UTC reset.

## Pitfalls

- A place name can match a neighbourhood or a street. Prefer the beach candidate,
  and if both appear, show the user the difference instead of choosing silently.
- "Today" and "tomorrow" are read in the resolved spot timezone (offline land
  lookup from its coordinates; open water falls back to `SURF_PAL_TIMEZONE`). If
  the user is elsewhere, pass `timezone` explicitly.
- Relative hours/minutes add in UTC, while days/weeks follow local calendar days
  across DST. A naive local time in a DST gap or overlap is rejected: ask for an
  explicit UTC offset or `Z` instead of guessing.
- Do not rebuild the forecast from `fetch_point_data`; it is for extra parameters,
  not a second opinion on waves.
- Do not call `surf_forecast` repeatedly looking for a better answer. Within three
  hours the data is identical; after that it costs a request.
- Tide comes from station data on Stormglass; Open-Meteo derives `tide_extremes`
  from modelled sea level (`basis: "derived"`), which is approximate near coasts.
  Never derive high tide from a forecast row's sea-level residual.

## Example

**"How's the surf today?"** — `list_spots` if the default is unknown, then a bare
`surf_forecast()`. Reply along these lines (illustrative, not real data): "7.4/10,
good. Best window is this afternoon, 15:00-18:00: 3-4 ft, 11 s from the SSE, light
offshore. Confidence is medium, so the size could land either side of that."

**"Is Praia do Rosa worth it on Saturday?"** — `find_spot("Praia do Rosa")`, confirm
the candidate, `describe_spot` with the confirmed name, `save_spot` with the
proposal, then `surf_forecast(spot="praia-do-rosa", start="saturday", hours=12)`. If
the facing estimate comes back `low`, ask which way the beach looks before trusting
the wind call.
