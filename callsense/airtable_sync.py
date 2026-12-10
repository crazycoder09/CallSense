"""Phase 3: check Airtable payment records and mark deals as closed.

Matching rules (in order):
1. Email (primary): the prospect's email from the calendar invite is compared
   with the payment's email after normalising (lower-case, trim, strip
   "+tags", and for Gmail ignore dots).
2. Name (fallback, only for payments whose email matched no call): exact
   normalised full-name match, or a fuzzy match >= 92/100 when no other
   prospect scores >= 85. If two prospects are that close, the calls are
   flagged "needs_review" and NOT counted as closed.
3. Timing: a payment counts only if it is dated between 1 day before the call
   and PURCHASE_WINDOW_DAYS (default 30) after it. If the prospect had several
   calls, the payment is credited to the most recent call before the payment,
   so one sale is never counted twice.
4. Refunded payments are ignored.

Calls with no matching payment:
- "paid_on_later_call" if the prospect paid but the sale is credited to a later call, otherwise
- "awaiting_payment" while the call is still inside the purchase window
  (they are re-checked on every sync, so late payments are picked up), then
- "no_purchase" once the window has passed.
Payments that match no call are listed as "unlinked" in the dashboard
(e.g. website purchases) so nothing is silently dropped.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from rapidfuzz import fuzz
from sqlalchemy import select

from .config import get_settings
from .db import Call, job_run, session_scope, utcnow

# Airtable column names (created by `python -m callsense.cli seed-airtable`)
F_NAME, F_EMAIL, F_AMOUNT, F_PRODUCT, F_DATE, F_STATUS = (
    "Customer Name",
    "Email",
    "Amount",
    "Product",
    "Payment Date",
    "Status",
)
NAME_FUZZY_THRESHOLD = 92  # accept a fuzzy name match at/above this score...
NAME_AMBIGUOUS_THRESHOLD = 85  # ...only if no other prospect scores at/above this


def _name_score(a: str, b: str) -> float:
    return max(fuzz.token_sort_ratio(a, b), fuzz.ratio(a.replace(" ", ""), b.replace(" ", "")))


@dataclass
class Payment:
    record_id: str
    name: str
    email: str | None
    amount: float | None
    product: str | None
    paid_on: date | None
    status: str


def normalize_email(email: str | None) -> str | None:
    if not email:
        return None
    email = email.strip().lower()
    if "@" not in email:
        return None
    local, domain = email.rsplit("@", 1)
    local = local.split("+", 1)[0]
    if domain in ("gmail.com", "googlemail.com"):
        local, domain = local.replace(".", ""), "gmail.com"
    return f"{local}@{domain}"


def normalize_name(name: str | None) -> str:
    name = re.sub(r"[^a-z\s]", "", (name or "").lower().replace("'", ""))
    return " ".join(name.split())


def airtable_table():
    from pyairtable import Api

    s = get_settings()
    if not s.has_airtable:
        raise RuntimeError("AIRTABLE_TOKEN / AIRTABLE_BASE_ID are not set")
    return Api(s.airtable_token).table(s.airtable_base_id, s.airtable_table)


def fetch_payments() -> list[Payment]:
    """One paginated read of the whole table (~1 API call per 100 rows)."""
    payments = []
    for rec in airtable_table().all():
        f = rec["fields"]
        paid_on = f.get(F_DATE)
        payments.append(
            Payment(
                record_id=rec["id"],
                name=f.get(F_NAME, ""),
                email=f.get(F_EMAIL),
                amount=f.get(F_AMOUNT),
                product=f.get(F_PRODUCT),
                paid_on=date.fromisoformat(paid_on) if paid_on else None,
                status=(f.get(F_STATUS) or "Paid"),
            )
        )
    return payments


def _in_window(call_start: datetime, paid_on: date | None, window_days: int) -> bool:
    if paid_on is None:
        return True
    d = call_start.date()
    return d - timedelta(days=1) <= paid_on <= d + timedelta(days=window_days)


def match_payments(calls: list[Call], payments: list[Payment], window_days: int, today: date) -> dict:
    """Pure matching logic. Returns {call_id: assignment dict} plus unlinked payments."""
    by_email: dict[str, list[Call]] = {}
    by_name: dict[str, list[Call]] = {}
    for c in calls:
        if (e := normalize_email(c.prospect_email)):
            by_email.setdefault(e, []).append(c)
        if (n := normalize_name(c.prospect_name)):
            by_name.setdefault(n, []).append(c)

    assignments: dict[int, dict] = {}
    review: dict[int, str] = {}
    unlinked: list[dict] = []

    for p in sorted(payments, key=lambda p: p.paid_on or date.min):
        if p.status.strip().lower() in ("refunded", "failed", "cancelled", "canceled"):
            continue
        method, candidates = None, []
        if (e := normalize_email(p.email)) and e in by_email:
            method, candidates = "email", by_email[e]
        else:
            pname = normalize_name(p.name)
            if pname in by_name:
                method, candidates = "name", by_name[pname]
            elif pname:
                scored = [(_name_score(pname, n), n) for n in by_name]
                close = [n for score, n in scored if score >= NAME_AMBIGUOUS_THRESHOLD]
                good = [n for score, n in scored if score >= NAME_FUZZY_THRESHOLD]
                if len(good) == 1 and len(close) == 1:
                    method, candidates = "name_fuzzy", by_name[good[0]]
                elif good:  # another prospect is almost as close -> a human should decide
                    for n in close:
                        for c in by_name[n]:
                            review[c.id] = f"Ambiguous name match for payment {p.record_id} ({p.name})"
                    continue

        eligible = [c for c in candidates if _in_window(c.call_start, p.paid_on, window_days)]
        if not eligible:
            unlinked.append({"record_id": p.record_id, "name": p.name, "email": p.email, "amount": p.amount,
                             "product": p.product, "paid_on": p.paid_on,
                             "reason": "no call within window" if candidates else "no matching call"})
            continue
        # credit the most recent call on/before the payment date (one sale -> one call)
        before = [c for c in eligible if p.paid_on is None or c.call_start.date() <= p.paid_on]
        target = max(before or eligible, key=lambda c: c.call_start)
        if target.id in assignments:  # second payment for same call (e.g. instalment) -> add amount
            assignments[target.id]["amount"] = (assignments[target.id]["amount"] or 0) + (p.amount or 0)
            continue
        assignments[target.id] = {
            "record_id": p.record_id,
            "amount": p.amount,
            "product": p.product,
            "paid_on": p.paid_on,
            "method": method,
            "note": f"Matched by {method.replace('_', ' ')} to Airtable payment from {p.name} <{p.email or 'no email'}>",
        }

    # earlier calls of a prospect whose payment was credited to a later call
    paid_later: dict[int, int] = {}
    for c in calls:
        if c.id in assignments:
            continue
        for other_id in assignments:
            other = next(o for o in calls if o.id == other_id)
            same = (normalize_email(c.prospect_email) and normalize_email(c.prospect_email) == normalize_email(other.prospect_email)) \
                or (normalize_name(c.prospect_name) and normalize_name(c.prospect_name) == normalize_name(other.prospect_name))
            if same and other.call_start > c.call_start:
                paid_later[c.id] = other.id

    result = {}
    for c in calls:
        if c.id in paid_later:
            result[c.id] = {"status": "paid_on_later_call",
                            "note": f"Prospect paid – the sale is credited to their later call #{paid_later[c.id]}"}
        elif c.id in assignments:
            result[c.id] = {"status": "matched", **assignments[c.id]}
        elif c.id in review:
            result[c.id] = {"status": "needs_review", "note": review[c.id]}
        elif (today - c.call_start.date()).days <= window_days:
            result[c.id] = {"status": "awaiting_payment", "note": f"No payment yet – re-checked until {c.call_start.date() + timedelta(days=window_days)}"}
        else:
            result[c.id] = {"status": "no_purchase", "note": f"No payment within {window_days} days of the call"}
    return {"calls": result, "unlinked": unlinked}


def sync_purchases(trigger: str = "manual", notify: bool = True) -> dict:
    """Fetch Airtable payments, update every call's closed status. Returns summary incl. newly closed calls."""
    settings = get_settings()
    stats = {"payments": 0, "matched": 0, "newly_closed": [], "reopened": [], "unlinked": []}
    with job_run("airtable_sync", trigger) as run:
        payments = fetch_payments()
        stats["payments"] = len(payments)
        with session_scope() as s:
            calls = s.scalars(select(Call)).all()
            outcome = match_payments(calls, payments, settings.purchase_window_days, utcnow().date())
            for c in calls:
                r = outcome["calls"][c.id]
                was_closed = c.is_closed
                first_check = c.purchase_checked_at is None  # don't announce historic deals on first sync
                c.match_status = r["status"]
                c.match_note = r.get("note")
                c.purchase_checked_at = utcnow()
                if r["status"] == "matched":
                    c.is_closed = True
                    c.match_method = r["method"]
                    c.purchase_record_id = r["record_id"]
                    c.purchase_amount = r["amount"]
                    c.purchase_product = r["product"]
                    c.purchase_date = r["paid_on"]
                    c.closed_at = c.closed_at or utcnow()
                    stats["matched"] += 1
                    if not was_closed and not first_check:
                        stats["newly_closed"].append(c.id)
                else:
                    c.is_closed = False
                    c.match_method = c.purchase_record_id = c.purchase_amount = None
                    c.purchase_product = c.purchase_date = c.closed_at = None
                    if was_closed:
                        stats["reopened"].append(c.id)
            stats["unlinked"] = outcome["unlinked"]
        run["detail"] = (
            f"payments={stats['payments']}, matched={stats['matched']}, newly_closed={stats['newly_closed']}, "
            f"reopened={stats['reopened']}, unlinked={len(stats['unlinked'])}"
        )

    if notify and stats["newly_closed"] and settings.has_slack and settings.slack_report_channel:
        from .slack_utils import post_closed_deals

        try:
            post_closed_deals(stats["newly_closed"])
        except Exception as exc:  # noqa: BLE001
            stats["notify_error"] = str(exc)
    return stats
