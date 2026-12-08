"""Calendar adapters: Google Calendar (+ Google Meet) and a file-backed simulation calendar.

Contract used by the Scheduling Agent:
* `busy(emails, start, end)`       -> {email: [(start,end), ...]} or None for calendars we cannot see
* `find_by_key(key)`               -> event dict | None    (idempotent lookup before (re)creating)
* `create_event(...)`              -> event dict (may raise CalendarTimeout with unknown outcome)
* `ensure_meet(event_id, key)`     -> event dict with Meet link
* `get_event / update_time / set_attendees / cancel_event`
All datetimes are naive UTC.
"""
from __future__ import annotations

import json
import secrets
import socket
import threading
from abc import ABC, abstractmethod
from datetime import datetime, timezone
from pathlib import Path

from app.config import Settings
from app.logging_setup import get_logger

log = get_logger("calendar")
SCOPES = ["https://www.googleapis.com/auth/calendar.events", "https://www.googleapis.com/auth/calendar.freebusy"]


class CalendarError(Exception):
    pass


class CalendarAuthError(CalendarError):
    """OAuth expired or calendar permission revoked."""


class CalendarUnavailable(CalendarError):
    """API down / quota - retry later."""


class CalendarTimeout(CalendarError):
    """Request timed out: the event MAY have been created - always look it up before retrying."""


def _iso(dt: datetime) -> str:
    return dt.replace(tzinfo=timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_iso(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(timezone.utc).replace(tzinfo=None)


def event_summary(ev: dict) -> dict:
    """Normalise a provider event into {id, status, start, end, meet_url, attendees, html_link, key}."""
    meet = ev.get("hangoutLink") or ""
    for ep in (ev.get("conferenceData") or {}).get("entryPoints", []) or []:
        if ep.get("entryPointType") == "video" and ep.get("uri"):
            meet = ep["uri"]
    return {
        "id": ev.get("id"),
        "status": ev.get("status", "confirmed"),
        "start": _parse_iso(ev["start"]["dateTime"]) if ev.get("start", {}).get("dateTime") else None,
        "end": _parse_iso(ev["end"]["dateTime"]) if ev.get("end", {}).get("dateTime") else None,
        "meet_url": meet or None,
        "attendees": sorted({a["email"].lower() for a in ev.get("attendees", []) if a.get("email")}),
        "html_link": ev.get("htmlLink"),
        "key": ((ev.get("extendedProperties") or {}).get("private") or {}).get("vtabKey"),
    }


class CalendarProvider(ABC):
    name = "base"

    @abstractmethod
    def busy(self, emails: list[str], start: datetime, end: datetime) -> dict[str, list[tuple[datetime, datetime]]] | None: ...

    @abstractmethod
    def find_by_key(self, key: str) -> dict | None: ...

    @abstractmethod
    def create_event(self, *, key: str, summary: str, description: str, start: datetime, end: datetime,
                     timezone_name: str, attendees: list[str]) -> dict: ...

    @abstractmethod
    def ensure_meet(self, event_id: str, key: str) -> dict: ...

    @abstractmethod
    def get_event(self, event_id: str) -> dict | None: ...

    @abstractmethod
    def update_time(self, event_id: str, start: datetime, end: datetime, timezone_name: str) -> dict: ...

    @abstractmethod
    def set_attendees(self, event_id: str, attendees: list[str]) -> dict: ...

    @abstractmethod
    def cancel_event(self, event_id: str) -> None: ...


# ===================================================================================== Google
def run_calendar_oauth(settings: Settings) -> None:
    from google_auth_oauthlib.flow import InstalledAppFlow
    if not settings.gmail_credentials_file.exists():
        raise SystemExit(f"OAuth client file missing: {settings.gmail_credentials_file}")
    flow = InstalledAppFlow.from_client_secrets_file(str(settings.gmail_credentials_file), SCOPES)
    creds = flow.run_local_server(port=0, prompt="consent")
    settings.calendar_token_file.parent.mkdir(parents=True, exist_ok=True)
    settings.calendar_token_file.write_text(creds.to_json(), encoding="utf-8")
    print(f"Saved Google Calendar token to {settings.calendar_token_file}")


class GoogleCalendarProvider(CalendarProvider):
    name = "google"

    def __init__(self, settings: Settings):
        self.settings = settings
        self.calendar_id = settings.calendar_id
        self._svc = None

    def _service(self):
        if self._svc is not None:
            return self._svc
        from google.auth.exceptions import RefreshError
        from google.auth.transport.requests import Request
        from google.oauth2.credentials import Credentials
        from googleapiclient.discovery import build
        from pathlib import Path
        tf = self.settings.calendar_token_file
        cache_tf = Path("var/oauth_cache") / tf.name
        read_tf = cache_tf if cache_tf.exists() else tf
        if not read_tf.exists():
            raise CalendarAuthError(f"No Calendar token at {tf}. Run: python run.py --auth-calendar")
        creds = Credentials.from_authorized_user_file(str(read_tf), SCOPES)
        if not creds.valid:
            if creds.expired and creds.refresh_token:
                try:
                    creds.refresh(Request())
                except RefreshError as e:
                    raise CalendarAuthError(f"Calendar OAuth refresh failed: {e}. Run: python run.py --auth-calendar") from e
                try:
                    tf.write_text(creds.to_json(), encoding="utf-8")
                except OSError:
                    try:
                        cache_tf.parent.mkdir(parents=True, exist_ok=True)
                        cache_tf.write_text(creds.to_json(), encoding="utf-8")
                    except OSError:
                        pass
            else:
                raise CalendarAuthError("Calendar credentials invalid. Run: python run.py --auth-calendar")
        self._svc = build("calendar", "v3", credentials=creds, cache_discovery=False)
        return self._svc

    def _exec(self, req):
        from google.auth.exceptions import RefreshError
        from googleapiclient.errors import HttpError
        try:
            return req.execute(num_retries=1)
        except RefreshError as e:
            self._svc = None
            raise CalendarAuthError(str(e)) from e
        except HttpError as e:
            status = getattr(e.resp, "status", 0)
            if status in (401, 403):
                self._svc = None
                raise CalendarAuthError(f"Calendar permission error {status}") from e
            if status == 404:
                return None
            if status == 409:
                raise CalendarError("conflict (duplicate event id)") from e
            raise CalendarUnavailable(f"Calendar API error {status}") from e
        except (socket.timeout, TimeoutError) as e:
            raise CalendarTimeout(str(e)) from e
        except OSError as e:
            raise CalendarUnavailable(f"network error: {e}") from e

    def busy(self, emails, start, end):
        body = {"timeMin": _iso(start), "timeMax": _iso(end), "items": [{"id": e} for e in emails]}
        resp = self._exec(self._service().freebusy().query(body=body))
        if resp is None:
            return None
        out = {}
        for email, cal in (resp.get("calendars") or {}).items():
            if cal.get("errors"):
                continue  # not visible to this account -> unknown (cannot verify)
            out[email.lower()] = [(_parse_iso(b["start"]), _parse_iso(b["end"])) for b in cal.get("busy", [])]
        return out

    def find_by_key(self, key):
        resp = self._exec(self._service().events().list(
            calendarId=self.calendar_id, privateExtendedProperty=f"vtabKey={key}", showDeleted=False, maxResults=5))
        items = (resp or {}).get("items", [])
        live = [i for i in items if i.get("status") != "cancelled"]
        return event_summary(live[0]) if live else None

    def create_event(self, *, key, summary, description, start, end, timezone_name, attendees):
        body = {
            "summary": summary, "description": description,
            "start": {"dateTime": _iso(start), "timeZone": timezone_name},
            "end": {"dateTime": _iso(end), "timeZone": timezone_name},
            "attendees": [{"email": a} for a in attendees],
            "extendedProperties": {"private": {"vtabKey": key}},
            "conferenceData": {"createRequest": {"requestId": key[:60],
                                                 "conferenceSolutionKey": {"type": "hangoutsMeet"}}},
            "reminders": {"useDefault": True},
        }
        if getattr(self.settings, "meeting_provider", "google_meet") == "jitsi":
            # the interview room is the customised VTAB Jitsi room (links are e-mailed per role), not Google Meet
            body.pop("conferenceData", None)
        ev = self._exec(self._service().events().insert(calendarId=self.calendar_id, body=body,
                                                        conferenceDataVersion=1, sendUpdates="all"))
        if ev is None:
            raise CalendarUnavailable("calendar not found")
        return event_summary(ev)

    def ensure_meet(self, event_id, key):
        ev = self._exec(self._service().events().get(calendarId=self.calendar_id, eventId=event_id))
        if ev is None:
            raise CalendarError("event not found")
        summ = event_summary(ev)
        if summ["meet_url"]:
            return summ
        patch = {"conferenceData": {"createRequest": {"requestId": (key + "-m" + secrets.token_hex(3))[:60],
                                                      "conferenceSolutionKey": {"type": "hangoutsMeet"}}}}
        ev = self._exec(self._service().events().patch(calendarId=self.calendar_id, eventId=event_id, body=patch,
                                                       conferenceDataVersion=1, sendUpdates="none"))
        return event_summary(ev)

    def get_event(self, event_id):
        ev = self._exec(self._service().events().get(calendarId=self.calendar_id, eventId=event_id))
        return event_summary(ev) if ev else None

    def update_time(self, event_id, start, end, timezone_name):
        body = {"start": {"dateTime": _iso(start), "timeZone": timezone_name},
                "end": {"dateTime": _iso(end), "timeZone": timezone_name}}
        return event_summary(self._exec(self._service().events().patch(
            calendarId=self.calendar_id, eventId=event_id, body=body, sendUpdates="all")))

    def set_attendees(self, event_id, attendees):
        body = {"attendees": [{"email": a} for a in attendees]}
        return event_summary(self._exec(self._service().events().patch(
            calendarId=self.calendar_id, eventId=event_id, body=body, sendUpdates="all")))

    def cancel_event(self, event_id):
        self._exec(self._service().events().delete(calendarId=self.calendar_id, eventId=event_id, sendUpdates="all"))


# ===================================================================================== Simulation
class SimCalendarProvider(CalendarProvider):
    """JSON-file calendar used in simulation mode and tests. Has fault-injection hooks."""
    name = "simulation"
    _lock = threading.Lock()

    def __init__(self, path: Path):
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # fault injection (tests)
        self.fail_create = 0            # raise CalendarUnavailable N times
        self.timeout_after_create = 0   # create the event, then raise CalendarTimeout (unknown outcome)
        self.meet_fail = 0              # create events without Meet link, and fail ensure_meet N times
        self.auth_broken = False
        self.unavailable = False
        self.calls: list[str] = []

    def _load(self) -> dict:
        if self.path.exists():
            return json.loads(self.path.read_text(encoding="utf-8"))
        return {"events": {}, "busy": {}}

    def _save(self, data: dict) -> None:
        self.path.write_text(json.dumps(data, indent=1, default=str), encoding="utf-8")

    def _guard(self, op: str):
        self.calls.append(op)
        if self.auth_broken:
            raise CalendarAuthError("simulated calendar permission revoked")
        if self.unavailable:
            raise CalendarUnavailable("simulated calendar outage")

    def add_busy(self, email: str, start: datetime, end: datetime) -> None:
        with self._lock:
            d = self._load()
            d["busy"].setdefault(email.lower(), []).append([start.isoformat(), end.isoformat()])
            self._save(d)

    def _to_summary(self, ev: dict) -> dict:
        return {"id": ev["id"], "status": ev["status"], "start": datetime.fromisoformat(ev["start"]),
                "end": datetime.fromisoformat(ev["end"]), "meet_url": ev.get("meet_url"),
                "attendees": sorted(ev["attendees"]), "html_link": f"sim://calendar/{ev['id']}", "key": ev["key"]}

    def busy(self, emails, start, end):
        self._guard("busy")
        d = self._load()
        out = {}
        for e in emails:
            blocks = [(datetime.fromisoformat(a), datetime.fromisoformat(b)) for a, b in d["busy"].get(e.lower(), [])]
            for ev in d["events"].values():
                if ev["status"] != "cancelled" and e.lower() in ev["attendees"]:
                    blocks.append((datetime.fromisoformat(ev["start"]), datetime.fromisoformat(ev["end"])))
            out[e.lower()] = [(a, b) for a, b in blocks if a < end and b > start]
        return out

    def find_by_key(self, key):
        self._guard("find_by_key")
        for ev in self._load()["events"].values():
            if ev["key"] == key and ev["status"] != "cancelled":
                return self._to_summary(ev)
        return None

    def create_event(self, *, key, summary, description, start, end, timezone_name, attendees):
        self._guard("create_event")
        if self.fail_create > 0:
            self.fail_create -= 1
            raise CalendarUnavailable("simulated calendar API failure")
        with self._lock:
            d = self._load()
            eid = "simev_" + secrets.token_hex(6)
            meet = None if self.meet_fail > 0 else f"https://meet.google.com/sim-{secrets.token_hex(2)}-{secrets.token_hex(2)}"
            d["events"][eid] = {"id": eid, "key": key, "status": "confirmed", "summary": summary,
                                "start": start.isoformat(), "end": end.isoformat(), "tz": timezone_name,
                                "attendees": sorted({a.lower() for a in attendees}), "meet_url": meet}
            self._save(d)
        if self.timeout_after_create > 0:
            self.timeout_after_create -= 1
            raise CalendarTimeout("simulated timeout after the event was created")
        return self._to_summary(d["events"][eid])

    def ensure_meet(self, event_id, key):
        self._guard("ensure_meet")
        with self._lock:
            d = self._load()
            ev = d["events"].get(event_id)
            if not ev:
                raise CalendarError("event not found")
            if not ev.get("meet_url"):
                if self.meet_fail > 0:
                    self.meet_fail -= 1
                    raise CalendarUnavailable("simulated Meet link generation failure")
                ev["meet_url"] = f"https://meet.google.com/sim-{secrets.token_hex(2)}-{secrets.token_hex(2)}"
                self._save(d)
            return self._to_summary(ev)

    def get_event(self, event_id):
        self._guard("get_event")
        ev = self._load()["events"].get(event_id)
        return self._to_summary(ev) if ev else None

    def update_time(self, event_id, start, end, timezone_name):
        self._guard("update_time")
        with self._lock:
            d = self._load()
            ev = d["events"][event_id]
            ev["start"], ev["end"], ev["tz"] = start.isoformat(), end.isoformat(), timezone_name
            self._save(d)
            return self._to_summary(ev)

    def set_attendees(self, event_id, attendees):
        self._guard("set_attendees")
        with self._lock:
            d = self._load()
            ev = d["events"][event_id]
            ev["attendees"] = sorted({a.lower() for a in attendees})
            self._save(d)
            return self._to_summary(ev)

    def cancel_event(self, event_id):
        self._guard("cancel_event")
        with self._lock:
            d = self._load()
            if event_id in d["events"]:
                d["events"][event_id]["status"] = "cancelled"
                self._save(d)

    # test helpers: external manual changes
    def external_delete(self, event_id: str) -> None:
        with self._lock:
            d = self._load()
            d["events"][event_id]["status"] = "cancelled"
            self._save(d)

    def external_add_attendee(self, event_id: str, email: str) -> None:
        with self._lock:
            d = self._load()
            d["events"][event_id]["attendees"] = sorted(set(d["events"][event_id]["attendees"]) | {email.lower()})
            self._save(d)


def build_calendar(settings: Settings) -> CalendarProvider:
    if settings.calendar_backend == "simulation":
        return SimCalendarProvider(settings.sim_calendar_file)
    return GoogleCalendarProvider(settings)
