from datetime import date, datetime
from types import SimpleNamespace

from callsense.airtable_sync import Payment, match_payments, normalize_email

TODAY = date(2026, 12, 10)


def call(id, name, email, when):
    return SimpleNamespace(id=id, prospect_name=name, prospect_email=email, call_start=datetime.fromisoformat(when))


def pay(rid, name, email, paid, status="Paid", amount=100):
    return Payment(rid, name, email, amount, "Pro", date.fromisoformat(paid), status)


def run(calls, payments):
    return match_payments(calls, payments, 30, TODAY)


def test_normalize_email():
    assert normalize_email(" Mark.Johnson@Gmail.com ") == "markjohnson@gmail.com"
    assert normalize_email("ann+coaching@example.com") == "ann@example.com"
    assert normalize_email("not-an-email") is None


def test_email_match_case_and_whitespace():
    out = run([call(1, "Mark Johnson", "mark.johnson@gmail.com", "2026-11-16T15:00")],
              [pay("rec1", "Mark J", "Mark.Johnson@gmail.com ", "2026-11-16")])
    assert out["calls"][1]["status"] == "matched" and out["calls"][1]["method"] == "email"


def test_name_fallback_when_email_differs():
    out = run([call(1, "Hannah Brooks", "hannah.brooks@gmail.com", "2026-11-18T18:00")],
              [pay("rec1", "Hannah Brooks", "hello@studio.example.com", "2026-11-19")])
    assert out["calls"][1]["method"] == "name"


def test_payment_credited_to_latest_call_only():
    calls = [call(1, "Olivia Bennett", "o@example.com", "2026-11-16T17:00"),
             call(2, "Olivia Bennett", "o@example.com", "2026-11-23T15:00")]
    out = run(calls, [pay("rec1", "Olivia Bennett", "o@example.com", "2026-11-24")])
    assert out["calls"][2]["status"] == "matched"
    assert out["calls"][1]["status"] == "paid_on_later_call"  # not double counted


def test_refund_ignored_and_old_call_no_purchase():
    calls = [call(1, "Megan Price", "m@example.com", "2026-11-24T16:00"),
             call(2, "Old Lead", "old@example.com", "2026-10-01T10:00")]
    out = run(calls, [pay("rec1", "Megan Price", "m@example.com", "2026-11-27", status="Refunded")])
    assert out["calls"][1]["status"] == "awaiting_payment"
    assert out["calls"][2]["status"] == "no_purchase"


def test_payment_outside_window_not_matched():
    out = run([call(1, "Late Payer", "l@example.com", "2026-09-01T10:00")],
              [pay("rec1", "Late Payer", "l@example.com", "2026-12-01")])
    assert out["calls"][1]["status"] == "no_purchase"
    assert out["unlinked"][0]["reason"] == "no call within window"


def test_ambiguous_fuzzy_name_needs_review():
    calls = [call(1, "Jon Smith", None, "2026-12-01T10:00"), call(2, "John Smith", None, "2026-12-02T10:00")]
    out = run(calls, [pay("rec1", "Jonn Smith", "x@example.com", "2026-12-03")])
    assert {out["calls"][1]["status"], out["calls"][2]["status"]} == {"needs_review"}


def test_unlinked_payment_reported():
    out = run([], [pay("rec1", "Web Buyer", "w@example.com", "2026-12-03")])
    assert out["unlinked"][0]["reason"] == "no matching call"
