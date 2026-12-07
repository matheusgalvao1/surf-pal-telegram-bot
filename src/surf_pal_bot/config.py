"""Settings, all env-driven so the same image runs locally and on Fly."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

from pydantic import Field, SecretStr, field_validator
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
    #: Comma-separated Telegram user ids allowed to talk to the bot.
    #: Empty means "let anyone in" — fine for local testing, refused on Fly.
    telegram_allowed_user_ids: Annotated[list[int], NoDecode] = Field(default_factory=list)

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
    #: Messages of history sent to the model. Four messages per surf exchange,
    #: so 100 is about 25 exchanges. Every reply pays for this.
    context_window_messages: int = 100
    #: The model's real context limit, if you know it. Set this to the provider's
    #: figure (e.g. 128000) so overflow is handled before the API 400s. Unset
    #: leaves Strands guessing 200k, which is optimistic for many models.
    model_context_window: int | None = None

    # --- surf-pal MCP server -------------------------------------------
    stormglass_api_key: SecretStr
    surf_pal_timezone: str = "America/Sao_Paulo"
    surf_pal_units: str = "surf"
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

    @field_validator("telegram_allowed_user_ids", mode="before")
    @classmethod
    def _split_ids(cls, value: object) -> object:
        if isinstance(value, str):
            return [int(part) for part in value.replace(" ", "").split(",") if part]
        return value

    @field_validator("model_id")
    @classmethod
    def _strip_model(cls, value: str) -> str:
        return value.strip()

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

    def mcp_env(self) -> dict[str, str]:
        """Environment for the surf-pal subprocess.

        The cache and spots live on the volume: without this every redeploy
        throws away the forecast snapshots and burns a Stormglass credit per spot.
        """
        return {
            "STORMGLASS_API_KEY": self.stormglass_api_key.get_secret_value(),
            "SURF_PAL_TIMEZONE": self.surf_pal_timezone,
            "SURF_PAL_UNITS": self.surf_pal_units,
            "SURF_PAL_CACHE_DIR": str(self.snapshot_dir.resolve()),
            "SURF_PAL_SPOTS_FILE": str(self.spots_file.resolve()),
        }
