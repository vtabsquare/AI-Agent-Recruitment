"""Plain-text email helpers.

Every email the system sends is written as plain text (greeting, short paragraphs, sign-off). The HTML
alternative is generated from that text: no cards, boxes, banners, colours or buttons, just the same text
with links made clickable, so the message looks like a normal hand-written email in any client.
"""
from __future__ import annotations

import html
import re

_URL_RE = re.compile(r"https?://[^\s<>\"')\]]+")

_POLICY_BTN_RE = re.compile(
    r"^(Yes, I Am Interested|Not Interested):\s*(https?://[^\s<>\"')\]]+)\s*$",
)

_DIVIDER_RE = re.compile(r"^(?:={8,}|-{2,})$")

_SECTION_HEADING_RE = re.compile(
    r"^(?:"
    r"[0-9]+\.\s+[A-Z][A-Z0-9\s/&().,:-]+"
    r"|INTERVIEW|CANDIDATE PROFILE|RESUME"
    r"|Reference details"
    r"|Confirmed Onboarding Summary:|Candidate Details:|Required documents:"
    r"|Available times \([^)]+\):|Step [0-9]+ - .+"
    r")$"
)

_KV_LINE_RE = re.compile(
    r"^(\s*(?:-\s+)?)([A-Za-z][A-Za-z0-9 /&().-]{1,32}?)(\s*:\s+)(.+)$"
)


def _linkify_urls(escaped_text: str) -> str:
    def repl(m: re.Match) -> str:
        url = m.group(0)
        trail = ""
        while url and url[-1] in ".,;:!?":
            trail = url[-1] + trail
            url = url[:-1]
        return (
            f'<a href="{url}" style="color:#1d4ed8;text-decoration:underline;font-weight:600;'
            f'word-break:break-word;display:inline-block;margin:2px 0;">{url}</a>{trail}'
        )

    parts = re.split(r'(<a\b[^>]*>.*?</a>)', escaped_text, flags=re.DOTALL)
    for i in range(0, len(parts), 2):
        parts[i] = _URL_RE.sub(repl, parts[i])
    return "".join(parts)


def _format_html_line(escaped_line: str) -> str:
    m_btn = _POLICY_BTN_RE.match(escaped_line)
    if m_btn:
        label, url = m_btn.group(1), m_btn.group(2)
        bg = "#16a34a" if label.startswith("Yes") else "#dc2626"
        return (
            f'<a href="{url}" style="display:inline-block;background:{bg};color:#ffffff;'
            f'text-decoration:none;font-weight:700;padding:10px 18px;border-radius:6px;'
            f'margin:6px 10px 6px 0;">{label}</a>'
        )
    if _DIVIDER_RE.match(escaped_line.strip()):
        return '<hr style="border:none;border-top:1px solid #e2e8f0;margin:12px 0;">'
    if _SECTION_HEADING_RE.match(escaped_line.strip()):
        return f'<strong style="color:#0f172a;font-size:15px;">{escaped_line}</strong>'
    m_kv = _KV_LINE_RE.match(escaped_line)
    if m_kv and not m_kv.group(2).lower().startswith(("http", "note", "please")):
        indent, key, sep, val = m_kv.groups()
        return f'{indent}<strong style="color:#334155;">{key}{sep}</strong>{_linkify_urls(val)}'
    return _linkify_urls(escaped_line)


def _linkify(escaped_text: str) -> str:
    return "\n".join(_format_html_line(line) for line in escaped_text.split("\n"))


def plain_text_to_html(text: str) -> str:
    """Render plain text as clean, readable HTML with clear headings, labels, buttons, and underlined links."""
    if not (text or "").strip():
        return ""
    body = _linkify(html.escape(text.strip("\n"), quote=False))
    return (
        '<div style="font-family:Arial,Helvetica,sans-serif;font-size:14.5px;line-height:1.7;'
        f'color:#1e293b;max-width:680px;white-space:pre-wrap;">{body}</div>'
    )


def context_footer(*, candidate_name: str = "", job_title: str = "", application_ref: str = "",
                   hr_contact: str = "") -> str:
    """Short reference block appended to application emails so every message carries its context."""
    lines = []
    if candidate_name:
        lines.append(f"Candidate      : {candidate_name}")
    if job_title:
        lines.append(f"Applied Role   : {job_title}")
    if application_ref:
        lines.append(f"Application ID : {application_ref}")
    if hr_contact:
        lines.append(f"HR Contact     : {hr_contact}")
    if not lines:
        return ""
    return "\n".join(["", "--", "Reference details", *lines]) + "\n"
