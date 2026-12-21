# Reading a forecast

Load this when you have a reply and need to turn it into advice.

## Anatomy of an hour

| Field | What it is | What to watch |
| --- | --- | --- |
| `wave.height` | Significant height of the combined sea, what a forecast site quotes | Not the same as the swell. A 2 m sea with a 1 m swell is mostly windsea. |
| `swell.height`, `swell.period_s`, `swell.direction` | The primary swell train | Period is the energy signal; 8 s is weak, 14 s is powerful. Direction is where it comes *from*. |
| `secondary_swell` | A second train, when present | Often shorter-period windsea or a different direction; mention it only if it changes the call. |
| `wind.speed`, `wind.gust`, `wind.direction` | Wind at the break | Gusts matter more than the average on exposed beaches. |
| `wind.relation` | `offshore`, `cross-offshore`, `cross`, `cross-onshore`, `onshore` | Present only when the spot has a facing direction. |
| `swell_alignment` | `aligned`, `oblique`, `mismatched` | How close the swell is to the direction the break faces. |
| `water_temperature`, `air_temperature` | Temperatures | Useful for "wetsuit or no wetsuit" questions. |
| `cloud_cover`, `precipitation` | Weather | Only mention when the user asks. |
| `sea_level` | A small residual relative to mean sea level | **Not tide.** Never read a high tide from this; use `tide_extremes`. |

## Score and rating

| Rating | Condition |
| --- | --- |
| `flat` | Wave height under 0.4 m, whatever the score |
| `blown out` | Wind ≥ 15 m/s, or ≥ 11 m/s onshore |
| `epic` | Score ≥ 8 |
| `good` | ≥ 6.5 |
| `fair` | ≥ 5 |
| `poor` | below 5 |
| `unknown` | No wave data for that hour |

The score is a heuristic (0-10) built from size, period, wind relation and swell
alignment against *this* break's configuration. `factors` lists the reasons, so
you can explain a score or disagree with one. A high score at a break with no
`facing_degrees` is missing the wind and alignment terms — say so rather than
overstating confidence.

## Confidence

| Confidence | Wave-height spread across models |
| --- | --- |
| `high` | ≤ max(0.25 m, 20 % of the value) |
| `medium` | ≤ max(0.5 m, 40 % of the value) |
| `low` | wider than that |

`model_spread` gives the actual min/max per parameter when the provider reports
multiple models (Stormglass; Open-Meteo returns one model and omits both spread
and confidence). When confidence is `low`,
quote the range ("models put the swell between 1.2 and 2.4 m") and avoid asserting
a precise size or a turn in the forecast. Confidence is absent when only one model
reports.

## Best window and daily rollup

`summary.best_window` is the highest-scoring pair of **consecutive sampled
points**, not an optimised surf session. At the default 3-hour interval that is
about six hours; `samples` and `span_hours` say exactly. If the user needs a
tighter window, ask for `interval_hours=1` around the best day.

`summary.days` groups rows by local date with min/max wave height, dominant swell,
max wind, the most common wind relation and that day's best hour. Use it for
"which day should I go?" without listing every row.

## Bands worth knowing

* Wind relation is classified in 45° sectors around the spot's offshore bearing.
* Swell within 50° of the break's window is `aligned` (+0.8); within 100° is
  `oblique` (+0.2); otherwise `mismatched` (-0.8).
* Wind above 9 m/s reduces its contribution; above 12 m/s it is halved.
* Ideal size defaults to 0.8-2.5 m and 8-14 s when the spot has no preference.

## Phrasing the answer

* Give the score and rating first, then the reason in one line.
* Translate conditions: "waist-high and clean" beats "1.1 m at 11 s" for most
  people, but keep the numbers available.
* Say which part is uncertain. A low-confidence 2 m forecast is a different
  decision from a high-confidence one.
* Do not upgrade a `fair` day to "worth it" because the user sounds keen. The
  score is the answer to "is it good", not to "will I enjoy it".
* Close with the caveat that matters: stale data, missing orientation, tide
  timing, or local knowledge (rocks, rips, crowds).
