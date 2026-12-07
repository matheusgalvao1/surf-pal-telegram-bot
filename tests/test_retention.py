from __future__ import annotations

import os
import time
from pathlib import Path

from surf_pal_bot.retention import prune_sessions


def _make_session(root: Path, name: str, age_days: float) -> Path:
    """A session directory whose newest file is `age_days` old."""
    directory = root / name / "agents" / "agent_default" / "messages"
    directory.mkdir(parents=True)
    message = directory / "message_0001.json"
    message.write_text('{"role": "user"}', encoding="utf-8")

    stamp = time.time() - age_days * 86_400
    for path in (
        message,
        directory,
        directory.parent,
        directory.parent.parent,
        directory.parent.parent.parent,
    ):
        os.utime(path, (stamp, stamp))
    return directory.parent.parent.parent


def test_removes_only_sessions_past_the_cutoff(tmp_path: Path) -> None:
    _make_session(tmp_path, "session_tg-1", age_days=1)
    _make_session(tmp_path, "session_tg-2", age_days=6.9)
    _make_session(tmp_path, "session_tg-3", age_days=7.1)
    _make_session(tmp_path, "session_tg-4", age_days=30)

    removed = prune_sessions(tmp_path, max_age_days=7)

    assert sorted(removed) == ["session_tg-3", "session_tg-4"]
    assert sorted(p.name for p in tmp_path.iterdir()) == ["session_tg-1", "session_tg-2"]


def test_recent_activity_keeps_an_old_session(tmp_path: Path) -> None:
    """A conversation started 10 days ago but used today must survive.

    This is why the age comes from the newest file, not the directory mtime.
    """
    session = _make_session(tmp_path, "session_tg-9", age_days=10)
    fresh = session / "agents" / "agent_default" / "messages" / "message_0002.json"
    fresh.write_text('{"role": "assistant"}', encoding="utf-8")

    assert prune_sessions(tmp_path, max_age_days=7) == []
    assert session.is_dir()


def test_zero_disables_pruning(tmp_path: Path) -> None:
    _make_session(tmp_path, "session_tg-1", age_days=400)
    assert prune_sessions(tmp_path, max_age_days=0) == []
    assert (tmp_path / "session_tg-1").is_dir()


def test_missing_directory_is_harmless(tmp_path: Path) -> None:
    assert prune_sessions(tmp_path / "nope", max_age_days=7) == []


def test_ignores_files_and_foreign_entries(tmp_path: Path) -> None:
    (tmp_path / "session_not_a_dir").write_text("x", encoding="utf-8")
    (tmp_path / "unrelated").mkdir()
    assert prune_sessions(tmp_path, max_age_days=1) == []
