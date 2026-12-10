# CallSense – write-up

## 1. Tools and stack

| Layer | Choice | Why |
|---|---|---|
| Call source | Google Drive API (service account) reading the **Meet Recordings** folder | This is where Google Meet saves recordings and transcripts. |
| Transcription | **Groq Whisper large-v3-turbo**, only used when Meet didn't produce a transcript | Fast and very cheap. Long recordings are compressed with ffmpeg to fit the upload limit. |
| Call analysis | **Groq `openai/gpt-oss-120b`**, JSON output validated with Pydantic | Returns summary, outcome, main objection and category, reason not closed, next steps, sentiment and key moments. Each call is analysed once and stored. |
| Storage | **Supabase Postgres** (SQLAlchemy). Tables: `reps`, `calls`, `job_runs` | Lets us track each rep's calls over time. Row Level Security is enabled. |
| Question bot | **LangGraph** agent (LLM → tools → LLM loop) with 4 tools: `get_sales_stats`, `search_calls`, `get_call_details`, `search_transcript` | All numbers come from SQL queries; the LLM never counts by itself. Every answer cites the calls behind it. Memory is kept per Slack thread, so "was this call closed?" works as a follow-up. |
| Slack | Slack Bolt in **Socket Mode** | Needs no public URL. Answers @mentions and DMs in a thread. |
| Payments | **Airtable API** (pyairtable). Reads the whole Payments table once per sync | Uses about 1 API call per 100 rows, well inside Airtable's free API quota. |
| Scheduling | **GitHub Actions cron**: ingest + Airtable check every 6 h, and the weekly report every **Saturday 09:00 UTC** | Free, and keeps working when the dashboard app is asleep. |
| UI | **Streamlit** dashboard: per-rep stats, call explorer, chat with the agent, Airtable match status, automation log, manual "run now" buttons. It also hosts the Slack bot. | |

**Staying inside Groq's free tier (8,000 tokens/minute)** (`callsense/groq_limits.py`):
- **Lower usage:** short prompts, compact JSON tool results, and older chat turns kept as question and answer only. A question costs about 2–4k tokens, and a call analysis about 2k.
- **Proactive pacing:** a rolling 60-second token budget pauses the next call before it would exceed the limit.
- **Recovery:** if Groq still returns 429, we wait the time it asks for and retry. If the daily quota is exhausted, ingestion stops cleanly and continues on the next run instead of hanging.
- **Visible waits:** every pause is logged in the terminal and GitHub Actions log, shown live in the Streamlit app (usage meter and rate-limit log), and posted once in the Slack thread ("⏳ waiting 40s…"). The ingestion job records the number of waits.

**Definitions used everywhere:** a deal is *closed* only when a payment is found in Airtable. Close rate = closed deals ÷ total calls for the same period. The weekly report covers the 7 days before the report (Saturday to Friday). Payments that arrive later are back-filled into the period of their call.

## 2. Matching calls to Airtable payments

The prospect's email comes from the **calendar invite** for the Meet call (the attendee who isn't on the company domain).

1. **Email match (primary).** The invite email and the Airtable email are both normalised: lower-case, trim spaces, drop `+tags`, and ignore dots for Gmail. For example, `Mark.Johnson@gmail.com ` matches `mark.johnson@gmail.com`.
2. **Name match (fallback).** Used only when the payment's email matches no call, for example when someone paid with a work email. We accept an exact full-name match, or a fuzzy match scoring at least 92/100, but only if no other prospect scores at least 85. If two prospects are that close, the call is marked **needs review** and is *not* counted as closed. A wrong "closed" is worse than a missing one.
3. **Date window.** The payment must be dated between 1 day before the call and 30 days after it (configurable with `PURCHASE_WINDOW_DAYS`).
4. **One sale, one call.** If a prospect had several calls (discovery, then follow-up), the payment is credited to their latest call before the payment date. Instalments for the same call are added together, not counted as extra deals.
5. **Refunded payments** are ignored. If a refund appears later, the deal is re-opened on the next sync.

**When no match is found:**
- The call is marked **awaiting payment** and re-checked on every sync, so late payments are picked up automatically. Calls where the prospect said "yes" on the call but no payment exists are shown as *agreed on the call but no payment yet*, which is useful for follow-up.
- After 30 days with no payment, the call is marked **no purchase**.
- **Payments that match no call** (website checkouts, typos) are listed in the dashboard so nobody's sale is silently lost. Fixing the email on either side resolves them.
- When a call flips to closed, the bot posts a "Deal closed" message in Slack showing how it was matched (email or name).

The rules are covered by unit tests in `tests/test_matching.py`. The sample data includes each case: case/whitespace differences in emails, a payment made with a different email (name fallback), a two-call prospect, a refund, and website payments with no call.

## 3. Estimated monthly running cost (about 100 calls/month, 6 reps)

| Item | This demo | Production estimate |
|---|---|---|
| Groq LLM: analysis of about 100 calls (~12k tokens each) plus ~500 Slack questions | free tier | **about $1–3** |
| Groq Whisper (only when Meet has no transcript; about 75 h of audio) | free tier | **$0–3**. $0 if Meet transcripts are switched on |
| Supabase Postgres (well under 500 MB) | free | $0 (Pro $25 only if needed) |
| GitHub Actions (about 250 min/month) | free | $0 |
| Streamlit Community Cloud | free | $0, or about **$5–7** for a small always-on host (Render/Railway/VM) so the Slack bot never sleeps |
| Slack, Airtable, Google Workspace | existing | existing |
| **Total** | **$0** | **about $5–15 / month** |

Groq prices are approximate, based on its published per-token and per-audio-hour rates; check the current price list. This workload is tiny for an LLM: even at 10× the call volume, AI costs stay under about $30/month.

## 4. Moving to the real workspace

- **Slack:** install the app from `slack_manifest.yml` in your workspace and replace the two tokens.
- **Google Meet:** each rep's recordings land in the organiser's own Drive. Either (a) share each rep's *Meet Recordings* folder (or a shared drive) with the service account, or (b) enable domain-wide delegation for read-only Drive, Calendar and Meet scopes. Attendee emails then come from the **Google Calendar event** or the **Meet REST API** (`conferenceRecords.participants`) instead of the demo's `.meta.json` sidecar files. Only `sources.py` changes.
- **Airtable:** point `AIRTABLE_BASE_ID` / `AIRTABLE_TABLE` at your payments table. If your column names differ, update the constants at the top of `airtable_sync.py`.
- **What I'll need from you:** a Slack admin to install the app, Workspace admin access (or folder sharing) for the recordings, and a read-only Airtable token for the payments base.
