"""Groq free-tier guard: keeps us under the tokens-per-minute limit and waits instead of failing.

Two layers:
1. Proactive  – a rolling 60-second token budget (GROQ_TPM_LIMIT, default 8000). Before each call we
                estimate its tokens; if the budget is used up we pause until enough of it frees up.
2. Reactive   – if Groq still answers 429, we read how long it asks us to wait (retry-after header or
                "try again in 41.4s" in the message), wait that long and retry.
                If the wait is long (daily quota exhausted), we stop with GroqDailyLimit instead of hanging.

Every wait is reported to: the Python log, an in-memory event list (shown in the Streamlit app) and an
optional per-request callback (CLI progress, Streamlit status box, Slack thread message).
"""
from __future__ import annotations

import contextvars
import logging
import os
import re
import threading
import time
from collections import deque
from contextlib import contextmanager
from datetime import datetime
from typing import Callable, TypeVar

log = logging.getLogger("callsense.groq")
T = TypeVar("T")

TPM_LIMIT = int(os.environ.get("GROQ_TPM_LIMIT", "8000"))
MAX_WAIT_SECONDS = int(os.environ.get("GROQ_MAX_WAIT_SECONDS", "90"))  # longer than this -> give up for now
ATTEMPTS = 6

EVENTS: deque[dict] = deque(maxlen=200)  # recent wait/resume events for the dashboard
STATS = {"waits": 0, "waited_seconds": 0.0, "calls": 0, "tokens": 0}

_notify: contextvars.ContextVar[Callable[[str], None] | None] = contextvars.ContextVar("groq_notify", default=None)
_lock = threading.Lock()
_window: deque[list] = deque()  # [timestamp, tokens] for calls in the last 60 s


class GroqDailyLimit(RuntimeError):
    """Raised when Groq asks us to wait longer than MAX_WAIT_SECONDS (daily quota)."""


@contextmanager
def wait_notifier(fn: Callable[[str], None] | None):
    """Send wait messages for calls made inside this block to `fn` (e.g. a progress callback)."""
    token = _notify.set(fn)
    try:
        yield
    finally:
        _notify.reset(token)


def _emit(message: str, kind: str) -> None:
    EVENTS.append({"time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "event": kind, "message": message})
    log.warning(message)
    fn = _notify.get()
    if fn:
        try:
            fn(message)
        except Exception:  # noqa: BLE001 - a broken notifier must not break the call
            pass


def _wait(seconds: float, reason: str) -> None:
    seconds = max(1.0, seconds)
    STATS["waits"] += 1
    STATS["waited_seconds"] += seconds
    _emit(f"⏳ {reason} – waiting {seconds:.0f}s, then continuing…", "waiting")
    time.sleep(seconds)
    _emit("▶️ Groq wait finished – resuming", "resumed")


def window_usage() -> int:
    with _lock:
        now = time.time()
        while _window and now - _window[0][0] > 60:
            _window.popleft()
        return sum(t for _, t in _window)


def _reserve(est_tokens: int) -> list:
    """Block until the rolling 60 s window has room for `est_tokens`, then reserve it."""
    while True:
        with _lock:
            now = time.time()
            while _window and now - _window[0][0] > 60:
                _window.popleft()
            used = sum(t for _, t in _window)
            if not _window or used + est_tokens <= TPM_LIMIT:
                entry = [now, est_tokens]
                _window.append(entry)
                return entry
            wait = 60 - (now - _window[0][0]) + 0.5
        _wait(wait, f"Groq per-minute budget nearly used ({used}/{TPM_LIMIT} tokens, next call ≈{est_tokens})")


_DURATION = re.compile(r"(?:(\d+)h)?(?:(\d+)m(?!s))?(?:([\d.]+)s)?")


def _parse_duration(text: str) -> float | None:
    text = text.strip().rstrip(".")
    if text.endswith("ms") and text[:-2].replace(".", "", 1).isdigit():
        return float(text[:-2]) / 1000
    m = _DURATION.fullmatch(text)
    if not m or not any(m.groups()):
        return None
    h, mnt, s = m.groups()
    return int(h or 0) * 3600 + int(mnt or 0) * 60 + float(s or 0)


def _retry_after(exc: Exception) -> tuple[float, bool]:
    """(seconds to wait, is_daily_limit) from a Groq 429 error."""
    msg = str(exc)
    daily = any(k in msg for k in ("per day", "(TPD)", "(RPD)", "(ASD)"))
    wait = None
    headers = getattr(getattr(exc, "response", None), "headers", None) or {}
    if headers.get("retry-after"):
        try:
            wait = float(headers["retry-after"])
        except ValueError:
            pass
    if wait is None:
        m = re.search(r"try again in ([0-9hms.]+)", msg)
        if m:
            wait = _parse_duration(m.group(1))
    return (wait if wait is not None else 60.0), daily


def _is_rate_limit(exc: Exception) -> bool:
    return getattr(exc, "status_code", None) == 429 or "rate_limit" in str(exc).lower() or "429" in str(exc)


def _is_transient(exc: Exception) -> bool:
    name = type(exc).__name__
    return name in ("APIConnectionError", "APITimeoutError", "InternalServerError") or getattr(exc, "status_code", 0) in (500, 502, 503)


def call_with_limits(fn: Callable[[], T], *, est_tokens: int, label: str,
                     usage: Callable[[T], int | None] = lambda r: None) -> T:
    """Run a Groq call inside the budget, waiting (with logs) on rate limits."""
    last_exc: Exception | None = None
    for attempt in range(1, ATTEMPTS + 1):
        entry = _reserve(est_tokens)
        try:
            result = fn()
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            if _is_rate_limit(exc):
                wait, daily = _retry_after(exc)
                if wait > MAX_WAIT_SECONDS:
                    kind = "daily" if daily else "long"
                    msg = f"Groq {kind} limit reached during {label}; it resets in about {wait / 60:.0f} min."
                    _emit("⛔ " + msg, "limit")
                    raise GroqDailyLimit(msg) from exc
                with _lock:  # the window is clearly full: count this minute as used
                    entry[1] = max(entry[1], TPM_LIMIT // 2)
                _wait(wait + 0.5, f"Groq rate limit hit during {label} (attempt {attempt}/{ATTEMPTS})")
                continue
            if _is_transient(exc) and attempt < ATTEMPTS:
                _wait(3 * attempt, f"Groq temporary error during {label}: {type(exc).__name__}")
                continue
            with _lock:
                entry[1] = 0
            raise
        actual = None
        try:
            actual = usage(result)
        except Exception:  # noqa: BLE001
            pass
        with _lock:
            if actual:
                entry[1] = actual
            STATS["calls"] += 1
            STATS["tokens"] += entry[1]
        return result
    raise last_exc  # type: ignore[misc]
