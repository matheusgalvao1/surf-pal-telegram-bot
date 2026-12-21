"""Expire old conversations.

Nothing in Strands or Telegram deletes a session, so they accumulate on the
volume forever. Pruning at startup (rather than on a timer) is deliberate: once
the bot scales to zero, every cold start is a natural opportunity to check, and
there is no cron to forget about.
"""

from __future__ import annotations

import logging
import shutil
import time
from pathlib import Path

logger = logging.getLogger(__name__)

SESSION_PREFIX = "session_"


def _newest_mtime(directory: Path) -> float:
    """Latest write anywhere in a session directory.

    `session.json` is not rewritten on every message, so the directory's own
    mtime would go stale and expire conversations people are still having.
    """
    newest = directory.stat().st_mtime
    for path in directory.rglob("*"):
        try:
            newest = max(newest, path.stat().st_mtime)
        except OSError:
            continue
    return newest


def prune_sessions(
    sessions_dir: Path,
    max_age_days: int,
    *,
    now: float | None = None,
    only: set[str] | None = None,
) -> list[str]:
    """Delete sessions untouched for longer than `max_age_days`.

    ``only`` restricts the pass to named session directories, letting the agent
    runtime hold the matching per-user lock while rechecking and removing one.
    Returns the removed session directory names, for logging and tests.
    Never raises: a broken session must not stop the bot from booting.
    """
    if max_age_days <= 0 or not sessions_dir.is_dir():
        return []

    cutoff = (now if now is not None else time.time()) - max_age_days * 86_400
    removed: list[str] = []

    for directory in sorted(sessions_dir.glob(f"{SESSION_PREFIX}*")):
        if only is not None and directory.name not in only:
            continue
        if not directory.is_dir() or directory.is_symlink():
            continue
        try:
            if _newest_mtime(directory) >= cutoff:
                continue
            shutil.rmtree(directory)
            removed.append(directory.name)
        except OSError as exc:
            logger.warning("could not prune %s: %s", directory.name, exc)

    if removed:
        logger.info("pruned %d session(s) idle for more than %d days", len(removed), max_age_days)
    return removed
