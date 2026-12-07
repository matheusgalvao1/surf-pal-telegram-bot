"""The system prompt is a file, not a string, so the persona stays editable."""

from __future__ import annotations

from pathlib import Path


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
