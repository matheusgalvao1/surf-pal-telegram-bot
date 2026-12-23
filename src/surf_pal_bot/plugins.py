"""Runtime prompt plugins that keep the persona and language rules last.

`AgentSkills` appends the available-skills XML to the system prompt on every
invocation. That leaves the persona and language rules buried above a block of
English XML, which some models follow less reliably. This plugin runs after
`AgentSkills` and keeps a short, high-priority reminder as the final system block,
including a per-message language hint when the user's message is clearly English
or Brazilian Portuguese.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any

from strands.hooks import BeforeInvocationEvent
from strands.plugins import Plugin, hook
from strands.types.content import SystemContentBlock

REMINDER_MARKER = "FINAL REMINDER:"

FINAL_REMINDER = (
    f"{REMINDER_MARKER}\n"
    "- Reply in the exact language of the user's last message: English in -> 100% "
    "English out; Portuguese in -> Brazilian Portuguese out.\n"
    "- If a `Current time` section is present, the user already has a saved default "
    "spot: use it now and never ask which beach they mean.\n"
    "- Stay João Frango: calm, warm, concise friend on the sand. No assistant phrasing, "
    "no tool narration, no raw JSON or data dump, no stacking catchphrases.\n"
    "- Keep it phone-short: score, best window, and at most one extra number (height or "
    "wind). Never mention high confidence, period, direction, temperatures or factors "
    "unless the user asks.\n"
    "- Quote numbers, units and local times exactly as returned by the tools."
)

_PT_WORDS = frozenset(
    {
        "voce",
        "você",
        "nao",
        "não",
        "ta",
        "tá",
        "tudo",
        "como",
        "qual",
        "que",
        "horas",
        "hoje",
        "amanha",
        "amanhã",
        "praia",
        "mar",
        "onda",
        "ondas",
        "bom",
        "boa",
        "obrigado",
        "obrigada",
        "vale",
        "cair",
        "esta",
        "está",
        "tem",
        "meu",
        "minha",
        "fala",
        "eai",
        "e",
        "ai",
        "aí",
        "muito",
        "pouco",
        "surfavel",
        "surfável",
        "marcar",
        "salva",
        "salvar",
    }
)
_EN_WORDS = frozenset(
    {
        "what",
        "how",
        "is",
        "it",
        "the",
        "today",
        "tomorrow",
        "time",
        "surf",
        "beach",
        "worth",
        "paddling",
        "hey",
        "please",
        "you",
        "where",
        "which",
        "can",
        "should",
        "i",
        "my",
        "good",
        "morning",
        "afternoon",
        "tonight",
        "conditions",
        "waves",
        "tide",
        "look",
        "looking",
        "tell",
        "me",
        "this",
        "weekend",
        "going",
        "in",
        "at",
    }
)
_PT_CHARS = frozenset("ãõçáéíóúâêôà")
_WORD_RE = re.compile(r"[a-zA-ZÀ-ÿ]+")


def _message_text(message: Any) -> str:
    if not isinstance(message, dict):
        return ""
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict):
                text = block.get("text")
                if isinstance(text, str):
                    parts.append(text)
        return " ".join(parts)
    return ""


def last_user_text(messages: Sequence[Any] | None) -> str:
    """Return the latest user message text from invocation messages."""
    for message in reversed(messages or ()):
        if isinstance(message, dict) and message.get("role") == "user":
            text = _message_text(message).strip()
            if text:
                return text
    return ""


def detect_language(text: str) -> str | None:
    """Best-effort language hint; return None unless clearly English or PT-BR."""
    if not text.strip():
        return None
    lowered = text.lower()
    words = _WORD_RE.findall(lowered)
    if not words:
        return None
    pt_hits = sum(1 for word in words if word in _PT_WORDS)
    en_hits = sum(1 for word in words if word in _EN_WORDS)
    if any(character in _PT_CHARS for character in lowered):
        pt_hits += 1
    if en_hits >= 1 and en_hits > pt_hits:
        return "en"
    if pt_hits >= 1 and pt_hits >= en_hits:
        return "pt-BR"
    return None


def _replacement_text(
    self_reminder: str,
    *,
    language: str | None,
    has_current_time: bool,
) -> str:
    notes: list[str] = []
    if language == "en":
        notes.append(
            "- The user's last message is in English: your entire reply must be in "
            "English, never Portuguese."
        )
    elif language == "pt-BR":
        notes.append(
            "- The user's last message is in Brazilian Portuguese: reply in natural "
            "Brazilian Portuguese."
        )
    if has_current_time:
        notes.append(
            "- A saved default spot already exists (see Current time): use it now and "
            "do not ask which beach the user means."
        )
    if not notes:
        return self_reminder
    return self_reminder + "\n" + "\n".join(notes)


class FinalReminderPlugin(Plugin):
    """Append the final persona reminder after any plugin-injected system blocks."""

    name = "surf_pal_final_reminder"

    def __init__(self, reminder: str = FINAL_REMINDER) -> None:
        self.reminder = reminder
        super().__init__()

    @staticmethod
    def _without_reminder(
        content: list[SystemContentBlock] | None,
        prompt: str | list[Any] | None,
    ) -> tuple[list[SystemContentBlock] | None, str | None]:
        if content is not None:
            return (
                [
                    block
                    for block in content
                    if not (
                        isinstance(block, dict)
                        and isinstance(block.get("text"), str)
                        and block["text"].startswith(REMINDER_MARKER)
                    )
                ],
                None,
            )
        text = prompt if isinstance(prompt, str) else ""
        if REMINDER_MARKER in text:
            text = text.partition(REMINDER_MARKER)[0].rstrip()
        return None, text

    @hook
    async def _on_before_invocation(self, event: BeforeInvocationEvent) -> None:
        agent = event.agent
        content = agent.system_prompt_content
        had_current_time = "## Current time" in str(content) or "## Current time" in str(
            agent.system_prompt or ""
        )
        language = detect_language(last_user_text(event.messages))
        reminder = _replacement_text(
            self.reminder,
            language=language,
            has_current_time=had_current_time,
        )
        blocks, text = self._without_reminder(content, agent.system_prompt)
        if blocks is not None:
            blocks.append({"text": reminder})
            agent.system_prompt = blocks
            return
        current = text or ""
        agent.system_prompt = f"{current}\n\n{reminder}" if current else reminder


def build_plugins(skills_dir: str) -> Sequence[Plugin]:
    """The skill plugin first, then the reminder that must stay last."""
    from strands import AgentSkills

    return [AgentSkills(skills=skills_dir), FinalReminderPlugin()]
