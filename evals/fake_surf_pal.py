"""Deterministic fake surf-pal MCP tools for persona and workflow evals.

The eval never starts the real MCP server or touches surf-pal's forecast caches:
that keeps runs offline apart from the candidate/judge LLM and keeps upstream
quota untouched. Tool names, descriptions and input shapes mirror the real
surf-pal tools closely enough for the model to make the same workflow choices.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from strands import tool


@dataclass
class FakeSurfPal:
    """Canned tool responses plus a log of everything the model called."""

    responses: dict[str, Any]
    cursor: dict[str, int] = field(default_factory=dict)
    calls: list[dict[str, Any]] = field(default_factory=list)

    def respond(self, tool_name: str, **request: Any) -> str:
        self.calls.append({"name": tool_name, "input": request})
        response = self.responses.get(
            tool_name, f"Error: fake tool {tool_name} has no configured response"
        )
        if isinstance(response, list):
            index = self.cursor.get(tool_name, 0)
            self.cursor[tool_name] = index + 1
            response = response[min(index, len(response) - 1)]
        if isinstance(response, str):
            return response
        return json.dumps(response, ensure_ascii=False)

    def tools(self) -> list[Any]:
        state = self

        @tool
        def list_spots() -> str:
            """List saved surf spots that can be used by name instead of lat/lng."""
            return state.respond("list_spots")

        @tool
        def surf_forecast(
            spot: str | None = None,
            lat: float | None = None,
            lng: float | None = None,
            start: str | None = None,
            end: str | None = None,
            hours: int = 120,
            interval_hours: int = 3,
            source: str | None = None,
            refresh: bool = False,
            units: str | None = None,
            timezone: str | None = None,
        ) -> str:
            """Surf forecast for a break: waves, swell, wind, water temperature and a 0-10 score.

            This is the main tool for "should I surf?" questions. Give a saved `spot`
            or `lat`/`lng`. `start` accepts ISO-8601, `now`, `today`, `tomorrow`.
            """
            return state.respond(
                "surf_forecast",
                spot=spot,
                lat=lat,
                lng=lng,
                start=start,
                end=end,
                hours=hours,
                interval_hours=interval_hours,
                source=source,
                refresh=refresh,
                units=units,
                timezone=timezone,
            )

        @tool
        def tide_extremes(
            lat: float | None = None,
            lng: float | None = None,
            start: str | None = None,
            end: str | None = None,
            hours: int = 48,
            datum: str = "MSL",
            units: str | None = None,
            timezone: str | None = None,
        ) -> str:
            """High and low tide times for a coordinate, from the nearest tide station."""
            return state.respond(
                "tide_extremes",
                lat=lat,
                lng=lng,
                start=start,
                end=end,
                hours=hours,
                datum=datum,
                units=units,
                timezone=timezone,
            )

        @tool
        def tide_sea_level(
            lat: float | None = None,
            lng: float | None = None,
            start: str | None = None,
            end: str | None = None,
            hours: int = 24,
            datum: str = "MSL",
            interval_hours: int = 1,
            units: str | None = None,
            timezone: str | None = None,
        ) -> str:
            """Hour-by-hour sea level (tide height) for a coordinate."""
            return state.respond(
                "tide_sea_level",
                lat=lat,
                lng=lng,
                start=start,
                end=end,
                hours=hours,
                datum=datum,
                interval_hours=interval_hours,
                units=units,
                timezone=timezone,
            )

        @tool
        def astronomy(
            lat: float | None = None,
            lng: float | None = None,
            start: str | None = None,
            days: int = 3,
            timezone: str | None = None,
        ) -> str:
            """Sunrise, sunset, dawn/dusk and moon data for a coordinate."""
            return state.respond(
                "astronomy",
                lat=lat,
                lng=lng,
                start=start,
                days=days,
                timezone=timezone,
            )

        @tool
        def fetch_point_data(
            lat: float | None = None,
            lng: float | None = None,
            endpoint: str = "weather",
            params: list[str] | None = None,
            start: str | None = None,
            end: str | None = None,
            hours: int = 24,
            interval_hours: int = 1,
            source: str | None = None,
            timezone: str | None = None,
        ) -> str:
            """Raw Stormglass point data for parameters the surf tools do not cover."""
            return state.respond(
                "fetch_point_data",
                lat=lat,
                lng=lng,
                endpoint=endpoint,
                params=params,
                start=start,
                end=end,
                hours=hours,
                interval_hours=interval_hours,
                source=source,
                timezone=timezone,
            )

        @tool
        def find_tide_stations(
            lat: float | None = None,
            lng: float | None = None,
            radius_km: float = 150,
            limit: int = 10,
        ) -> str:
            """List tide stations near a coordinate, closest first."""
            return state.respond(
                "find_tide_stations",
                lat=lat,
                lng=lng,
                radius_km=radius_km,
                limit=limit,
            )

        @tool
        def get_elevation(
            lat: float | None = None,
            lng: float | None = None,
            units: str | None = None,
        ) -> str:
            """Seabed or land elevation at a coordinate (bathymetry for a break)."""
            return state.respond("get_elevation", lat=lat, lng=lng, units=units)

        @tool
        def save_spot(
            name: str,
            lat: float,
            lng: float,
            facing_degrees: float | None = None,
            offshore_wind_from: float | None = None,
            ideal_swell_height_m: list[float] | None = None,
            ideal_swell_period_s: list[float] | None = None,
            aliases: list[str] | None = None,
            notes: str | None = None,
            make_default: bool = False,
        ) -> str:
            """Save or update a surf spot so it can be used by name."""
            return state.respond(
                "save_spot",
                name=name,
                lat=lat,
                lng=lng,
                facing_degrees=facing_degrees,
                offshore_wind_from=offshore_wind_from,
                ideal_swell_height_m=ideal_swell_height_m,
                ideal_swell_period_s=ideal_swell_period_s,
                aliases=aliases,
                notes=notes,
                make_default=make_default,
            )

        @tool
        def set_default_spot(name: str) -> str:
            """Choose the spot used when a tool is called without coordinates."""
            return state.respond("set_default_spot", name=name)

        @tool
        def find_spot(query: str, limit: int = 5) -> str:
            """Find a beach by name and return coordinate candidates."""
            return state.respond("find_spot", query=query, limit=limit)

        @tool
        def describe_spot(
            lat: float,
            lng: float,
            name: str | None = None,
            include_elevation: bool = False,
            units: str | None = None,
        ) -> str:
            """Propose nearby name, facing direction and offshore wind for a coordinate."""
            return state.respond(
                "describe_spot",
                lat=lat,
                lng=lng,
                name=name,
                include_elevation=include_elevation,
                units=units,
            )

        @tool
        def check_api_key() -> str:
            """Verify the forecast provider key and report today's quota usage."""
            return state.respond("check_api_key")

        @tool
        def get_local_time(spot: str | None = None) -> str:
            """Return the current local time at one of this user's saved surf spots."""
            return state.respond("get_local_time", spot=spot)

        return [
            list_spots,
            surf_forecast,
            tide_extremes,
            tide_sea_level,
            astronomy,
            fetch_point_data,
            find_tide_stations,
            get_elevation,
            save_spot,
            set_default_spot,
            find_spot,
            describe_spot,
            check_api_key,
            get_local_time,
        ]
