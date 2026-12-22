"""Wrap MCP tools so every call is bound to the authenticated Telegram user.

surf-pal's shared MCP process keeps one spot profile per caller. The model must
never choose another user's profile id, so the wrapper hides the internal
`profile_id` argument from the tool schema and injects the real id at call time.
"""

from __future__ import annotations

import copy
from typing import Any

from strands.tools.tools import AgentTool

PROFILE_ARGUMENT = "profile_id"


class ProfileScopedTool(AgentTool):
    """Delegate to an MCP tool while pinning `profile_id` to one user."""

    def __init__(self, tool: AgentTool, profile_id: int) -> None:
        super().__init__()
        self._tool = tool
        self.profile_id = int(profile_id)

    @property
    def tool_name(self) -> str:
        return self._tool.tool_name

    @property
    def tool_type(self) -> str:
        return self._tool.tool_type

    @property
    def supports_hot_reload(self) -> bool:
        return self._tool.supports_hot_reload

    @property
    def tool_spec(self) -> dict[str, Any]:
        spec = copy.deepcopy(self._tool.tool_spec)
        schema = spec.get("inputSchema")
        if isinstance(schema, dict):
            json_schema = schema.get("json")
            if isinstance(json_schema, dict):
                properties = json_schema.get("properties")
                if isinstance(properties, dict):
                    properties.pop(PROFILE_ARGUMENT, None)
                required = json_schema.get("required")
                if isinstance(required, list):
                    json_schema["required"] = [
                        name for name in required if name != PROFILE_ARGUMENT
                    ]
        return spec

    async def stream(
        self,
        tool_use: dict[str, Any],
        invocation_state: dict[str, Any],
        **kwargs: Any,
    ) -> Any:
        original_input = tool_use.get("input")
        arguments = dict(original_input) if isinstance(original_input, dict) else {}
        # Overwrite, never trust, anything the model supplied for the profile.
        arguments[PROFILE_ARGUMENT] = str(self.profile_id)
        scoped_use = {**tool_use, "input": arguments}
        async for event in self._tool.stream(scoped_use, invocation_state, **kwargs):
            yield event
