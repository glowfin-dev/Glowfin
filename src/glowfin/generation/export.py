"""Conversations as Markdown, with citations turned into permalinks when the forge is known."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from glowfin.generation.citation_paths import CITATION_RE, decode_path, display_citations
from glowfin.utils.links import Forge, permalink

if TYPE_CHECKING:
    from glowfin.storage.metadata import Conversation, Message, RepoRecord


def link_citations(text: str, forge: Forge | None, commit: str | None) -> str:
    """Replace ``[path:10-12]`` citations with Markdown links to those lines."""
    if forge is None or not commit:
        return display_citations(text)

    def repl(m: re.Match[str]) -> str:
        file, start = decode_path(m.group(1)), int(m.group(2))
        end = int(m.group(3) or start)
        label = f"{file}:{start}" + (f"-{end}" if end != start else "")
        return f"[{label}]({permalink(forge, commit, file, start, end)})"

    return CITATION_RE.sub(repl, text)


def _grounding_line(meta: dict[str, object]) -> str | None:
    grounding = meta.get("grounding")
    if not isinstance(grounding, dict):
        return None
    sentences = grounding.get("sentences") or []
    verified = sum(1 for s in sentences if isinstance(s, dict) and s.get("label") == "verified")
    line = f"Grounding: {grounding.get('verdict', '?')} ({float(grounding.get('score', 0)):.2f})"
    if sentences:
        line += f", {verified} of {len(sentences)} sentences verified"
    return line


def conversation_markdown(
    repo: RepoRecord,
    conversation: Conversation,
    messages: list[Message],
    forge: Forge | None,
) -> str:
    """The conversation as a Markdown document someone else can read and check."""
    at = f" at commit `{repo.head_sha[:10]}`" if repo.head_sha else ""
    parts = [
        f"# {conversation.title}",
        "",
        f"_Questions about **{repo.name}**{at}, answered by Glowfin from the code on "
        f"{datetime.now(UTC).date()}. Every sentence cites the lines it is based on._",
    ]
    for message in messages:
        parts.append("")
        if message.role == "user":
            parts += [f"**Question:** {message.content}"]
            continue
        error = message.meta.get("error")
        if isinstance(error, dict) and not message.content:
            parts.append(f"> {error.get('message', 'No answer.')}")
            continue
        parts.append(link_citations(message.content, forge, repo.head_sha))
        grounding = _grounding_line(message.meta)
        if grounding:
            parts += ["", f"_{grounding}_"]
    return "\n".join(parts).rstrip() + "\n"
