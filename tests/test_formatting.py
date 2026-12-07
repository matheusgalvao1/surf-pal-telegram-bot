from __future__ import annotations

from surf_pal_bot.formatting import CHUNK_LIMIT, chunk_markdown, render, to_telegram_html


def test_bold_and_inline_code() -> None:
    out = to_telegram_html("**7.4/10**, good. Data as of `08:00`.")
    assert "<b>7.4/10</b>" in out
    assert "<code>08:00</code>" in out


def test_escapes_angle_brackets() -> None:
    assert "&lt;script&gt;" in to_telegram_html("a <script> tag")
    assert "<script>" not in to_telegram_html("a <script> tag")


def test_heading_becomes_bold() -> None:
    assert "<b>Verdict</b>" in to_telegram_html("### Verdict\nscore 9.0")


def test_bullets_become_dots() -> None:
    out = to_telegram_html("- one\n* two")
    assert "• one" in out and "• two" in out


def test_code_span_not_bolded() -> None:
    out = to_telegram_html("`a ** b` then **bold**")
    assert "<code>a ** b</code>" in out
    assert "<b>bold</b>" in out


def test_chunking_respects_limit_and_keeps_order() -> None:
    text = "\n\n".join(f"paragraph {i} " + "x" * 400 for i in range(20))
    chunks = chunk_markdown(text)
    assert len(chunks) > 1
    assert all(len(chunk) <= CHUNK_LIMIT for chunk in chunks)
    assert chunks[0].startswith("paragraph 0")
    assert "paragraph 19" in chunks[-1]


def test_oversized_paragraph_is_hard_split() -> None:
    chunks = chunk_markdown("y" * 10_000)
    assert all(len(chunk) <= CHUNK_LIMIT for chunk in chunks)
    assert "".join(chunks) == "y" * 10_000


def test_render_splits_markdown_so_tags_stay_whole() -> None:
    text = "\n\n".join("**" + "z" * 900 + "**" for _ in range(10))
    for chunk in render(text):
        assert chunk.count("<b>") == chunk.count("</b>")


def test_empty_text_renders_nothing() -> None:
    assert render("   ") == []
