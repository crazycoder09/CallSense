"""Command line entry points (used locally and by GitHub Actions).

    python -m callsense.cli ingest            # Phase 1: pull + transcribe + analyse new calls
    python -m callsense.cli sync              # Phase 3: Airtable purchase check
    python -m callsense.cli report [--dry-run]# Phase 1: weekly Slack report
    python -m callsense.cli pipeline          # ingest + sync (scheduled job)
    python -m callsense.cli reanalyze         # re-run AI analysis on all stored transcripts
    python -m callsense.cli ask "question"    # Phase 2: ask the agent from the terminal
    python -m callsense.cli bot               # run the Slack bot (socket mode)
    python -m callsense.cli seed-airtable     # create the Payments table + sample rows
    python -m callsense.cli demo-payment      # add the "new payment" used in the demo video
    python -m callsense.cli reset             # wipe the local database tables
"""
from __future__ import annotations

import argparse
import csv
import logging
import sys

from .config import ROOT, get_settings

SAMPLE_PAYMENTS = ROOT / "sample_data" / "airtable_payments.csv"
DEMO_PAYMENT = ROOT / "sample_data" / "demo_new_payment.csv"


def _print(msg: str) -> None:
    print(msg, flush=True)


def cmd_ingest(args) -> None:
    from .ingest import ingest

    ingest(trigger=args.trigger, progress=_print)


def cmd_sync(args) -> None:
    from .airtable_sync import sync_purchases

    r = sync_purchases(trigger=args.trigger)
    _print(f"payments={r['payments']} matched={r['matched']} newly_closed={r['newly_closed']} "
           f"reopened={r['reopened']} unlinked={len(r['unlinked'])}")


def cmd_reanalyze(args) -> None:
    """Clear stored analyses so the next ingest re-runs the AI analysis (transcripts are kept)."""
    from sqlalchemy import update

    from .db import Call, session_scope

    with session_scope() as s:
        n = s.execute(update(Call).values(analyzed_at=None, analysis_error=None)).rowcount
    _print(f"Marked {n} calls for re-analysis")
    cmd_ingest(args)


def cmd_pipeline(args) -> None:
    s = get_settings()
    failed = False
    try:
        cmd_ingest(args)
    except Exception as exc:  # noqa: BLE001 - still run the purchase sync
        failed = True
        _print(f"ingest failed: {exc}")
    if s.has_airtable:
        cmd_sync(args)
    if failed:
        sys.exit(1)


def cmd_report(args) -> None:
    from .report import build_report, report_markdown

    if args.refresh:  # best effort: a failed refresh must not block the Saturday report
        try:
            cmd_pipeline(args)
        except (SystemExit, Exception):  # noqa: BLE001
            _print("refresh had errors – posting report with the data we have")
    if args.dry_run:
        _print(report_markdown(build_report()))
        return
    from .slack_utils import post_weekly_report

    _print(str(post_weekly_report(trigger=args.trigger)))


def cmd_ask(args) -> None:
    from .agent import ask

    _print(ask(" ".join(args.question), thread_id="cli"))


def cmd_bot(args) -> None:
    from .slack_bot import run_forever

    _print("CallSense Slack bot running (socket mode). Ctrl+C to stop.")
    run_forever()


def _rows(path):
    with open(path, newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            yield {
                "Customer Name": row["Customer Name"],
                "Email": row["Email"],
                "Amount": float(row["Amount"]),
                "Product": row["Product"],
                "Payment Date": row["Payment Date"],
                "Status": row["Status"],
            }


def cmd_seed_airtable(args) -> None:
    from pyairtable import Api

    s = get_settings()
    api = Api(s.airtable_token)
    base = api.base(s.airtable_base_id)
    existing = {t.name: t for t in base.tables()}
    if s.airtable_table not in existing:
        base.create_table(
            s.airtable_table,
            fields=[
                {"name": "Customer Name", "type": "singleLineText"},
                {"name": "Email", "type": "email"},
                {"name": "Amount", "type": "currency", "options": {"precision": 2, "symbol": "$"}},
                {"name": "Product", "type": "singleLineText"},
                {"name": "Payment Date", "type": "date", "options": {"dateFormat": {"name": "iso"}}},
                {"name": "Status", "type": "singleSelect",
                 "options": {"choices": [{"name": "Paid"}, {"name": "Refunded"}]}},
            ],
            description="Sample payment records for the CallSense demo",
        )
        _print(f"Created table '{s.airtable_table}'")
    table = api.table(s.airtable_base_id, s.airtable_table)
    if table.all(max_records=1) and not args.force:
        _print("Table already has records – skipping (use --force to add anyway)")
        return
    rows = list(_rows(SAMPLE_PAYMENTS))
    table.batch_create(rows, typecast=True)
    _print(f"Inserted {len(rows)} sample payments")


def cmd_demo_payment(args) -> None:
    from .airtable_sync import airtable_table

    rows = list(_rows(DEMO_PAYMENT))
    airtable_table().batch_create(rows, typecast=True)
    for r in rows:
        _print(f"Added payment: {r['Customer Name']} <{r['Email']}> ${r['Amount']} on {r['Payment Date']}")


def cmd_reset(args) -> None:
    from .db import Base, get_engine

    if not args.yes:
        _print("This deletes all calls, reps and job runs. Re-run with --yes to confirm.")
        return
    Base.metadata.drop_all(get_engine())
    Base.metadata.create_all(get_engine())
    _print("Database reset.")


def main(argv=None) -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    for noisy in ("httpx", "googleapiclient", "slack_bolt", "slack_sdk"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    p = argparse.ArgumentParser(prog="callsense")
    p.add_argument("--trigger", default="manual", help="label stored in the job log (manual / schedule / ...)")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("ingest").set_defaults(fn=cmd_ingest)
    sub.add_parser("sync").set_defaults(fn=cmd_sync)
    sub.add_parser("pipeline").set_defaults(fn=cmd_pipeline)
    sub.add_parser("reanalyze").set_defaults(fn=cmd_reanalyze)
    r = sub.add_parser("report")
    r.add_argument("--dry-run", action="store_true", help="print instead of posting to Slack")
    r.add_argument("--refresh", action="store_true", help="run ingest + Airtable sync first")
    r.set_defaults(fn=cmd_report)
    a = sub.add_parser("ask")
    a.add_argument("question", nargs="+")
    a.set_defaults(fn=cmd_ask)
    sub.add_parser("bot").set_defaults(fn=cmd_bot)
    sa = sub.add_parser("seed-airtable")
    sa.add_argument("--force", action="store_true")
    sa.set_defaults(fn=cmd_seed_airtable)
    sub.add_parser("demo-payment").set_defaults(fn=cmd_demo_payment)
    rs = sub.add_parser("reset")
    rs.add_argument("--yes", action="store_true")
    rs.set_defaults(fn=cmd_reset)

    args = p.parse_args(argv)
    args.fn(args)


if __name__ == "__main__":
    main()
