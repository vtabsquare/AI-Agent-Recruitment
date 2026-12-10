"""Plain-text email helpers.

Every email the system sends is written as plain text (greeting, short paragraphs, sign-off). The HTML
alternative is generated from that text: no cards, boxes, banners, colours or buttons, just the same text
with links made clickable, so the message looks like a normal hand-written email in any client.
"""
from __future__ import annotations

import html
import re

_URL_RE = re.compile(r"https?://[^\s<>\"')\]]+")


def _linkify(escaped_line: str) -> str:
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

    return _URL_RE.sub(repl, escaped_line)


def plain_text_to_html(text: str) -> str:
    """Render plain text as minimal HTML: same words, same line breaks, clickable links, nothing else."""
    if not (text or "").strip():
        return ""
    body = _linkify(html.escape(text.strip("\n"), quote=False))
    return (
        '<div style="font-family:Arial,Helvetica,sans-serif;font-size:14.5px;line-height:1.65;'
        f'color:#1e293b;white-space:pre-wrap;">{body}</div>'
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
