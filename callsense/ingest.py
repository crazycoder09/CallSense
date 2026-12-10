"""Phase 1 pipeline: pull calls -> transcribe if needed -> analyse -> store.

Idempotent: every run only processes calls that are new or whose previous
transcription/analysis failed (e.g. a Groq rate limit), so it is safe to run
on a schedule.
"""
from __future__ import annotations

import logging
from datetime import timedelta

from sqlalchemy import select

from .analysis import analyze_transcript, transcribe
from .config import get_settings
from .db import Call, Rep, job_run, session_scope, utcnow
from .groq_limits import STATS as GROQ_STATS
from .groq_limits import GroqDailyLimit, wait_notifier
from .sources import CallItem, get_source

log = logging.getLogger(__name__)


def _is_internal(email: str | None) -> bool:
    return bool(email) and email.lower().strip().endswith("@" + get_settings().internal_email_domain)


def _people(item: CallItem) -> tuple[dict | None, dict | None]:
    """Return (rep, prospect) as {"name", "email"} dicts from calendar metadata."""
    people = ([item.organizer] if item.organizer else []) + list(item.attendees)
    rep = next((p for p in people if _is_internal(p.get("email"))), item.organizer)
    prospect = next(
        (p for p in item.attendees if p.get("email") and not _is_internal(p.get("email"))),
        None,
    )
    if prospect is None and " - " in item.title:
        # Fallback: "Discovery Call - Jane Doe (2026-...)" -> "Jane Doe"
        guess = item.title.split(" - ", 1)[1].split("(")[0].strip()
        prospect = {"name": guess, "email": None}
    return rep, prospect


def _get_or_create_rep(session, rep: dict | None) -> Rep | None:
    if not rep or not (rep.get("name") or rep.get("email")):
        return None
    email = (rep.get("email") or "").lower().strip() or None
    found = None
    if email:
        found = session.scalar(select(Rep).where(Rep.email == email))
    if not found and rep.get("name"):
        found = session.scalar(select(Rep).where(Rep.name == rep["name"]))
    if not found:
        found = Rep(name=rep.get("name") or email.split("@")[0].replace(".", " ").title(), email=email)
        session.add(found)
        session.flush()
    return found


def ingest(trigger: str = "manual", progress=None) -> dict:
    """Run the full ingestion pipeline. `progress(msg)` is an optional callback for UIs."""
    say = progress or (lambda msg: log.info(msg))
    stats = {"found": 0, "new": 0, "transcribed": 0, "analyzed": 0, "errors": 0}

    with job_run("ingest", trigger) as run:
        source = get_source()
        say(f"Listing calls from source: {source.name}")
        items = {i.key: i for i in source.list_calls()}
        stats["found"] = len(items)

        # 1) register new calls (metadata only)
        with session_scope() as s:
            known = set(s.scalars(select(Call.source_key)))
            for item in sorted(items.values(), key=lambda i: i.start or utcnow()):
                if item.key in known:
                    continue
                rep, prospect = _people(item)
                duration = None
                if item.start and item.end:
                    duration = round((item.end - item.start) / timedelta(minutes=1), 1)
                s.add(
                    Call(
                        source=item.source,
                        source_key=item.key,
                        title=item.title,
                        call_start=item.start or utcnow(),
                        duration_minutes=duration,
                        recording_url=item.recording_url,
                        transcript_url=item.transcript_url,
                        rep=_get_or_create_rep(s, rep),
                        prospect_name=(prospect or {}).get("name"),
                        prospect_email=((prospect or {}).get("email") or "").lower().strip() or None,
                    )
                )
                stats["new"] += 1
        say(f"Found {stats['found']} calls, {stats['new']} new")

        # 2) transcribe + 3) analyse whatever is still pending
        with session_scope() as s:
            pending = s.scalars(select(Call).where(Call.analyzed_at.is_(None)).order_by(Call.call_start)).all()
            pending_ids = [c.id for c in pending]

        waits_before, waited_before = GROQ_STATS["waits"], GROQ_STATS["waited_seconds"]
        stopped_for_limit = False
        for call_id in pending_ids:
            if stopped_for_limit:
                break
            with wait_notifier(say), session_scope() as s:
                call = s.get(Call, call_id)
                item = items.get(call.source_key)
                label = f"#{call.id} {call.title}"
                try:
                    if not call.transcript:
                        if item is None:
                            raise RuntimeError("source files no longer available")
                        if item.has_transcript:
                            call.transcript = item.load_transcript()
                            call.transcript_source = "meet_transcript"
                        elif item.has_audio:
                            say(f"Transcribing with Whisper: {label}")
                            call.transcript = transcribe(item.load_audio(), item.recording_name or "audio.mp3")
                            call.transcript_source = "whisper"
                            stats["transcribed"] += 1
                        s.flush()

                    say(f"Analysing: {label}")
                    result = analyze_transcript(
                        call.transcript,
                        title=call.title,
                        rep_name=call.rep_name if call.rep else None,
                        prospect_name=call.prospect_name,
                    )
                    for field, value in result.model_dump().items():
                        setattr(call, field, value)
                    call.analysis_model = get_settings().analysis_model
                    call.analyzed_at = utcnow()
                    call.analysis_error = None
                    stats["analyzed"] += 1
                except GroqDailyLimit as exc:  # quota gone for now: stop cleanly, next run continues
                    call.analysis_error = str(exc)
                    stats["errors"] += 1
                    stopped_for_limit = True
                    say(f"⛔ {exc} Remaining calls will be processed on the next run.")
                except Exception as exc:  # noqa: BLE001 - keep going, retry next run
                    call.analysis_error = str(exc)[:1000]
                    stats["errors"] += 1
                    say(f"⚠️ {label}: {exc}")

        stats["groq_waits"] = GROQ_STATS["waits"] - waits_before
        stats["groq_wait_seconds"] = round(GROQ_STATS["waited_seconds"] - waited_before)

        run["detail"] = ", ".join(f"{k}={v}" for k, v in stats.items())
    say(f"Done: {stats}")
    return stats
