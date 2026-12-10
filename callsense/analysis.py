"""Transcription (Groq Whisper) and call analysis (Groq LLM, JSON output)."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, field_validator

from .config import get_settings
from .groq_limits import call_with_limits

OBJECTION_CATEGORIES = [
    "pricing",  # too expensive, budget, cash flow
    "timing",  # not now, busy season, after holidays
    "needs_approval",  # spouse / partner / boss must agree
    "competitor",  # comparing with another provider, already using something
    "trust",  # sceptical, wants proof, past bad experience
    "not_a_fit",  # wrong stage / wrong need, disqualified
    "features",  # missing feature / format
    "none",  # no real objection
]
OUTCOMES = [
    "closed_on_call",  # prospect agreed and paid / started checkout on the call
    "verbal_yes_pending_payment",  # agreed but will pay later
    "follow_up_scheduled",
    "thinking_it_over",
    "not_interested",
    "disqualified",
]

MAX_WHISPER_BYTES = 24 * 1024 * 1024  # Groq free tier upload limit is 25 MB


@lru_cache(maxsize=1)
def groq_client():
    from groq import Groq

    key = get_settings().groq_api_key
    if not key:
        raise RuntimeError("GROQ_API_KEY is not set")
    # retries are handled by groq_limits (so every wait is visible in the logs)
    return Groq(api_key=key, max_retries=0, timeout=120)


# --------------------------------------------------------------------------- transcription


def _shrink_audio(data: bytes, filename: str) -> tuple[bytes, str]:
    """Re-encode to 16 kHz mono 32 kbps MP3 with ffmpeg so long recordings fit the upload limit."""
    if not shutil.which("ffmpeg"):
        raise RuntimeError(
            f"{filename} is {len(data) / 1e6:.0f} MB (limit 25 MB) and ffmpeg is not installed to compress it."
        )
    with tempfile.TemporaryDirectory() as tmp:
        src = Path(tmp) / filename
        dst = Path(tmp) / "audio.mp3"
        src.write_bytes(data)
        subprocess.run(
            ["ffmpeg", "-y", "-i", str(src), "-vn", "-ac", "1", "-ar", "16000", "-b:a", "32k", str(dst)],
            check=True,
            capture_output=True,
        )
        return dst.read_bytes(), "audio.mp3"


def transcribe(data: bytes, filename: str) -> str:
    if len(data) > MAX_WHISPER_BYTES:
        data, filename = _shrink_audio(data, filename)
    resp = call_with_limits(
        lambda: groq_client().audio.transcriptions.create(
            file=(filename, data),
            model=get_settings().whisper_model,
            response_format="json",
            language="en",
            temperature=0.0,
        ),
        est_tokens=0,  # Whisper has its own audio-seconds limit; 429s are still handled
        label=f"Whisper transcription of {filename[:60]}",
    )
    return resp.text.strip()


# --------------------------------------------------------------------------- analysis


class CallAnalysis(BaseModel):
    summary: str
    call_outcome: Literal[tuple(OUTCOMES)]  # type: ignore[valid-type]
    main_objection: str | None = None
    objection_category: Literal[tuple(OBJECTION_CATEGORIES)] = "none"  # type: ignore[valid-type]
    other_objections: list[str] = Field(default_factory=list)
    reason_not_closed: str | None = None
    next_steps: str | None = None
    sentiment: Literal["positive", "neutral", "negative"] = "neutral"
    interest_level: int = Field(default=3, ge=1, le=5)
    products_discussed: list[str] = Field(default_factory=list)
    key_moments: list[str] = Field(default_factory=list)

    @field_validator("other_objections", "products_discussed", "key_moments", mode="before")
    @classmethod
    def _str_list(cls, v):
        """Models sometimes return objects ({"name": .., "price": ..}) instead of strings – flatten them."""
        if v is None:
            return []
        if not isinstance(v, list):
            v = [v]
        out = []
        for item in v:
            if isinstance(item, dict):
                item = " – ".join(str(x) for x in item.values() if x not in (None, ""))
            if str(item).strip():
                out.append(str(item).strip())
        return out

    @field_validator("objection_category", mode="before")
    @classmethod
    def _cat(cls, v):
        v = (v or "none").strip().lower().replace(" ", "_").replace("-", "_")
        return v if v in OBJECTION_CATEGORIES else "none"

    @field_validator("call_outcome", mode="before")
    @classmethod
    def _outcome(cls, v):
        v = (v or "").strip().lower().replace(" ", "_").replace("-", "_")
        return v if v in OUTCOMES else "thinking_it_over"

    @field_validator("sentiment", mode="before")
    @classmethod
    def _sent(cls, v):
        v = (v or "neutral").strip().lower()
        return v if v in ("positive", "neutral", "negative") else "neutral"

    @field_validator("interest_level", mode="before")
    @classmethod
    def _interest(cls, v):
        try:
            return min(5, max(1, int(v)))
        except (TypeError, ValueError):
            return 3

    @field_validator("main_objection", "reason_not_closed", "next_steps", mode="before")
    @classmethod
    def _nullish(cls, v):
        if isinstance(v, str) and v.strip().lower() in ("", "none", "null", "n/a", "na"):
            return None
        return v


SYSTEM_PROMPT = f"""Analyse this sales call transcript. Reply with ONLY a JSON object:
summary: 3-4 sentences (prospect, need, offer, how it ended)
call_outcome: {"|".join(OUTCOMES)}
  (closed_on_call = paid/checkout during call; verbal_yes_pending_payment = said yes, pays later)
main_objection: biggest objection, one short sentence in the prospect's words, or null
objection_category: {"|".join(OBJECTION_CATEGORIES)}
  pricing=price/budget/cash flow (even if a payment plan solved it); timing=no time/busy/later;
  needs_approval=spouse/partner/boss; competitor=other provider; trust=sceptical/wants proof;
  not_a_fit=unqualified; features=missing format/feature; none=no objection
other_objections: [short strings]
reason_not_closed: 1-2 sentences if not closed on the call, else null
next_steps: string or null
sentiment: positive|neutral|negative
interest_level: 1-5
products_discussed: ["Plan – price"]
key_moments: 2-3 short quotes
Use only facts from the transcript."""

_TIMESTAMP = re.compile(r"^\d{1,2}:\d{2}(:\d{2})?$")


def compact_transcript(text: str, max_chars: int) -> str:
    """Drop timestamp/blank lines; if still too long keep the start and the end (where outcomes are)."""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip() and not _TIMESTAMP.match(ln.strip())]
    text = "\n".join(lines)
    if len(text) <= max_chars:
        return text
    head = int(max_chars * 0.6)
    return text[:head] + "\n[... middle of call omitted ...]\n" + text[-(max_chars - head):]


def analyze_transcript(transcript: str, *, title: str, rep_name: str | None, prospect_name: str | None) -> CallAnalysis:
    settings = get_settings()
    # Free tier = 8k tokens/minute, so one call must stay well below that (~16k chars ≈ 4k tokens).
    text = compact_transcript(transcript, int(os.environ.get("ANALYSIS_MAX_CHARS", "16000")))
    user = f"Title: {title}\nRep: {rep_name or 'unknown'}\nProspect: {prospect_name or 'unknown'}\n\n{text}"
    est = (len(SYSTEM_PROMPT) + len(user)) // 4 + 900  # prompt + expected output/reasoning
    resp = call_with_limits(
        lambda: groq_client().chat.completions.create(
            model=settings.analysis_model,
            messages=[{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": user}],
            response_format={"type": "json_object"},
            temperature=0.1,
            max_tokens=2000,
            **({"reasoning_effort": "low"} if "gpt-oss" in settings.analysis_model else {}),
        ),
        est_tokens=est,
        label=f"analysis of '{title[:60]}'",
        usage=lambda r: r.usage.total_tokens,
    )
    data = json.loads(resp.choices[0].message.content)
    return CallAnalysis.model_validate(data)
