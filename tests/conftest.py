from __future__ import annotations

from collections.abc import AsyncIterable
from typing import Any

from strands.models.model import Model


class FakeModel(Model):
    """Streams one fixed text block, so the agent loop runs without a network call."""

    def __init__(self, text: str = "7.4/10, good.") -> None:
        self.text = text
        self.config: dict[str, Any] = {"model_id": "fake", "params": {}}

    def get_config(self) -> Any:
        return self.config

    def update_config(self, **model_config: Any) -> None:
        self.config.update(model_config)

    async def structured_output(self, output_model: Any, prompt: Any, **kwargs: Any):
        if False:  # pragma: no cover - never reached, keeps the signature honest
            yield {}
        raise NotImplementedError

    async def stream(
        self,
        messages: list[Any],
        tool_specs: list[Any] | None = None,
        system_prompt: str | None = None,
        **kwargs: Any,
    ) -> AsyncIterable[Any]:
        yield {"messageStart": {"role": "assistant"}}
        yield {"contentBlockStart": {"contentBlockIndex": 0, "start": {}}}
        yield {"contentBlockDelta": {"contentBlockIndex": 0, "delta": {"text": self.text}}}
        yield {"contentBlockStop": {"contentBlockIndex": 0}}
        yield {"messageStop": {"stopReason": "end_turn"}}
        yield {
            "metadata": {
                "usage": {"inputTokens": 1, "outputTokens": 1, "totalTokens": 2},
                "metrics": {"latencyMs": 1},
            }
        }
