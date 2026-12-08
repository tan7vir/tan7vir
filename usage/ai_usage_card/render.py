"""Draw the card as SVG, light and dark, from a `Summary` and nothing else.

Two layouts share the pieces below: the wide card (840 wide) and a narrow phone card (400 wide,
one column, text no smaller than 15, so it stays readable when GitHub scales it to a 360px screen).
Colours come from the profile's `assets/banner.svg` (dark navy panel, amber, coral, violet,
teal and green accents). The caller runs `privacy.check_privacy` on the output.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date
from typing import List, Tuple
from xml.sax.saxutils import escape

from .summarise import Summary, WeekTotal

WIDTH, HEIGHT = 840, 392
PHONE_WIDTH = 400
MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
SANS = "'Segoe UI', 'Helvetica Neue', Arial, sans-serif"
MONO = "'Courier New', ui-monospace, monospace"
CURRENT_WEEK_OPACITY = 0.4


@dataclass(frozen=True)
class Theme:
    name: str
    bg_from: str
    bg_to: str
    border: str
    text: str
    muted: str
    track: str
    bars: str
    cost: str
    models: str
    tools: dict


# tan7vir: the colours of the profile (`hero/stack.mjs` THEMES): dark bg #0a0a0b, text #f5f2ea, accent #ff7a1a; light bg
# #f5f2ea, text #111111, accent #c45a0e. The accent draws the bars. Light cost text is darker than the accent, which has
# only 3.9:1 on the light bg (text needs 4.5:1). `tests/test_tan7vir.py` checks every pair.
DARK = Theme("dark", "#0a0a0b", "#141416", "#2c2c30", "#f5f2ea", "#a3a097", "#222226", "#ff7a1a", "#ff7a1a", "#a58bee",
             {"Claude Code": "#E4715C", "Codex": "#4FC3D9", "Grok": "#9C82E2", "Cursor": "#4EB586", "default": "#E8A33D"})
LIGHT = Theme("light", "#f5f2ea", "#efebe0", "#d6d0c0", "#111111", "#5b574e", "#e0dbcc", "#c45a0e", "#a34a06", "#6f50c8",
              {"Claude Code": "#B8432C", "Codex": "#0B7A93", "Grok": "#6f50c8", "Cursor": "#1A7A50", "default": "#9A6414"})

def fmt_tokens(tokens: int) -> str:
    """1.2B, 12.3M, 123M, 4.5K; a real zero stays "0"."""
    if tokens < 1000:
        return str(int(tokens))
    for power, suffix in enumerate("KMBT", start=1):
        scaled = tokens / 1000.0 ** power
        digits = 1 if round(scaled, 1) < 100 else 0
        if round(scaled, digits) < 1000 or suffix == "T":  # 999.96K must not print as 1000.0K
            return "%.*f%s" % (digits, scaled, suffix)
    raise AssertionError("unreachable")


def fmt_cost(cost: float) -> str:
    if cost <= 0:
        return "$0"
    if round(cost, 2) < 100:  # 99.996 must not print as $100.00
        return "$%.2f" % cost
    return "${:,}".format(int(round(cost)))


def fmt_day(day: date) -> str:
    return "%d %s" % (day.day, MONTHS[day.month - 1])


def fmt_date(day: date) -> str:
    return "%d %s %d" % (day.day, MONTHS[day.month - 1], day.year)


def _clip(label: str, limit: int) -> str:
    return label if len(label) <= limit else label[:limit - 1] + "…"


def _text(x: float, y: float, content: str, size: int, fill: str, anchor: str = "start", weight: int = 400,
          family: str = SANS, spacing: float = 0) -> str:
    extra = ' letter-spacing="%s"' % spacing if spacing else ""
    return ('<text x="%s" y="%s" font-family="%s" font-size="%d" font-weight="%d" fill="%s" text-anchor="%s"%s>%s</text>'
            % (x, y, family, size, weight, fill, anchor, extra, escape(content)))


def period_label(summary: Summary) -> str:
    """The card's period: the real first day while the history is still growing, then the rolling six months."""
    return "LAST 6 MONTHS" if summary.full_window else "SINCE " + fmt_date(summary.first_day).upper()


def _week_title(week: WeekTotal) -> str:
    span = fmt_day(week.first) if week.first == week.last else "%s to %s" % (fmt_day(week.first), fmt_day(week.last))
    return "%s%s: %s, %s" % (span, " (so far)" if week.current else "", fmt_tokens(week.tokens), fmt_cost(week.cost_usd))


MIN_BAR = 2.0  # tan7vir: the thinnest bar that stays readable, in px
NARROWEST_CHART = 360  # tan7vir: the width of the chart in the phone layout; both layouts use the same bars
BAR_SHARE = 0.76


def _bars(summary: Summary) -> Tuple[str, List[WeekTotal]]:
    """tan7vir: the unit of the chart and its bars. One bar per week, unless that makes a bar of the phone layout thinner
    than `MIN_BAR`: then one bar per calendar month, clipped to the days of the card (the same type as a week)."""
    weeks = summary.weekly
    if NARROWEST_CHART / max(len(weeks), 1) * BAR_SHARE >= MIN_BAR:
        return "WEEK", weeks
    months = []  # type: List[WeekTotal]
    for total in summary.daily:
        last = months[-1] if months else None
        if last is not None and (last.first.year, last.first.month) == (total.day.year, total.day.month):
            months[-1] = WeekTotal(last.first, total.day, last.tokens + total.tokens, last.cost_usd + total.cost_usd, False)
        else:
            months.append(WeekTotal(total.day, total.day, total.tokens, total.cost_usd, False))
    if months:
        months[-1] = replace(months[-1], current=months[-1].last == summary.last_day)
    return "MONTH", months


def _chart(summary: Summary, theme: Theme, x0: float, baseline: float, width: float, height: float) -> List[str]:
    """One bar per week, Monday to Sunday (per month on a long history, see `_bars`). The current bar is drawn faded: it is not finished, so a low bar there is not a drop."""
    parts = []
    weekly = _bars(summary)[1]
    peak = max([w.tokens for w in weekly] + [0])
    slot = width / max(len(weekly), 1)
    bar = slot * BAR_SHARE
    for i, week in enumerate(weekly):
        x = round(x0 + i * slot + (slot - bar) / 2, 2)
        if week.tokens > 0:
            h = max(2.0, round(week.tokens / peak * height, 2))
            parts.append('<rect x="%s" y="%s" width="%s" height="%s" rx="2" fill="%s"%s><title>%s</title></rect>'
                         % (x, round(baseline - h, 2), round(bar, 2), h, theme.bars,
                            ' fill-opacity="%s"' % CURRENT_WEEK_OPACITY if week.current else "", escape(_week_title(week))))
        else:  # a real zero is drawn as a thin stub, never left blank
            parts.append('<rect x="%s" y="%s" width="%s" height="1.5" fill="%s"/>' % (x, baseline - 1.5, round(bar, 2), theme.muted))
    parts.append('<line x1="%s" y1="%s" x2="%s" y2="%s" stroke="%s" stroke-width="1"/>' % (x0, baseline + 0.5, x0 + width, baseline + 0.5, theme.border))
    return parts


def _heading(x: float, y: float, label: str, theme: Theme, size: int = 13) -> str:
    return _text(x, y, label, size, theme.muted, weight=700, family=MONO, spacing=2)


def _open(summary: Summary, theme: Theme, width: int, height: int) -> List[str]:
    """The svg tag, the background and the border."""
    period = "over the last 6 months" if summary.full_window else "since " + fmt_date(summary.first_day)
    label = "AI usage %s: %s tokens, %s API-equivalent" % (period, fmt_tokens(summary.total_tokens), fmt_cost(summary.total_cost_usd))
    if summary.lines_added is not None:  # tan7vir
        label += ", %s lines added" % fmt_tokens(summary.lines_added)
    return [
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 %d %d" width="%d" height="%d" role="img" aria-label="%s">'
        % (width, height, width, height, escape(label)),
        '<defs><linearGradient id="bg" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="%s"/><stop offset="1" stop-color="%s"/></linearGradient></defs>'
        % (theme.bg_from, theme.bg_to),
        '<rect width="%d" height="%d" rx="16" fill="url(#bg)"/>' % (width, height),
        '<rect x="0.75" y="0.75" width="%s" height="%s" rx="15.5" fill="none" stroke="%s" stroke-width="1.5"/>'
        % (width - 1.5, height - 1.5, theme.border),
    ]


def _tool_rows(summary: Summary, t: Theme, x: float, right: float, tokens_x: float, y0: float, pitch: float) -> List[str]:
    out = []
    for i, tool in enumerate(summary.tools):
        y = y0 + i * pitch
        colour = t.tools.get(tool.label, t.tools["default"])
        out.append('<circle cx="%s" cy="%s" r="5" fill="%s"/>' % (x + 6, y - 5, colour))
        out.append(_text(x + 20, y, _clip(tool.label, 16), 15, t.text))
        out.append(_text(tokens_x, y, fmt_tokens(tool.tokens), 15, t.text, anchor="end", weight=700))
        out.append(_text(right, y, fmt_cost(tool.cost_usd), 15, t.cost, anchor="end"))
    if not summary.tools:
        out.append(_text(x, y0, "No usage in this period", 15, t.muted))
    return out


def _model_rows(summary: Summary, t: Theme, x: float, right: float, tokens_x: float, y0: float, pitch: float, clip: int) -> List[str]:
    out = []
    bar_width = right - x
    for i, model in enumerate(summary.models):
        y = y0 + i * pitch
        share = model.tokens / summary.total_tokens if summary.total_tokens else 0
        out.append(_text(x, y, _clip(model.label, clip), 15, t.muted if model.label == "other" else t.text))
        out.append(_text(tokens_x, y, fmt_tokens(model.tokens), 15, t.text, anchor="end", weight=700))
        out.append(_text(right, y, fmt_cost(model.cost_usd), 15, t.cost, anchor="end"))
        out.append('<rect x="%s" y="%s" width="%s" height="3" rx="1.5" fill="%s"/>' % (x, y + 6, bar_width, t.track))
        if share > 0:
            out.append('<rect x="%s" y="%s" width="%s" height="3" rx="1.5" fill="%s"/>' % (x, y + 6, max(2.0, round(bar_width * share, 2)), t.models))
    if not summary.models:
        out.append(_text(x, y0, "No usage in this period", 15, t.muted))
    return out


def render(summary: Summary, theme: Theme) -> str:
    """The wide card, 840 x 392."""
    t = theme
    out = _open(summary, t, WIDTH, HEIGHT)
    add = out.append

    # Header: label, updated date, the two headline numbers.
    add(_text(28, 38, "AI USAGE · " + period_label(summary), 14, t.muted, weight=700, family=MONO, spacing=3))
    add(_text(812, 38, "updated " + fmt_date(summary.updated), 14, t.muted, anchor="end"))
    add(_text(28, 88, fmt_tokens(summary.total_tokens), 46, t.text, weight=800))
    add(_text(28, 112, "tokens", 15, t.muted))
    add(_text(300, 88, fmt_cost(summary.total_cost_usd), 46, t.cost, weight=800))
    add(_text(300, 112, "API-equivalent", 15, t.muted))
    if summary.lines_added is not None:  # tan7vir: the third headline number
        add(_text(572, 88, fmt_tokens(summary.lines_added), 46, t.text, weight=800))
        add(_text(572, 112, "lines added", 15, t.muted))
    add('<line x1="28" y1="128" x2="812" y2="128" stroke="%s" stroke-width="1"/>' % t.border)

    # Left column: daily tokens, then the split by tool.
    unit, bars = _bars(summary)  # tan7vir: weeks, or months on a long history
    peak = max([w.tokens for w in bars] + [0])
    add(_heading(28, 156, "TOKENS PER " + unit, t))
    add(_text(400, 156, "peak " + fmt_tokens(peak), 13, t.muted, anchor="end"))
    out.extend(_chart(summary, t, 28, 236, 372, 64))
    add(_text(28, 258, fmt_day(summary.first_day), 13, t.muted))
    add(_text(400, 258, fmt_day(summary.last_day), 13, t.muted, anchor="end"))
    add(_heading(28, 290, "BY TOOL", t))
    out.extend(_tool_rows(summary, t, 28, 400, 300, 314, 22))

    # Right column: top models.
    add(_heading(440, 156, "TOP MODELS", t))
    out.extend(_model_rows(summary, t, 440, 812, 722, 188, 28, 28))
    add("</svg>")
    return "\n".join(out) + "\n"


def render_phone(summary: Summary, theme: Theme) -> str:
    """The phone card: 400 wide, one column, no text under 15 (about 11px at the 294px GitHub gives it on a 360px phone). Its height follows the rows."""
    t = theme
    left, right = 20, 380
    tool_pitch, model_pitch = 26, 32
    tools_y = 346
    models_head = tools_y + max(len(summary.tools), 1) * tool_pitch + 22
    models_y = models_head + 32
    last_model_y = models_y + (max(len(summary.models), 1) - 1) * model_pitch
    height = last_model_y + 28  # the last row's share bar ends 9 below its baseline; the rest is padding
    out = _open(summary, t, PHONE_WIDTH, height)
    add = out.append
    cost = fmt_cost(summary.total_cost_usd)
    cost_size = 40 if len(cost) <= 8 else 32  # "$123,456" fits between x=200 and the 380 margin at 40; "$1,234,567" does not
    three = summary.lines_added is not None  # tan7vir: three columns (x=20, 148, 276) at a smaller size
    if three:
        cost_size = 28 if len(cost) <= 7 else 22

    add(_text(left, 38, "AI USAGE · " + period_label(summary), 15, t.muted, weight=700, family=MONO, spacing=2))
    add(_text(left, 60, "updated " + fmt_date(summary.updated), 15, t.muted))
    add(_text(left, 112, fmt_tokens(summary.total_tokens), 28 if three else 40, t.text, weight=800))
    add(_text(left, 134, "tokens", 15, t.muted))
    cost_x = 148 if three else 200
    add(_text(cost_x, 112, cost, cost_size, t.cost, weight=800))
    add(_text(cost_x, 134, "API-equivalent", 15, t.muted))
    if three:
        add(_text(276, 112, fmt_tokens(summary.lines_added), 28, t.text, weight=800))
        add(_text(276, 134, "lines added", 15, t.muted))
    add('<line x1="%d" y1="150" x2="%d" y2="150" stroke="%s" stroke-width="1"/>' % (left, right, t.border))

    unit, bars = _bars(summary)  # tan7vir: weeks, or months on a long history
    peak = max([w.tokens for w in bars] + [0])
    add(_heading(left, 178, "TOKENS PER " + unit, t, 15))
    add(_text(right, 178, "peak " + fmt_tokens(peak), 15, t.muted, anchor="end"))
    out.extend(_chart(summary, t, left, 260, right - left, 66))
    add(_text(left, 284, fmt_day(summary.first_day), 15, t.muted))
    add(_text(right, 284, fmt_day(summary.last_day), 15, t.muted, anchor="end"))

    add(_heading(left, 318, "BY TOOL", t, 15))
    out.extend(_tool_rows(summary, t, left, right, 250, tools_y, tool_pitch))

    add(_heading(left, models_head, "TOP MODELS", t, 15))
    out.extend(_model_rows(summary, t, left, right, 290, models_y, model_pitch, 26))
    add("</svg>")
    return "\n".join(out) + "\n"
