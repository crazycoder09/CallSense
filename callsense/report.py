"""Phase 1: the Saturday report (per rep: total calls, closed deals, close rate)."""
from __future__ import annotations

from datetime import date

from .analysis import OBJECTION_CATEGORIES
from .config import get_settings
from .stats import objection_breakdown, rep_stats, report_period, team_totals

CATEGORY_LABELS = {
    "pricing": "Pricing",
    "timing": "Timing",
    "needs_approval": "Needs approval",
    "competitor": "Competitor",
    "trust": "Trust / proof",
    "not_a_fit": "Not a fit",
    "features": "Features",
    "none": "No objection",
}
assert set(CATEGORY_LABELS) == set(OBJECTION_CATEGORIES)


def build_report(start: date | None = None, end: date | None = None) -> dict:
    if start is None or end is None:
        start, end = report_period()
    rows = rep_stats(start, end)
    return {
        "start": start,
        "end": end,
        "rows": rows,
        "team": team_totals(rows),
        "objections": objection_breakdown(start, end),
    }


def _table(rows: list[dict], team: dict) -> str:
    width = max([len(r["rep"]) for r in rows] + [10])
    lines = [f"{'Rep':<{width}}  Calls  Closed  Close rate", "-" * (width + 27)]
    for r in rows:
        lines.append(f"{r['rep']:<{width}}  {r['calls']:>5}  {r['closed']:>6}  {r['close_rate']:>9.0f}%")
    lines.append("-" * (width + 27))
    lines.append(f"{'TEAM':<{width}}  {team['calls']:>5}  {team['closed']:>6}  {team['close_rate']:>9.0f}%")
    return "\n".join(lines)


def report_blocks(report: dict) -> tuple[list[dict], str]:
    """Slack Block Kit blocks + plain-text fallback."""
    start, end, team = report["start"], report["end"], report["team"]
    period = f"{start:%a %d %b} – {end:%a %d %b %Y}"
    objections = [
        f"{CATEGORY_LABELS.get(cat, cat)} ({n})"
        for cat, n in report["objections"].most_common()
        if cat != "none"
    ][:3]

    best = max(report["rows"], key=lambda r: (r["closed"], r["close_rate"]), default=None)
    highlights = []
    if best and best["closed"]:
        highlights.append(f":trophy: Top closer: *{best['rep']}* – {best['closed']} deals ({best['close_rate']:.0f}%)")
    if objections:
        highlights.append(":no_entry: Top objections: " + ", ".join(objections))
    if team["awaiting_payment"]:
        highlights.append(
            f":hourglass_flowing_sand: {team['awaiting_payment']} call(s) still awaiting payment – "
            "they'll be counted as closed automatically if a payment lands in Airtable."
        )
    if team["revenue"]:
        highlights.append(f":moneybag: Revenue from these calls: ${team['revenue']:,.0f}")

    blocks = [
        {"type": "header", "text": {"type": "plain_text", "text": ":bar_chart: Weekly Sales Call Report"}},
        {"type": "context", "elements": [{"type": "mrkdwn", "text": f"*{period}*  ·  closed = payment found in Airtable"}]},
        {
            "type": "section",
            "fields": [
                {"type": "mrkdwn", "text": f"*Total calls*\n{team['calls']}"},
                {"type": "mrkdwn", "text": f"*Closed deals*\n{team['closed']}"},
                {"type": "mrkdwn", "text": f"*Close rate*\n{team['close_rate']:.0f}%"},
            ],
        },
        {"type": "section", "text": {"type": "mrkdwn", "text": "```" + _table(report["rows"], team) + "```"}},
    ]
    if highlights:
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": "\n".join(highlights)}})
    footer = "Ask me anything about these calls – mention @CallSense or DM me."
    if get_settings().app_url:
        footer += f"  ·  <{get_settings().app_url}|Open dashboard>"
    blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text": footer}]})

    fallback = f"Weekly sales report {period}: {team['calls']} calls, {team['closed']} closed ({team['close_rate']:.0f}%)"
    return blocks, fallback


def report_markdown(report: dict) -> str:
    """Same report for the Streamlit preview."""
    start, end = report["start"], report["end"]
    return f"**Weekly Sales Call Report – {start:%a %d %b} to {end:%a %d %b %Y}**\n\n```\n" + _table(
        report["rows"], report["team"]
    ) + "\n```"
