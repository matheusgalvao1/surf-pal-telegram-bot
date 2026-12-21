# Quota and caching

Load this before any call that might spend a credit, or when the user asks why a
forecast is not current.

## Provider budgets

| Provider | Free budget | Forecast fetch | Horizon |
| --- | --- | --- | --- |
| Stormglass (default) | 10 requests/day, key required | 1 request | 240 h fetched (360 h max) |
| Open-Meteo | 10,000 calls/day (300k/month), keyless | 2 calls (marine + weather) | 168 h |

Both use the same 3-hour snapshot TTL and 48-hour stale fallback. Open-Meteo has
no quota block (`quota: null`) and is rate-limited rather than quota-exhausted.

## Cost per call

| Call | Cost (Stormglass / Open-Meteo) |
| --- | --- |
| `surf_forecast` with a snapshot under 3 h old covering the window | 0 / 0 |
| `surf_forecast` that fetches | 1 / 2 |
| `tide_extremes`, `tide_sea_level` | 1 / 1 each |
| `astronomy`, `get_elevation` | 1 / 1 each |
| `fetch_point_data` | 1 / unsupported |
| `find_tide_stations` | 0 / unsupported |
| `find_spot`, `describe_spot` (OSM) | 0 / 0 |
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
* `refresh=true`.

## Stale fallback

If the API fails (or Stormglass's quota is exhausted), a snapshot up to 48 hours
old is served with `data.stale: true`. That is a deliberate fallback, not current
data: say how old it is and that it is not live. Beyond 48 hours the server
refuses instead of pretending.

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
| `429` | Open-Meteo rate limit | Wait and retry |
| `5xx` / timeout | Upstream trouble | One retry is already attempted; fall back to stale, then say so |
