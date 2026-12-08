"""Deterministic date/time/timezone handling for scheduling (DST-safe, no guessing).

All persisted datetimes are naive UTC. Local times are converted with zoneinfo; non-existent
(DST gap) and ambiguous (DST overlap) local times are rejected instead of silently shifted.
"""
from __future__ import annotations

import re
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

TZ_ALIASES = {
    "IST": "Asia/Kolkata", "UTC": "UTC", "GMT": "UTC", "Z": "UTC", "BST": "Europe/London",
    "CET": "Europe/Paris", "CEST": "Europe/Paris", "EET": "Europe/Athens", "EEST": "Europe/Athens",
    "EST": "America/New_York", "EDT": "America/New_York", "ET": "America/New_York",
    "CST": "America/Chicago", "CDT": "America/Chicago", "CT": "America/Chicago",
    "MST": "America/Denver", "MDT": "America/Denver", "MT": "America/Denver",
    "PST": "America/Los_Angeles", "PDT": "America/Los_Angeles", "PT": "America/Los_Angeles",
    "SGT": "Asia/Singapore", "GST": "Asia/Dubai", "JST": "Asia/Tokyo", "AEST": "Australia/Sydney",
    "AEDT": "Australia/Sydney", "NZST": "Pacific/Auckland", "PKT": "Asia/Karachi", "WIB": "Asia/Jakarta",
}
WEEKDAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], start=1)}


class TimeParseError(ValueError):
    pass


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def resolve_tz(token: str | None) -> ZoneInfo | None:
    if not token:
        return None
    t = token.strip().strip("()").strip()
    if not t:
        return None
    alias = TZ_ALIASES.get(t.upper())
    if alias:
        return ZoneInfo(alias)
    if "/" in t or t.upper() == "UTC":
        try:
            return ZoneInfo(t)
        except (ZoneInfoNotFoundError, ValueError):
            return None
    return None


def tz_name(tz: ZoneInfo) -> str:
    return getattr(tz, "key", str(tz))


def local_to_utc(local: datetime, tz: ZoneInfo) -> datetime:
    """Convert a naive local wall time to naive UTC. Rejects DST gaps and overlaps."""
    a = local.replace(tzinfo=tz, fold=0)
    b = local.replace(tzinfo=tz, fold=1)
    utc = a.astimezone(timezone.utc)
    if utc.astimezone(tz).replace(tzinfo=None) != local:
        raise TimeParseError(f"{local:%Y-%m-%d %H:%M} does not exist in {tz_name(tz)} (clocks move forward "
                             "for daylight saving)")
    if a.utcoffset() != b.utcoffset():
        raise TimeParseError(f"{local:%Y-%m-%d %H:%M} is ambiguous in {tz_name(tz)} (clocks move back for "
                             "daylight saving)")
    return utc.replace(tzinfo=None)


def utc_to_local(utc_naive: datetime, tz: ZoneInfo) -> datetime:
    return utc_naive.replace(tzinfo=timezone.utc).astimezone(tz)


def fmt_range(start_utc: datetime, end_utc: datetime, tz: ZoneInfo) -> str:
    s, e = utc_to_local(start_utc, tz), utc_to_local(end_utc, tz)
    abbr = s.tzname() or tz_name(tz)
    day = f"{s:%a}, {s.day} {s:%b %Y}"
    return f"{day}, {s:%H:%M}-{e:%H:%M} {abbr} ({tz_name(tz)})"


def parse_clock(token: str) -> time:
    t = token.strip().lower().replace(".", "")
    m = re.fullmatch(r"(\d{1,2})(?::(\d{2}))?\s*(am|pm)?", t)
    if not m:
        raise TimeParseError(f"cannot read time '{token}'")
    h, mi, ap = int(m.group(1)), int(m.group(2) or 0), m.group(3)
    if ap:
        if not 1 <= h <= 12:
            raise TimeParseError(f"invalid 12-hour time '{token}'")
        h = (h % 12) + (12 if ap == "pm" else 0)
    elif m.group(2) is None:
        raise TimeParseError(f"time '{token}' needs minutes or am/pm (e.g. 11:00 or 11am)")
    if not (0 <= h <= 23 and 0 <= mi <= 59):
        raise TimeParseError(f"invalid time '{token}'")
    return time(h, mi)


_DATE_PATTERNS = [
    (re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b"), "ymd"),
    (re.compile(r"\b(\d{1,2})(?:st|nd|rd|th)?\s+([a-z]{3,9})\.?,?\s+(\d{4})\b", re.I), "dmy"),
    (re.compile(r"\b([a-z]{3,9})\.?\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(\d{4})\b", re.I), "mdy"),
]


def find_full_date(text: str) -> tuple[date, tuple[int, int]] | None:
    """Find an explicit calendar date that includes the year. Returns (date, span)."""
    for pat, kind in _DATE_PATTERNS:
        m = pat.search(text)
        if not m:
            continue
        try:
            if kind == "ymd":
                d = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
            elif kind == "dmy":
                mon = MONTHS.get(m.group(2)[:3].lower())
                if not mon:
                    continue
                d = date(int(m.group(3)), mon, int(m.group(1)))
            else:
                mon = MONTHS.get(m.group(1)[:3].lower())
                if not mon:
                    continue
                d = date(int(m.group(3)), mon, int(m.group(2)))
        except ValueError as e:
            raise TimeParseError(f"invalid date '{m.group(0)}': {e}") from e
        return d, m.span()
    return None


def parse_working_hours(spec: str) -> tuple[time, time]:
    a, _, b = spec.partition("-")
    return parse_clock(a), parse_clock(b)


def weekday_key(d: date) -> str:
    return WEEKDAYS[d.weekday()]


def add_hours(dt: datetime, hours: float) -> datetime:
    return dt + timedelta(hours=hours)
