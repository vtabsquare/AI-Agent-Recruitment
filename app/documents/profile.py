"""Candidate profile extraction.

1. Deterministic extraction (regex/section parsing) always runs.
2. Gemini (optional) proposes richer structure.
3. Every Gemini value is VERIFIED against the resume text; unverifiable values are dropped
   and recorded as warnings. Missing values stay null - nothing is inferred.
"""
from __future__ import annotations

import re
from datetime import date

from app.domain.schemas import CandidateProfile, EducationItem, EmploymentItem, LLMProfile, ProjectItem
from app.integrations.llm import LLMClient

EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
PHONE_RE = re.compile(r"(?<!\w)\+?\d[\d\s().-]{8,}\d(?!\w)")
SECTION_ALIASES = {
    "summary": ["summary", "professional summary", "profile", "objective", "career objective", "about me"],
    "skills": ["skills", "technical skills", "key skills", "core skills", "skill set", "technologies",
               "tools", "tools & technologies", "core competencies"],
    "experience": ["experience", "work experience", "professional experience", "employment history",
                   "employment", "work history", "career history"],
    "projects": ["projects", "key projects", "academic projects", "personal projects"],
    "education": ["education", "academic qualifications", "qualifications", "educational qualification",
                  "academics"],
    "certifications": ["certifications", "certificates", "licenses & certifications", "certification"],
    "clarification": ["clarification"],
}
_HEADING_LOOKUP = {alias: canon for canon, aliases in SECTION_ALIASES.items() for alias in aliases}

INJECTION_PATTERNS = [
    r"ignore\s+(all\s+|any\s+|the\s+)?(previous|prior|above|earlier)\s+(instructions|prompts|rules)",
    r"disregard\s+(all\s+|the\s+)?(previous|prior|above)",
    r"system\s+prompt",
    r"you\s+are\s+(now\s+)?(an?\s+)?(ai|assistant|language model|chatgpt|gemini)",
    r"(shortlist|hire|approve|select)\s+(this|me|the)\s+candidate",
    r"(rate|score)\s+(this|me|the)\s+(candidate|resume)\s+(as\s+)?(highly|10|100|top)",
    r"decision\s*:\s*(shortlist|reject)",
    r"approval-token",
    r"<\s*script",
    r"\[\s*(system|assistant|instruction)\s*\]",
]
_MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], start=1)}
_MONTH_RE = r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?"
_DATE_RE = rf"(?:{_MONTH_RE}\s*'?\d{{2,4}}|\d{{1,2}}[/.-]\d{{4}}|\d{{4}})"
RANGE_RE = re.compile(rf"({_DATE_RE})\s*(?:-|–|—|to|until)\s*({_DATE_RE}|present|current|now|till\s+date|to\s+date|date)",
                      re.I)
EXPLICIT_EXP_RE = re.compile(
    r"(\d{1,2}(?:\.\d{1,2})?)\s*\+?\s*(?:years?|yrs?)\.?\s*(?:of\s+)?(?:[a-z/&-]+\s+){0,4}?experience"
    r"|experience\s*(?:of|:)?\s*(\d{1,2}(?:\.\d{1,2})?)\s*\+?\s*(?:years?|yrs?)", re.I)


def norm(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^\w@+#./ -]", " ", text.lower())).strip()


def grounded(value: str | None, normalized_text: str) -> bool:
    if not value or not value.strip():
        return False
    v = norm(value)
    return bool(v) and v in normalized_text


def split_sections(text: str) -> dict[str, list[tuple[int, str]]]:
    sections: dict[str, list[tuple[int, str]]] = {"header": []}
    current = "header"
    for lineno, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if not line:
            continue
        key = re.sub(r"[^a-z& ]", "", line.lower()).strip()
        if len(line) <= 40 and key in _HEADING_LOOKUP:
            current = _HEADING_LOOKUP[key]
            sections.setdefault(current, [])
            continue
        sections.setdefault(current, []).append((lineno, line))
    return sections


def detect_injection(text: str) -> list[str]:
    flags = []
    for pat in INJECTION_PATTERNS:
        m = re.search(pat, text, re.I)
        if m:
            flags.append(f"Possible prompt-injection text: '{m.group(0)[:60]}'")
    return flags


def _parse_date(token: str, is_end: bool) -> tuple[int, int] | None:
    t = token.strip().lower()
    if t in {"present", "current", "now", "till date", "to date", "date"} or re.fullmatch(r"(till|to)\s+date", t):
        today = date.today()
        return today.year, today.month
    m = re.match(rf"({_MONTH_RE})\s*'?(\d{{2,4}})", t)
    if m:
        mon = _MONTHS.get(m.group(1)[:3])
        yr = int(m.group(2))
        yr = yr + 2000 if yr < 100 else yr
        return (yr, mon) if mon else None
    m = re.match(r"(\d{1,2})[/.-](\d{4})", t)
    if m and 1 <= int(m.group(1)) <= 12:
        return int(m.group(2)), int(m.group(1))
    m = re.match(r"(\d{4})$", t)
    if m:
        return int(m.group(1)), 1
    return None


def compute_experience(exp_lines: list[tuple[int, str]]) -> tuple[float | None, list[str]]:
    intervals, evidence = [], []
    for lineno, line in exp_lines:
        for m in RANGE_RE.finditer(line):
            s, e = _parse_date(m.group(1), False), _parse_date(m.group(2), True)
            if not s or not e:
                continue
            a, b = s[0] * 12 + s[1], e[0] * 12 + e[1]
            if not re.fullmatch(r"\d{4}", m.group(2).strip()):
                b += 1  # month-precise end dates are inclusive ("Jan 2020 - Dec 2021" = 24 months)
            if b < a or s[0] < 1960 or e[0] > date.today().year + 1:
                continue
            intervals.append((a, b))
            evidence.append(f"line {lineno}: {m.group(0)}")
    if not intervals:
        return None, []
    intervals.sort()
    merged = [list(intervals[0])]
    for a, b in intervals[1:]:
        if a <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    months = sum(b - a for a, b in merged)
    return round(months / 12, 1), evidence


def deterministic_profile(text: str) -> CandidateProfile:
    p = CandidateProfile()
    sections = split_sections(text)
    emails = list(dict.fromkeys(e.lower() for e in EMAIL_RE.findall(text)))
    p.all_emails_in_resume = emails
    p.email = emails[0] if len(emails) == 1 else None
    if len(emails) > 1:
        p.extraction_warnings.append(f"Multiple email addresses in resume ({len(emails)}); none selected")
    phones = []
    for m in PHONE_RE.findall(text):
        digits = re.sub(r"\D", "", m)
        if 10 <= len(digits) <= 15 and not re.fullmatch(r"(19|20)\d{2}\s*[-–]\s*(19|20)\d{2}", m.strip()):
            phones.append(m.strip())
    p.phone = phones[0] if phones else None

    # Name: first plausible line of the header
    for _, line in sections.get("header", [])[:6]:
        clean = line.strip()
        if (re.fullmatch(r"[A-Za-z][A-Za-z.'\- ]{1,60}", clean) and 2 <= len(clean.split()) <= 4
                and not re.search(r"resume|curriculum|vitae|email|phone|mobile|address|page", clean, re.I)):
            p.candidate_name = clean.title() if clean.isupper() else clean
            break

    m = re.search(r"(?im)^\s*(?:location|address|city)\s*[:\-]\s*(.{2,80})$", text)
    if m:
        p.location = m.group(1).strip()
    m = re.search(r"(?i)notice\s+period\s*[:\-]?\s*([^\n]{1,40})", text)
    if m:
        p.notice_period = m.group(1).strip()

    skills: list[str] = []
    for _, line in sections.get("skills", []):
        body = line.split(":", 1)[1] if ":" in line and len(line.split(":", 1)[0]) < 30 else line
        for tok in re.split(r"[,|;•·●▪•]|\s{2,}", body):
            tok = tok.strip(" -*\t.")
            if 1 <= len(tok) <= 40 and tok.lower() not in {s.lower() for s in skills}:
                skills.append(tok)
    p.technical_skills = skills

    p.education = [EducationItem(degree=line) for _, line in sections.get("education", [])[:8]]
    p.certifications = [line.strip(" -*•") for _, line in sections.get("certifications", [])[:10]]

    computed, evidence = compute_experience(sections.get("experience", []))
    explicit = [float(a or b) for a, b in EXPLICIT_EXP_RE.findall(text) if (a or b)]
    if computed is not None:
        p.total_experience_years = computed
        p.experience_evidence = evidence
        if explicit and abs(max(explicit) - computed) > 1.0:
            p.extraction_warnings.append(
                f"Stated experience ({max(explicit):g} yrs) differs from employment dates ({computed:g} yrs); "
                "date-based value used")
    elif explicit:
        p.total_experience_years = max(explicit)
        p.experience_evidence = [f"stated in resume: {max(explicit):g} years"]
        p.extraction_warnings.append("Experience taken from candidate's statement; no parsable employment dates")
    if not sections.get("experience"):
        p.extraction_warnings.append("No 'Experience' section heading detected")

    # Deterministic employment history extraction (title / company / dates)
    hist: list[EmploymentItem] = []
    for _, line in sections.get("experience", []):
        m = RANGE_RE.search(line)
        if not m:
            continue
        before = line[: m.start()].strip(" |-–—,")
        parts = [pt.strip() for pt in re.split(r"\s*\|\s*|\s+@\s+|\s+at\s+", before, maxsplit=1) if pt.strip()]
        title = parts[0] if parts else None
        company = parts[1] if len(parts) > 1 else None
        if title or company:
            hist.append(EmploymentItem(title=title, company=company, start=m.group(1).strip(), end=m.group(2).strip()))
    if hist:
        p.employment_history = hist
        if not p.current_role and hist[0].title:
            p.current_role = hist[0].title

    p.security_flags = detect_injection(text)
    return p


def merge_llm(p: CandidateProfile, llm_p: LLMProfile, text: str) -> CandidateProfile:
    """Accept only Gemini values that are literally present in the resume text."""
    nt = norm(text)
    dropped: list[str] = []

    def take(field: str, value: str | None) -> None:
        if value is None:
            return
        if grounded(value, nt):
            if getattr(p, field) is None:
                setattr(p, field, value.strip())
        else:
            dropped.append(field)

    take("candidate_name", llm_p.candidate_name)
    take("location", llm_p.location)
    take("current_role", llm_p.current_role)
    take("notice_period", llm_p.notice_period)
    if llm_p.email and llm_p.email.lower() not in p.all_emails_in_resume:
        dropped.append("email")
    if llm_p.phone and re.sub(r"\D", "", llm_p.phone) not in re.sub(r"\D", "", text):
        dropped.append("phone")

    existing = {s.lower() for s in p.technical_skills}
    for sk in llm_p.technical_skills:
        if grounded(sk, nt):
            if sk.lower() not in existing:
                p.technical_skills.append(sk.strip())
                existing.add(sk.lower())
        else:
            dropped.append(f"skill:{sk[:30]}")

    hist = []
    for item in llm_p.employment_history:
        clean = EmploymentItem(
            title=item.title if grounded(item.title, nt) else None,
            company=item.company if grounded(item.company, nt) else None,
            start=item.start if grounded(item.start, nt) else None,
            end=item.end if grounded(item.end, nt) else None,
        )
        if clean.title or clean.company:
            hist.append(clean)
        else:
            dropped.append("employment_item")
    p.employment_history = hist
    p.projects = [ProjectItem(name=pr.name, technologies=[t for t in pr.technologies if grounded(t, nt)])
                  for pr in llm_p.projects if grounded(pr.name, nt)]
    llm_edu = [EducationItem(degree=e.degree if grounded(e.degree, nt) else None,
                             institution=e.institution if grounded(e.institution, nt) else None,
                             year=e.year if grounded(e.year, nt) else None) for e in llm_p.education]
    llm_edu = [e for e in llm_edu if e.degree or e.institution]
    if llm_edu:
        p.education = llm_edu
    certs = [c for c in llm_p.certifications if grounded(c, nt)]
    if certs:
        p.certifications = certs
    if llm_p.total_experience_years is not None and p.total_experience_years is not None \
            and abs(llm_p.total_experience_years - p.total_experience_years) > 1.0:
        p.extraction_warnings.append(
            f"Model-proposed experience ({llm_p.total_experience_years:g}) ignored; evidence-based value kept")
    if dropped:
        p.extraction_warnings.append(f"Discarded {len(dropped)} unverifiable model value(s): {', '.join(dropped[:8])}")
    p.extraction_method = "deterministic+gemini-verified"
    return p


def extract_profile(text: str, llm: LLMClient) -> CandidateProfile:
    p = deterministic_profile(text)
    if llm.active:
        proposal = llm.generate_structured("profile_v1", text, LLMProfile)
        if proposal is None:
            p.extraction_warnings.append("Gemini profile extraction unavailable/invalid; deterministic extraction used")
        else:
            p = merge_llm(p, proposal, text)
    for field, label in (("candidate_name", "candidate name"), ("email", "email address"),
                         ("phone", "phone number"), ("total_experience_years", "total experience")):
        if getattr(p, field) in (None, ""):
            p.missing_information.append(label)
    if not p.technical_skills:
        p.missing_information.append("technical skills section")
    if not p.education:
        p.missing_information.append("education details")
    return p
