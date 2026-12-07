"""Markdown -> Telegram HTML, chunked safely.

Chunk the *markdown* first and convert each chunk afterwards. That way a split
can never land inside a `<b>` or `<code>` tag, which Telegram rejects outright.
"""

from __future__ import annotations

import html
import re

#: Telegram's hard limit is 4096 characters of parsed text. Leave room for the
#: HTML we add and for the counter being UTF-16 based.
CHUNK_LIMIT = 3500

_FENCE = re.compile(r"```[a-zA-Z0-9_+-]*\n?(.*?)```", re.DOTALL)
_INLINE_CODE = re.compile(r"`([^`\n]+)`")
_HEADING = re.compile(r"^[ \t]{0,3}#{1,6}[ \t]+(.+?)[ \t]*#*[ \t]*$", re.MULTILINE)
_BOLD = re.compile(r"\*\*(?!\s)(.+?)(?<!\s)\*\*", re.DOTALL)
_ITALIC = re.compile(r"(?<![\*\w])\*(?!\s)([^*\n]+?)(?<!\s)\*(?![\*\w])")
_LINK = re.compile(r"\[([^\]\n]+)\]\((https?://[^)\s]+)\)")
_BULLET = re.compile(r"^[ \t]*[*-][ \t]+", re.MULTILINE)


def _escape(text: str) -> str:
    return html.escape(text, quote=False)


def to_telegram_html(markdown: str) -> str:
    """Convert the small markdown subset a model emits into Telegram HTML."""
    fences: list[str] = []

    def _stash(match: re.Match[str]) -> str:
        fences.append(f"<pre>{_escape(match.group(1).rstrip())}</pre>")
        return f"\x00{len(fences) - 1}\x00"

    text = _FENCE.sub(_stash, markdown)

    codes: list[str] = []

    def _stash_code(match: re.Match[str]) -> str:
        codes.append(f"<code>{_escape(match.group(1))}</code>")
        return f"\x01{len(codes) - 1}\x01"

    text = _INLINE_CODE.sub(_stash_code, text)

    # Everything left is ordinary prose that must be escaped, then marked up.
    text = _escape(text)
    text = _HEADING.sub(lambda m: f"<b>{m.group(1)}</b>", text)
    text = _LINK.sub(
        lambda m: f'<a href="{html.escape(m.group(2), quote=True)}">{m.group(1)}</a>', text
    )
    text = _BOLD.sub(r"<b>\1</b>", text)
    text = _ITALIC.sub(r"<i>\1</i>", text)
    text = _BULLET.sub("• ", text)

    for index, block in enumerate(fences):
        text = text.replace(f"\x00{index}\x00", block)
    for index, code in enumerate(codes):
        text = text.replace(f"\x01{index}\x01", code)
    return text.strip()


def chunk_markdown(text: str, limit: int = CHUNK_LIMIT) -> list[str]:
    """Split on paragraph, then line, then hard boundaries."""
    text = text.strip()
    if len(text) <= limit:
        return [text] if text else []

    chunks: list[str] = []
    current = ""
    for paragraph in re.split(r"\n{2,}", text):
        candidate = f"{current}\n\n{paragraph}" if current else paragraph
        if len(candidate) <= limit:
            current = candidate
            continue

        if current:
            chunks.append(current)
            current = ""

        if len(paragraph) <= limit:
            current = paragraph
            continue

        # A single oversized paragraph: prefer line breaks, then raw length.
        buffered = ""
        for line in paragraph.splitlines():
            piece = f"{buffered}\n{line}" if buffered else line
            if len(piece) <= limit:
                buffered = piece
                continue
            if buffered:
                chunks.append(buffered)
            while len(line) > limit:
                chunks.append(line[:limit])
                line = line[limit:]
            buffered = line
        if buffered:
            current = buffered

    if current:
        chunks.append(current)
    return chunks


def render(markdown: str) -> list[str]:
    """Telegram-ready HTML chunks, in order."""
    return [to_telegram_html(chunk) for chunk in chunk_markdown(markdown)]
