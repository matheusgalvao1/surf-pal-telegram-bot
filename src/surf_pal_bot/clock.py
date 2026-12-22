"""Resolve a user's local clock only from a spot they saved.

There is deliberately no global fallback timezone. A brand-new profile has no
location, so the bot has no local clock until the user says where they are and
that place is saved as a spot.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo

from strands import tool
from surf_pal.timeutil import timezone_for_coords

from .config import Settings


def _load_profile_spots(
    settings: Settings, user_id: int
) -> tuple[dict[str, dict[str, Any]], str | None]:
    path = settings.profiles_dir / str(int(user_id)) / "spots.json"
    if not path.is_file():
        return {}, None
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return {}, None
    if not isinstance(document, dict):
        return {}, None

    raw_entries = document.get("spots")
    if not isinstance(raw_entries, dict):
        raw_entries = {
            key: value
            for key, value in document.items()
            if key != "default" and isinstance(value, dict)
        }
    entries = {str(key): value for key, value in raw_entries.items() if isinstance(value, dict)}
    raw_default = document.get("default")
    default = str(raw_default).strip().lower() if isinstance(raw_default, str) else None
    return entries, default or None


def _spot_tokens(key: str, spot: dict[str, Any]) -> set[str]:
    tokens = {key.strip().lower()}
    name = spot.get("name")
    if isinstance(name, str):
        tokens.add(name.strip().lower())
    aliases = spot.get("aliases") or []
    if isinstance(aliases, str):
        aliases = [aliases]
    if isinstance(aliases, list):
        for alias in aliases:
            if isinstance(alias, str):
                tokens.add(alias.strip().lower())
    tokens.discard("")
    return tokens


def resolve_profile_spot(
    settings: Settings,
    user_id: int,
    name: str | None = None,
) -> tuple[str, dict[str, Any]] | None:
    """Find one saved spot by name/alias, or the profile's default spot."""
    entries, default = _load_profile_spots(settings, user_id)
    if not entries:
        return None
    if name is not None and name.strip():
        needle = name.strip().lower()
        for key, spot in entries.items():
            if needle in _spot_tokens(key, spot):
                return key, spot
        return None
    if default is not None:
        for key, spot in entries.items():
            if default == key.strip().lower() or default in _spot_tokens(key, spot):
                return key, spot
    if len(entries) == 1:
        return next(iter(entries.items()))
    return None


def spot_timezone(spot: dict[str, Any]) -> ZoneInfo | None:
    try:
        lat = float(spot["lat"])
        lng = float(spot["lng"])
    except (KeyError, TypeError, ValueError):
        return None
    return timezone_for_coords(lat, lng)


def default_spot_timezone(settings: Settings, user_id: int) -> str | None:
    """Resolve the IANA timezone of this user's default saved spot, if any."""
    resolved = resolve_profile_spot(settings, user_id)
    if resolved is None:
        return None
    timezone = spot_timezone(resolved[1])
    return timezone.key if timezone is not None else None


def build_local_time_tool(settings: Settings, user_id: int):
    @tool
    def get_local_time(spot: str | None = None) -> str:
        """Return the current local time at one of this user's saved surf spots.

        Use this only after you know which place the user is interested in.
        Omit `spot` to use their default saved break, or pass a saved spot's
        name or alias. If no spot is saved or the location cannot be resolved,
        ask the user where they are and save that place first; never assume a
        timezone or fall back to a global default.

        Args:
            spot: Saved spot name or alias. Omit for the user's default break.
        """
        entries, _ = _load_profile_spots(settings, user_id)
        if not entries:
            return (
                "Error: no saved spot for this user. Ask where they are interested "
                "in and save that place as a spot before answering the time."
            )
        resolved = resolve_profile_spot(settings, user_id, spot)
        if resolved is None:
            available = ", ".join(str(value.get("name") or key) for key, value in entries.items())
            if spot and spot.strip():
                return (
                    f"Error: no saved spot named {spot.strip()!r}. "
                    f"Saved spots: {available}. Ask which place the user means."
                )
            return (
                "Error: no default saved spot. "
                f"Saved spots: {available}. Ask which place the user means."
            )

        key, record = resolved
        timezone = spot_timezone(record)
        if timezone is None:
            return (
                f"Error: could not resolve a land timezone for spot {key!r}. "
                "Ask for a nearby town or beach; do not guess a default timezone."
            )

        current = datetime.now(UTC)
        local = current.astimezone(timezone)
        return json.dumps(
            {
                "spot": str(record.get("name") or key),
                "timezone": timezone.key,
                "local_time": local.strftime("%Y-%m-%d %H:%M"),
                "weekday": local.strftime("%A"),
                "utc_offset": local.strftime("%z"),
                "utc_time": current.strftime("%Y-%m-%d %H:%M UTC"),
            },
            ensure_ascii=False,
        )

    return get_local_time
