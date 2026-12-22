# Troubleshooting

Load this when a tool call fails or returns something surprising. Most of these
have one clear next step; none of them are solved by guessing.

## The tools are not there

Clients prefix tool names with the server: `surf_pal_surf_forecast`,
`mcp__surf_pal__surf_forecast`, or similar. Match on the suffix. If no surf tools
exist at all, the MCP server is not connected — point the user to its README and
stop; do not estimate conditions from memory.

## `find_spot` did not find the beach

* `found: false` is a real answer. Ask for the nearest town, state or country, or
  for coordinates. Never substitute remembered coordinates.
* Several candidates is normal for a common name. Show the name, region and kind,
  and ask which one. Prefer `kind` containing `beach` over `administrative`,
  `neighbourhood` or `estate_agent`.
* The same beach may appear twice at slightly different points. Pick the one with
  the beach kind and the more specific region.
* If the spot is already saved, `find_spot` returns `source: "spots.json"` and
  `saved_as`; no network call was made.

## `describe_spot` looks wrong

* `orientation: null` means no coastline segment was found nearby. The facing
  direction is unknown; ask the user, or accept "I can't tell". Do not invent a
  bearing.
* `confidence: low` means the coastline curves or the point is far from the shore.
  Present the estimate as a starting point and ask a local or the user.
* A note saying the nearest coastline is more than 0.5 km away means the
  coordinates may be inland. Prefer the beach candidate's coordinates.
* `nearby` can be a river, a street or a district even with the natural-feature
  filter. That is why the confirmed `name` argument exists: pass it, and keep the
  user's name in the proposal.
* `sources` tells you what was actually used (`nominatim:reverse`,
  `osm:overpass`, `osm:map-api`). Empty sources mean everything was skipped,
  usually because `SURF_PAL_DISABLE_GEOCODER` is set.

## Saving a spot

* The **first** saved spot becomes the default automatically. Later ones need
  `make_default=true` or `set_default_spot`.
* Re-saving the same name updates it; it does not create a duplicate.
* `aliases` are matched by `find_spot` and by `surf_forecast(spot=...)`, so add the
  local nickname.
* `facing_degrees` is the direction the beach looks at (waves arrive from there).
  South is 180. `offshore_wind_from` defaults to facing + 180; override it when the
  clean wind is not exactly offshore.
* Ideal ranges are `[min, max]` in metres and seconds. Leaving them out uses
  0.8-2.5 m and 8-14 s, which is wrong for a longboard beach or a big-wave reef.

## `surf_forecast` problems

* `422` mentioning coordinates usually means the point is on land. Run
  `describe_spot` and use a beach candidate, or ask for a point in the water.
* "No forecast hours" means the API returned nothing for that point and window.
  Check the coordinates first, then the dates.
* `hours` above 360 is rejected; Stormglass stops at 15 days, Open-Meteo at 7
  days (168 h).
* A Stormglass-only tool (`find_tide_stations`, `fetch_point_data`) fails with
  "does not support" when Open-Meteo is configured. Use a supported tool or ask
  the user to switch providers.
* Passing both `spot` and `lat`/`lng` is an error. Pick one.
* An unknown spot name is an error, not a silent fallback. Run `list_spots`,
  `find_spot`, or ask which break they mean.
* If the default spot is unset, ask which break; do not pick one from the file
  arbitrarily.

## Time and units

* Naive times (`2026-12-12T06:00`) are read in the tool's `timezone`, which
  defaults to the resolved spot's IANA land timezone, then `SURF_PAL_TIMEZONE`
  (open-water coordinates fall back to that env value). If the user is somewhere
  else, pass `timezone` explicitly.
* `today` and `tomorrow` also depend on that timezone. Near midnight, confirm which
  day they mean. `+Nh` offsets add in UTC and `+Nd`/`+Nw` advance local calendar
  days across DST.
* A naive time inside a DST gap or fall-back overlap is an error; pass an explicit
  UTC offset (e.g. `-04:00` or `-05:00`) or `Z`.
* `units` is `metric` (m, m/s, °C), `imperial` (ft, mph, °F) or `surf` (ft, knots,
  °C). Reply in the units the tool returned; do not convert silently.
* Each row has UTC `time` and local `time_local`. Quote `time_local` and its
  `label` when talking to a person.

## Tides

* On Stormglass, tide comes from the nearest station (`basis: "api"`). On
  Open-Meteo, `tide_extremes` is derived from modelled sea level
  (`basis: "derived"`) and there is no station - treat it as approximate near
  coasts. Never derive high tide from `sea_level` in a forecast row; it is a small
  residual.
* A `caveat` appears when the station is more than 40 km away. Pass it on: the
  timing is approximate at that distance.
* `datum` changes the reference level (`MSL`, `MLLW`, `LAT`, …). Keep the same
  datum when comparing two tide calls; Open-Meteo supports `MSL` only.

## Stale data and quota

* `data.stale: true` means the API was unavailable or out of quota. Say how old the
  data is; do not present it as current.
* `quota: null` on a cached reply is normal (and always `null` on Open-Meteo).
  `check_api_key` confirms Stormglass quota or Open-Meteo reachability for free.
* Tides, sea level, astronomy and OSM lookups have their own disk caches and also
  serve stale entries when the upstream fails; an empty `quota` does not mean
  those results were fresh.
* After the stale window (48 h for forecasts/tides, 7 days for astronomy/OSM) the
  cached entry is no longer served. The error is intentional; do not try to work
  around it.
* `refresh=true` may be ignored when the host sets `SURF_PAL_ALLOW_REFRESH=0`;
  report the cached result instead of claiming a fresh fetch.
* Open-Meteo 429s use bounded retries and a short cooldown; if it says it is
  cooling down, wait rather than retrying immediately.

## Safety

The forecast is a model of the ocean, not a lifeguard. It does not know about
rocks, rips, local rules, or the surfer's ability. When the user is deciding
whether to go, conditions are only part of the answer.
