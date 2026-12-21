"""Settings, all env-driven so the same image runs locally and on Fly."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # --- Telegram -------------------------------------------------------
    telegram_bot_token: SecretStr
    #: open: any private-chat Telegram user is auto-provisioned.
    #: allowlist: emergency lockdown to TELEGRAM_ALLOWED_USER_IDS and admins.
    telegram_access_mode: Literal["open", "allowlist"] = "open"
    #: Comma-separated Telegram user ids allowed in allowlist mode.
    telegram_allowed_user_ids: Annotated[list[int], NoDecode] = Field(default_factory=list)
    #: Comma-separated admin ids: always allowed, can use /stats and /block.
    telegram_admin_user_ids: Annotated[list[int], NoDecode] = Field(default_factory=list)
    #: Explicit owner of the legacy single-user /data/spots.json file. Required
    #: once to migrate it into that user's profile; never guessed from admins.
    telegram_legacy_spots_owner_id: int | None = None

    # --- Model (OpenRouter is OpenAI-compatible) ------------------------
    openrouter_api_key: SecretStr
    openrouter_base_url: str = "https://openrouter.ai/api/v1"
    model_id: str = "anthropic/claude-sonnet-4.5"
    model_temperature: float = 0.3
    model_max_tokens: int = 1400
    #: Hard stop for a single Telegram message: model turns and output budget.
    max_agent_turns: int = 8
    max_output_tokens: int = 8000
    #: Wall-clock ceiling for one reply, so a stuck tool call cannot hang a chat.
    request_timeout_seconds: float = 120.0
    #: Updates accepted but not yet fully processed before /tg returns 503 so
    #: Telegram retries instead of piling unlimited tasks into memory.
    max_pending_updates: int = Field(default=50, ge=1)
    #: Discard pending/completed inbox records older than this (0 disables).
    inbox_retention_hours: int = Field(default=24, ge=0)
    #: Maximum persisted delivery attempts per update before dropping it.
    max_update_delivery_attempts: int = Field(default=5, ge=1)
    #: Messages of history sent to the model. Four messages per surf exchange,
    #: so 40 is about 10 exchanges. Every reply pays for the whole window; 100
    #: is ~35k tokens per reply, which is costly for open use.
    context_window_messages: int = 40
    #: The model's real context limit, if you know it. Set this to the provider's
    #: figure (e.g. 128000) so overflow is handled before the API 400s. Unset
    #: leaves Strands guessing 200k, which is optimistic for many models.
    model_context_window: int | None = None

    # --- Open-access limits and backpressure ----------------------------
    #: Reject messages longer than this many characters. 0 disables the cap.
    max_input_chars: int = Field(default=2000, ge=0)
    #: Per-user model turns per UTC day. 0 disables the cap.
    user_daily_messages: int = Field(default=25, ge=0)
    #: Token bucket burst per user, refilled over user_burst_window_seconds.
    user_burst_messages: int = Field(default=3, ge=0)
    user_burst_window_seconds: float = Field(default=60.0, ge=0.0)
    #: Whole-bot model turns per UTC day. 0 disables the cap.
    global_daily_messages: int = Field(default=500, ge=0)
    #: Concurrent agent turns and bounded waiting queue.
    max_concurrent_turns: int = Field(default=8, ge=1)
    max_queued_turns: int = Field(default=40, ge=0)
    max_queued_per_user: int = Field(default=1, ge=0)
    queue_timeout_seconds: float = Field(default=30.0, ge=0.0)

    # --- Delivery mode --------------------------------------------------
    #: Shared secret Telegram echoes back on every webhook call. Set it to switch
    #: from long polling to a webhook, which is what lets Fly stop the machine
    #: between messages. Unset keeps polling (the right thing locally).
    webhook_secret: SecretStr | None = None
    #: Public base URL of this machine. Defaults to https://$FLY_APP_NAME.fly.dev.
    webhook_base_url: str | None = None
    #: Port the webhook server binds to; Fly routes its proxy here.
    port: int = 8080

    # --- surf-pal MCP server -------------------------------------------
    #: Forecast provider: stormglass (default, needs STORMGLASS_API_KEY) or
    #: openmeteo (keyless).
    surf_pal_provider: Literal["stormglass", "openmeteo"] = "stormglass"
    #: Provider-specific model selection (default "all").
    surf_pal_source: str = "all"
    #: Only required when surf_pal_provider is "stormglass".
    stormglass_api_key: SecretStr | None = None
    surf_pal_timezone: str = "America/Sao_Paulo"
    surf_pal_units: str = "metric"
    #: Optional contact appended to the OSM User-Agent, as their policy asks.
    surf_pal_contact_email: str | None = None
    #: Local Open-Meteo quota units allowed per UTC day (0 disables). One HTTP
    #: request with >10 variables or a multi-day span can reserve more than one
    #: unit; leaves headroom below the free tier's 10,000/day allowance.
    surf_pal_daily_call_budget: int = Field(default=9000, ge=0)
    #: Allow model-triggered refresh=true to bypass the snapshot cache. Off in
    #: open mode so one message cannot spend upstream quota needlessly.
    surf_pal_allow_refresh: bool = False
    #: Override the MCP server binary. Auto-detected from the venv when unset.
    surf_pal_mcp_command: str | None = None

    # --- Local state ----------------------------------------------------
    #: Fly mounts its volume here. Locally this stays ./data.
    data_dir: Path = Path("data")
    skills_dir: Path = Path("skills")
    #: Persona and house rules. Edit markdown, not Python.
    prompt_file: Path = Path("prompt/system.md")
    #: Delete conversations untouched for this long. 0 disables pruning.
    session_max_age_days: int = 7
    #: Expire daily usage/rate-limit rows and inactive (non-blocked) user rows.
    #: 0 disables expiry. Current-day quota counters are always retained.
    data_retention_days: int = Field(default=30, ge=0)

    @field_validator("telegram_allowed_user_ids", "telegram_admin_user_ids", mode="before")
    @classmethod
    def _split_ids(cls, value: object) -> object:
        if isinstance(value, str):
            return [int(part) for part in value.replace(" ", "").split(",") if part]
        return value

    @field_validator("telegram_access_mode", mode="before")
    @classmethod
    def _normalize_access_mode(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip().lower() or "open"
        return value

    @field_validator("model_id")
    @classmethod
    def _strip_model(cls, value: str) -> str:
        return value.strip()

    @field_validator("surf_pal_provider", mode="before")
    @classmethod
    def _normalize_provider(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip().lower().replace("-", "") or "stormglass"
        return value

    @field_validator("surf_pal_source", mode="before")
    @classmethod
    def _normalize_source(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip() or "all"
        return value

    @field_validator(
        "webhook_secret",
        "webhook_base_url",
        "stormglass_api_key",
        "surf_pal_contact_email",
        "telegram_legacy_spots_owner_id",
        mode="before",
    )
    @classmethod
    def _blank_is_unset(cls, value: object) -> object:
        """An empty env var means "not configured", not an empty secret."""
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @model_validator(mode="after")
    def _require_stormglass_key(self) -> Settings:
        if self.surf_pal_provider == "stormglass" and self.stormglass_api_key is None:
            raise ValueError(
                "STORMGLASS_API_KEY is required when SURF_PAL_PROVIDER=stormglass. "
                "Set the key or choose SURF_PAL_PROVIDER=openmeteo."
            )
        return self

    @property
    def sessions_dir(self) -> Path:
        return self.data_dir / "sessions"

    @property
    def snapshot_dir(self) -> Path:
        return self.data_dir / "cache"

    @property
    def spots_file(self) -> Path:
        return self.data_dir / "spots.json"

    @property
    def allowlist(self) -> frozenset[int]:
        return frozenset(self.telegram_allowed_user_ids)

    @property
    def admins(self) -> frozenset[int]:
        return frozenset(self.telegram_admin_user_ids)

    @property
    def db_path(self) -> Path:
        return self.data_dir / "bot.db"

    @property
    def profiles_dir(self) -> Path:
        return self.data_dir / "profiles"

    def is_admin(self, user_id: int) -> bool:
        return user_id in self.admins

    def allows(self, user_id: int) -> bool:
        """Whether this Telegram user may talk to the bot."""
        if self.is_admin(user_id) or self.telegram_access_mode == "open":
            return True
        return user_id in self.allowlist

    @property
    def public_base_url(self) -> str | None:
        """Where Telegram can reach us, or None when we don't know."""
        if self.webhook_base_url:
            return self.webhook_base_url.rstrip("/")
        app_name = os.getenv("FLY_APP_NAME")
        return f"https://{app_name}.fly.dev" if app_name else None

    def mcp_env(self) -> dict[str, str]:
        """Environment for the surf-pal subprocess.

        The cache and spots live on the volume: without this every redeploy
        throws away the forecast snapshots and spends forecast-provider quota
        per spot.
        """
        env = {
            "SURF_PAL_PROVIDER": self.surf_pal_provider,
            "SURF_PAL_SOURCE": self.surf_pal_source,
            "SURF_PAL_TIMEZONE": self.surf_pal_timezone,
            "SURF_PAL_UNITS": self.surf_pal_units,
            "SURF_PAL_CACHE_DIR": str(self.snapshot_dir.resolve()),
            "SURF_PAL_PROFILES_DIR": str(self.profiles_dir.resolve()),
            "SURF_PAL_SPOTS_FILE": str(self.spots_file.resolve()),
            "SURF_PAL_DAILY_CALL_BUDGET": str(self.surf_pal_daily_call_budget),
            "SURF_PAL_ALLOW_REFRESH": "1" if self.surf_pal_allow_refresh else "0",
        }
        if self.stormglass_api_key is not None:
            env["STORMGLASS_API_KEY"] = self.stormglass_api_key.get_secret_value()
        if self.surf_pal_contact_email is not None:
            env["SURF_PAL_CONTACT_EMAIL"] = self.surf_pal_contact_email
        return env
