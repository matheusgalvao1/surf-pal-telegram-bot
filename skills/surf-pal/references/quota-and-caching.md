# Quota and caching

Load this before any call that might spend a credit, or when the user asks why a
forecast is not current.

## Provider budgets

| Provider | Free budget (upstream) | Forecast fetch | Horizon |
| --- | --- | --- | --- |
| Stormglass (default) | 10 requests/day, key required | 1 HTTP request | 240 h fetched (360 h max) |
| Open-Meteo | 10,000 calls/day (300k/month), keyless | 2 HTTP requests; normally 3 local quota units (marine 2 + weather 1) | 168 h |

Both use the same 3-hour snapshot TTL and 48-hour stale fallback. Open-Meteo has
no API quota block (`quota: null`), is rate-limited, and can be capped by the
host's persistent `SURF_PAL_DAILY_CALL_BUDGET`.

## Cost per call

| Call | Cost (Stormglass / Open-Meteo) |
| --- | --- |
| `surf_forecast` with a snapshot under 3 h old covering the window | 0 / 0 |
| `surf_forecast` that fetches | 1 / 2 |
| `tide_extremes`, `tide_sea_level` (fresh 3 h) | 0 cached / 1 miss |
| `astronomy` (fresh 24 h) | 0 cached / 1 miss |
| `get_elevation` | 1 / 1 |
| `fetch_point_data` | 1 / unsupported |
| `find_spot`, `describe_spot` (OSM, cached 24 h) | 0 / 0 |
| `find_tide_stations` | 0 / unsupported |
| `list_spots`, `set_default_spot`, `check_api_key` | 0 / 0 |

The Stormglass free tier is 10 requests per day, counted from 00:00 UTC, and one
forecast request carries 240 hours of every parameter and every model.

## When a forecast is free

All four must be true: the same coordinates (to 4 decimals) and `source` were
fetched before, the snapshot covers the requested window, it is less than 3 hours
old, and `refresh` is not set. The 3 hours run from the fetch, not from the last
question.

Asking for another day, a tighter window or an hourly interval inside the stored
horizon is free. These are not:

* a window past the snapshot's end,
* a different `source`,
* a coordinate even slightly different from the saved spot,
* `refresh=true` unless the host disabled it with `SURF_PAL_ALLOW_REFRESH=0`.

With `SURF_PAL_ALLOW_REFRESH=0`, `refresh=true` is ignored: it behaves as a normal
cache lookup and only fetches if no fresh snapshot covers the window.

## Other disk caches and concurrency

Tides, sea level, astronomy and OSM geocoding are cached in their own namespaces
under `SURF_PAL_CACHE_DIR`:

| Data | Fresh | Stale fallback |
| --- | --- | --- |
| `tide_extremes`, `tide_sea_level` | 3 h | 48 h |
| `astronomy` | 24 h | 7 days |
| OSM search/reverse/coastline | 24 h | 7 days |

Entries are written atomically, expire after their stale horizon, and are capped
by entry count and total size per namespace; the OSM in-memory cache is also
bounded. A broken cache directory is treated as a miss, not an error. Concurrent
identical misses are coalesced by normalized key (provider, rounded coordinates
to ~11 m, window/source/datum or output timezone, geocoder URL), so two
simultaneous calls share one upstream request. OSM requests stay globally paced to
at most one per second; cache hits, coalesced waiters and stale fallbacks do not
make extra requests.

## Open-Meteo daily call budget

A host may configure `SURF_PAL_DAILY_CALL_BUDGET` (default 9000 quota units; `0`
disables). At the Open-Meteo transport boundary, every outbound attempt including
retries reserves conservative units in `<SURF_PAL_CACHE_DIR>/openmeteo_budget.sqlite3`
for the UTC day (marine forecast 2 units, weather 1; forecast fetch normally 3
units total). Reservations use a SQLite transaction across processes and survive
restarts; if storage fails, uncached requests are rejected. When exhausted, the
tool reports `Open-Meteo daily call budget exhausted`; cached forecasts, tides,
astronomy and geocode results still work. Do not retry around it.

## Stale fallback

If the API fails (or Stormglass's quota is exhausted or Open-Meteo is in a rate
limit cooldown), a cached entry inside its stale window is served instead of an
error. Say that it is not current; a forecast snapshot stale flag appears in
`data.stale`. Beyond the stale window the server refuses instead of pretending.

Open-Meteo 429s and transient 5xx/transport failures use bounded retries with
backoff (up to 3 attempts) and honor `Retry-After` when it fits the bound; a large
`Retry-After` or exhausted retries opens a short cooldown so bursts do not hammer
the API. Do not retry in a loop yourself.

## What the reply tells you

* `requests_used`: 1 or 2 if this call fetched (2 on Open-Meteo), 0 if it sliced a
  snapshot.
* `age_minutes`: age of the data, from the fetch.
* `cached`: true when nothing was fetched.
* `stale`: true only for the fallback case.
* `horizon_hours`: how far the stored window reaches, normally 240 on Stormglass
  or 168 on Open-Meteo.

`quota` is present only when the call itself made a request. A cached reply can
show `quota: null`; Open-Meteo always shows `quota: null`. Call `check_api_key`
(free) to confirm Stormglass quota or Open-Meteo reachability.

## Budget sense (Stormglass)

| Habit | Requests/day |
| --- | --- |
| One spot, one check, follow-ups | 1 |
| Same spot morning and evening | 2 |
| One spot plus tide | 2 |
| One spot, tide and sunrise | 3 |
| Three spots in a weekend | 3-4 |

Ten distinct spots in one day exhausts the tier. A new break is a new snapshot;
asking about the same break again is free. On Open-Meteo the same habits fit
easily inside the daily call budget.

## When the quota is gone

On Stormglass, continue answering from the snapshot for that spot. Tell the user
when it resets (00:00 UTC) and what still works: cached forecasts, saved-spot
lookups, and name resolution. Do not retry the failing call in a loop, and do not
silently swap in a different spot. On Open-Meteo a 429 is a temporary rate limit:
wait and retry instead of treating it as an exhausted daily quota.

## API errors you may see

| Status | Meaning | Action |
| --- | --- | --- |
| `402` | Stormglass daily quota exceeded | Report `used/limit` and the reset time |
| `403` | Invalid Stormglass key | Run `check_api_key`, point to the server setup |
| `422` / `400` | Rejected parameter or coordinate | Check the point is at sea; pass the detail through |
| `429` | Open-Meteo rate limit; bounded retries/cooldown, stale cache if available, then report the wait |
| `5xx` / timeout | Upstream trouble; bounded retry, fall back to stale, then say so |
