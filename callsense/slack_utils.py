"""Posting to Slack (weekly report, closed-deal alerts) + markdown -> Slack mrkdwn."""
from __future__ import annotations

import re
from functools import lru_cache

from .config import get_settings
from .db import job_run
from .report import build_report, report_blocks
from .stats import fmt_date, get_call


@lru_cache(maxsize=1)
def slack_client():
    from slack_sdk import WebClient

    token = get_settings().slack_bot_token
    if not token:
        raise RuntimeError("SLACK_BOT_TOKEN is not set")
    return WebClient(token=token)


def to_mrkdwn(text: str) -> str:
    """Convert the agent's GitHub-style markdown to Slack mrkdwn."""
    text = re.sub(r"\[([^\]]+)\]\((https?://[^)\s]+|file://[^)\s]+)\)", r"<\2|\1>", text)  # links
    text = re.sub(r"\*\*(.+?)\*\*", r"*\1*", text)  # bold
    text = re.sub(r"__(.+?)__", r"*\1*", text)
    text = re.sub(r"^#{1,6}\s*(.+)$", r"*\1*", text, flags=re.M)  # headings
    text = re.sub(r"^(\s*)[-*]\s+", r"\1• ", text, flags=re.M)  # bullets
    return text


def post_weekly_report(channel: str | None = None, trigger: str = "manual") -> dict:
    channel = channel or get_settings().slack_report_channel
    if not channel:
        raise RuntimeError("SLACK_REPORT_CHANNEL is not set")
    with job_run("weekly_report", trigger) as run:
        report = build_report()
        blocks, fallback = report_blocks(report)
        resp = slack_client().chat_postMessage(channel=channel, blocks=blocks, text=fallback)
        run["detail"] = f"posted to {channel}: {fallback}"
    return {"ok": resp["ok"], "ts": resp["ts"], "text": fallback}


def post_closed_deals(call_ids: list[int]) -> None:
    channel = get_settings().slack_report_channel
    for cid in call_ids:
        c = get_call(cid)
        if not c:
            continue
        link = f"<{c.link}|recording>" if c.link and c.link.startswith("http") else "recording"
        amount = f"${c.purchase_amount:,.0f}" if c.purchase_amount else "payment"
        text = (
            f":tada: *Deal closed!* {c.prospect_name} paid {amount}"
            f"{f' for {c.purchase_product}' if c.purchase_product else ''} on {c.purchase_date}.\n"
            f"Call #{c.id} with *{c.rep_name}* on {fmt_date(c.call_start)} · {link} · "
            f"matched by {(c.match_method or '').replace('_', ' ')}"
        )
        slack_client().chat_postMessage(channel=channel, text=text)
