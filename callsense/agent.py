"""Phase 2: LangGraph question-answering agent over the analysed call data.

Graph:  START -> agent (Groq LLM with tools) -> tools -> agent -> ... -> END

Accuracy: every number comes from a database query tool (the LLM never counts by itself), and every
answer cites the calls behind it.
Token budget (Groq free tier = 8k tokens/min): short prompt and tool descriptions, compact JSON tool
results, and older turns are kept only as question + final answer (their tool data is dropped).
"""
from __future__ import annotations

import json
import logging
import re
from datetime import date, timedelta
from functools import lru_cache
from typing import Annotated, Callable, Optional, TypedDict

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.messages.utils import count_tokens_approximately
from langchain_core.tools import tool
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages
from langgraph.prebuilt import ToolNode, tools_condition

from .analysis import OBJECTION_CATEGORIES, OUTCOMES
from .config import get_settings
from .groq_limits import GroqDailyLimit, call_with_limits, wait_notifier
from .stats import (
    all_reps,
    call_ref,
    find_call_by_link,
    find_calls,
    get_call,
    local_today,
    rep_stats,
    resolve_rep,
    team_totals,
    this_week,
)

log = logging.getLogger(__name__)


def _date(value: Optional[str]) -> date | None:
    return date.fromisoformat(value.strip()[:10]) if value else None


def _dump(obj) -> str:
    """Compact JSON without nulls – tool results are a big part of the token bill."""
    def clean(o):
        if isinstance(o, dict):
            return {k: clean(v) for k, v in o.items() if v not in (None, "", [], {})}
        if isinstance(o, list):
            return [clean(v) for v in o]
        return o

    return json.dumps(clean(obj), default=str, ensure_ascii=False, separators=(",", ":"))


def _rep_or_error(rep_name: Optional[str]):
    if not rep_name:
        return None, None
    rep = resolve_rep(rep_name)
    return rep, None if rep else _dump({"error": f"No rep '{rep_name}'", "reps": [r.name for r in all_reps()]})


# ----------------------------------------------------------------------------- tools


@tool
def get_sales_stats(start_date: Optional[str] = None, end_date: Optional[str] = None, rep_name: Optional[str] = None) -> str:
    """Calls, closed deals, close rate per rep + team for a date range (YYYY-MM-DD, inclusive; omit = all time).
    Use for any count / close-rate question."""
    try:
        rep, err = _rep_or_error(rep_name)
        if err:
            return err
        start, end = _date(start_date), _date(end_date)
        rows = rep_stats(start, end, rep.id if rep else None)
        rows = [r for r in rows if r["calls"]] or rows
        out = {"period": f"{start or 'all time'} to {end or 'today'}",
               "per_rep": [{k: r[k] for k in ("rep", "calls", "closed", "close_rate")} for r in rows]}
        if not rep:
            t = team_totals(rows)
            out["team"] = {k: t[k] for k in ("calls", "closed", "close_rate")}
        closed = find_calls(rep_id=rep.id if rep else None, start=start, end=end, closed=True, limit=10)
        out["closed_calls"] = [call_ref(c) for c in closed]
        if rep:  # "how many calls did X make" needs the call list too
            out["calls"] = [call_ref(c) for c in find_calls(rep_id=rep.id, start=start, end=end, limit=10)]
        return _dump(out)
    except Exception as exc:  # noqa: BLE001
        return _dump({"error": str(exc)})


@tool
def search_calls(
    rep_name: Optional[str] = None,
    prospect: Optional[str] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    closed: Optional[bool] = None,
    objection_category: Optional[str] = None,
    outcome: Optional[str] = None,
    payment_status: Optional[str] = None,
    keyword: Optional[str] = None,
    limit: int = 10,
) -> str:
    """List calls (newest first) + total count. Filters (all optional): rep_name, prospect (name/email),
    start_date/end_date YYYY-MM-DD, closed (paid in Airtable), objection_category
    (pricing|timing|needs_approval|competitor|trust|not_a_fit|features|none), outcome
    (closed_on_call|verbal_yes_pending_payment|follow_up_scheduled|thinking_it_over|not_interested|disqualified),
    payment_status (matched|paid_on_later_call|awaiting_payment|no_purchase|needs_review), keyword (searches summaries/transcripts)."""
    try:
        rep, err = _rep_or_error(rep_name)
        if err:
            return err
        if objection_category and objection_category not in OBJECTION_CATEGORIES:
            return _dump({"error": f"objection_category must be one of {OBJECTION_CATEGORIES}"})
        if outcome and outcome not in OUTCOMES:
            return _dump({"error": f"outcome must be one of {OUTCOMES}"})
        calls = find_calls(
            rep_id=rep.id if rep else None, prospect=prospect, start=_date(start_date), end=_date(end_date),
            closed=closed, objection_category=objection_category, outcome=outcome,
            match_status=payment_status, text=keyword,
        )
        limit = max(1, min(int(limit or 10), 15))
        return _dump({"total": len(calls), "calls": [call_ref(c) for c in calls[:limit]]})
    except Exception as exc:  # noqa: BLE001
        return _dump({"error": str(exc)})


@tool
def get_call_details(call: str) -> str:
    """Full analysis of ONE call (summary, outcome, objections, why not closed, next steps, Airtable payment).
    `call` = call id, recording link, or prospect name (latest call)."""
    try:
        c = None
        ref = (call or "").strip().lstrip("#")
        if ref.isdigit():
            c = get_call(int(ref))
        if c is None and ("http" in ref or "/" in ref or len(ref) > 25):
            c = find_call_by_link(ref)
        if c is None and ref:
            matches = find_calls(prospect=ref, limit=5)
            if len(matches) > 1:
                return _dump({"note": "several calls match, latest detailed", "calls": [call_ref(m) for m in matches],
                              "latest": _details(matches[0])})
            c = matches[0] if matches else None
        return _dump(_details(c)) if c else _dump({"error": f"No call found for '{call}'"})
    except Exception as exc:  # noqa: BLE001
        return _dump({"error": str(exc)})


def _details(c) -> dict:
    return {
        **call_ref(c),
        "summary": c.summary,
        "outcome_on_call": c.call_outcome,
        "main_objection": c.main_objection,
        "other_objections": c.other_objections,
        "reason_not_closed": c.reason_not_closed,
        "next_steps": c.next_steps,
        "sentiment": c.sentiment,
        "interest_1_5": c.interest_level,
        "products": c.products_discussed,
        "key_moments": c.key_moments,
        "payment": {"amount": c.purchase_amount, "product": c.purchase_product, "paid_on": c.purchase_date,
                    "matched_by": c.match_method, "note": c.match_note},
    }


@tool
def search_transcript(call_id: int, query: str) -> str:
    """Transcript lines from one call mentioning words in `query`. Use only if get_call_details lacks the answer."""
    c = get_call(int(call_id))
    if not c or not c.transcript:
        return _dump({"error": "call or transcript not found"})
    words = [w.lower() for w in re.findall(r"[a-zA-Z0-9$']{3,}", query)]
    lines = [ln for ln in c.transcript.splitlines() if ln.strip()]
    hits = [i for i, ln in enumerate(lines) if any(w in ln.lower() for w in words)]
    keep = sorted({j for i in hits for j in range(max(0, i - 1), min(len(lines), i + 2))})
    return _dump({"id": c.id, "excerpt": "\n".join(lines[i] for i in keep)[:2000] or "(no matching lines)"})


TOOLS = [get_sales_stats, search_calls, get_call_details, search_transcript]


# ----------------------------------------------------------------------------- graph


class State(TypedDict):
    messages: Annotated[list, add_messages]


def system_prompt() -> str:
    today = local_today()
    wk_start, wk_end = this_week(today)
    lw_start = wk_start - timedelta(days=7)
    reps = ", ".join(r.name for r in all_reps()) or "none yet"
    return f"""You are CallSense, answering questions about the team's recorded sales calls using the tools.
Today: {today:%a %Y-%m-%d}. This week: {wk_start}..{wk_end}. Last week: {lw_start}..{wk_start - timedelta(days=1)}. Reps: {reps}.
Rules:
- Get every fact from tools; never guess or count yourself (use per_rep/team/total).
- closed=true means a payment was found in Airtable. Said yes on the call but no payment → "agreed on the call, no payment yet".
- Cite calls as [Prospect – Rep – date](url) (call #id); list up to 10 behind any count.
- "This call" = the call discussed earlier in this conversation; if none, ask which call.
- No time period in the question → all time (omit dates). Don't restate date ranges in the answer.
- Answer first (e.g. the number), then short bullets. Copy call dates exactly from tool results."""


def _compact_history(messages: list) -> list:
    """Keep the current turn in full; earlier turns only as question + final answer (no tool payloads)."""
    last_human = max((i for i, m in enumerate(messages) if isinstance(m, HumanMessage)), default=0)
    older = [m for m in messages[:last_human]
             if isinstance(m, HumanMessage) or (isinstance(m, AIMessage) and m.content and not m.tool_calls)]
    while older and count_tokens_approximately(older) > 1500:
        older = older[2:]  # drop the oldest question/answer pair
    return older + messages[last_human:]


_TOOL_SCHEMA_TOKENS = 700  # rough size of the 4 tool definitions sent with every request


@lru_cache(maxsize=1)
def build_graph():
    from langchain_groq import ChatGroq

    settings = get_settings()
    extra = {"reasoning_effort": "low"} if "gpt-oss" in settings.agent_model else {}
    llm = ChatGroq(model=settings.agent_model, api_key=settings.groq_api_key, temperature=0,
                   max_retries=0, max_tokens=1200, **extra)
    llm_with_tools = llm.bind_tools(TOOLS)

    def agent_node(state: State):
        messages = [SystemMessage(system_prompt())] + _compact_history(state["messages"])
        est = count_tokens_approximately(messages) + _TOOL_SCHEMA_TOKENS + 600
        response = call_with_limits(
            lambda: llm_with_tools.invoke(messages),
            est_tokens=est,
            label="question answering",
            usage=lambda r: (r.usage_metadata or {}).get("total_tokens"),
        )
        return {"messages": [response]}

    graph = StateGraph(State)
    graph.add_node("agent", agent_node)
    graph.add_node("tools", ToolNode(TOOLS))
    graph.add_edge(START, "agent")
    graph.add_conditional_edges("agent", tools_condition, {"tools": "tools", END: END})
    graph.add_edge("tools", "agent")
    return graph.compile(checkpointer=InMemorySaver())


_thread_alias: dict[str, str] = {}  # a thread whose state broke mid-run continues under a fresh id


def ask(question: str, thread_id: str = "default", on_wait: Callable[[str], None] | None = None) -> str:
    """Ask the agent. Conversations are remembered per thread_id (e.g. a Slack thread).
    `on_wait(message)` is called whenever we pause for the Groq rate limit."""
    if not get_settings().has_groq:
        return "GROQ_API_KEY is not configured."
    graph = build_graph()
    last_error: Exception | None = None
    with wait_notifier(on_wait):
        for attempt in range(2):
            config = {"configurable": {"thread_id": _thread_alias.get(thread_id, thread_id)}, "recursion_limit": 12}
            try:
                result = graph.invoke({"messages": [HumanMessage(question)]}, config=config)
                for msg in reversed(result["messages"]):
                    if isinstance(msg, AIMessage) and msg.content and not msg.tool_calls:
                        return msg.content.strip()
                    if isinstance(msg, (HumanMessage, ToolMessage)):
                        break
                return "Sorry, I couldn't produce an answer – please rephrase the question."
            except GroqDailyLimit as exc:
                _thread_alias[thread_id] = f"{thread_id}:r{len(_thread_alias)}"
                return f"⛔ {exc} Please try again later."
            except Exception as exc:  # noqa: BLE001 - e.g. Groq tool_use_failed
                last_error = exc
                log.warning("agent attempt %s failed: %s", attempt + 1, exc)
                _thread_alias[thread_id] = f"{thread_id}:r{len(_thread_alias)}"
    return f"Sorry, something went wrong answering that ({type(last_error).__name__}). Please try again."
