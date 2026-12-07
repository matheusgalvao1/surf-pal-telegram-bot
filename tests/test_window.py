from __future__ import annotations

import pytest
from conftest import FakeModel
from strands import Agent
from strands.agent.conversation_manager import SlidingWindowConversationManager


def _tool_use(i: int) -> dict:
    return {
        "role": "assistant",
        "content": [{"toolUse": {"toolUseId": f"tool-{i}", "name": "surf_forecast", "input": {}}}],
    }


def _tool_result(i: int) -> dict:
    return {
        "role": "user",
        "content": [
            {
                "toolResult": {
                    "toolUseId": f"tool-{i}",
                    "status": "success",
                    "content": [{"text": '{"score": 9.6}'}],
                }
            }
        ],
    }


def _user(text: str) -> dict:
    return {"role": "user", "content": [{"text": text}]}


def _assistant(text: str) -> dict:
    return {"role": "assistant", "content": [{"text": text}]}


def _tool_heavy_conversation(turns: int) -> list[dict]:
    messages: list[dict] = []
    for i in range(turns):
        messages.append(_user(f"question {i}"))
        messages.append(_tool_use(i))
        messages.append(_tool_result(i))
        messages.append(_assistant(f"answer {i}"))
    return messages


def _is_orphaned_tool_result(message: dict) -> bool:
    return message["role"] == "user" and any("toolResult" in block for block in message["content"])


def _is_dangling_tool_use(messages: list[dict], index: int) -> bool:
    message = messages[index]
    if not any("toolUse" in block for block in message["content"]):
        return False
    following = messages[index + 1] if index + 1 < len(messages) else None
    return following is None or not any("toolResult" in block for block in following["content"])


@pytest.mark.parametrize("window_size", range(1, 17))
def test_window_never_starts_with_an_orphaned_tool_result(window_size: int) -> None:
    agent = Agent(
        model=FakeModel(),
        tools=[],
        conversation_manager=SlidingWindowConversationManager(
            window_size=window_size, should_truncate_results=False
        ),
        callback_handler=None,
    )
    agent.messages = _tool_heavy_conversation(turns=6)

    agent.conversation_manager.apply_management(agent)

    assert agent.messages, "window removed everything, leaving nothing to send"
    assert not _is_orphaned_tool_result(agent.messages[0]), (
        f"window={window_size} starts with an orphaned toolResult: {agent.messages[0]}"
    )
    assert not _is_dangling_tool_use(agent.messages, 0), (
        f"window={window_size} starts with a toolUse with no result: {agent.messages[0]}"
    )


@pytest.mark.parametrize("window_size", [4, 8, 12])
def test_window_keeps_the_most_recent_turn(window_size: int) -> None:
    agent = Agent(
        model=FakeModel(),
        tools=[],
        conversation_manager=SlidingWindowConversationManager(
            window_size=window_size, should_truncate_results=False
        ),
        callback_handler=None,
    )
    agent.messages = _tool_heavy_conversation(turns=6)

    agent.conversation_manager.apply_management(agent)

    assert any(block.get("text") == "answer 5" for m in agent.messages for block in m["content"]), (
        "the newest answer was evicted before older ones"
    )


def test_window_counts_messages_not_turns() -> None:
    """30 messages is roughly 7 tool-using exchanges, not 30 exchanges."""
    agent = Agent(
        model=FakeModel(),
        tools=[],
        conversation_manager=SlidingWindowConversationManager(window_size=30),
        callback_handler=None,
    )
    agent.messages = _tool_heavy_conversation(turns=20)

    agent.conversation_manager.apply_management(agent)

    assert len(agent.messages) <= 30
    questions = [
        block["text"]
        for m in agent.messages
        for block in m["content"]
        if block.get("text", "").startswith("question")
    ]
    # One exchange costs four messages, so a 30-message window keeps ~7 of them.
    assert 5 <= len(questions) <= 8, f"kept {len(questions)} exchanges"


def test_a_300_message_window_works_but_keeps_a_lot() -> None:
    """300 is mechanically fine — it just makes every request enormous."""
    agent = Agent(
        model=FakeModel(),
        tools=[],
        conversation_manager=SlidingWindowConversationManager(window_size=300),
        callback_handler=None,
    )
    agent.messages = _tool_heavy_conversation(turns=100)  # 400 messages

    agent.conversation_manager.apply_management(agent)

    assert len(agent.messages) <= 300
    assert not _is_orphaned_tool_result(agent.messages[0])
    assert not _is_dangling_tool_use(agent.messages, 0)
    kept = sum(
        1
        for block in (blk for m in agent.messages for blk in m["content"])
        if block.get("text", "").startswith("question")
    )
    assert 70 <= kept <= 76, f"kept {kept} exchanges out of 100"
