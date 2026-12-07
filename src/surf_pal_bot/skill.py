"""Narrow file access for the skill's reference docs.

`AgentSkills` injects `SKILL.md` and lists `references/*.md`, but deliberately
ships no file tools — you choose what the model may reach. This tool can only
read markdown inside the surf-pal skill directory, so the bot never gets a shell
or filesystem access it does not need.
"""

from __future__ import annotations

from pathlib import Path

from strands import tool

MAX_REFERENCE_CHARS = 24_000


def build_reference_tool(skills_dir: Path):
    root = (skills_dir / "surf-pal").resolve()

    @tool
    def read_skill_reference(path: str) -> str:
        """Read a reference document from the surf-pal skill.

        Use this when SKILL.md points at a `references/...` file and the question
        needs the detail: forecast fields and confidence bands, the exact quota
        accounting, or troubleshooting for ambiguous place names.

        Args:
            path: Path relative to the skill directory, e.g.
                "references/forecast-reading.md".
        """
        candidate = (root / path).resolve()
        # `relative_to` is the guard: symlinks and "../../etc/passwd" both escape it.
        try:
            candidate.relative_to(root)
        except ValueError:
            return f"Error: {path!r} is outside the surf-pal skill directory."
        if candidate.suffix != ".md" or not candidate.is_file():
            available = sorted(str(p.relative_to(root)) for p in root.rglob("*.md") if p.is_file())
            return f"Error: no such reference {path!r}. Available: {', '.join(available)}"
        text = candidate.read_text(encoding="utf-8")
        if len(text) > MAX_REFERENCE_CHARS:
            return text[:MAX_REFERENCE_CHARS] + "\n\n[truncated]"
        return text

    return read_skill_reference
