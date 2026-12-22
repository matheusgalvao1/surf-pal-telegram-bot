from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from surf_pal_bot.config import Settings
from surf_pal_bot.skill import build_reference_tool

SKILLS = Path(__file__).resolve().parents[1] / "skills"


def _invoke(tool, **kwargs) -> str:
    # Strands tools expose the plain function via `. __wrapped__`-style helpers in
    # newer versions; call the underlying callable directly for the unit test.
    fn = getattr(tool, "_tool_func", None) or getattr(tool, "__wrapped__", None)
    if fn is not None:
        return fn(**kwargs)
    return tool(**kwargs)


def test_reads_existing_reference() -> None:
    tool = build_reference_tool(SKILLS)
    text = _invoke(tool, path="references/forecast-reading.md")
    assert "Error" not in text[:20]
    assert len(text) > 100


def test_blocks_path_traversal() -> None:
    tool = build_reference_tool(SKILLS)
    text = _invoke(tool, path="../../pyproject.toml")
    assert text.startswith("Error")


def test_unknown_reference_lists_available() -> None:
    tool = build_reference_tool(SKILLS)
    text = _invoke(tool, path="references/nope.md")
    assert "no such reference" in text
    assert "forecast-reading.md" in text


def test_allowlist_parses_comma_separated_ids() -> None:
    settings = Settings(
        _env_file=None,
        telegram_bot_token="1:abc",
        telegram_allowed_user_ids="12, 34 ,56",
        openrouter_api_key="sk-or-x",
        stormglass_api_key="sg-x",
    )
    assert settings.allowlist == frozenset({12, 34, 56})


def test_mcp_env_points_state_at_data_dir() -> None:
    settings = Settings(
        _env_file=None,
        telegram_bot_token="1:abc",
        telegram_allowed_user_ids="",
        openrouter_api_key="sk-or-x",
        stormglass_api_key="sg-x",
        data_dir=Path("/data"),
    )
    env = settings.mcp_env()
    assert env["SURF_PAL_CACHE_DIR"].startswith("/data/cache")
    assert env["SURF_PAL_SPOTS_FILE"].startswith("/data/spots.json")
    assert env["STORMGLASS_API_KEY"] == "sg-x"
    assert env["SURF_PAL_PROVIDER"] == "stormglass"
    assert env["SURF_PAL_SOURCE"] == "all"


def test_openmeteo_provider_needs_no_stormglass_key() -> None:
    settings = Settings(
        _env_file=None,
        telegram_bot_token="1:abc",
        telegram_allowed_user_ids="",
        openrouter_api_key="sk-or-x",
        surf_pal_provider="open-meteo",
        surf_pal_source="ecmwf_wam",
    )
    assert settings.surf_pal_provider == "openmeteo"
    env = settings.mcp_env()
    assert env["SURF_PAL_PROVIDER"] == "openmeteo"
    assert env["SURF_PAL_SOURCE"] == "ecmwf_wam"
    assert "STORMGLASS_API_KEY" not in env


def test_stormglass_provider_requires_an_api_key() -> None:
    with pytest.raises(ValidationError):
        Settings(
            _env_file=None,
            telegram_bot_token="1:abc",
            telegram_allowed_user_ids="",
            openrouter_api_key="sk-or-x",
            surf_pal_provider="stormglass",
        )


def test_blank_stormglass_key_is_unset_for_openmeteo() -> None:
    settings = Settings(
        _env_file=None,
        telegram_bot_token="1:abc",
        telegram_allowed_user_ids="",
        openrouter_api_key="sk-or-x",
        surf_pal_provider="openmeteo",
        stormglass_api_key="",
    )
    assert settings.stormglass_api_key is None
    assert "STORMGLASS_API_KEY" not in settings.mcp_env()


def test_blank_provider_and_source_fall_back_to_defaults() -> None:
    settings = Settings(
        _env_file=None,
        telegram_bot_token="1:abc",
        telegram_allowed_user_ids="",
        openrouter_api_key="sk-or-x",
        stormglass_api_key="sg-x",
        surf_pal_provider="",
        surf_pal_source="",
    )
    assert settings.surf_pal_provider == "stormglass"
    assert settings.surf_pal_source == "all"


def _base_settings(**overrides) -> Settings:
    values = {
        "telegram_bot_token": "1:abc",
        "telegram_allowed_user_ids": "",
        "openrouter_api_key": "sk-or-x",
        "stormglass_api_key": "sg-x",
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)


def test_no_webhook_secret_means_long_polling(monkeypatch) -> None:
    monkeypatch.delenv("FLY_APP_NAME", raising=False)
    settings = _base_settings()
    assert settings.webhook_secret is None
    assert settings.public_base_url is None


def test_blank_webhook_secret_counts_as_unset(monkeypatch) -> None:
    monkeypatch.setenv("WEBHOOK_SECRET", "")
    monkeypatch.delenv("FLY_APP_NAME", raising=False)
    assert _base_settings().webhook_secret is None


def test_public_url_defaults_to_the_fly_hostname(monkeypatch) -> None:
    monkeypatch.setenv("FLY_APP_NAME", "surf-pal-bot")
    assert _base_settings().public_base_url == "https://surf-pal-bot.fly.dev"


def test_explicit_public_url_wins_and_loses_its_slash(monkeypatch) -> None:
    monkeypatch.setenv("FLY_APP_NAME", "surf-pal-bot")
    settings = _base_settings(webhook_base_url="https://bot.example.com/")
    assert settings.public_base_url == "https://bot.example.com"


def test_open_access_is_the_default_and_admins_are_parsed() -> None:
    settings = _base_settings(telegram_admin_user_ids="1, 2")
    assert settings.telegram_access_mode == "open"
    assert settings.admins == frozenset({1, 2})
    assert settings.allows(12345)
    assert settings.is_admin(1)
    assert not settings.is_admin(12345)


def test_allowlist_mode_limits_users_except_admins() -> None:
    settings = _base_settings(
        telegram_access_mode="allowlist",
        telegram_allowed_user_ids="10, 20",
        telegram_admin_user_ids="99",
    )
    assert settings.allows(10)
    assert settings.allows(99)
    assert not settings.allows(12345)


def test_telegram_deployment_defaults_to_metric_units() -> None:
    settings = _base_settings()
    assert settings.surf_pal_units == "metric"
    assert settings.mcp_env()["SURF_PAL_UNITS"] == "metric"


def test_no_global_default_timezone_is_configured_or_forwarded() -> None:
    settings = _base_settings()
    assert not hasattr(settings, "surf_pal_timezone")
    assert "SURF_PAL_TIMEZONE" not in settings.mcp_env()


def test_contact_email_is_optional_and_forwarded_to_mcp() -> None:
    without = _base_settings()
    assert "SURF_PAL_CONTACT_EMAIL" not in without.mcp_env()

    with_email = _base_settings(surf_pal_contact_email="ops@example.com")
    assert with_email.mcp_env()["SURF_PAL_CONTACT_EMAIL"] == "ops@example.com"

    blank = _base_settings(surf_pal_contact_email="   ")
    assert blank.surf_pal_contact_email is None
    assert "SURF_PAL_CONTACT_EMAIL" not in blank.mcp_env()


def test_state_paths_live_under_the_data_dir(tmp_path) -> None:
    settings = _base_settings(data_dir=tmp_path / "data")
    assert settings.db_path == tmp_path / "data" / "bot.db"
    assert settings.profiles_dir == tmp_path / "data" / "profiles"


def test_open_use_defaults_cap_history_and_turns() -> None:
    settings = _base_settings()
    assert settings.context_window_messages == 40
    assert settings.user_daily_messages == 25
    assert settings.global_daily_messages == 500
    assert settings.max_concurrent_turns == 8
    assert settings.max_queued_turns == 40
    assert settings.max_queued_per_user == 1
    assert settings.max_input_chars == 2000
    assert settings.max_pending_updates == 50
    assert settings.inbox_retention_hours == 24
    assert settings.max_update_delivery_attempts == 5
    assert settings.surf_pal_daily_call_budget == 9000
    assert settings.mcp_env()["SURF_PAL_DAILY_CALL_BUDGET"] == "9000"


def test_mcp_env_forwards_profiles_and_disables_refresh_by_default(tmp_path) -> None:
    settings = _base_settings(data_dir=tmp_path / "data")
    env = settings.mcp_env()
    assert env["SURF_PAL_PROFILES_DIR"].endswith("/profiles")
    assert env["SURF_PAL_ALLOW_REFRESH"] == "0"

    enabled = _base_settings(surf_pal_allow_refresh=True)
    assert enabled.mcp_env()["SURF_PAL_ALLOW_REFRESH"] == "1"
