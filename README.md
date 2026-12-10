# CallSense – AI sales-call insights in Slack

CallSense pulls in recorded Google Meet sales calls, transcribes and analyses them with AI, checks Airtable to see
whether each prospect paid, and makes it all available in Slack:

| Phase | What it does | Where |
|---|---|---|
| 1. Ingestion + weekly report | Reads Meet recordings/transcripts from Google Drive, transcribes audio-only calls (Whisper), AI-analyses each call, stores it in Postgres. Every Saturday posts per-rep **calls / closed deals / close rate** to Slack. | `callsense/ingest.py`, `report.py`, `.github/workflows/weekly_report.yml` |
| 2. Question bot | `@CallSense how many deals did Sarah close?` – a LangGraph agent answers from the database and cites the calls (recording link, date, rep, prospect). Thread follow-ups keep context. | `callsense/agent.py`, `slack_bot.py` |
| 3. Airtable purchase check | Matches each call to Airtable payments (email → name fallback, date window, refunds ignored). A match marks the deal **closed** and feeds the report and the bot; new closes are announced in Slack. | `callsense/airtable_sync.py` |

The full write-up for reviewers (stack, matching rules, costs) is in [docs/WRITEUP.md](docs/WRITEUP.md).

## Architecture

```
Google Drive "Meet Recordings"  ──►  ingest.py ──► Groq Whisper (audio-only calls)
 (recording / transcript / meta)         │
                                         ├──► Groq gpt-oss-120b  → JSON analysis (summary, objection, outcome…)
                                         ▼
Airtable "Payments" ──► airtable_sync.py ──► Supabase Postgres (reps, calls, job_runs)
                                                    ▲            ▲
                              LangGraph agent (tools)│            │ report.py
Slack (Socket Mode) ◄──► slack_bot.py ───────────────┘            │
Streamlit dashboard (hosts the bot) ──────────────────────────────┘
GitHub Actions cron: pipeline every 6 h · weekly report Saturday 09:00 UTC
```

## Run locally

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
cp .env.example .env            # fill in your keys
python scripts/generate_sample_data.py --audio all   # sample calls + Airtable CSV (already in repo)
python -m callsense.cli seed-airtable                # create the Payments table + sample rows
python -m callsense.cli ingest                       # Phase 1
python -m callsense.cli sync                         # Phase 3
python -m callsense.cli report --dry-run             # preview the Saturday report
python -m callsense.cli ask "How many calls did John make this week?"
streamlit run app.py                                 # dashboard + Slack bot
pytest -q                                            # matching-rule tests
```

## Setup checklist

| Service | What to create | Env var(s) |
|---|---|---|
| Groq | API key | `GROQ_API_KEY` |
| Slack | App from `slack_manifest.yml` (Socket Mode), invite it to `#sales-reports` | `SLACK_BOT_TOKEN`, `SLACK_APP_TOKEN`, `SLACK_REPORT_CHANNEL` |
| Airtable | Empty base + personal access token (`data.records:read/write`, `schema.bases:read/write`) | `AIRTABLE_TOKEN`, `AIRTABLE_BASE_ID` |
| Supabase | Project → *Connect* → Session pooler URI | `DATABASE_URL` |
| Google Cloud | Service account with Drive API; share the "Meet Recordings" folder with it (Viewer) | `GOOGLE_DRIVE_FOLDER_ID`, `GOOGLE_SERVICE_ACCOUNT_JSON` or `GOOGLE_SERVICE_ACCOUNT_FILE`, `CALL_SOURCE=drive` |

### Deploy
* **Streamlit Community Cloud** → New app → this repo, branch `master`, file `app.py`, Python 3.12 → paste the
  variables into *Secrets* (TOML: `GROQ_API_KEY = "..."`; the service account JSON as one string in
  `GOOGLE_SERVICE_ACCOUNT_JSON = '''{...}'''`).
* **GitHub Actions** → *Settings → Secrets and variables → Actions*: add the same values as repository secrets
  (and optionally the variables `TIMEZONE`, `APP_URL`, `CALL_SOURCE`).

## Demo script (Loom)
1. Dashboard → *Automation log* tab: runs from GitHub Actions; click **① Ingest** to show a new call being processed.
2. Slack: `report` (or run the *Saturday sales report* workflow manually) → the weekly report appears.
3. Slack questions: *How many calls did John make this week?* · *How many deals did Sarah close?* ·
   *Show me all calls where pricing was the main objection* · *Summarize the call with Laura Chen* →
   *Was this call closed?* · *Why wasn't the deal with Noah Simmons closed?*
4. Airtable: Daniel Wright said yes on his call but hasn't paid → add the row from `sample_data/demo_new_payment.csv`
   in Airtable (or `python -m callsense.cli demo-payment`) → click **② Check Airtable payments** → Slack announces
   the closed deal and the dashboard/report update.

## Screenshots
| | |
|---|---|
| Dashboard – per-rep calls, closed deals, close rate | ![](docs/screenshots/01_dashboard.png) |
| Calls – AI analysis per call | ![](docs/screenshots/02_calls.png) |
| Airtable matching – how each call was matched | ![](docs/screenshots/03_airtable_matching.png) |
| Automation log – ingestion, Airtable sync, weekly report runs | ![](docs/screenshots/04_automation_log.png) |
| Ask CallSense – same LangGraph agent as the Slack bot | ![](docs/screenshots/05_ask_agent.png) |
| GitHub Actions – scheduled workflows | ![](docs/screenshots/06_github_actions_runs.png) |
