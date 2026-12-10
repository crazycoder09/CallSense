"""Phase 2: the Slack bot (Socket Mode – no public URL needed).

- @CallSense <question> in a channel -> answer in a thread
- Direct message -> answer in a thread
- Follow-up questions in the same thread keep context ("why wasn't it closed?")
"""
from __future__ import annotations

import logging
import re
import threading

from slack_bolt import App
from slack_bolt.adapter.socket_mode import SocketModeHandler

from .agent import ask
from .config import get_settings
from .slack_utils import post_weekly_report, to_mrkdwn

log = logging.getLogger(__name__)
MENTION = re.compile(r"<@[A-Z0-9]+>")

HELP = """*Hi, I'm CallSense* :wave: Ask me about our sales calls, for example:
• How many calls did John make this week?
• How many deals did Sarah close?
• Show me all calls where pricing was the main objection.
• Summarize the call with Mark Johnson. → then: _Was this call closed?_ / _Why wasn't this deal closed?_
• You can also paste a recording link and ask about it.
Commands: `report` (post the weekly report here), `help`."""


def create_app() -> App:
    settings = get_settings()
    app = App(token=settings.slack_bot_token)

    def handle(event: dict, say, client) -> None:
        if event.get("bot_id") or event.get("subtype"):
            return
        text = MENTION.sub("", event.get("text", "")).strip()
        thread_ts = event.get("thread_ts") or event["ts"]
        channel = event["channel"]

        if not text or text.lower() in ("help", "hi", "hello"):
            say(text=HELP, thread_ts=thread_ts)
            return
        if text.lower() in ("report", "weekly report"):
            post_weekly_report(channel=channel, trigger="slack")
            return

        try:
            client.reactions_add(channel=channel, timestamp=event["ts"], name="eyes")
        except Exception:  # noqa: BLE001 - reaction is cosmetic
            pass
        notified = []

        def on_wait(message: str) -> None:  # tell the user once per question that we're pausing
            if not notified and message.startswith("⏳"):
                notified.append(True)
                say(text=f"{message}\n_(Groq free-tier limit – I'll answer automatically.)_", thread_ts=thread_ts)

        answer = ask(text, thread_id=f"slack:{channel}:{thread_ts}", on_wait=on_wait)
        say(text=to_mrkdwn(answer), thread_ts=thread_ts, unfurl_links=False, unfurl_media=False)
        try:
            client.reactions_remove(channel=channel, timestamp=event["ts"], name="eyes")
        except Exception:  # noqa: BLE001
            pass

    @app.event("app_mention")
    def on_mention(event, say, client):
        handle(event, say, client)

    @app.event("message")
    def on_message(event, say, client):
        if event.get("channel_type") == "im":  # channels are handled by app_mention
            handle(event, say, client)

    return app


_handler: SocketModeHandler | None = None
_lock = threading.Lock()


def start_in_background() -> SocketModeHandler:
    """Start the Socket Mode connection in background threads (used by the Streamlit app)."""
    global _handler
    with _lock:
        if _handler is None:
            settings = get_settings()
            _handler = SocketModeHandler(create_app(), settings.slack_app_token)
            _handler.connect()
            log.info("Slack bot connected (socket mode)")
        return _handler


def run_forever() -> None:
    settings = get_settings()
    SocketModeHandler(create_app(), settings.slack_app_token).start()
