"""CallSense – Streamlit dashboard + host for the Slack bot."""
from __future__ import annotations

import queue
import threading
import uuid
from datetime import timedelta

import pandas as pd
import streamlit as st

st.set_page_config(page_title="CallSense", page_icon="📞", layout="wide")

from callsense.config import get_settings  # noqa: E402  (after set_page_config)
from callsense.db import JobRun, session_scope  # noqa: E402
from callsense.groq_limits import EVENTS as GROQ_EVENTS  # noqa: E402
from callsense.groq_limits import STATS as GROQ_STATS  # noqa: E402
from callsense.groq_limits import TPM_LIMIT, window_usage  # noqa: E402
from callsense.report import CATEGORY_LABELS, build_report, report_markdown  # noqa: E402
from callsense.stats import (  # noqa: E402
    find_calls,
    fmt_date,
    local_today,
    rep_stats,
    report_period,
    team_totals,
    this_week,
)

settings = get_settings()


# ----------------------------------------------------------------------------- Slack bot (background)


@st.cache_resource(show_spinner=False)
def start_slack_bot():
    """Runs once per server process: keeps the Slack Socket Mode connection alive while the app is awake."""
    if not settings.has_slack_socket:
        return "not configured"
    try:
        from callsense.slack_bot import start_in_background

        start_in_background()
        return "connected"
    except Exception as exc:  # noqa: BLE001
        return f"error: {exc}"


bot_status = start_slack_bot()


# ----------------------------------------------------------------------------- sidebar


def status(ok: bool, label: str, detail: str = "") -> None:
    st.sidebar.markdown(f"{'🟢' if ok else '⚪'} **{label}** {detail}")


st.sidebar.title("📞 CallSense")
st.sidebar.caption("AI insights from sales calls")
status(settings.has_groq, "Groq", f"`{settings.agent_model}`")
status(settings.call_source == "drive" and settings.has_drive, "Google Drive (Meet recordings)",
       "" if settings.call_source == "drive" else "– using local sample folder")
status(settings.has_airtable, "Airtable payments")
status(settings.db_kind == "postgres", "Database", f"`{settings.db_kind}`")
status(bot_status == "connected", "Slack bot", f"– {bot_status}")

used = window_usage()
st.sidebar.progress(min(used / TPM_LIMIT, 1.0), text=f"Groq tokens, last 60 s: {used:,} / {TPM_LIMIT:,}")
st.sidebar.caption(f"Groq waits this session: {GROQ_STATS['waits']} ({GROQ_STATS['waited_seconds']:.0f}s) · "
                   f"calls: {GROQ_STATS['calls']} · tokens: {GROQ_STATS['tokens']:,}")

st.sidebar.divider()
st.sidebar.subheader("Run automations")


def run_with_log(label: str, fn):
    with st.sidebar.status(label, expanded=True) as box:
        try:
            result = fn(lambda msg: box.write(msg))
            box.update(label=f"{label} – done", state="complete")
            return result
        except Exception as exc:  # noqa: BLE001
            box.update(label=f"{label} – failed", state="error")
            box.write(str(exc))


if st.sidebar.button("① Ingest & analyse new calls", use_container_width=True, disabled=not settings.has_groq):
    from callsense.ingest import ingest

    run_with_log("Ingesting calls", lambda say: ingest(trigger="streamlit", progress=say))

if st.sidebar.button("② Check Airtable payments", use_container_width=True, disabled=not settings.has_airtable):
    from callsense.airtable_sync import sync_purchases

    def _sync(say):
        r = sync_purchases(trigger="streamlit")
        say(f"{r['payments']} payments · {r['matched']} calls closed · newly closed: {r['newly_closed'] or 'none'}")
        return r

    run_with_log("Checking Airtable", _sync)

if st.sidebar.button("③ Post weekly report to Slack", use_container_width=True,
                     disabled=not (settings.has_slack and settings.slack_report_channel)):
    from callsense.slack_utils import post_weekly_report

    run_with_log("Posting report", lambda say: say(post_weekly_report(trigger="streamlit")["text"]))

st.sidebar.caption("Scheduled via GitHub Actions: pipeline every 6 h · report every Saturday 09:00 UTC.")


# ----------------------------------------------------------------------------- tabs

tab_dash, tab_calls, tab_ask, tab_pay, tab_jobs = st.tabs(
    ["📊 Dashboard", "📞 Calls", "💬 Ask CallSense", "💳 Airtable matching", "⚙️ Automation log"]
)

PERIODS = {
    "This week": lambda: this_week(),
    "Last report week (Sat–Fri)": lambda: report_period(),
    "Last 30 days": lambda: (local_today() - timedelta(days=29), local_today()),
    "All time": lambda: (None, None),
}

with tab_dash:
    period = st.radio("Period", list(PERIODS), horizontal=True, index=3)
    start, end = PERIODS[period]()
    rows = rep_stats(start, end)
    team = team_totals(rows)
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Total calls", team["calls"])
    c2.metric("Closed deals", team["closed"])
    c3.metric("Close rate", f"{team['close_rate']:.0f}%")
    c4.metric("Revenue (Airtable)", f"${team['revenue']:,.0f}")

    if rows:
        df = pd.DataFrame(rows).rename(columns={
            "rep": "Rep", "calls": "Calls", "closed": "Closed", "close_rate": "Close rate %",
            "awaiting_payment": "Awaiting payment", "revenue": "Revenue $"})
        left, right = st.columns([3, 2])
        left.dataframe(df, hide_index=True, use_container_width=True)
        right.bar_chart(df.set_index("Rep")[["Calls", "Closed"]], stack=False)

        calls = find_calls(start=start, end=end)
        objections = pd.Series([CATEGORY_LABELS.get(c.objection_category or "none") for c in calls]).value_counts()
        st.subheader("Main objections")
        st.bar_chart(objections)
    else:
        st.info("No calls yet – click **① Ingest & analyse new calls** in the sidebar.")

    with st.expander("Preview the Saturday Slack report"):
        st.markdown(report_markdown(build_report()))


with tab_calls:
    calls = find_calls()
    if not calls:
        st.info("No calls ingested yet.")
    else:
        f1, f2, f3 = st.columns(3)
        rep_f = f1.selectbox("Rep", ["All"] + sorted({c.rep_name for c in calls}))
        cat_f = f2.selectbox("Main objection", ["All"] + list(CATEGORY_LABELS.values()))
        closed_f = f3.selectbox("Closed (Airtable)", ["All", "Closed", "Not closed"])
        shown = [
            c for c in calls
            if (rep_f == "All" or c.rep_name == rep_f)
            and (cat_f == "All" or CATEGORY_LABELS.get(c.objection_category or "none") == cat_f)
            and (closed_f == "All" or c.is_closed == (closed_f == "Closed"))
        ]
        table = pd.DataFrame([{
            "ID": c.id, "Date": fmt_date(c.call_start), "Rep": c.rep_name, "Prospect": c.prospect_name,
            "Closed": "✅" if c.is_closed else "—", "Payment status": c.match_status,
            "Objection": CATEGORY_LABELS.get(c.objection_category or "none"), "Outcome on call": c.call_outcome,
            "Transcript": c.transcript_source, "Recording": c.link,
        } for c in shown])
        st.dataframe(table, hide_index=True, use_container_width=True,
                     column_config={"Recording": st.column_config.LinkColumn("Recording", display_text="open")})

        pick = st.selectbox("Call details", shown, format_func=lambda c: f"#{c.id} · {c.prospect_name} · {c.rep_name} · {fmt_date(c.call_start)}")
        if pick:
            a, b = st.columns([3, 2])
            with a:
                st.markdown(f"### {pick.prospect_name} – {pick.rep_name}")
                st.caption(f"{fmt_date(pick.call_start)} · {pick.duration_minutes or '?'} min · transcript: {pick.transcript_source}")
                if pick.analysis_error and not pick.analyzed_at:
                    st.error(pick.analysis_error)
                st.markdown(f"**Summary.** {pick.summary or '–'}")
                st.markdown(f"**Main objection** ({CATEGORY_LABELS.get(pick.objection_category or 'none')}): {pick.main_objection or '–'}")
                if pick.reason_not_closed:
                    st.markdown(f"**Why not closed:** {pick.reason_not_closed}")
                st.markdown(f"**Next steps:** {pick.next_steps or '–'}")
                if pick.key_moments:
                    st.markdown("**Key moments**\n" + "\n".join(f"- {m}" for m in pick.key_moments))
            with b:
                st.markdown("#### Airtable purchase check")
                if pick.is_closed:
                    st.success(f"Closed – ${pick.purchase_amount:,.0f} {pick.purchase_product or ''} paid {pick.purchase_date}")
                else:
                    st.warning(pick.match_status.replace("_", " "))
                st.caption(pick.match_note or "")
                st.markdown(f"**Outcome on the call (AI):** {pick.call_outcome}  \n**Sentiment:** {pick.sentiment} · "
                            f"**Interest:** {pick.interest_level}/5  \n**Prospect email:** {pick.prospect_email}")
                if pick.link:
                    st.link_button("Open recording", pick.link)
            with st.expander("Transcript"):
                st.text(pick.transcript or "")


with tab_ask:
    st.caption("Same LangGraph agent as the Slack bot. Try: *How many calls did John make this week?* · "
               "*Show me all calls where pricing was the main objection* · *Summarize the call with Laura Chen* → *Was it closed?*")
    if "thread" not in st.session_state:
        st.session_state.thread = f"web:{uuid.uuid4()}"
        st.session_state.chat = []
    if st.button("New conversation"):
        st.session_state.thread = f"web:{uuid.uuid4()}"
        st.session_state.chat = []
    for role, text in st.session_state.chat:
        st.chat_message(role).markdown(text)
    if question := st.chat_input("Ask about your sales calls…", disabled=not settings.has_groq):
        st.chat_message("user").markdown(question)
        from callsense.agent import ask

        with st.chat_message("assistant"):
            # Run the agent in a worker thread so this page can show live "waiting for Groq" messages.
            waits: queue.Queue = queue.Queue()
            result: dict = {}
            thread_id = st.session_state.thread
            worker = threading.Thread(
                target=lambda: result.update(answer=ask(question, thread_id=thread_id, on_wait=waits.put)),
                daemon=True,
            )
            worker.start()
            with st.status("Looking through the calls…", expanded=False) as box:
                while worker.is_alive() or not waits.empty():
                    try:
                        msg = waits.get(timeout=0.3)
                        box.update(label=msg, state="running", expanded=True)
                        box.write(msg)
                    except queue.Empty:
                        pass
                box.update(label="Done", state="complete", expanded=False)
            answer = result.get("answer", "Sorry, no answer was produced.")
            st.markdown(answer)
        st.session_state.chat += [("user", question), ("assistant", answer)]


with tab_pay:
    st.markdown(
        "**How calls are matched to Airtable payments:** ① prospect email from the calendar invite = payment email "
        "(normalised: case, spaces, `+tags`, Gmail dots) → ② if no email match, exact/fuzzy (≥92) full-name match, "
        "only when it's unambiguous → ③ payment must be dated from 1 day before to "
        f"{settings.purchase_window_days} days after the call; credited to the prospect's latest call before the payment "
        "→ refunds are ignored. Unmatched calls stay *awaiting payment* (re-checked every sync) until the window ends, "
        "then become *no purchase*."
    )
    calls = find_calls()
    if calls:
        df = pd.DataFrame([{
            "ID": c.id, "Call date": fmt_date(c.call_start), "Prospect": c.prospect_name, "Email": c.prospect_email,
            "Rep": c.rep_name, "Status": c.match_status, "Matched by": c.match_method,
            "Amount": c.purchase_amount, "Paid on": c.purchase_date, "Note": c.match_note,
        } for c in calls])
        counts = df["Status"].value_counts()
        cols = st.columns(len(counts))
        for col, (k, v) in zip(cols, counts.items()):
            col.metric(k.replace("_", " ").title(), v)
        st.dataframe(df, hide_index=True, use_container_width=True)

    if settings.has_airtable and st.button("Show Airtable payments that match no call"):
        from callsense.airtable_sync import fetch_payments, match_payments
        from callsense.db import utcnow

        out = match_payments(calls, fetch_payments(), settings.purchase_window_days, utcnow().date())
        st.dataframe(pd.DataFrame(out["unlinked"]), hide_index=True, use_container_width=True)


with tab_jobs:
    with session_scope() as s:
        runs = s.query(JobRun).order_by(JobRun.started_at.desc()).limit(50).all()
    if runs:
        st.dataframe(pd.DataFrame([{
            "Job": r.job, "Trigger": r.trigger, "Started (UTC)": r.started_at, "Status": r.status,
            "Seconds": round((r.finished_at - r.started_at).total_seconds(), 1) if r.finished_at else None,
            "Detail": r.detail,
        } for r in runs]), hide_index=True, use_container_width=True)
    else:
        st.info("No automation runs yet.")

    st.subheader("Groq rate-limit log")
    st.caption(f"Budget: {TPM_LIMIT:,} tokens/minute (free tier). Calls pause automatically when it's used up, "
               "or when Groq answers 429, and resume afterwards. Waits from scheduled GitHub Actions runs are "
               "in each run's log and in the job's Detail column above.")
    if GROQ_EVENTS:
        st.dataframe(pd.DataFrame(list(GROQ_EVENTS)[::-1]), hide_index=True, use_container_width=True)
    else:
        st.info("No rate-limit waits in this app session.")
