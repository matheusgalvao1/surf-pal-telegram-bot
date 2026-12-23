"""The system prompt is a file, not a string, so the persona stays editable."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


class PromptMissingError(RuntimeError):
    """Raised at startup when the prompt file is absent or empty."""


def load_system_prompt(path: Path) -> str:
    try:
        text = path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise PromptMissingError(
            f"System prompt not found at {path}. It ships with the image; if you "
            f"moved it, set the path in Settings.prompt_file."
        ) from exc
    if not text:
        raise PromptMissingError(f"System prompt at {path} is empty.")
    return text


def current_time_context(
    timezone_name: str | None,
    *,
    now: datetime | None = None,
) -> str | None:
    """Ground the model with the real clock for this turn when a spot is known.

    The timezone must come from the user's saved spot. There is no global
    fallback: without a known location the bot must ask where the user is
    interested in before answering about time.
    """
    if timezone_name is None or not timezone_name.strip():
        return None
    try:
        zone = ZoneInfo(timezone_name.strip())
    except (ZoneInfoNotFoundError, ValueError):
        return None
    current = now or datetime.now(UTC)
    local = current.astimezone(zone)
    return (
        "## Current time\n\n"
        f"- UTC: {current.strftime('%Y-%m-%d %H:%M')} UTC\n"
        f"- Local ({zone.key}): {local.strftime('%Y-%m-%d %H:%M %Z')} "
        f"({local.strftime('%A')})\n\n"
        "This is the only clock for 'now', 'today', 'tomorrow', relative dates and "
        "questions about the current time, and its local timezone comes from the "
        "user's default saved spot. Never infer the current time from a tool's "
        "generated_at/fetched_at or from an earlier message. Because this block is "
        "present, the user already has a saved default spot: for any surf, tide or "
        "astronomy question this turn, call the surf tool now (with `spot` omitted or "
        "via `list_spots` if needed) instead of asking which beach they mean."
    )
