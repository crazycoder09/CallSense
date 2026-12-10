"""Shared queries used by the weekly report, the agent tools and the dashboard."""
from __future__ import annotations

from collections import Counter
from datetime import date, datetime, time, timedelta, timezone

from rapidfuzz import fuzz, process
from sqlalchemy import or_, select
from sqlalchemy.orm import joinedload

from .config import get_settings
from .db import Call, Rep, session_scope

# ----------------------------------------------------------------------------- time helpers


def local_now() -> datetime:
    return datetime.now(get_settings().tz)


def local_today() -> date:
    return local_now().date()


def to_local(dt_utc_naive: datetime) -> datetime:
    return dt_utc_naive.replace(tzinfo=timezone.utc).astimezone(get_settings().tz)


def _utc_naive(d: date) -> datetime:
    """Local midnight of `d` expressed as naive UTC."""
    return datetime.combine(d, time.min, tzinfo=get_settings().tz).astimezone(timezone.utc).replace(tzinfo=None)


def day_range_utc(start: date | None, end: date | None) -> tuple[datetime | None, datetime | None]:
    """Inclusive local date range -> [start, end) naive UTC datetimes."""
    return (_utc_naive(start) if start else None, _utc_naive(end + timedelta(days=1)) if end else None)


def this_week(today: date | None = None) -> tuple[date, date]:
    today = today or local_today()
    monday = today - timedelta(days=today.weekday())
    return monday, monday + timedelta(days=6)


def report_period(today: date | None = None) -> tuple[date, date]:
    """The 7 days before the report day (Saturday -> previous Saturday..Friday)."""
    today = today or local_today()
    return today - timedelta(days=7), today - timedelta(days=1)


def fmt_date(dt_utc_naive: datetime) -> str:
    return to_local(dt_utc_naive).strftime("%a %d %b %Y, %H:%M")


# ----------------------------------------------------------------------------- name resolution


def all_reps() -> list[Rep]:
    with session_scope() as s:
        return s.scalars(select(Rep).order_by(Rep.name)).all()


def resolve_rep(name: str | None) -> Rep | None:
    """'John', 'john carter', 'Jon' -> Rep. Matches on full name or first name."""
    if not name:
        return None
    reps = all_reps()
    if not reps:
        return None
    q = name.strip().lower()
    for r in reps:
        if q in (r.name.lower(), r.name.split()[0].lower()) or (r.email and q == r.email.lower()):
            return r
    choices = {r.id: r.name for r in reps}
    best = process.extractOne(q, choices, scorer=fuzz.WRatio, score_cutoff=75)
    return next(r for r in reps if r.id == best[2]) if best else None


# ----------------------------------------------------------------------------- calls


def find_calls(
    *,
    rep_id: int | None = None,
    prospect: str | None = None,
    start: date | None = None,
    end: date | None = None,
    closed: bool | None = None,
    objection_category: str | None = None,
    outcome: str | None = None,
    match_status: str | None = None,
    text: str | None = None,
    limit: int | None = None,
) -> list[Call]:
    q = select(Call).options(joinedload(Call.rep)).order_by(Call.call_start.desc())
    s_utc, e_utc = day_range_utc(start, end)
    if rep_id:
        q = q.where(Call.rep_id == rep_id)
    if s_utc:
        q = q.where(Call.call_start >= s_utc)
    if e_utc:
        q = q.where(Call.call_start < e_utc)
    if closed is not None:
        q = q.where(Call.is_closed.is_(closed))
    if objection_category:
        q = q.where(Call.objection_category == objection_category)
    if outcome:
        q = q.where(Call.call_outcome == outcome)
    if match_status:
        q = q.where(Call.match_status == match_status)
    if prospect:
        like = f"%{prospect.strip()}%"
        q = q.where(or_(Call.prospect_name.ilike(like), Call.prospect_email.ilike(like)))
    if text:
        like = f"%{text.strip()}%"
        q = q.where(
            or_(
                Call.summary.ilike(like),
                Call.main_objection.ilike(like),
                Call.reason_not_closed.ilike(like),
                Call.transcript.ilike(like),
                Call.title.ilike(like),
            )
        )
    if limit:
        q = q.limit(limit)
    with session_scope() as s:
        return s.scalars(q).unique().all()


def get_call(call_id: int) -> Call | None:
    with session_scope() as s:
        return s.scalar(select(Call).options(joinedload(Call.rep)).where(Call.id == call_id))


def find_call_by_link(text: str) -> Call | None:
    """Resolve a pasted Drive link / file id / call id to a call."""
    text = text.strip().strip("<>").split("|")[0]
    with session_scope() as s:
        calls = s.scalars(select(Call).options(joinedload(Call.rep))).unique().all()
    for c in calls:
        for url in (c.recording_url, c.transcript_url):
            if url and (url in text or text in url):
                return c
        file_id = c.source_key.split(":", 1)[-1]
        if len(file_id) > 10 and file_id in text:
            return c
    return None


# ----------------------------------------------------------------------------- stats


def rep_stats(start: date | None, end: date | None, rep_id: int | None = None) -> list[dict]:
    calls = find_calls(start=start, end=end, rep_id=rep_id)
    reps = [r for r in all_reps() if rep_id is None or r.id == rep_id]
    rows = []
    for r in reps:
        mine = [c for c in calls if c.rep_id == r.id]
        closed = [c for c in mine if c.is_closed]
        rows.append(
            {
                "rep": r.name,
                "calls": len(mine),
                "closed": len(closed),
                "close_rate": round(100 * len(closed) / len(mine), 1) if mine else 0.0,
                "awaiting_payment": sum(1 for c in mine if c.match_status == "awaiting_payment"),
                "revenue": round(sum(c.purchase_amount or 0 for c in closed), 2),
            }
        )
    rows.sort(key=lambda r: (-r["closed"], -r["calls"], r["rep"]))
    return rows


def team_totals(rows: list[dict]) -> dict:
    calls = sum(r["calls"] for r in rows)
    closed = sum(r["closed"] for r in rows)
    return {
        "rep": "TEAM",
        "calls": calls,
        "closed": closed,
        "close_rate": round(100 * closed / calls, 1) if calls else 0.0,
        "awaiting_payment": sum(r["awaiting_payment"] for r in rows),
        "revenue": round(sum(r["revenue"] for r in rows), 2),
    }


def objection_breakdown(start: date | None, end: date | None) -> Counter:
    return Counter(c.objection_category or "none" for c in find_calls(start=start, end=end))


def call_ref(c: Call) -> dict:
    """Compact, citation-ready description of a call (kept small: it is sent to the LLM)."""
    return {
        "id": c.id,
        "date": to_local(c.call_start).strftime("%Y-%m-%d %H:%M"),
        "rep": c.rep_name,
        "prospect": c.prospect_name,
        "closed": c.is_closed,
        "payment": c.match_status,
        "objection": c.objection_category,
        "url": c.link,
    }
