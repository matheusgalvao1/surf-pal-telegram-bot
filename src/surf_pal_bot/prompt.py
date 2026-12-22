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


def current_time_context(timezone_name: str, *, now: datetime | None = None) -> str:
    """Ground the model with the real clock for this turn.

    Without this, models infer "now" from a tool's fetched_at/generated_at in
    conversation history and can call yesterday's snapshot "today".
    """
    current = now or datetime.now(UTC)
    zone_name = timezone_name.strip() or "UTC"
    try:
        zone = ZoneInfo(zone_name)
    except (ZoneInfoNotFoundError, ValueError):
        zone = UTC
        zone_name = "UTC"
    local = current.astimezone(zone)
    return (
        "## Current time\n\n"
        f"- UTC: {current.strftime('%Y-%m-%d %H:%M')} UTC\n"
        f"- Local ({zone_name}): {local.strftime('%Y-%m-%d %H:%M %Z')} "
        f"({local.strftime('%A')})\n\n"
        "This is the only clock for 'now', 'today', 'tomorrow', relative dates and "
        "questions about the current time. Never infer the current time from a "
        "tool's generated_at/fetched_at or from an earlier message."
    )
