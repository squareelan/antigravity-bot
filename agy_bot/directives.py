"""Bounded `<ollie_actions>` directive parser, live stream filter & untrusted escaping."""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger("agy_bot.directives")

OPEN_TAG = "<ollie_actions>"
CLOSE_TAG = "</ollie_actions>"
MAX_DIRECTIVE_BYTES = 16 * 1024
DEFAULT_MAX_ACTIONS = 10
MAX_FIELD_CHARS = 1000

ALLOWED_ACTION_OPS: frozenset[str] = frozenset(
    {
        "working_add",
        "working_done",
        "priority_add",
        "priority_update",
        "priority_done",
        "memory_upsert",
        "memory_forget",
        "suggest_policy_edit",
        "suggest_email_filter",
        "suggest_memory",
        "suggest_priority",
    }
)

TIER1_OPS: frozenset[str] = frozenset(
    {
        "working_add",
        "working_done",
        "priority_add",
        "priority_update",
        "priority_done",
        "memory_upsert",
        "memory_forget",
    }
)

TIER3_OPS: frozenset[str] = frozenset(
    {
        "suggest_policy_edit",
        "suggest_email_filter",
        "suggest_memory",
        "suggest_priority",
    }
)

_TRAILING_BLOCK_RE = re.compile(
    r"(?is)<ollie_actions>\s*(?P<body>(?:(?!</?ollie_actions>).)*?)\s*</ollie_actions>\s*$"
)
_TRAILING_UNCLOSED_RE = re.compile(r"(?is)<ollie_actions>(?:(?!</?ollie_actions>).)*$")
_ANY_ACTION_BLOCK_RE = re.compile(r"(?is)<ollie_actions>.*?(?:</ollie_actions>|$)")
_ACTION_TAG_ESCAPE_RE = re.compile(r"(?i)<\s*(/?)\s*ollie_actions\s*>")


@dataclass(frozen=True)
class AgentAction:
    """Validated structured action emitted by the assistant inside `<ollie_actions>`."""

    op: str
    data: dict[str, Any] = field(default_factory=dict)


def _is_inside_code_fence(text: str, pos: int) -> bool:
    """Return True if byte/char offset `pos` falls inside an unclosed ``` fenced block."""
    fence_count = 0
    for line in text[:pos].splitlines():
        if line.lstrip().startswith("```"):
            fence_count += 1
    return (fence_count % 2) == 1


def _is_inside_code_context(text: str, pos: int) -> bool:
    """Return True if `pos` falls inside a ``` code fence or an open inline `` `...` `` span."""
    if _is_inside_code_fence(text, pos):
        return True
    line_start = text.rfind("\n", 0, pos) + 1
    line_prefix = text[line_start:pos]
    open_ticks = 0
    for m in re.finditer(r"`+", line_prefix):
        run = len(m.group(0))
        if open_ticks == 0:
            open_ticks = run
        elif run == open_ticks:
            open_ticks = 0
    return open_ticks > 0


def _sanitize_value(value: Any) -> Any:
    if isinstance(value, str):
        return value.strip()[:MAX_FIELD_CHARS]
    if isinstance(value, list):
        return [_sanitize_value(v) for v in value[:20]]
    if isinstance(value, dict):
        return {str(k)[:64]: _sanitize_value(v) for k, v in list(value.items())[:20]}
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return str(value)[:MAX_FIELD_CHARS]


def parse_and_strip_actions(
    text: str,
    *,
    max_bytes: int = MAX_DIRECTIVE_BYTES,
    max_actions: int = DEFAULT_MAX_ACTIONS,
) -> tuple[str, list[AgentAction]]:
    """Strip a trailing `<ollie_actions>` block outside code fences and parse valid actions."""
    if not text:
        return "", []

    match = _TRAILING_BLOCK_RE.search(text)
    if match is not None:
        if _is_inside_code_context(text, match.start()):
            return text, []
        visible = text[: match.start()].rstrip()
        raw_body = match.group("body")
        if len(raw_body.encode("utf-8")) > max_bytes:
            logger.warning(
                "Ignoring oversized <ollie_actions> block (%d bytes > %d)",
                len(raw_body.encode("utf-8")),
                max_bytes,
            )
            return visible, []
        try:
            parsed = json.loads(raw_body)
        except (json.JSONDecodeError, RecursionError) as exc:
            logger.warning("Ignoring malformed <ollie_actions> JSON: %s", exc)
            return visible, []

        if isinstance(parsed, dict):
            items = [parsed]
        elif isinstance(parsed, list):
            items = parsed
        else:
            return visible, []

        actions: list[AgentAction] = []
        for item in items:
            if len(actions) >= max_actions:
                break
            if not isinstance(item, dict):
                continue
            op = str(item.get("op", "")).strip().lower()
            if op not in ALLOWED_ACTION_OPS:
                logger.debug("Skipping unsupported <ollie_actions> op: %r", op)
                continue
            data = {
                str(k)[:64]: _sanitize_value(v)
                for k, v in item.items()
                if k != "op"
            }
            actions.append(AgentAction(op=op, data=data))
        return visible, actions

    # Defensively strip an unclosed trailing `<ollie_actions>...` (e.g., truncated turn).
    unclosed = _TRAILING_UNCLOSED_RE.search(text)
    if unclosed is not None and not _is_inside_code_context(text, unclosed.start()):
        return text[: unclosed.start()].rstrip(), []

    return text, []


def strip_all_action_blocks(text: str) -> str:
    """Remove any `<ollie_actions>` blocks defensively before silence-token matching."""
    if not text:
        return ""
    return _ANY_ACTION_BLOCK_RE.sub("", text).strip()


def escape_untrusted_text(value: str, *tag_names: str) -> str:
    """Case-insensitively escape untrusted closing delimiters and `<ollie_actions>` tags."""
    escaped = value
    for tag in tag_names:
        clean_tag = tag.strip()
        if not clean_tag:
            continue
        pat = re.compile(rf"(?i)<\s*/\s*{re.escape(clean_tag)}\s*>")
        escaped = pat.sub(f"&lt;/{clean_tag}&gt;", escaped)
    escaped = _ACTION_TAG_ESCAPE_RE.sub(
        lambda m: f"&lt;{m.group(1)}ollie_actions&gt;",
        escaped,
    )
    return escaped


def format_inline_learning_footer(applied_items: list[tuple[str, str]]) -> str:
    """Format a concise 1-line inline footer for clean private DM/CLI Tier-1 updates.

    `applied_items` is a list of `(change_id, summary)` tuples.
    """
    if not applied_items:
        return ""
    if len(applied_items) == 1:
        cid, summary = applied_items[0]
        short = summary.replace("\n", " ").strip()[:100]
        return f"_Saved: {short} (`{cid}` — `!undo` to revert)_"
    ids = ", ".join(f"`{cid}`" for cid, _ in applied_items[:3])
    extra = f" +{len(applied_items) - 3}" if len(applied_items) > 3 else ""
    return f"_Saved {len(applied_items)} updates ({ids}{extra} — `!undo` to revert)_"


def build_runtime_learning_protocol() -> str:
    """Compact runtime prompt protocol (<= 950 chars) for clean private 1:1 admin turns."""
    return (
        "### Assistant Learning Protocol\n"
        "When the user states a lasting fact, contact, workflow preference, focus, waiting-on "
        "item, or priority change in this private DM, append ONE trailing "
        "`<ollie_actions>[...]</ollie_actions>` JSON array at the end of your reply:\n"
        "- Tier 1 (auto-saved + `!undo`): `working_add` (`kind`: focus|waiting_on|context, `text`, "
        "`due_at`/`expires_at`), `working_done` (`id`|`text`), `priority_add` (`rank`: P0|P1|P2, "
        "`title`, `due_date`/`notes`), `priority_update`, `priority_done`, `memory_upsert` "
        "(`category`: fact|contact|project|preference|lesson, `mem_key`, `content`), "
        "`memory_forget` (`mem_key`).\n"
        "- Tier 3 (staged for Slack approval): `suggest_policy_edit` (`filename`: "
        "SOUL.md|USER.md|HEARTBEAT.md, `mode`: append_rule|replace_text), `suggest_email_filter` "
        "(`kind`: mute|vip, `pattern`), `suggest_memory`, `suggest_priority`.\n"
        "Emit `<ollie_actions>` ONLY when a real update or suggestion is warranted."
    )


def _trailing_tag_prefix_len(text: str, tag_lower: str) -> int:
    """Return length of the longest suffix of `text` that matches a prefix of `tag_lower`."""
    lower = text.lower()
    max_len = min(len(lower), len(tag_lower) - 1)
    for k in range(max_len, 0, -1):
        if lower.endswith(tag_lower[:k]):
            return k
    return 0


class ActionDirectiveStreamFilter:
    """Incremental streaming filter that suppresses `<ollie_actions>...</ollie_actions>` live.

    Instantiate fresh per `engine.prompt()` attempt and call `await flush()` at turn end so
    harmless text ending with `<` or a partial tag prefix is never dropped.
    """

    def __init__(self, emit: Callable[[str], Awaitable[None]]) -> None:
        self._emit = emit
        self._buf = ""
        self._suppressing = False

    async def feed(self, chunk: str) -> None:
        if not chunk:
            return
        self._buf += chunk
        await self._drain()

    async def _drain(self) -> None:
        open_lower = OPEN_TAG.lower()
        close_lower = CLOSE_TAG.lower()
        while self._buf:
            if not self._suppressing:
                lower = self._buf.lower()
                idx = lower.find(open_lower)
                if idx != -1:
                    chunk = self._buf[:idx]
                    self._buf = self._buf[idx + len(OPEN_TAG) :]
                    self._suppressing = True
                    if chunk:
                        await self._emit(chunk)
                    continue
                keep = _trailing_tag_prefix_len(self._buf, open_lower)
                emit_len = len(self._buf) - keep
                if emit_len > 0:
                    chunk = self._buf[:emit_len]
                    self._buf = self._buf[emit_len:]
                    await self._emit(chunk)
                break
            else:
                lower = self._buf.lower()
                idx = lower.find(close_lower)
                if idx != -1:
                    self._buf = self._buf[idx + len(CLOSE_TAG) :]
                    self._suppressing = False
                    continue
                # Keep only enough trailing chars to match a split `</ollie_actions>`.
                keep = _trailing_tag_prefix_len(self._buf, close_lower)
                if keep:
                    self._buf = self._buf[-keep:]
                else:
                    self._buf = ""
                break

    async def flush(self) -> None:
        """Flush any buffered non-directive tail once the stream finishes."""
        if not self._suppressing and self._buf:
            tail = self._buf
            self._buf = ""
            await self._emit(tail)
        else:
            self._buf = ""
