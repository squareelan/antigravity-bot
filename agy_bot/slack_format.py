"""Code-fence-aware Markdown -> Slack mrkdwn & rich Block Kit (incl. native table) converter."""

from __future__ import annotations

import re
import unicodedata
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
_RICH_CELL_TOKEN_RE = re.compile(r"(\*\*[^*\n]+?\*\*|`[^`\n]+`)")

_BOLD_OPEN = "\uE000"
_BOLD_CLOSE = "\uE001"
_MAX_HEADER_CHARS = 150
_MAX_TABLE_COL_WIDTH = 34
_SLACK_TABLE_MAX_ROWS = 100
_SLACK_TABLE_MAX_COLS = 20
_SLACK_TABLE_MAX_CHARS = 9500


def _display_width(text: str) -> int:
    """Estimate terminal/Slack monospace display width (counting wide emojis & CJK as 2)."""
    width = 0
    for ch in text:
        if unicodedata.combining(ch) or ch == "\ufe0f":
            continue
        eaw = unicodedata.east_asian_width(ch)
        if eaw in ("W", "F") or ord(ch) >= 0x1F300:
            width += 2
        else:
            width += 1
    return width


def _pad_display(text: str, target_width: int) -> str:
    pad = max(0, target_width - _display_width(text))
    return text + (" " * pad)


def _strip_md_inline_for_cell(cell: str) -> str:
    """Strip inline Markdown markers for clean monospace or plain text cells."""
    s = _LINK_RE.sub(r"\1", cell.strip())
    s = _BOLD_RE.sub(r"\1", s)
    s = _STRIKE_RE.sub(r"\1", s)
    s = s.replace("`", "")
    s = _ITALIC_STAR_RE.sub(r"\1", s)
    return re.sub(r"\s+", " ", s).strip()


def _split_raw_table_row(line: str) -> list[str]:
    stripped = line.strip()
    if stripped.startswith("|"):
        stripped = stripped[1:]
    if stripped.endswith("|"):
        stripped = stripped[:-1]
    return [re.sub(r"\s+", " ", c.strip()) for c in stripped.split("|")]


def _split_table_row(line: str) -> list[str]:
    return [_strip_md_inline_for_cell(c) for c in _split_raw_table_row(line)]


def _format_monospace_table(rows: list[list[str]]) -> str:
    """Render parsed GFM table rows as an aligned monospace Slack code block."""
    if not rows:
        return ""
    ncols = max(len(r) for r in rows)
    norm_rows = [r + [""] * (ncols - len(r)) for r in rows]

    def _clip_cell(val: str, width: int) -> str:
        if _display_width(val) <= width:
            return val
        out: list[str] = []
        cur = 0
        for ch in val:
            cw = _display_width(ch)
            if cur + cw > max(1, width - 1):
                break
            out.append(ch)
            cur += cw
        return "".join(out).rstrip() + "…"

    widths = [
        min(_MAX_TABLE_COL_WIDTH, max((_display_width(r[c]) for r in norm_rows), default=1))
        for c in range(ncols)
    ]
    total = sum(widths) + 3 * max(0, ncols - 1)
    while total > 94 and any(w > 10 for w in widths):
        widest = max(range(ncols), key=lambda idx: widths[idx])
        widths[widest] -= 1
        total -= 1

    rendered_lines: list[str] = []
    for r_idx, row in enumerate(norm_rows):
        cells = [_pad_display(_clip_cell(row[c], widths[c]), widths[c]) for c in range(ncols)]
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


def _rich_text_table_cell(raw_cell: str, *, is_header: bool = False) -> dict[str, Any]:
    """Build a Slack Block Kit `rich_text` table cell (never empty, supports bold & code)."""
    cleaned = _LINK_RE.sub(r"\1", raw_cell.strip())
    if is_header:
        plain = _strip_md_inline_for_cell(cleaned) or "—"
        return {
            "type": "rich_text",
            "elements": [
                {
                    "type": "rich_text_section",
                    "elements": [{"type": "text", "text": plain, "style": {"bold": True}}],
                }
            ],
        }

    elems: list[dict[str, Any]] = []
    pos = 0
    for m in _RICH_CELL_TOKEN_RE.finditer(cleaned):
        if m.start() > pos:
            chunk = cleaned[pos : m.start()]
            if chunk:
                elems.append({"type": "text", "text": chunk})
        tok = m.group(0)
        if tok.startswith("**") and tok.endswith("**") and len(tok) > 4:
            inner = tok[2:-2].replace("`", "")
            if inner:
                elems.append({"type": "text", "text": inner, "style": {"bold": True}})
        elif tok.startswith("`") and tok.endswith("`") and len(tok) > 2:
            inner = tok[1:-1]
            if inner:
                elems.append({"type": "text", "text": inner, "style": {"code": True}})
        pos = m.end()
    if pos < len(cleaned):
        tail = cleaned[pos:]
        if tail:
            elems.append({"type": "text", "text": tail})

    if not elems:
        elems = [{"type": "text", "text": "—"}]
    return {"type": "rich_text", "elements": [{"type": "rich_text_section", "elements": elems}]}


def _build_native_slack_table_block(raw_rows: list[list[str]]) -> dict[str, Any] | None:
    """Build a native Slack Block Kit `table` block if rows fit Slack's strict API limits."""
    if not raw_rows or len(raw_rows) > _SLACK_TABLE_MAX_ROWS:
        return None
    ncols = max(len(r) for r in raw_rows)
    if ncols < 2 or ncols > _SLACK_TABLE_MAX_COLS:
        return None

    norm_rows = [r + [""] * (ncols - len(r)) for r in raw_rows]
    plain_rows = [[_strip_md_inline_for_cell(c) or "—" for c in row] for row in norm_rows]
    total_chars = sum(len(c) for row in plain_rows for c in row)
    if total_chars > _SLACK_TABLE_MAX_CHARS:
        return None

    slack_rows: list[list[dict[str, Any]]] = []
    for r_idx, row in enumerate(norm_rows):
        slack_rows.append(
            [_rich_text_table_cell(cell, is_header=(r_idx == 0)) for cell in row]
        )

    col_settings: list[dict[str, Any]] = []
    for c_idx in range(ncols):
        header_low = plain_rows[0][c_idx].lower()
        max_len = max(len(row[c_idx]) for row in plain_rows)
        is_numeric_col = any(
            k in header_low for k in ("r:r", "price", "quant", "rsi", "score", "%")
        )
        # Wrap descriptive columns so Slack never truncates details with ellipsis.
        should_wrap = max_len > 14 or any(
            k in header_low
            for k in ("note", "detail", "setup", "tech", "catalyst", "signal", "option")
        )
        col_settings.append(
            {
                "align": "right" if (is_numeric_col and not should_wrap) else "left",
                "is_wrapped": should_wrap,
            }
        )

    return {
        "type": "table",
        "column_settings": col_settings,
        "rows": slack_rows,
    }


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
        converted = _BULLET_RE.sub(r"\1• ", converted)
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

    safe_limit = max(200, max_chars - 16)

    def flush(reopen: bool) -> None:
        nonlocal current_lines, current_len
        if in_fence:
            current_lines.append("```")
        chunks.append("\n".join(current_lines).rstrip())
        current_lines = [fence_header] if (reopen and in_fence) else []
        current_len = sum(len(x) + 1 for x in current_lines)

    for raw_line in text.splitlines():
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
    """Convert Markdown into Slack Block Kit pages (`header`, `divider`, `table`, and `section`).

    Enforces Slack's constraint of at most 1 native `table` block per message by cleanly advancing
    to a threaded follow-up page when a second table appears.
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

    lines = markdown_text.splitlines()
    i = 0
    n = len(lines)
    while i < n:
        line = lines[i]
        stripped = line.strip()
        if stripped.startswith("```"):
            in_fence = not in_fence
            buf_lines.append(line)
            i += 1
            continue

        if not in_fence:
            # Detect GFM pipe table and emit a native Slack Block Kit `table` block!
            if i + 1 < n and "|" in line and _TABLE_SEP_RE.match(lines[i + 1]):
                table_raw_rows = [_split_raw_table_row(line)]
                i += 2
                while i < n and "|" in lines[i] and lines[i].strip():
                    if _TABLE_SEP_RE.match(lines[i]):
                        i += 1
                        continue
                    table_raw_rows.append(_split_raw_table_row(lines[i]))
                    i += 1
                native_table = _build_native_slack_table_block(table_raw_rows)
                if native_table is not None:
                    flush_buffer()
                    raw_blocks.append(native_table)
                else:
                    plain_rows = [
                        [_strip_md_inline_for_cell(c) for c in row] for row in table_raw_rows
                    ]
                    buf_lines.append(_format_monospace_table(plain_rows))
                continue

            if _HR_LINE_RE.match(stripped):
                flush_buffer()
                add_divider()
                i += 1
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
                i += 1
                continue
            if stripped.startswith("## ") and len(stripped) > 3:
                flush_buffer()
                add_divider()
                buf_lines.append(line)
                i += 1
                continue

        buf_lines.append(line)
        i += 1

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
    cur_has_table = False

    def _block_chars(blk: dict[str, Any]) -> int:
        btype = blk.get("type")
        if btype in ("section", "header"):
            return len(str((blk.get("text") or {}).get("text", "")))
        if btype == "table":
            return sum(
                len(str(el.get("text", "")))
                for row in (blk.get("rows") or [])
                for cell in row
                for sec in (cell.get("elements") or [])
                for el in (sec.get("elements") or [])
            )
        return 10

    def _fallback(blks: list[dict[str, Any]]) -> str:
        texts: list[str] = []
        for b in blks:
            btype = b.get("type")
            if btype in ("header", "section"):
                t = str((b.get("text") or {}).get("text", "")).strip()
                if t:
                    texts.append(t)
            elif btype == "table":
                texts.append("[Table]")
        joined = "\n\n".join(texts)
        return joined[:3000] if joined else "Update"

    def flush_page() -> None:
        nonlocal cur_blocks, cur_chars, cur_has_table
        while cur_blocks and cur_blocks[0].get("type") == "divider":
            cur_blocks.pop(0)
        while cur_blocks and cur_blocks[-1].get("type") == "divider":
            cur_blocks.pop()
        if cur_blocks:
            pages.append((cur_blocks, _fallback(cur_blocks)))
        cur_blocks = []
        cur_chars = 0
        cur_has_table = False

    for blk in raw_blocks:
        cost = _block_chars(blk)
        is_table = blk.get("type") == "table"
        # Enforce Slack's max-1-table-per-message limit cleanly, keeping a section's heading with
        # its table when moving the second table onto the next page!
        if cur_blocks and is_table and cur_has_table:
            carried: list[dict[str, Any]] = []
            if (
                cur_blocks
                and cur_blocks[-1].get("type") == "section"
                and _block_chars(cur_blocks[-1]) < 160
            ):
                carried.append(cur_blocks.pop())
            flush_page()
            for cb in carried:
                cur_blocks.append(cb)
                cur_chars += _block_chars(cb)
            cur_blocks.append(blk)
            cur_chars += cost
            cur_has_table = True
            continue

        if cur_blocks and (
            len(cur_blocks) >= max_blocks_per_page or cur_chars + cost > max_chars_per_page
        ):
            flush_page()
            if blk.get("type") == "divider":
                continue

        cur_blocks.append(blk)
        cur_chars += cost
        if is_table:
            cur_has_table = True

    flush_page()
    return pages
