from __future__ import annotations

import json
from pathlib import Path

from surf_pal_bot.clock import build_local_time_tool, default_spot_timezone
from surf_pal_bot.config import Settings

SKILLS = Path(__file__).resolve().parents[1] / "skills"
PROMPT = Path(__file__).resolve().parents[1] / "prompt" / "system.md"


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        _env_file=None,
        telegram_bot_token="1:abc",
        telegram_allowed_user_ids="",
        openrouter_api_key="sk-or-x",
        stormglass_api_key="sg-x",
        data_dir=tmp_path / "data",
        skills_dir=SKILLS,
        prompt_file=PROMPT,
    )


def _save_profile_spots(settings: Settings, user_id: int, document: dict) -> None:
    profile = settings.profiles_dir / str(user_id)
    profile.mkdir(parents=True, exist_ok=True)
    (profile / "spots.json").write_text(json.dumps(document), encoding="utf-8")


def test_local_time_tool_uses_saved_default_spot(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    _save_profile_spots(
        settings,
        7,
        {
            "spots": {
                "lisbon": {"name": "Lisbon", "lat": 38.7223, "lng": -9.1393},
                "mariscal": {"name": "Praia do Mariscal", "lat": -27.1774, "lng": -48.4998},
            },
            "default": "lisbon",
        },
    )
    tool = build_local_time_tool(settings, 7)

    payload = json.loads(tool._tool_func())

    assert payload["spot"] == "Lisbon"
    assert payload["timezone"] == "Europe/Lisbon"
    assert payload["local_time"]
    assert payload["weekday"]


def test_local_time_tool_resolves_saved_alias(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    _save_profile_spots(
        settings,
        7,
        {
            "spots": {
                "mariscal": {
                    "name": "Praia do Mariscal",
                    "lat": -27.1774,
                    "lng": -48.4998,
                    "aliases": ["mariscal"],
                }
            },
            "default": "mariscal",
        },
    )
    tool = build_local_time_tool(settings, 7)

    payload = json.loads(tool._tool_func(spot="Mariscal"))

    assert payload["timezone"] == "America/Sao_Paulo"


def test_local_time_tool_refuses_without_a_saved_location(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    tool = build_local_time_tool(settings, 8)

    result = tool._tool_func()

    assert result.startswith("Error: no saved spot")
    assert "Europe/" not in result
    assert "America/" not in result


def test_local_time_tool_rejects_unknown_spot_name(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    _save_profile_spots(
        settings,
        7,
        {
            "spots": {"lisbon": {"name": "Lisbon", "lat": 38.7223, "lng": -9.1393}},
            "default": "lisbon",
        },
    )
    tool = build_local_time_tool(settings, 7)

    result = tool._tool_func(spot="Tokyo")

    assert result.startswith("Error: no saved spot named 'Tokyo'")
    assert default_spot_timezone(settings, 7) == "Europe/Lisbon"
