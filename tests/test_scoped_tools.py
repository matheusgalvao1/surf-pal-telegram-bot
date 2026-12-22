from __future__ import annotations

from typing import Any

import pytest
from strands.tools.tools import AgentTool

from surf_pal_bot.scoped_tools import PROFILE_ARGUMENT, ProfileScopedTool


class FakeTool(AgentTool):
    def __init__(self) -> None:
        super().__init__()
        self.calls: list[dict[str, Any]] = []

    @property
    def tool_name(self) -> str:
        return "surf_forecast"

    @property
    def tool_type(self) -> str:
        return "python"

    @property
    def tool_spec(self) -> dict[str, Any]:
        return {
            "name": "surf_forecast",
            "description": "forecast",
            "inputSchema": {
                "json": {
                    "type": "object",
                    "properties": {
                        "spot": {"type": "string"},
                        PROFILE_ARGUMENT: {"type": "string"},
                    },
                    "required": ["spot", PROFILE_ARGUMENT],
                }
            },
        }

    async def stream(self, tool_use, invocation_state, **kwargs):
        self.calls.append(tool_use)
        yield {"result": "ok"}


def test_profile_argument_is_hidden_from_the_model_schema() -> None:
    scoped = ProfileScopedTool(FakeTool(), 42)  # type: ignore[arg-type]

    schema = scoped.tool_spec["inputSchema"]["json"]
    assert PROFILE_ARGUMENT not in schema["properties"]
    assert PROFILE_ARGUMENT not in schema["required"]
    assert "spot" in schema["properties"]


@pytest.mark.asyncio
async def test_profile_id_is_injected_and_cannot_be_spoofed_by_the_model() -> None:
    inner = FakeTool()
    scoped = ProfileScopedTool(inner, 42)  # type: ignore[arg-type]
    events = [
        event
        async for event in scoped.stream(
            {
                "toolUseId": "call-1",
                "name": "surf_forecast",
                "input": {"spot": "mariscal", PROFILE_ARGUMENT: "999"},
            },
            {},
        )
    ]

    assert events == [{"result": "ok"}]
    assert inner.calls == [
        {
            "toolUseId": "call-1",
            "name": "surf_forecast",
            "input": {"spot": "mariscal", PROFILE_ARGUMENT: "42"},
        }
    ]


def test_profile_capable_tool_check_fails_closed_when_argument_missing() -> None:
    from surf_pal_bot.agent import _profile_capable_tools

    good = ProfileScopedTool(FakeTool(), 1)  # hides the argument in its spec
    raw_good = FakeTool()
    _profile_capable_tools([raw_good])

    class NoProfileTool(FakeTool):
        @property
        def tool_name(self) -> str:
            return "legacy_tool"

        @property
        def tool_spec(self) -> dict[str, Any]:
            return {
                "name": "legacy_tool",
                "description": "old",
                "inputSchema": {"json": {"type": "object", "properties": {}}},
            }

    with pytest.raises(RuntimeError, match="legacy_tool"):
        _profile_capable_tools([raw_good, NoProfileTool()])
    assert good.tool_name == "surf_forecast"


def test_smoke_check_rejects_legacy_spots_path(tmp_path) -> None:
    from surf_pal_bot.agent import _smoke_check_profile_storage
    from surf_pal_bot.config import Settings

    settings = Settings(
        _env_file=None,
        telegram_bot_token="1:abc",
        openrouter_api_key="x",
        surf_pal_provider="openmeteo",
        data_dir=tmp_path / "data",
    )

    class FakeClient:
        def __init__(self, file_path: str) -> None:
            self.file_path = file_path

        def call_tool_sync(self, **kwargs: Any) -> dict[str, Any]:
            assert kwargs["arguments"] == {"profile_id": "0"}
            return {"content": [{"type": "text", "text": f'{{"file": "{self.file_path}"}}'}]}

    expected = str(settings.profiles_dir / "0" / "spots.json")
    _smoke_check_profile_storage(FakeClient(expected), settings)  # type: ignore[arg-type]

    with pytest.raises(RuntimeError, match="ignored profile_id"):
        _smoke_check_profile_storage(
            FakeClient(str(settings.spots_file)),
            settings,  # type: ignore[arg-type]
        )
