"""Local private chart parser & headless Matplotlib PNG renderer for Slack visuals.

Agents emit declarative JSON inside `<ollie_chart>...</ollie_chart>` blocks (zero arbitrary code
execution, zero third-party chart URLs). Ollie Bot parses, validates, strips those tags from text,
and renders crisp high-DPI PNG charts locally in memory for Slack upload.
"""

from __future__ import annotations

import io
import json
import logging
import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

logger = logging.getLogger("agy_bot.charts")

_CHART_BLOCK_RE = re.compile(
    r"<ollie_chart>\s*([\s\S]*?)\s*</ollie_chart>",
    re.IGNORECASE,
)
_CHART_TAG_STRIP_RE = re.compile(
    r"</?ollie_chart\b[^>]*>",
    re.IGNORECASE,
)

MAX_CHARTS_PER_TURN = 4
MAX_ITEMS_PER_CHART = 30

# Clean modern dark-slate financial palette (renders crisp on both light and dark Slack themes).
_BG_FIG = "#0F172A"
_BG_AX = "#1E293B"
_BG_CARD = "#1E293B"
_BORDER = "#334155"
_TEXT_MAIN = "#F8FAFC"
_TEXT_MUTED = "#94A3B8"
_GRID = "#334155"

_SIGNAL_COLORS: dict[str, str] = {
    "buy": "#22C55E",
    "strong_buy": "#16A34A",
    "bull": "#22C55E",
    "positive": "#22C55E",
    "green": "#22C55E",
    "watch": "#F59E0B",
    "caution": "#F59E0B",
    "amber": "#F59E0B",
    "yellow": "#F59E0B",
    "hold": "#64748B",
    "neutral": "#64748B",
    "slate": "#64748B",
    "sell": "#EF4444",
    "strong_sell": "#DC2626",
    "bear": "#EF4444",
    "negative": "#EF4444",
    "red": "#EF4444",
    "blue": "#38BDF8",
    "accent": "#38BDF8",
    "purple": "#A78BFA",
}


class MacroCardItem(BaseModel):
    model_config = ConfigDict(extra="ignore")

    label: str = Field(min_length=1, max_length=40)
    value: str = Field(min_length=1, max_length=40)
    subtext: str = Field(default="", max_length=60)
    status: str = Field(default="neutral", max_length=20)


class BarItem(BaseModel):
    model_config = ConfigDict(extra="ignore")

    label: str = Field(min_length=1, max_length=32)
    value: float
    tag: str = Field(default="", max_length=24)
    color: str = Field(default="", max_length=20)


class ScatterPoint(BaseModel):
    model_config = ConfigDict(extra="ignore")

    label: str = Field(min_length=1, max_length=16)
    x: float
    y: float
    color: str = Field(default="", max_length=20)


class ChartSpec(BaseModel):
    """Validated declarative visual specification emitted via `<ollie_chart>`."""

    model_config = ConfigDict(extra="ignore")

    type: Literal["macro_dashboard", "hbar", "scatter"]
    title: str = Field(min_length=1, max_length=120)
    subtitle: str = Field(default="", max_length=160)
    filename: str = Field(default="", max_length=64)

    # macro_dashboard fields
    cards: list[MacroCardItem] = Field(default_factory=list, max_length=6)
    fear_greed_score: float | None = Field(default=None, ge=0.0, le=100.0)
    fear_greed_label: str = Field(default="", max_length=40)

    # hbar fields
    items: list[BarItem] = Field(default_factory=list, max_length=MAX_ITEMS_PER_CHART)
    x_label: str = Field(default="", max_length=60)
    value_suffix: str = Field(default="", max_length=12)
    value_prefix: str = Field(default="", max_length=8)
    reference_line: float | None = None
    reference_label: str = Field(default="", max_length=40)
    sort_desc: bool = False

    # scatter fields
    points: list[ScatterPoint] = Field(default_factory=list, max_length=MAX_ITEMS_PER_CHART)
    y_label: str = Field(default="", max_length=60)
    x_min: float | None = None
    x_max: float | None = None
    y_min: float | None = None
    y_max: float | None = None
    highlight_box: dict[str, float] | None = None
    highlight_label: str = Field(default="", max_length=40)

    def safe_filename(self, index: int = 1) -> str:
        raw = self.filename.strip() or f"{self.type}_{index}"
        cleaned = re.sub(r"[^a-zA-Z0-9_-]+", "_", raw).strip("_")[:48] or f"chart_{index}"
        if not cleaned.lower().endswith(".png"):
            cleaned += ".png"
        return cleaned


def _resolve_color(name: str, *, default: str = "#38BDF8") -> str:
    low = (name or "").strip().lower()
    if not low:
        return default
    if low in _SIGNAL_COLORS:
        return _SIGNAL_COLORS[low]
    if re.fullmatch(r"#[0-9a-f]{6}", low):
        return low
    return default


def parse_and_strip_charts(text: str) -> tuple[str, list[ChartSpec]]:
    """Extract up to MAX_CHARTS_PER_TURN validated ChartSpecs and strip all chart blocks."""
    if not text:
        return "", []

    charts: list[ChartSpec] = []

    def _replace(match: re.Match[str]) -> str:
        raw_body = match.group(1).strip()
        # Strip optional ```json ... ``` wrapper inside the tag.
        if raw_body.startswith("```"):
            lines = raw_body.splitlines()
            if lines and lines[0].startswith("```"):
                lines = lines[1:]
            if lines and lines[-1].strip() == "```":
                lines = lines[:-1]
            raw_body = "\n".join(lines).strip()
        if len(charts) < MAX_CHARTS_PER_TURN and raw_body:
            try:
                parsed = json.loads(raw_body)
                items = parsed if isinstance(parsed, list) else [parsed]
                for item in items:
                    if len(charts) >= MAX_CHARTS_PER_TURN:
                        break
                    if isinstance(item, dict):
                        charts.append(ChartSpec.model_validate(item))
            except (json.JSONDecodeError, ValidationError) as exc:
                logger.warning("Ignoring malformed <ollie_chart> block: %s", exc)
        return ""

    cleaned = _CHART_BLOCK_RE.sub(_replace, text)
    cleaned = _CHART_TAG_STRIP_RE.sub("", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    return cleaned, charts


def _render_macro_dashboard(spec: ChartSpec) -> bytes:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.patches as patches
    import matplotlib.pyplot as plt

    has_fg = spec.fear_greed_score is not None
    cards = spec.cards[:6]
    fig_h = 3.6 if has_fg else 2.4
    fig = plt.figure(figsize=(10.5, fig_h), dpi=200, facecolor=_BG_FIG)
    ax = fig.add_axes([0.02, 0.04, 0.96, 0.92], facecolor=_BG_FIG)
    ax.set_xlim(0, 100)
    ax.set_ylim(0, 100)
    ax.axis("off")

    # Header
    ax.text(
        1.5,
        93,
        spec.title,
        color=_TEXT_MAIN,
        fontsize=14,
        fontweight="bold",
        va="top",
        ha="left",
    )
    if spec.subtitle:
        ax.text(
            1.5,
            82.5 if has_fg else 78,
            spec.subtitle,
            color=_TEXT_MUTED,
            fontsize=9.5,
            va="top",
            ha="left",
        )

    # KPI Cards row
    if cards:
        n = len(cards)
        gap = 1.8
        total_w = 97.0 - gap * (n - 1)
        card_w = total_w / n
        card_y = 43 if has_fg else 12
        card_h = 32 if has_fg else 56
        for i, card in enumerate(cards):
            x0 = 1.5 + i * (card_w + gap)
            accent = _resolve_color(card.status, default="#38BDF8")
            rect = patches.FancyBboxPatch(
                (x0, card_y),
                card_w,
                card_h,
                boxstyle="round,pad=0.6,rounding_size=2.0",
                facecolor=_BG_CARD,
                edgecolor=_BORDER,
                linewidth=1.1,
            )
            ax.add_patch(rect)
            # Top accent bar on each card
            bar = patches.FancyBboxPatch(
                (x0 + 0.4, card_y + card_h - 1.8),
                card_w - 0.8,
                1.8,
                boxstyle="round,pad=0.0,rounding_size=0.8",
                facecolor=accent,
                edgecolor="none",
            )
            ax.add_patch(bar)
            ax.text(
                x0 + 2.0,
                card_y + card_h - 5.5,
                card.label.upper(),
                color=_TEXT_MUTED,
                fontsize=7.8,
                fontweight="bold",
                va="top",
            )
            ax.text(
                x0 + 2.0,
                card_y + card_h * 0.46,
                card.value,
                color=_TEXT_MAIN,
                fontsize=14.5 if n <= 4 else 12.0,
                fontweight="bold",
                va="center",
            )
            if card.subtext:
                ax.text(
                    x0 + 2.0,
                    card_y + 4.5,
                    card.subtext,
                    color=accent,
                    fontsize=8.3,
                    fontweight="semibold",
                    va="bottom",
                )

    # CNN Fear & Greed 0–100 horizontal gauge bar
    if has_fg:
        score = float(spec.fear_greed_score or 0.0)
        fg_label = spec.fear_greed_label or (
            "Extreme Fear"
            if score < 25
            else "Fear"
            if score < 45
            else "Neutral"
            if score <= 55
            else "Greed"
            if score < 75
            else "Extreme Greed"
        )
        ax.text(
            1.5,
            34.5,
            f"CNN FEAR & GREED INDEX:  {score:.0f} / 100  ({fg_label})",
            color=_TEXT_MAIN,
            fontsize=10.0,
            fontweight="bold",
            va="bottom",
        )
        bar_x, bar_y, bar_w, bar_h = 1.5, 19.0, 97.0, 10.5
        zones = [
            (0, 25, "#DC2626", "Extreme Fear"),
            (25, 45, "#F97316", "Fear"),
            (45, 55, "#EAB308", "Neutral"),
            (55, 75, "#84CC16", "Greed"),
            (75, 100, "#16A34A", "Extreme Greed"),
        ]
        for z0, z1, col, zname in zones:
            zx = bar_x + bar_w * (z0 / 100.0)
            zw = bar_w * ((z1 - z0) / 100.0)
            ax.add_patch(
                patches.Rectangle((zx, bar_y), zw, bar_h, facecolor=col, edgecolor=_BG_FIG, lw=1.2)
            )
            ax.text(
                zx + zw / 2,
                bar_y - 4.5,
                zname,
                color=_TEXT_MUTED,
                fontsize=7.6,
                ha="center",
                va="top",
            )
        # Needle marker
        mx = bar_x + bar_w * (max(0.0, min(100.0, score)) / 100.0)
        ax.plot([mx, mx], [bar_y - 2.0, bar_y + bar_h + 2.5], color="#FFFFFF", lw=2.6, zorder=10)
        ax.scatter([mx], [bar_y + bar_h + 2.5], color="#FFFFFF", s=45, zorder=11)

    buf = io.BytesIO()
    fig.savefig(buf, format="png", facecolor=_BG_FIG, dpi=200)
    plt.close(fig)
    return buf.getvalue()


def _render_hbar(spec: ChartSpec) -> bytes:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    items = list(spec.items[:MAX_ITEMS_PER_CHART])
    if not items:
        raise ValueError("hbar chart requires at least one item")
    if spec.sort_desc:
        items.sort(key=lambda x: x.value, reverse=True)

    labels = [it.label for it in items][::-1]
    values = [it.value for it in items][::-1]
    tags = [it.tag for it in items][::-1]
    colors = [
        _resolve_color(
            it.color,
            default=("#22C55E" if it.value >= 0 else "#EF4444"),
        )
        for it in items
    ][::-1]

    fig_h = max(3.2, min(9.5, 1.45 + 0.44 * len(items)))
    fig, ax = plt.subplots(figsize=(10.2, fig_h), dpi=200, facecolor=_BG_FIG)
    ax.set_facecolor(_BG_AX)

    y_pos = list(range(len(labels)))
    bars = ax.barh(y_pos, values, height=0.64, color=colors, edgecolor="none", zorder=3)

    ax.set_yticks(y_pos)
    ax.set_yticklabels(labels, color=_TEXT_MAIN, fontsize=10, fontweight="bold")
    ax.tick_params(axis="x", colors=_TEXT_MUTED, labelsize=9)
    ax.tick_params(axis="y", length=0, pad=8)
    ax.grid(axis="x", color=_GRID, linestyle="--", alpha=0.55, zorder=1)
    for spine in ("top", "right"):
        ax.spines[spine].set_visible(False)
    for spine in ("left", "bottom"):
        ax.spines[spine].set_color(_BORDER)

    vmin, vmax = min(values), max(values)
    has_neg = vmin < 0
    span = max(abs(vmax - vmin), abs(vmax), abs(vmin), 1.0)
    pad_right = span * 0.24
    pad_left = span * 0.24 if has_neg else 0.0
    left_lim = (vmin - pad_left) if has_neg else min(0.0, vmin)
    right_lim = max(0.0, vmax) + pad_right
    ax.set_xlim(left_lim, right_lim)

    if has_neg:
        ax.axvline(0.0, color=_TEXT_MUTED, linewidth=1.0, zorder=2)

    if spec.reference_line is not None:
        ax.axvline(
            spec.reference_line,
            color="#38BDF8",
            linestyle=":",
            linewidth=1.5,
            zorder=4,
        )
        if spec.reference_label:
            ax.text(
                spec.reference_line,
                len(labels) - 0.35,
                f" {spec.reference_label}",
                color="#38BDF8",
                fontsize=8.5,
                fontweight="semibold",
                va="bottom",
                ha="left",
            )

    offset = span * 0.018
    for bar, val, tag in zip(bars, values, tags, strict=True):
        val_str = f"{spec.value_prefix}{val:+.2f}{spec.value_suffix}" if (
            has_neg and spec.value_suffix == "%"
        ) else f"{spec.value_prefix}{val:.2f}{spec.value_suffix}"
        annot = f"{val_str}  ({tag})" if tag else val_str
        y_mid = bar.get_y() + bar.get_height() / 2
        if val >= 0:
            ax.text(
                val + offset,
                y_mid,
                annot,
                va="center",
                ha="left",
                color=_TEXT_MAIN,
                fontsize=8.8,
                fontweight="semibold",
            )
        else:
            ax.text(
                val - offset,
                y_mid,
                annot,
                va="center",
                ha="right",
                color=_TEXT_MAIN,
                fontsize=8.8,
                fontweight="semibold",
            )

    if spec.x_label:
        ax.set_xlabel(spec.x_label, color=_TEXT_MUTED, fontsize=9.5, labelpad=6)

    fig.suptitle(
        spec.title,
        x=0.03,
        y=0.97,
        ha="left",
        color=_TEXT_MAIN,
        fontsize=13.5,
        fontweight="bold",
    )
    if spec.subtitle:
        fig.text(0.03, 0.915 if fig_h < 4.5 else 0.93, spec.subtitle, color=_TEXT_MUTED, fontsize=9)

    fig.tight_layout(rect=[0.01, 0.01, 0.99, 0.89])
    buf = io.BytesIO()
    fig.savefig(buf, format="png", facecolor=_BG_FIG, dpi=200)
    plt.close(fig)
    return buf.getvalue()


def _render_scatter(spec: ChartSpec) -> bytes:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.patches as patches
    import matplotlib.pyplot as plt

    points = list(spec.points[:MAX_ITEMS_PER_CHART])
    if not points:
        raise ValueError("scatter chart requires at least one point")

    fig, ax = plt.subplots(figsize=(10.0, 5.4), dpi=200, facecolor=_BG_FIG)
    ax.set_facecolor(_BG_AX)

    xs = [p.x for p in points]
    ys = [p.y for p in points]
    colors = [_resolve_color(p.color, default="#38BDF8") for p in points]

    x_span = max(max(xs) - min(xs), 1.0)
    y_span = max(max(ys) - min(ys), 0.5)
    xmin = spec.x_min if spec.x_min is not None else min(xs) - x_span * 0.14
    xmax = spec.x_max if spec.x_max is not None else max(xs) + x_span * 0.14
    ymin = spec.y_min if spec.y_min is not None else min(ys) - y_span * 0.16
    ymax = spec.y_max if spec.y_max is not None else max(ys) + y_span * 0.16
    ax.set_xlim(xmin, xmax)
    ax.set_ylim(ymin, ymax)

    if spec.highlight_box:
        bx0 = float(spec.highlight_box.get("x0", xmin))
        bx1 = float(spec.highlight_box.get("x1", xmax))
        by0 = float(spec.highlight_box.get("y0", ymin))
        by1 = float(spec.highlight_box.get("y1", ymax))
        ax.add_patch(
            patches.Rectangle(
                (bx0, by0),
                bx1 - bx0,
                by1 - by0,
                facecolor="#22C55E",
                alpha=0.12,
                edgecolor="#22C55E",
                linestyle="--",
                linewidth=1.1,
                zorder=1,
            )
        )
        if spec.highlight_label:
            ax.text(
                bx0 + (bx1 - bx0) * 0.04,
                by1 - (by1 - by0) * 0.08,
                spec.highlight_label,
                color="#4ADE80",
                fontsize=8.5,
                fontweight="bold",
                va="top",
                zorder=2,
            )

    ax.scatter(xs, ys, c=colors, s=95, edgecolors="#F8FAFC", linewidths=0.9, zorder=4)
    for idx, p in enumerate(points):
        dy = 7 if idx % 2 == 0 else -12
        ax.annotate(
            p.label,
            (p.x, p.y),
            textcoords="offset points",
            xytext=(6, dy),
            color=_TEXT_MAIN,
            fontsize=8.8,
            fontweight="bold",
            zorder=5,
        )

    ax.grid(color=_GRID, linestyle="--", alpha=0.5, zorder=0)
    ax.tick_params(colors=_TEXT_MUTED, labelsize=9)
    for spine in ("top", "right"):
        ax.spines[spine].set_visible(False)
    for spine in ("left", "bottom"):
        ax.spines[spine].set_color(_BORDER)

    if spec.x_label:
        ax.set_xlabel(spec.x_label, color=_TEXT_MUTED, fontsize=9.5, labelpad=6)
    if spec.y_label:
        ax.set_ylabel(spec.y_label, color=_TEXT_MUTED, fontsize=9.5, labelpad=6)

    fig.suptitle(
        spec.title,
        x=0.03,
        y=0.97,
        ha="left",
        color=_TEXT_MAIN,
        fontsize=13.5,
        fontweight="bold",
    )
    if spec.subtitle:
        fig.text(0.03, 0.92, spec.subtitle, color=_TEXT_MUTED, fontsize=9)

    fig.tight_layout(rect=[0.01, 0.01, 0.99, 0.89])
    buf = io.BytesIO()
    fig.savefig(buf, format="png", facecolor=_BG_FIG, dpi=200)
    plt.close(fig)
    return buf.getvalue()


def render_chart_png(spec: ChartSpec) -> bytes:
    """Render a validated ChartSpec into high-DPI PNG bytes in memory."""
    if spec.type == "macro_dashboard":
        return _render_macro_dashboard(spec)
    if spec.type == "hbar":
        return _render_hbar(spec)
    if spec.type == "scatter":
        return _render_scatter(spec)
    raise ValueError(f"Unsupported chart type: {spec.type!r}")


def render_charts_safe(
    specs: list[ChartSpec] | tuple[ChartSpec, ...],
) -> list[tuple[str, str, bytes]]:
    """Render each ChartSpec safely; return list of `(filename, title, png_bytes)`."""
    rendered: list[tuple[str, str, bytes]] = []
    for idx, spec in enumerate(specs[:MAX_CHARTS_PER_TURN], start=1):
        try:
            png = render_chart_png(spec)
            rendered.append((spec.safe_filename(idx), spec.title, png))
        except Exception as exc:
            logger.warning("Failed rendering chart %s (%s): %s", spec.title, spec.type, exc)
    return rendered


def format_chart_schema_hint() -> str:
    """Compact schema guide for prompts that request visual charts."""
    return (
        "To attach visual PNG charts in Slack, emit 1-2 `<ollie_chart>{...}</ollie_chart>` JSON "
        "blocks (Ollie Bot renders them locally and strips the tags). Supported `type` values:\n"
        '1. `macro_dashboard`: `{"type":"macro_dashboard","title":"...","subtitle":"...",'
        '"cards":[{"label":"QQQ vs 200D","value":"-1.2%","subtext":"Below 200D",'
        '"status":"caution"}],"fear_greed_score":40,"fear_greed_label":"Fear"}`\n'
        '2. `hbar`: `{"type":"hbar","title":"...","subtitle":"...","x_label":"Quant Score",'
        '"reference_line":4.5,"reference_label":"Strong Buy","sort_desc":true,'
        '"items":[{"label":"SEZL","value":4.98,"tag":"Buy","color":"buy"}]}`\n'
        '3. `scatter`: `{"type":"scatter","title":"...","x_label":"% Off 52W High",'
        '"y_label":"Blended Quant","highlight_box":{"x0":-35,"x1":-10,"y0":4.0,"y1":5.0},'
        '"highlight_label":"Dip-Buy Zone",'
        '"points":[{"label":"ASX","x":-32.9,"y":4.91,"color":"buy"}]}`'
    )


__all__ = [
    "BarItem",
    "ChartSpec",
    "MacroCardItem",
    "MAX_CHARTS_PER_TURN",
    "ScatterPoint",
    "format_chart_schema_hint",
    "parse_and_strip_charts",
    "render_chart_png",
    "render_charts_safe",
]
