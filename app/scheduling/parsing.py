"""Strict parsing of admin availability replies and candidate scheduling replies.

Deterministic rules decide; Gemini (optional) is only consulted for ambiguous candidate replies and
its answer is validated against the current offer. Quoted text of replies is never interpreted.
"""
from __future__ import annotations

import hashlib
import hmac
import re
import secrets
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from enum import Enum

from pydantic import BaseModel, Field

from app.scheduling.timeutil import (
    TZ_ALIASES, WEEKDAYS, TimeParseError, find_full_date, local_to_utc, parse_clock, resolve_tz,
)
from app.services.approvals import split_reply

# ---------------------------------------------------------------------------------------- tokens
SCHED_TOKEN_RE = re.compile(r"SCHED-TOKEN:\s*(AAR-[A-Za-z0-9\-]+\.\d+\.[a-f0-9]{16}\.[a-f0-9]{32})")
OFFER_REF_RE = re.compile(r"\b(OFR-\d{8}-[A-F0-9]{8})\b")


def extract_sched_tokens(body: str) -> list[str]:
    """Extract unique SCHED-TOKENs even when email clients wrap quoted lines with `> `."""
    unquoted = re.sub(r"(?m)^(?:\s*>+\s*)+", "", body or "")
    normalized = re.sub(r"SCHED-TOKEN:\s*\r?\n\s*", "SCHED-TOKEN: ", unquoted)
    return list(dict.fromkeys(SCHED_TOKEN_RE.findall(normalized)))


def sign_sched_token(secret: str, aar_id: str, expires_at: datetime) -> str:
    payload = f"{aar_id}.{int(expires_at.timestamp())}.{secrets.token_hex(8)}"
    sig = hmac.new(secret.encode(), ("sched:" + payload).encode(), hashlib.sha256).hexdigest()[:32]
    return f"{payload}.{sig}"


def verify_sched_token(secret: str, token: str) -> str | None:
    """Return the admin-availability-request id if the signature is valid (expiry checked by caller)."""
    parts = token.split(".")
    if len(parts) != 4:
        return None
    payload, sig = ".".join(parts[:3]), parts[3]
    expected = hmac.new(secret.encode(), ("sched:" + payload).encode(), hashlib.sha256).hexdigest()[:32]
    return parts[0] if hmac.compare_digest(expected, sig) else None


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def sign_offer_token(secret: str, offer_id: str, expires_at: datetime) -> str:
    payload = f"{offer_id}.{int(expires_at.timestamp())}.{secrets.token_hex(8)}"
    sig = hmac.new(secret.encode(), ("offer:" + payload).encode(), hashlib.sha256).hexdigest()[:32]
    return f"{payload}.{sig}"


def verify_offer_token(secret: str, token: str) -> str | None:
    """Return offer_id if the signature is valid (expiry checked by caller)."""
    parts = (token or "").strip().split(".")
    if len(parts) != 4:
        return None
    payload, sig = ".".join(parts[:3]), parts[3]
    expected = hmac.new(secret.encode(), ("offer:" + payload).encode(), hashlib.sha256).hexdigest()[:32]
    return parts[0] if hmac.compare_digest(expected, sig) else None


# ---------------------------------------------------------------------------------------- admin
@dataclass
class ParsedSlot:
    source: str
    start_utc: datetime | None = None
    end_utc: datetime | None = None
    tz: str | None = None
    error: str | None = None


@dataclass
class AdminReply:
    slots: list[ParsedSlot] = field(default_factory=list)
    decline: str | None = None
    unavailable: str | None = None
    withdraw: list[str] = field(default_factory=list)  # slot ids or ["ALL"]
    reassign: str | None = None
    duration: int | None = None
    confirm: bool = False
    free_text: str = ""
    errors: list[str] = field(default_factory=list)

    @property
    def has_instruction(self) -> bool:
        return bool(self.slots or self.decline is not None or self.unavailable is not None or self.withdraw
                    or self.reassign or self.duration or self.confirm)


_SLOT_LINE = re.compile(r"^\s*SLOT\s*\d*\s*[:\-]\s*(.+?)\s*$", re.I)
_TIME_RANGE = re.compile(
    r"(\d{1,2}(?::\d{2})?\s*(?:am|pm)?)\s*(?:-|–|—|to|until)\s*(\d{1,2}(?::\d{2})?\s*(?:am|pm)?)", re.I)
_TIME_SINGLE = re.compile(r"\b(\d{1,2}:\d{2}\s*(?:am|pm)?|\d{1,2}\s*(?:am|pm))\b", re.I)


def parse_slot_text(text: str, duration_min: int) -> ParsedSlot:
    out = ParsedSlot(source=text.strip()[:200])
    try:
        found = find_full_date(text)
        if not found:
            out.error = "date missing (use YYYY-MM-DD, e.g. 2026-12-10)"
            return out
        d, (a, b) = found
        rest = text[:a] + " " + text[b:]
        tz_tok = None
        for tok in re.findall(r"[A-Za-z]+/[A-Za-z_]+(?:/[A-Za-z_]+)?|\b[A-Z]{1,5}\b", rest):
            if resolve_tz(tok):
                tz_tok = tok
        if tz_tok is None:
            out.error = "timezone missing (e.g. IST or Asia/Kolkata)"
            return out
        tz = resolve_tz(tz_tok)
        rest = rest.replace(tz_tok, " ")
        m = _TIME_RANGE.search(rest)
        if m:
            start_t, end_t = parse_clock(m.group(1)), parse_clock(m.group(2))
            # "2-3pm": inherit meridiem from the end time
            if re.fullmatch(r"\d{1,2}", m.group(1).strip()) and re.search(r"pm", m.group(2), re.I) and start_t.hour < 12:
                start_t = start_t.replace(hour=start_t.hour + 12)
        else:
            m1 = _TIME_SINGLE.search(rest)
            if not m1:
                out.error = "start time missing (e.g. 11:00-11:45)"
                return out
            start_t, end_t = parse_clock(m1.group(1)), None
        start_local = datetime.combine(d, start_t)
        end_local = datetime.combine(d, end_t) if end_t else start_local + timedelta(minutes=duration_min)
        if end_local <= start_local:
            out.error = "end time must be after start time"
            return out
        out.start_utc = local_to_utc(start_local, tz)
        out.end_utc = local_to_utc(end_local, tz)
        out.tz = getattr(tz, "key", str(tz))
    except TimeParseError as e:
        out.error = str(e)
    return out


def parse_admin_reply(body: str, duration_min: int) -> AdminReply:
    new_text, _quoted = split_reply(body or "")
    r = AdminReply(free_text=new_text.strip()[:4000])
    lines = new_text.splitlines()
    for line in lines:
        s = line.strip()
        if not s:
            continue
        if m := re.match(r"^DURATION\s*[:\-]\s*(\d{2,3})\s*(?:min(?:ute)?s?)?\s*$", s, re.I):
            r.duration = int(m.group(1))
    dur = r.duration or duration_min
    for line in lines:
        s = line.strip()
        if not s:
            continue
        if m := _SLOT_LINE.match(s):
            r.slots.append(parse_slot_text(m.group(1), dur))
        elif m := re.match(r"^DECLINE\b\s*[:\-]?\s*(.*)$", s, re.I):
            r.decline = m.group(1).strip()
        elif m := re.match(r"^UNAVAILABLE\b\s*[:\-]?\s*(.*)$", s, re.I):
            r.unavailable = m.group(1).strip()
        elif m := re.match(r"^WITHDRAW\s*[:\-]\s*(.+)$", s, re.I):
            val = m.group(1).strip()
            r.withdraw = ["ALL"] if val.upper().startswith("ALL") else re.findall(r"SLT-\d{8}-[A-F0-9]{8}", val)
            if not r.withdraw:
                r.errors.append("WITHDRAW needs ALL or slot ids (SLT-...)")
        elif m := re.match(r"^REASSIGN\s*[:\-]\s*(\S+@\S+)\s*$", s, re.I):
            r.reassign = m.group(1).strip().lower().strip("<>")
        elif re.match(r"^CONFIRM\s*\.?$", s, re.I):
            r.confirm = True
    if r.duration is not None and not (15 <= r.duration <= 240):
        r.errors.append("DURATION must be between 15 and 240 minutes")
    exclusive = sum(bool(x) for x in (r.slots, r.decline is not None, r.unavailable is not None, r.reassign))
    if exclusive > 1:
        r.errors.append("Send only one of SLOT lines, DECLINE, UNAVAILABLE or REASSIGN in a reply")
    return r


# ---------------------------------------------------------------------------------------- candidate
class CandidateKind(str, Enum):
    ACCEPT_SLOT = "ACCEPT_SLOT"
    RESCHEDULE_REQUEST = "RESCHEDULE_REQUEST"
    REJECT_ALL_SLOTS = "REJECT_ALL_SLOTS"
    WITHDRAW_APPLICATION = "WITHDRAW_APPLICATION"
    ASK_QUESTION = "ASK_QUESTION"
    REQUEST_CLARIFICATION = "REQUEST_CLARIFICATION"
    NO_RESPONSE = "NO_RESPONSE"
    AMBIGUOUS_RESPONSE = "AMBIGUOUS_RESPONSE"
    UNRELATED_MESSAGE = "UNRELATED_MESSAGE"


class LLMSchedulingReply(BaseModel):
    kind: CandidateKind
    option_number: int | None = None
    preferred_times_text: str | None = None
    confidence: float = Field(ge=0.0, le=1.0)


@dataclass
class Preference:
    raw: str = ""
    weekdays: list[str] = field(default_factory=list)
    negative_weekdays: list[str] = field(default_factory=list)
    dates: list[str] = field(default_factory=list)
    times: list[str] = field(default_factory=list)
    parts_of_day: list[str] = field(default_factory=list)
    timezone: str | None = None

    @property
    def vague(self) -> bool:
        return not (self.weekdays or self.dates)

    def summary(self) -> str:
        bits = []
        if self.dates:
            bits.append("dates: " + ", ".join(self.dates))
        if self.weekdays:
            bits.append("days: " + ", ".join(d.capitalize() for d in self.weekdays))
        if self.times:
            bits.append("times: " + ", ".join(self.times))
        if self.parts_of_day:
            bits.append("time of day: " + ", ".join(self.parts_of_day))
        if self.negative_weekdays:
            bits.append("NOT on: " + ", ".join(d.capitalize() for d in self.negative_weekdays))
        if self.timezone:
            bits.append("timezone: " + self.timezone)
        return "; ".join(bits) or "no specific date/time given"

    def to_dict(self) -> dict:
        return {"raw": self.raw[:1000], "weekdays": self.weekdays, "negative_weekdays": self.negative_weekdays,
                "dates": self.dates, "times": self.times, "parts_of_day": self.parts_of_day,
                "timezone": self.timezone, "vague": self.vague, "summary": self.summary()}


@dataclass
class CandidateDecision:
    kind: CandidateKind
    option: int | None = None
    preference: Preference | None = None
    subtype: str | None = None  # TIMEZONE | ACCOMMODATION | INTERVIEWER_CHANGE | INVALID_OPTION | VAGUE
    reason: str = ""
    offer_ref: str | None = None


_NEG = re.compile(r"(\bnot\b|n'?t\b|\bcannot\b|\bunable\b|\bunavailable\b|\bbusy\b|\bno\b|\bimpossible\b)", re.I)
_WITHDRAW = re.compile(r"\b(withdraw|withdrawing|no longer interested in (?:the|this) (?:role|position|job)|"
                       r"accepted another (?:offer|job)|cancel my application)\b", re.I)
_DECLINE = re.compile(r"^\s*decline\b|\b(not interested in (?:the )?interview|decline (?:the|this) interview|"
                      r"don'?t want to (?:attend|interview)|will not attend)\b", re.I)
_RESCHED = re.compile(r"\b(reschedul\w*|another (?:time|date|day|slot)|different (?:time|date|day|slot)|"
                      r"other (?:times|dates|slots)|none of (?:these|the|them)|doesn'?t work|don'?t work|"
                      r"does not work|do not work|not available|unavailable|(?:can|could) we (?:do|move|make|have|"
                      r"shift|change)|how about|what about|is it possible to|would it be possible|"
                      r"move (?:it|the interview)|postpone|prefer|instead|change (?:the )?(?:time|date|slot))\b", re.I)
_POSITIVE = re.compile(r"\b(works?|fine|good|great|perfect|ok(?:ay)?|yes|confirm\w*|accept\w*|book|suits?|"
                       r"available|i'?ll take|sounds good)\b", re.I)
_ACCOMMODATION = re.compile(r"\b(accommodation|accessib\w*|disabilit\w*|wheelchair|interpreter|sign language|"
                            r"special arrangement|alternative arrangement|in[- ]person instead|phone instead|"
                            r"medical)\b", re.I)
_INTERVIEWER = re.compile(r"\b(different|another|change (?:the|my)?) interviewer\b", re.I)
_TZ_REQ = re.compile(r"\b(time ?zone|my local time|convert(?:ed)? to|in my time)\b", re.I)
_EXPLICIT_OPTION = re.compile(
    r"^\s*(?:accept|confirm|book|option|slot|choose|select)?\s*(?:option|slot|#)?\s*#?\s*([1-9])\s*[.!)]?\s*$", re.I)
_OPTION_ANY = re.compile(r"\b(?:option|slot|choice)\s*#?\s*([1-9])\b", re.I)
_PARTS = {"morning": ("09:00", "12:00"), "afternoon": ("12:00", "17:00"), "evening": ("17:00", "20:00")}


def _clauses(text: str) -> list[str]:
    # Negation applies only within its own clause: "Monday doesn't work, could we do Tuesday" -> Tuesday positive.
    return [c for c in re.split(r"[.;\n!?,]|\b(?:but|however|while|how about|what about|could we|can we|"
                                r"would|instead|rather|or maybe)\b", text, flags=re.I) if c and c.strip()]


def extract_preference(text: str) -> Preference:
    p = Preference(raw=text.strip())
    for clause in _clauses(text):
        neg = bool(_NEG.search(clause))
        for m in re.finditer(r"\b(mon|tue|wed|thu|fri|sat|sun)[a-z]*\b", clause, re.I):
            day = m.group(1).lower()
            (p.negative_weekdays if neg else p.weekdays).append(day)
    p.weekdays = [d for d in dict.fromkeys(p.weekdays) if d not in p.negative_weekdays]
    p.negative_weekdays = list(dict.fromkeys(p.negative_weekdays))
    for m in re.finditer(r"\b\d{4}-\d{2}-\d{2}\b|\b\d{1,2}(?:st|nd|rd|th)?\s+(?:jan|feb|mar|apr|may|jun|jul|aug|sep|"
                         r"oct|nov|dec)[a-z]*\b|\b(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\s+\d{1,2}"
                         r"(?:st|nd|rd|th)?\b", text, re.I):
        p.dates.append(m.group(0))
    for m in re.finditer(r"\b\d{1,2}(?::\d{2})?\s*(?:am|pm)\b|\b\d{1,2}:\d{2}\b", text, re.I):
        p.times.append(m.group(0).strip())
    for part in _PARTS:
        if re.search(rf"\b{part}s?\b", text, re.I):
            p.parts_of_day.append(part)
    for tok in re.findall(r"[A-Za-z]+/[A-Za-z_]+|\b[A-Z]{2,5}\b", text):
        if tok.upper() in TZ_ALIASES or "/" in tok:
            if resolve_tz(tok):
                p.timezone = getattr(resolve_tz(tok), "key", tok)
    return p


@dataclass
class OfferOption:
    n: int
    slot_id: str
    local_date: date
    weekday: str
    local_start: str  # HH:MM


def _option_matches(opt: OfferOption, pref: Preference) -> bool:
    if pref.dates:
        ok = False
        for d in pref.dates:
            dm = re.search(r"(\d{4})-(\d{2})-(\d{2})", d)
            if dm and date(int(dm.group(1)), int(dm.group(2)), int(dm.group(3))) == opt.local_date:
                ok = True
            elif str(opt.local_date.day) in re.findall(r"\d{1,2}", d) and opt.local_date.strftime("%b").lower() in d.lower():
                ok = True
        if not ok:
            return False
    if pref.weekdays and opt.weekday not in pref.weekdays:
        return False
    if pref.times:
        try:
            wanted = {parse_clock(t).strftime("%H:%M") for t in pref.times}
        except TimeParseError:
            wanted = set()
        if wanted and opt.local_start not in wanted:
            return False
    return True


def classify_candidate_reply(body: str, options: list[OfferOption]) -> CandidateDecision:
    new_text, quoted = split_reply(body or "")
    text = new_text.strip()
    ref = OFFER_REF_RE.search(body or "")
    d = CandidateDecision(kind=CandidateKind.AMBIGUOUS_RESPONSE, offer_ref=ref.group(1) if ref else None)
    if not text:
        d.reason = "empty reply"
        return d
    valid_n = {o.n for o in options}
    if _WITHDRAW.search(text):
        d.kind, d.reason = CandidateKind.WITHDRAW_APPLICATION, "withdrawal wording"
        return d
    m = _EXPLICIT_OPTION.match(text.splitlines()[0]) if text.splitlines() else None
    if m:
        n = int(m.group(1))
        d.kind, d.option, d.reason = CandidateKind.ACCEPT_SLOT, n, "explicit option number"
        if n not in valid_n:
            d.kind, d.subtype, d.reason = CandidateKind.REQUEST_CLARIFICATION, "INVALID_OPTION", f"option {n} not offered"
        return d
    if _DECLINE.search(text):
        d.kind, d.reason = CandidateKind.REJECT_ALL_SLOTS, "declines the interview slots"
        return d
    if _ACCOMMODATION.search(text):
        d.kind, d.subtype, d.reason = CandidateKind.ASK_QUESTION, "ACCOMMODATION", "accommodation request"
        return d
    if _INTERVIEWER.search(text):
        d.kind, d.subtype, d.reason = CandidateKind.ASK_QUESTION, "INTERVIEWER_CHANGE", "asks for another interviewer"
        return d
    pref = extract_preference(text)
    d.preference = pref
    resched = bool(_RESCHED.search(text))
    positive = bool(_POSITIVE.search(text))
    m = _OPTION_ANY.search(text)
    if m and not resched:
        n = int(m.group(1))
        if n in valid_n:
            d.kind, d.option, d.reason = CandidateKind.ACCEPT_SLOT, n, "option referenced in natural language"
        else:
            d.kind, d.subtype, d.reason = CandidateKind.REQUEST_CLARIFICATION, "INVALID_OPTION", f"option {n} not offered"
        return d
    if _TZ_REQ.search(text) and pref.timezone and not resched and not (pref.weekdays or pref.dates):
        d.kind, d.subtype, d.reason = CandidateKind.REQUEST_CLARIFICATION, "TIMEZONE", f"wants times in {pref.timezone}"
        return d
    matches = [o for o in options if _option_matches(o, pref)] if (pref.weekdays or pref.dates or pref.times) else []
    if positive and not resched and len(matches) == 1 and not pref.negative_weekdays:
        d.kind, d.option, d.reason = CandidateKind.ACCEPT_SLOT, matches[0].n, "natural-language acceptance of one option"
        return d
    offered_days = {o.weekday for o in options}
    wants_other = bool(pref.weekdays and not set(pref.weekdays) & offered_days) or bool(pref.dates and not matches) \
        or bool((pref.weekdays or pref.dates) and pref.times and not matches)  # offered day, but another time
    rejects_offered = bool(set(pref.negative_weekdays) & offered_days)
    if resched or wants_other or rejects_offered:
        d.kind = CandidateKind.RESCHEDULE_REQUEST
        d.subtype = "VAGUE" if pref.vague else None
        d.reason = "reschedule request" + (" (vague preference)" if pref.vague else "")
        return d
    if positive and len(matches) > 1:
        d.kind, d.subtype, d.reason = CandidateKind.REQUEST_CLARIFICATION, "MULTIPLE_MATCH", "matches several options"
        return d
    if "?" in text:
        d.kind, d.reason = CandidateKind.ASK_QUESTION, "question"
        return d
    d.reason = "no clear choice"
    return d
