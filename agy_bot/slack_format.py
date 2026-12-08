"""Code-fence-aware Markdown -> Slack mrkdwn & rich Block Kit converter."""

from __future__ import annotations

import re
from typing import Any

_FENCE_SPLIT_RE = re.compile(r"(```[^\n]*\n[\s\S]*?```)", re.MULTILINE)
_INLINE_CODE_SPLIT_RE = re.compile(r"(`[^`\n]+`)")
_LINK_RE = re.compile(r"\[([^\]]+)\]\((https?://[^)\s]+)\)")
_BOLD_RE = re.compile(r"\*\*(.+?)\*\*")
_ITALIC_STAR_RE = re.compile(r"(?<!\*)\*(?!\s)([^*\n]+?)(?<!\s)\*(?!\*)")
_STRIKE_RE = re.compile(r"~~(.+?)~~")
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$", re.MULTILINE)
_BULLET_RE = re.compile(r"^([ \t]*)[*-]\s+", re.MULTILINE)
_HR_LINE_RE = re.compile(r"^\s*(?:-{3,}|\*{3,}|_{3,})\s*$")
_TABLE_SEP_RE = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(?:\|\s*:?-{2,}:?\s*)+\|?\s*$")

_BOLD_OPEN = "\uE000"
_BOLD_CLOSE = "\uE001"
_MAX_HEADER_CHARS = 150
_MAX_TABLE_COL_WIDTH = 34


def _strip_md_inline_for_cell(cell: str) -> str:
    """Strip inline Markdown markers for clean monospace table cells."""
    s = _LINK_RE.sub(r"\1", cell.strip())
    s = _BOLD_RE.sub(r"\1", s)
    s = _STRIKE_RE.sub(r"\1", s)
    s = s.replace("`", "")
    # Collapse single *italic* wrappers cleanly.
    s = _ITALIC_STAR_RE.sub(r"\1", s)
    return re.sub(r"\s+", " ", s).strip()


def _split_table_row(line: str) -> list[str]:
    stripped = line.strip()
    if stripped.startswith("|"):
        stripped = stripped[1:]
    if stripped.endswith("|"):
        stripped = stripped[:-1]
    return [_strip_md_inline_for_cell(c) for c in stripped.split("|")]


def _format_monospace_table(rows: list[list[str]]) -> str:
    """Render parsed GFM table rows as a clean aligned monospace Slack code block."""
    if not rows:
        return ""
    ncols = max(len(r) for r in rows)
    norm_rows = [r + [""] * (ncols - len(r)) for r in rows]

    def _clip_cell(val: str, width: int) -> str:
        if len(val) <= width:
            return val
        return val[: max(1, width - 1)].rstrip() + "…"

    widths = [
        min(_MAX_TABLE_COL_WIDTH, max((len(r[c]) for r in norm_rows), default=1))
        for c in range(ncols)
    ]
    # Keep total table line width reasonable for Slack desktop/laptop panes (~92 chars).
    total = sum(widths) + 3 * max(0, ncols - 1)
    while total > 94 and any(w > 10 for w in widths):
        widest = max(range(ncols), key=lambda idx: widths[idx])
        widths[widest] -= 1
        total -= 1

    rendered_lines: list[str] = []
    for r_idx, row in enumerate(norm_rows):
        cells = [_clip_cell(row[c], widths[c]).ljust(widths[c]) for c in range(ncols)]
        rendered_lines.append(" | ".join(cells).rstrip())
        if r_idx == 0:
            rendered_lines.append("-+-".join("-" * w for w in widths))
    return "```\n" + "\n".join(rendered_lines) + "\n```"


def _convert_markdown_tables(text: str) -> str:
    """Convert GFM pipe tables outside code fences into aligned monospace code blocks."""
    lines = text.splitlines()
    out: list[str] = []
    i = 0
    n = len(lines)
    while i < n:
        if (
            i + 1 < n
            and "|" in lines[i]
            and _TABLE_SEP_RE.match(lines[i + 1])
            and not lines[i].lstrip().startswith("```")
        ):
            table_rows = [_split_table_row(lines[i])]
            i += 2
            while i < n and "|" in lines[i] and lines[i].strip():
                if _TABLE_SEP_RE.match(lines[i]):
                    i += 1
                    continue
                table_rows.append(_split_table_row(lines[i]))
                i += 1
            out.append(_format_monospace_table(table_rows))
            continue
        out.append(lines[i])
        i += 1
    return "\n".join(out)


def _convert_plain_segment(text: str) -> str:
    # First convert GFM tables so pipes/formatting inside tables become clean code blocks.
    with_tables = _convert_markdown_tables(text)
    segments = _FENCE_SPLIT_RE.split(with_tables)
    final_parts: list[str] = []
    for s_idx, seg in enumerate(segments):
        if s_idx % 2 == 1:
            final_parts.append(seg)
            continue
        # Protect inline code spans with sentinels so `**NVDA (`-5.72%`):**` converts cleanly.
        inline_codes: list[str] = []

        def _stash_code(match: re.Match[str], _codes: list[str] = inline_codes) -> str:
            token = f"\uE002{len(_codes)}\uE003"
            _codes.append(match.group(0))
            return token

        stashed = _INLINE_CODE_SPLIT_RE.sub(_stash_code, seg)
        converted = _LINK_RE.sub(r"<\2|\1>", stashed)
        # Convert leading Markdown bullets (`* ` / `- `) before italic/bold conversion.
        converted = _BULLET_RE.sub(r"\1• ", converted)
        # Protect headings and bold with private-use sentinels before italic conversion.
        converted = _HEADING_RE.sub(rf"{_BOLD_OPEN}\2{_BOLD_CLOSE}", converted)
        converted = _BOLD_RE.sub(rf"{_BOLD_OPEN}\1{_BOLD_CLOSE}", converted)
        converted = _ITALIC_STAR_RE.sub(r"_\1_", converted)
        converted = converted.replace(_BOLD_OPEN, "*").replace(_BOLD_CLOSE, "*")
        converted = _STRIKE_RE.sub(r"~\1~", converted)
        for idx, code_span in enumerate(inline_codes):
            converted = converted.replace(f"\uE002{idx}\uE003", code_span)
        final_parts.append(converted)
    return "".join(final_parts)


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


def _plain_header_text(raw: str) -> str:
    cleaned = _strip_md_inline_for_cell(raw)
    if len(cleaned) <= _MAX_HEADER_CHARS:
        return cleaned
    return cleaned[: _MAX_HEADER_CHARS - 1].rstrip() + "…"


def markdown_to_slack_block_pages(
    markdown_text: str,
    *,
    max_section_chars: int = 2900,
    max_blocks_per_page: int = 40,
    max_chars_per_page: int = 9000,
) -> list[tuple[list[dict[str, Any]], str]]:
    """Convert Markdown into Slack Block Kit pages (`header`, `divider`, and `section` blocks).

    Returns a list of `(blocks, fallback_text)` tuples, splitting cleanly on section boundaries
    so long briefings stay readable with a clean top-level post and threaded follow-up pages.
    """
    if not markdown_text or not markdown_text.strip():
        return []

    raw_blocks: list[dict[str, Any]] = []
    buf_lines: list[str] = []
    in_fence = False

    def flush_buffer() -> None:
        nonlocal buf_lines
        raw = "\n".join(buf_lines).strip()
        buf_lines = []
        if not raw:
            return
        mrkdwn = markdown_to_mrkdwn(raw).strip()
        if not mrkdwn:
            return
        for chunk in split_mrkdwn_chunks(mrkdwn, max_chars=max_section_chars):
            c = chunk.strip()
            if c:
                raw_blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": c}})

    def add_divider() -> None:
        if raw_blocks and raw_blocks[-1].get("type") != "divider":
            raw_blocks.append({"type": "divider"})

    for line in markdown_text.splitlines():
        stripped = line.strip()
        if stripped.startswith("```"):
            in_fence = not in_fence
            buf_lines.append(line)
            continue

        if not in_fence:
            if _HR_LINE_RE.match(stripped):
                flush_buffer()
                add_divider()
                continue
            if stripped.startswith("# ") and len(stripped) > 2:
                flush_buffer()
                add_divider()
                raw_blocks.append(
                    {
                        "type": "header",
                        "text": {
                            "type": "plain_text",
                            "text": _plain_header_text(stripped[2:]),
                            "emoji": True,
                        },
                    }
                )
                continue
            if stripped.startswith("## ") and len(stripped) > 3:
                flush_buffer()
                add_divider()
                buf_lines.append(line)
                continue

        buf_lines.append(line)

    flush_buffer()

    while raw_blocks and raw_blocks[0].get("type") == "divider":
        raw_blocks.pop(0)
    while raw_blocks and raw_blocks[-1].get("type") == "divider":
        raw_blocks.pop()

    if not raw_blocks:
        return []

    pages: list[tuple[list[dict[str, Any]], str]] = []
    cur_blocks: list[dict[str, Any]] = []
    cur_chars = 0

    def _block_chars(blk: dict[str, Any]) -> int:
        if blk.get("type") in ("section", "header"):
            return len(str((blk.get("text") or {}).get("text", "")))
        return 10

    def _fallback(blks: list[dict[str, Any]]) -> str:
        texts = [
            str((b.get("text") or {}).get("text", "")).strip()
            for b in blks
            if b.get("type") in ("header", "section")
        ]
        joined = "\n\n".join(t for t in texts if t)
        return joined[:3000] if joined else "Update"

    def flush_page() -> None:
        nonlocal cur_blocks, cur_chars
        while cur_blocks and cur_blocks[0].get("type") == "divider":
            cur_blocks.pop(0)
        while cur_blocks and cur_blocks[-1].get("type") == "divider":
            cur_blocks.pop()
        if cur_blocks:
            pages.append((cur_blocks, _fallback(cur_blocks)))
        cur_blocks = []
        cur_chars = 0

    for blk in raw_blocks:
        cost = _block_chars(blk)
        # Prefer starting a fresh page cleanly on a divider once the current page is substantial.
        if (
            cur_blocks
            and (
                len(cur_blocks) >= max_blocks_per_page
                or cur_chars + cost > max_chars_per_page
            )
        ):
            flush_page()
            if blk.get("type") == "divider":
                continue
        cur_blocks.append(blk)
        cur_chars += cost

    flush_page()
    return pages
