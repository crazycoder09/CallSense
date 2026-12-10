"""Where call recordings come from.

Google Meet saves recordings (and transcripts, when enabled) into the meeting
organiser's Google Drive, in a folder called "Meet Recordings". We read that
folder with the Google Drive API. A local folder with the same layout is
supported for offline development.

One call = files sharing the same base name:
    <base>.mp4 / .mp3 / .m4a ...   recording (Meet saves .mp4)
    <base> - Transcript            Meet transcript (Google Doc, or a .txt file)
    <base>.meta.json               calendar details: start time, organiser, attendees + emails

In production the `.meta.json` details come from the Google Calendar event /
Meet REST API (conferenceRecords.participants). For this demo they are sidecar
files so everything runs on free accounts.
"""
from __future__ import annotations

import io
import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from .config import get_settings

AUDIO_EXTS = (".mp4", ".mp3", ".m4a", ".wav", ".webm", ".ogg", ".mpeg", ".mpga", ".flac")
TRANSCRIPT_SUFFIXES = (" - Transcript.txt", " - Transcript", ".transcript.txt")
META_SUFFIX = ".meta.json"
DATE_IN_TITLE = re.compile(r"\((\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2})")


@dataclass
class CallItem:
    key: str  # stable unique id (base name)
    title: str
    source: str
    start: datetime | None = None  # naive UTC
    end: datetime | None = None
    organizer: dict | None = None  # {"name", "email"}
    attendees: list[dict] = field(default_factory=list)
    recording_url: str | None = None
    transcript_url: str | None = None
    recording_name: str | None = None
    recording_size: int | None = None
    _load_transcript: Callable[[], str] | None = None
    _load_audio: Callable[[], bytes] | None = None

    @property
    def has_transcript(self) -> bool:
        return self._load_transcript is not None

    @property
    def has_audio(self) -> bool:
        return self._load_audio is not None

    def load_transcript(self) -> str | None:
        return self._load_transcript() if self._load_transcript else None

    def load_audio(self) -> bytes | None:
        return self._load_audio() if self._load_audio else None


def _split_name(name: str) -> tuple[str, str] | None:
    """Return (base, kind) where kind is audio|transcript|meta, or None if unrelated."""
    for suffix in TRANSCRIPT_SUFFIXES:
        if name.endswith(suffix):
            return name[: -len(suffix)], "transcript"
    if name.endswith(META_SUFFIX):
        return name[: -len(META_SUFFIX)], "meta"
    lower = name.lower()
    for ext in AUDIO_EXTS:
        if lower.endswith(ext):
            return name[: -len(ext)], "audio"
    return None


def _parse_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def _apply_meta(item: CallItem, meta: dict) -> None:
    item.title = meta.get("meeting_title") or item.title
    item.start = _parse_dt(meta.get("start_time")) or item.start
    item.end = _parse_dt(meta.get("end_time"))
    item.organizer = meta.get("organizer")
    item.attendees = meta.get("attendees") or []


def _date_from_title(title: str) -> datetime | None:
    m = DATE_IN_TITLE.search(title)
    if not m:
        return None
    return datetime.fromisoformat(f"{m.group(1)}T{m.group(2)}")


# --------------------------------------------------------------------------- local


class LocalSource:
    name = "local"

    def __init__(self, folder: Path):
        self.folder = folder

    def list_calls(self) -> list[CallItem]:
        if not self.folder.exists():
            raise FileNotFoundError(f"Recordings folder not found: {self.folder}")
        groups: dict[str, dict[str, Path]] = {}
        for path in sorted(self.folder.iterdir()):
            parsed = _split_name(path.name)
            if parsed:
                base, kind = parsed
                groups.setdefault(base, {})[kind] = path

        items = []
        for base, files in groups.items():
            if "audio" not in files and "transcript" not in files:
                continue
            item = CallItem(key=f"local:{base}", title=base, source=self.name, start=_date_from_title(base))
            if "meta" in files:
                _apply_meta(item, json.loads(files["meta"].read_text()))
            if "transcript" in files:
                p = files["transcript"]
                item.transcript_url = p.resolve().as_uri()
                item._load_transcript = lambda p=p: p.read_text(encoding="utf-8")
            if "audio" in files:
                p = files["audio"]
                item.recording_url = p.resolve().as_uri()
                item.recording_name = p.name
                item.recording_size = p.stat().st_size
                item._load_audio = lambda p=p: p.read_bytes()
            items.append(item)
        return items


# --------------------------------------------------------------------------- drive


class DriveSource:
    name = "drive"
    SCOPES = ["https://www.googleapis.com/auth/drive.readonly"]

    def __init__(self, folder_id: str, sa_file: str, sa_json: str | None):
        from google.oauth2 import service_account
        from googleapiclient.discovery import build

        if sa_json:
            creds = service_account.Credentials.from_service_account_info(json.loads(sa_json), scopes=self.SCOPES)
        else:
            creds = service_account.Credentials.from_service_account_file(sa_file, scopes=self.SCOPES)
        self.service = build("drive", "v3", credentials=creds, cache_discovery=False)
        self.folder_id = folder_id

    def _list_folder(self) -> list[dict]:
        files, token = [], None
        while True:
            resp = (
                self.service.files()
                .list(
                    q=f"'{self.folder_id}' in parents and trashed = false",
                    fields="nextPageToken, files(id, name, mimeType, webViewLink, size, createdTime)",
                    pageSize=1000,
                    pageToken=token,
                    supportsAllDrives=True,
                    includeItemsFromAllDrives=True,
                )
                .execute()
            )
            files.extend(resp.get("files", []))
            token = resp.get("nextPageToken")
            if not token:
                return files

    def _download(self, file_id: str) -> bytes:
        from googleapiclient.http import MediaIoBaseDownload

        buf = io.BytesIO()
        request = self.service.files().get_media(fileId=file_id, supportsAllDrives=True)
        downloader = MediaIoBaseDownload(buf, request, chunksize=10 * 1024 * 1024)
        done = False
        while not done:
            _, done = downloader.next_chunk()
        return buf.getvalue()

    def _read_text(self, f: dict) -> str:
        if f["mimeType"] == "application/vnd.google-apps.document":
            data = self.service.files().export(fileId=f["id"], mimeType="text/plain").execute()
        else:
            data = self._download(f["id"])
        return data.decode("utf-8-sig", errors="replace")

    def list_calls(self) -> list[CallItem]:
        groups: dict[str, dict[str, dict]] = {}
        for f in self._list_folder():
            parsed = _split_name(f["name"])
            if parsed:
                base, kind = parsed
                groups.setdefault(base, {})[kind] = f

        items = []
        for base, files in groups.items():
            if "audio" not in files and "transcript" not in files:
                continue
            anchor = files.get("audio") or files.get("transcript")
            item = CallItem(
                key=f"drive:{anchor['id']}",
                title=base,
                source=self.name,
                start=_date_from_title(base) or _parse_dt(anchor.get("createdTime")),
            )
            if "meta" in files:
                _apply_meta(item, json.loads(self._read_text(files["meta"])))
            if "transcript" in files:
                f = files["transcript"]
                item.transcript_url = f.get("webViewLink")
                item._load_transcript = lambda f=f: self._read_text(f)
            if "audio" in files:
                f = files["audio"]
                item.recording_url = f.get("webViewLink")
                item.recording_name = f["name"]
                item.recording_size = int(f.get("size") or 0)
                item._load_audio = lambda f=f: self._download(f["id"])
            items.append(item)
        return items


def get_source():
    s = get_settings()
    if s.call_source == "drive":
        if not s.has_drive:
            raise RuntimeError(
                "CALL_SOURCE=drive but GOOGLE_DRIVE_FOLDER_ID or the service-account credentials are missing."
            )
        return DriveSource(s.drive_folder_id, s.google_sa_file, s.google_sa_json)
    return LocalSource(s.local_recordings_dir)
