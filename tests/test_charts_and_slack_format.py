"""Unit tests for local Matplotlib chart rendering and rich Slack formatting/Block Kit."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock

from agy_bot.assistant import AssistantService
from agy_bot.charts import (
    BarItem,
    ChartSpec,
    MacroCardItem,
    ScatterPoint,
    parse_and_strip_charts,
    render_chart_png,
    render_charts_safe,
)
from agy_bot.config import AssistantConfig, MemoryConfig
from agy_bot.db import Database
from agy_bot.memory import MemoryStore
from agy_bot.slack_feedback import SlackFeedbackController
from agy_bot.slack_format import markdown_to_mrkdwn, markdown_to_slack_block_pages

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


def test_parse_and_render_all_chart_types() -> None:
    raw = (
        "# Market Brief\n\nSummary text.\n\n"
        '<ollie_chart>\n```json\n'
        '{"type":"macro_dashboard","title":"Macro & Sentiment","subtitle":"Dec 8, 2026",'
        '"cards":['
        '{"label":"QQQ vs 200D","value":"+1.8%","subtext":"Above 200D","status":"buy"},'
        '{"label":"VIX","value":"18.4","subtext":"Elevated","status":"caution"},'
        '{"label":"10Y Yield","value":"4.32%","subtext":"+12 bps / 20D","status":"neutral"},'
        '{"label":"Regime","value":"Caution","subtext":"65% Cap","status":"watch"}'
        '],"fear_greed_score":38,"fear_greed_label":"Fear"}\n'
        "```\n</ollie_chart>\n\n"
        "<ollie_chart>"
        '{"type":"hbar","title":"Top Quant Scores","x_label":"Blended Quant",'
        '"reference_line":4.5,"reference_label":"Strong Buy","sort_desc":true,'
        '"items":['
        '{"label":"SEZL","value":4.98,"tag":"Buy","color":"buy"},'
        '{"label":"ASX","value":4.91,"tag":"Watch","color":"watch"},'
        '{"label":"ORCL","value":2.10,"tag":"Sell","color":"sell"}'
        "]}</ollie_chart>\n\n"
        "<ollie_chart>"
        '{"type":"scatter","title":"Quant vs Drawdown","x_label":"% Off 52W High",'
        '"y_label":"Quant Score","highlight_box":{"x0":-40,"x1":-10,"y0":4.0,"y1":5.0},'
        '"highlight_label":"Dip-Buy Zone","points":['
        '{"label":"ASX","x":-32.9,"y":4.91,"color":"buy"},'
        '{"label":"EXLS","x":-3.1,"y":4.82,"color":"watch"}'
        "]}</ollie_chart>\n\n"
        "<ollie_chart>{not valid json}</ollie_chart>"
    )
    cleaned, specs = parse_and_strip_charts(raw)
    assert "<ollie_chart>" not in cleaned
    assert "Summary text." in cleaned
    assert len(specs) == 3

    rendered = render_charts_safe(specs)
    assert len(rendered) == 3
    for fname, title, png in rendered:
        assert fname.endswith(".png")
        assert title
        assert png.startswith(PNG_MAGIC)
        assert len(png) > 5000


def test_render_diverging_negative_hbar_and_direct_spec() -> None:
    spec = ChartSpec(
        type="hbar",
        title="Daily Movers",
        value_suffix="%",
        items=[
            BarItem(label="SEZL", value=5.57, tag="Buy"),
            BarItem(label="NVDA", value=-5.72, tag="Watch"),
            BarItem(label="SNDK", value=-11.35, tag="Watch"),
        ],
    )
    png = render_chart_png(spec)
    assert png.startswith(PNG_MAGIC)

    macro = ChartSpec(
        type="macro_dashboard",
        title="Cards Only",
        cards=[MacroCardItem(label="VIX", value="19.2", status="caution")],
    )
    assert render_chart_png(macro).startswith(PNG_MAGIC)

    scat = ChartSpec(
        type="scatter",
        title="Points",
        points=[ScatterPoint(label="AAPL", x=-5.0, y=4.2, color="buy")],
    )
    assert render_chart_png(scat).startswith(PNG_MAGIC)


def test_markdown_to_mrkdwn_tables_bullets_and_italics() -> None:
    md = (
        "# Pre-Market Brief\n\n"
        "* **NVDA (`-5.72%`):** *Governance overhang* continues.\n"
        "- **MU:** Downgraded by [Bernstein](https://example.com/mu).\n\n"
        "| Ticker | Price | Quant | Action |\n"
        "| --- | --- | --- | --- |\n"
        "| **ASX** | `$32.16` | 4.91 | Watch |\n"
        "| **EXLS** | `$45.47` | 4.82 | Buy |\n"
    )
    out = markdown_to_mrkdwn(md)
    # Leading bullets become clean unicode bullets without colliding with bold asterisks.
    assert "• *NVDA (`-5.72%`):* _Governance overhang_ continues." in out
    assert "• *MU:* Downgraded by <https://example.com/mu|Bernstein>." in out
    # Markdown table becomes a padded monospace code block.
    assert "```\nTicker | Price" in out
    assert "-------+-" in out
    assert "ASX    | $32.16" in out


def test_markdown_to_slack_block_pages_headers_dividers_and_native_tables() -> None:
    md = (
        "# Daily Investing Brief\n"
        "*Overview subtitle*\n\n"
        "---\n\n"
        "## 1. Macro Regime\n"
        "| Indicator | Reading |\n"
        "| --- | --- |\n"
        "| QQQ vs 200D | Below |\n\n"
        "## 2. Buy / Sell Signals\n"
        "| Ticker | Action | R:R | Note |\n"
        "| --- | --- | --- | --- |\n"
        "| **SEZL** | 🟢 Buy | 2.2:1 | Starter / CSP `$140` |\n"
        "| **ORCL** | 🟡 Watch |  | Wait past earnings |\n"
    )
    pages = markdown_to_slack_block_pages(md)
    # Two native tables must split cleanly across two pages (Slack allows max 1 table per message),
    # carrying "## 2. Buy / Sell Signals" with the second table!
    assert len(pages) == 2

    blocks_p1, fallback_p1 = pages[0]
    types_p1 = [b["type"] for b in blocks_p1]
    assert types_p1[0] == "header"
    assert blocks_p1[0]["text"]["text"] == "Daily Investing Brief"
    assert types_p1.count("table") == 1
    assert "Daily Investing Brief" in fallback_p1

    blocks_p2, _ = pages[1]
    types_p2 = [b["type"] for b in blocks_p2]
    assert types_p2.count("table") == 1
    assert blocks_p2[0]["type"] == "section"
    assert "Buy / Sell Signals" in blocks_p2[0]["text"]["text"]
    tbl = next(b for b in blocks_p2 if b["type"] == "table")
    assert len(tbl["rows"]) == 3
    # Header row cells are bold rich_text; empty cell becomes "—"; Note column wraps.
    assert tbl["rows"][0][0]["elements"][0]["elements"][0]["style"] == {"bold": True}
    assert tbl["rows"][2][2]["elements"][0]["elements"][0]["text"] == "—"
    assert tbl["column_settings"][3]["is_wrapped"] is True


async def test_proactive_alert_uploads_charts_and_handles_missing_scope(tmp_path: Path) -> None:
    db = Database(tmp_path / "bot.db")
    await db.initialize()
    memory = MemoryStore(tmp_path / "workspace", db, MemoryConfig())
    memory.init_workspace()
    assistant = AssistantService(db=db, memory=memory, config=AssistantConfig())
    await assistant.load_caches()

    client = AsyncMock()
    client.chat_postMessage.return_value = {"ok": True, "ts": "200.1"}
    client.files_upload_v2.return_value = {"ok": True}

    fb = SlackFeedbackController(
        allowed_user_ids={"U_ADMIN"},
        db=db,
        assistant=assistant,
        get_client=lambda: client,
        resolve_channel=AsyncMock(return_value="D_ADMIN"),
    )
    chart = ChartSpec(
        type="hbar",
        title="Quant Top 2",
        items=[BarItem(label="SEZL", value=4.98, color="buy")],
    )
    ch, ts, _ = await fb.post_proactive_alert(
        event_kind="schedule.cron",
        text="# Investing Brief\n\n## Signals\n- **SEZL**: Buy",
        job_id="stock_pre_market",
        channel_id="C_INVESTING",
        charts=[chart],
    )
    assert ch == "C_INVESTING" and ts == "200.1"
    blocks = client.chat_postMessage.call_args.kwargs["blocks"]
    assert blocks[0]["type"] == "header"
    assert client.files_upload_v2.call_count == 1
    upload_kwargs = client.files_upload_v2.call_args.kwargs
    assert upload_kwargs["channel"] == "C_INVESTING"
    assert upload_kwargs["content"].startswith(PNG_MAGIC)

    # Missing scope error is non-fatal (alert still succeeds).
    client.files_upload_v2.side_effect = RuntimeError("Slack API error: missing_scope files:write")
    ch2, ts2, _ = await fb.post_proactive_alert(
        event_kind="schedule.cron",
        text="# Brief 2\nBody",
        channel_id="C_INVESTING",
        charts=[chart],
    )
    assert ch2 == "C_INVESTING" and ts2 == "200.1"
