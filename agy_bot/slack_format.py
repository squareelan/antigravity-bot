"""Code-fence-aware Markdown -> Slack mrkdwn converter and chunk splitter."""

from __future__ import annotations

import re

_FENCE_SPLIT_RE = re.compile(r"(```[^\n]*\n[\s\S]*?```)", re.MULTILINE)
_INLINE_CODE_SPLIT_RE = re.compile(r"(`[^`\n]+`)")
_LINK_RE = re.compile(r"\[([^\]]+)\]\((https?://[^)\s]+)\)")
_BOLD_RE = re.compile(r"\*\*(.+?)\*\*")
_STRIKE_RE = re.compile(r"~~(.+?)~~")
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$", re.MULTILINE)


def _convert_plain_segment(text: str) -> str:
    parts = _INLINE_CODE_SPLIT_RE.split(text)
    out: list[str] = []
    for idx, part in enumerate(parts):
        if idx % 2 == 1:
            # Inline code span — preserve verbatim.
            out.append(part)
            continue
        converted = _LINK_RE.sub(r"<\2|\1>", part)
        converted = _HEADING_RE.sub(r"*\2*", converted)
        converted = _BOLD_RE.sub(r"*\1*", converted)
        converted = _STRIKE_RE.sub(r"~\1~", converted)
        out.append(converted)
    return "".join(out)


def markdown_to_mrkdwn(text: str) -> str:
    """Convert standard Markdown to Slack mrkdwn without mutating fenced or inline code."""
    if not text:
        return ""
    segments = _FENCE_SPLIT_RE.split(text)
    out: list[str] = []
    for idx, seg in enumerate(segments):
        if idx % 2 == 1:
            # Fenced code block: strip language tag on opening fence for cleaner Slack rendering.
            lines = seg.splitlines()
            if lines and lines[0].startswith("```"):
                lines[0] = "```"
            out.append("\n".join(lines))
        else:
            out.append(_convert_plain_segment(seg))
    return "".join(out)


def split_mrkdwn_chunks(text: str, max_chars: int = 3500) -> list[str]:
    """Split text into chunks <= max_chars while keeping code fences balanced across splits."""
    if not text:
        return [""]
    if len(text) <= max_chars:
        return [text]

    chunks: list[str] = []
    current_lines: list[str] = []
    current_len = 0
    in_fence = False
    fence_header = "```"

    # Reserve headroom for closing/reopening a fence if needed.
    safe_limit = max(200, max_chars - 16)

    def flush(reopen: bool) -> None:
        nonlocal current_lines, current_len
        if in_fence:
            current_lines.append("```")
        chunks.append("\n".join(current_lines).rstrip())
        current_lines = [fence_header] if (reopen and in_fence) else []
        current_len = sum(len(x) + 1 for x in current_lines)

    for raw_line in text.splitlines():
        # Split pathological single lines longer than safe_limit.
        sub_lines = (
            [raw_line[i : i + safe_limit] for i in range(0, len(raw_line), safe_limit)]
            if len(raw_line) > safe_limit
            else [raw_line]
        )
        for line in sub_lines:
            stripped = line.strip()
            line_cost = len(line) + (1 if current_lines else 0)
            if current_lines and current_len + line_cost > safe_limit:
                flush(reopen=True)

            if stripped.startswith("```"):
                if not in_fence:
                    in_fence = True
                    fence_header = stripped
                else:
                    in_fence = False
                    fence_header = "```"

            current_lines.append(line)
            current_len += line_cost

    if current_lines:
        flush(reopen=False)

    return [c for c in chunks if c] or [""]
