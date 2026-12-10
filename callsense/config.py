"""Central configuration.

Values are read from (in order): real environment variables, a local `.env`
file, and Streamlit secrets (when running on Streamlit Community Cloud).
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")


def _load_streamlit_secrets() -> None:
    """Copy top-level Streamlit secrets into os.environ (no-op outside Streamlit)."""
    try:
        import streamlit as st

        for key, value in st.secrets.items():
            if key in os.environ:
                continue
            if isinstance(value, (str, int, float, bool)):
                os.environ[key] = str(value)
            elif isinstance(value, dict) or hasattr(value, "to_dict"):
                # e.g. [GOOGLE_SERVICE_ACCOUNT_JSON] table in secrets.toml
                data = value.to_dict() if hasattr(value, "to_dict") else dict(value)
                os.environ[key] = json.dumps(data)
    except Exception:
        pass


def _get(name: str, default: str | None = None) -> str | None:
    value = os.environ.get(name)
    if value is None or value.strip() == "":
        return default
    return value.strip()


@dataclass(frozen=True)
class Settings:
    # Groq
    groq_api_key: str | None
    analysis_model: str
    agent_model: str
    whisper_model: str
    # Storage
    database_url: str
    # Slack
    slack_bot_token: str | None
    slack_app_token: str | None
    slack_report_channel: str | None
    # Airtable
    airtable_token: str | None
    airtable_base_id: str | None
    airtable_table: str
    # Call source
    call_source: str  # "drive" | "local"
    drive_folder_id: str | None
    google_sa_file: str
    google_sa_json: str | None
    local_recordings_dir: Path
    # Business rules
    internal_email_domain: str
    timezone: str
    purchase_window_days: int
    app_url: str | None

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)

    @property
    def has_groq(self) -> bool:
        return bool(self.groq_api_key)

    @property
    def has_slack(self) -> bool:
        return bool(self.slack_bot_token)

    @property
    def has_slack_socket(self) -> bool:
        return bool(self.slack_bot_token and self.slack_app_token)

    @property
    def has_airtable(self) -> bool:
        return bool(self.airtable_token and self.airtable_base_id)

    @property
    def has_drive(self) -> bool:
        return bool(self.drive_folder_id and (self.google_sa_json or Path(self.google_sa_file).exists()))

    @property
    def db_kind(self) -> str:
        return "postgres" if self.database_url.startswith("postgresql") else "sqlite"


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    _load_streamlit_secrets()

    db_url = _get("DATABASE_URL", f"sqlite:///{ROOT / 'callsense.db'}")
    if db_url.startswith("postgres://"):
        db_url = "postgresql://" + db_url[len("postgres://"):]
    if db_url.startswith("postgresql://"):
        db_url = "postgresql+psycopg://" + db_url[len("postgresql://"):]

    drive_folder = _get("GOOGLE_DRIVE_FOLDER_ID")
    source = (_get("CALL_SOURCE") or ("drive" if drive_folder else "local")).lower()

    sa_file = _get("GOOGLE_SERVICE_ACCOUNT_FILE", str(ROOT / "credentials" / "google_service_account.json"))
    if not Path(sa_file).is_absolute():
        sa_file = str(ROOT / sa_file)

    local_dir = Path(_get("LOCAL_RECORDINGS_DIR", str(ROOT / "sample_data" / "meet_recordings")))
    if not local_dir.is_absolute():
        local_dir = ROOT / local_dir

    return Settings(
        groq_api_key=_get("GROQ_API_KEY"),
        analysis_model=_get("GROQ_ANALYSIS_MODEL", "openai/gpt-oss-120b"),
        agent_model=_get("GROQ_AGENT_MODEL", "openai/gpt-oss-120b"),
        whisper_model=_get("GROQ_WHISPER_MODEL", "whisper-large-v3-turbo"),
        database_url=db_url,
        slack_bot_token=_get("SLACK_BOT_TOKEN"),
        slack_app_token=_get("SLACK_APP_TOKEN"),
        slack_report_channel=_get("SLACK_REPORT_CHANNEL"),
        airtable_token=_get("AIRTABLE_TOKEN"),
        airtable_base_id=_get("AIRTABLE_BASE_ID"),
        airtable_table=_get("AIRTABLE_TABLE", "Payments"),
        call_source=source,
        drive_folder_id=drive_folder,
        google_sa_file=sa_file,
        google_sa_json=_get("GOOGLE_SERVICE_ACCOUNT_JSON"),
        local_recordings_dir=local_dir,
        internal_email_domain=_get("INTERNAL_EMAIL_DOMAIN", "brightlane-demo.com").lower(),
        timezone=_get("TIMEZONE", "UTC"),
        purchase_window_days=int(_get("PURCHASE_WINDOW_DAYS", "30")),
        app_url=_get("APP_URL"),
    )
