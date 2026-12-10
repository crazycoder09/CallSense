"""Database models (SQLAlchemy). Postgres (Supabase) in production, SQLite locally.

All datetimes are stored as naive UTC.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import date, datetime, timezone
from functools import lru_cache
from typing import Iterator

from sqlalchemy import (
    JSON,
    Boolean,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    create_engine,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, relationship, sessionmaker

from .config import get_settings


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class Base(DeclarativeBase):
    pass


class Rep(Base):
    __tablename__ = "reps"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(120), unique=True)
    email: Mapped[str | None] = mapped_column(String(255), unique=True, nullable=True)

    calls: Mapped[list["Call"]] = relationship(back_populates="rep")


class Call(Base):
    __tablename__ = "calls"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    source: Mapped[str] = mapped_column(String(20))
    source_key: Mapped[str] = mapped_column(String(255), unique=True)
    title: Mapped[str] = mapped_column(String(500))
    call_start: Mapped[datetime] = mapped_column(DateTime)
    duration_minutes: Mapped[float | None] = mapped_column(Float, nullable=True)
    recording_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    transcript_url: Mapped[str | None] = mapped_column(Text, nullable=True)

    rep_id: Mapped[int | None] = mapped_column(ForeignKey("reps.id"), nullable=True)
    rep: Mapped[Rep | None] = relationship(back_populates="calls")
    prospect_name: Mapped[str | None] = mapped_column(String(200), nullable=True)
    prospect_email: Mapped[str | None] = mapped_column(String(255), nullable=True)

    transcript: Mapped[str | None] = mapped_column(Text, nullable=True)
    transcript_source: Mapped[str | None] = mapped_column(String(30), nullable=True)  # meet_transcript | whisper

    # --- AI analysis ---
    summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    call_outcome: Mapped[str | None] = mapped_column(String(50), nullable=True)
    main_objection: Mapped[str | None] = mapped_column(Text, nullable=True)
    objection_category: Mapped[str | None] = mapped_column(String(50), nullable=True)
    other_objections: Mapped[list | None] = mapped_column(JSON, nullable=True)
    reason_not_closed: Mapped[str | None] = mapped_column(Text, nullable=True)
    next_steps: Mapped[str | None] = mapped_column(Text, nullable=True)
    sentiment: Mapped[str | None] = mapped_column(String(20), nullable=True)
    interest_level: Mapped[int | None] = mapped_column(Integer, nullable=True)
    products_discussed: Mapped[list | None] = mapped_column(JSON, nullable=True)
    key_moments: Mapped[list | None] = mapped_column(JSON, nullable=True)
    analysis_model: Mapped[str | None] = mapped_column(String(100), nullable=True)
    analyzed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    analysis_error: Mapped[str | None] = mapped_column(Text, nullable=True)

    # --- Airtable purchase check ---
    is_closed: Mapped[bool] = mapped_column(Boolean, default=False)
    match_status: Mapped[str] = mapped_column(String(30), default="not_checked")
    match_method: Mapped[str | None] = mapped_column(String(30), nullable=True)
    match_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    purchase_record_id: Mapped[str | None] = mapped_column(String(50), nullable=True)
    purchase_amount: Mapped[float | None] = mapped_column(Float, nullable=True)
    purchase_product: Mapped[str | None] = mapped_column(String(200), nullable=True)
    purchase_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    purchase_checked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    @property
    def rep_name(self) -> str:
        return self.rep.name if self.rep else "Unknown rep"

    @property
    def link(self) -> str | None:
        return self.recording_url or self.transcript_url


class JobRun(Base):
    """Log of automation runs (ingestion, Airtable sync, weekly report)."""

    __tablename__ = "job_runs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    job: Mapped[str] = mapped_column(String(50))
    trigger: Mapped[str] = mapped_column(String(50), default="manual")
    started_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    status: Mapped[str] = mapped_column(String(20), default="running")
    detail: Mapped[str | None] = mapped_column(Text, nullable=True)


@lru_cache(maxsize=1)
def get_engine():
    settings = get_settings()
    kwargs: dict = {"pool_pre_ping": True}
    if settings.db_kind == "sqlite":
        kwargs["connect_args"] = {"check_same_thread": False}
    else:
        kwargs["pool_size"] = 3
        kwargs["max_overflow"] = 2
    engine = create_engine(settings.database_url, **kwargs)
    Base.metadata.create_all(engine)
    if settings.db_kind == "postgres":
        # Supabase exposes tables in `public` through its REST API; with RLS on and no
        # policies, only our direct (owner) connection can read them.
        from sqlalchemy import text

        with engine.begin() as conn:
            for table in Base.metadata.tables:
                conn.execute(text(f'ALTER TABLE "{table}" ENABLE ROW LEVEL SECURITY'))
    return engine


@lru_cache(maxsize=1)
def _session_factory():
    return sessionmaker(bind=get_engine(), expire_on_commit=False)


@contextmanager
def session_scope() -> Iterator[Session]:
    session = _session_factory()()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


@contextmanager
def job_run(job: str, trigger: str = "manual") -> Iterator[dict]:
    """Record a job run. The yielded dict's 'detail' key is saved at the end."""
    with session_scope() as s:
        run = JobRun(job=job, trigger=trigger)
        s.add(run)
        s.flush()
        run_id = run.id
    info: dict = {"detail": ""}
    status = "success"
    try:
        yield info
    except Exception as exc:  # noqa: BLE001
        status = "failed"
        info["detail"] = f"{info.get('detail', '')}\nERROR: {exc}".strip()
        raise
    finally:
        with session_scope() as s:
            run = s.get(JobRun, run_id)
            run.status = status
            run.finished_at = utcnow()
            run.detail = (info.get("detail") or "")[:4000]
