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
    r"^(\s*(?:-\s+)?)([A-Za-z][A-Za-z0-9 /&().;-]{1,36}?)(\s*:\s+)(.+)$"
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


_EMAIL_HEADERS: dict[str, tuple[str, str, str, str]] = {
    "acknowledgement": ("Application Received", "We Have Received Your Application", "Thank you for applying. Our recruitment team is reviewing your profile.", "Recruitment Team"),
    "shortlist": ("Shortlisted", "Congratulations! You Have Been Shortlisted", "Your profile stood out during screening and has advanced to the next stage.", "Recruitment Team"),
    "not_proceeding": ("Application Update", "Application Status Update", "Thank you for your interest in VTAB Square. Here is an update on your application.", "Recruitment Team"),
    "candidate_rejected": ("Application Update", "Application Status Update", "Thank you for taking the time to interview with our team.", "Recruitment Team"),
    "application_status": ("Application Status", "Your Application Status", "Here is the latest status of your application with VTAB Square.", "Recruitment Team"),
    "clarification_request": ("Action Needed", "Additional Information Requested", "We need a few more details to continue reviewing your application.", "Recruitment Team"),
    "invalid_resume": ("Action Needed", "Unable to Open Your Resume", "Please re-send your resume in PDF, DOC, or DOCX format so we can review it.", "Recruitment Team"),
    "missing_resume": ("Action Needed", "Resume Required to Complete Application", "Please reply with your resume attached to proceed with your application.", "Recruitment Team"),
    "job_clarification": ("Action Needed", "Confirm Your Applied Role", "Please let us know which open position you would like to be considered for.", "Recruitment Team"),
    "job_role_info": ("Open Positions", "Current Opportunities at VTAB Square", "Explore our active openings and reply with your resume to apply.", "Recruitment Team"),
    "no_application_found": ("Enquiry", "Your Recruitment Enquiry", "We could not find an active application linked to your email address.", "Recruitment Team"),
    "withdrawal_ack": ("Withdrawn", "Application Withdrawn", "Your application has been withdrawn as requested.", "Recruitment Team"),
    "withdrawal_which": ("Action Needed", "Confirm Application to Withdraw", "You have multiple active applications—please confirm which one to withdraw.", "Recruitment Team"),
    "sched_candidate_offer": ("Interview Invitation", "You're Invited to an Interview", "Please confirm your availability for the upcoming interview.", "Recruitment Team"),
    "sched_candidate_confirmation": ("Interview Confirmed", "Your Interview Is Confirmed", "Your interview schedule and meeting details are ready below.", "Recruitment Team"),
    "sched_candidate_confirmation_live": ("Interview Confirmed", "Your Live Interview Is Confirmed", "Your interview schedule, preparation notes, and join link are ready below.", "Recruitment Team"),
    "sched_candidate_message": ("Interview Scheduling", "Interview Scheduling Update", "An update regarding your interview schedule.", "Recruitment Team"),
    "sched_candidate_reminder": ("Reminder", "Please Choose Your Interview Time", "A friendly reminder to select your preferred interview slot before it expires.", "Recruitment Team"),
    "sched_interview_reminder": ("Reminder", "Upcoming Interview Reminder", "A quick reminder regarding your scheduled interview.", "Recruitment Team"),
    "sched_interview_reminder_live": ("Reminder", "Upcoming Live Interview Reminder", "Your live video interview link and schedule are ready below.", "Recruitment Team"),
    "phase3_interview_invitation": ("Live Interview", "Your Interview Workspace Is Ready", "Open your secure workspace to complete setup and begin your interview.", "Recruitment Team"),
    "candidate_selected": ("Selected", "Congratulations! You Have Been Selected", "Your interview performance impressed our team. Welcome to the next stage.", "Talent Acquisition"),
    "candidate_policy_offer": ("Policy Review", "Company Policy Review & Acceptance", "Please review the attached policy document and confirm your interest below.", "HR & Onboarding"),
    "candidate_doc_verification": ("Document Verification", "Document Verification Required", "Please upload your mandatory verification documents to proceed with onboarding.", "HR & Onboarding"),
    "candidate_doc_correction": ("Action Required", "Document Correction Requested", "Please re-upload the requested document(s) so we can complete verification.", "HR & Onboarding"),
    "candidate_officially_onboarded": ("Welcome Aboard", "Congratulations! You Are Officially Onboarded", "Your onboarding approval is complete. Review your confirmed details below.", "HR & Onboarding"),
    "candidate_onboarding_initiated": ("Onboarding", "Welcome! Your Onboarding Has Started", "Review your role details, required steps, and HR contact information below.", "HR & Onboarding"),
    "candidate_onboarding_status": ("Onboarding Update", "Onboarding Status Update", "Here is the latest progress on your onboarding journey.", "HR & Onboarding"),
    "sched_admin_availability": ("Scheduling", "Interview Availability Needed", "Please review and provide available interview slots for this candidate.", "Recruiter Portal"),
    "sched_admin_confirm": ("Scheduling", "Confirm Interview Availability", "Review the detected interview slot(s) below before offering to the candidate.", "Recruiter Portal"),
    "sched_admin_candidate_selected": ("Action Needed", "Confirm Candidate Interview Slot", "The candidate has confirmed availability—review and finalize the booking below.", "Recruiter Portal"),
    "sched_admin_notice": ("Scheduling Notice", "Scheduling Update", "An automated update from the interview scheduling workflow.", "Recruiter Portal"),
    "sched_admin_reminder": ("Reminder", "Interview Availability Reminder", "We are still waiting for interview slot availability for this candidate.", "Recruiter Portal"),
    "sched_interviewer_confirmation": ("Interview Confirmed", "Interview Confirmed – Candidate Profile", "Candidate profile summary, meeting link, and resume are ready.", "Recruiter Portal"),
    "sched_interviewer_confirmation_live": ("Interview Confirmed", "Interview Confirmed – Candidate Profile & Resume", "Candidate profile summary, recruiter link, and resume are ready below.", "Recruiter Portal"),
    "consolidated_evaluation": ("Evaluation Report", "Interview Evaluation Report Ready", "Evidence-based AI evaluation, rubric scores, and decision links are ready.", "Recruiter Portal"),
    "p4_evaluation_admin": ("Evaluation Review", "Interview Evaluation – Action Required", "Please review the evaluation report and record your hiring decision.", "Recruiter Portal"),
    "phase3_admin_report": ("Evaluation Report", "Interview Report Ready", "Candidate evaluation summary and downloadable PDF report are ready.", "Recruiter Portal"),
    "recruiter_docs_submitted": ("Document Review", "Documents Submitted for Verification", "A selected candidate has uploaded their mandatory documents for review.", "HR & Onboarding"),
    "recruiter_policy_notice": ("Policy Update", "Candidate Policy Response", "Automated notification of a candidate's company policy decision.", "HR & Onboarding"),
    "recruiter_status_notification": ("Status Update", "Candidate Onboarding Status Updated", "Automated confirmation of a candidate's onboarding or joining status.", "HR & Onboarding"),
    "approval_request": ("Screening Review", "Candidate Screening Approval Required", "Review the candidate's match summary and record your screening decision.", "Recruiter Portal"),
    "p4_incident_alert": ("System Alert", "System Attention Required", "An operational alert requires human review.", "System Operations"),
    "operator_alert": ("System Alert", "Operational Alert", "An operational notice requires your attention.", "System Operations"),
}

_CTA_LABELS = {
    "join link", "recruiter link", "interview workspace", "confirm or decline",
    "review on the dashboard", "review on dashboard", "download pdf report",
    "open in dashboard", "review & verify documents", "open in recruitment dashboard",
    "document upload portal", "choose your interview slot", "choose your slot",
    "recruiter dashboard", "meet link", "approve", "decline", "request review",
    "request clarification", "open dashboard", "view resume", "download resume", "open scheduling page",
}

_DEADLINE_RE = re.compile(r"^(?:Please choose a slot within|Reminder:|Important:|Deadline:)", re.IGNORECASE)


_STAGE_ICONS: dict[str, tuple[str, str]] = {
    "Application Received": ("&#9993;", "#1d4ed8"),
    "Shortlisted": ("&#9733;", "#f97316"),
    "Interview Invitation": ("&#128197;", "#0b2e6b"),
    "Interview Confirmed": ("&#10003;", "#059669"),
    "Live Interview": ("&#127909;", "#1d4ed8"),
    "Selected": ("&#127942;", "#059669"),
    "Policy Review": ("&#128220;", "#0b2e6b"),
    "Document Verification": ("&#128196;", "#1d4ed8"),
    "Welcome Aboard": ("&#127881;", "#059669"),
    "Onboarding": ("&#128640;", "#0b2e6b"),
    "Evaluation Report": ("&#128202;", "#0b2e6b"),
    "System Alert": ("&#9888;", "#dc2626"),
}


def _render_kv_strip(kv_items: list[tuple[str, str]]) -> str:
    if not kv_items:
        return ""
    if len(kv_items) >= 2:
        cells = []
        total = len(kv_items)
        for idx, (k, v) in enumerate(kv_items):
            border = "border-right:1px solid #e2e8f0;" if idx < total - 1 and total <= 3 else ""
            width = "31%" if total == 3 else "47%"
            cells.append(
                f'<div style="display:inline-block;vertical-align:top;width:{width};min-width:150px;'
                f'padding:4px 10px 4px 0;margin-right:6px;margin-bottom:2px;{border}">'
                f'<div style="font-size:9.5px;font-weight:700;letter-spacing:0.7px;text-transform:uppercase;'
                f'color:#64748b;margin-bottom:1px;">{k}:</div>'
                f'<div style="font-size:13px;font-weight:700;color:#0a1f44;line-height:1.38;">{_linkify_urls(v)}</div>'
                f'</div>'
            )
        return (
            '<div style="margin:10px 0;padding:8px 12px;background-color:#f8fafc;'
            'border:1px solid #e2e8f0;border-radius:10px;">'
            + "".join(cells)
            + "</div>"
        )
    k, v = kv_items[0]
    return (
        f'<div style="margin:2px 0;font-size:13.5px;line-height:1.5;color:#1e293b;">'
        f'<strong style="color:#0a1f44;">{k}: </strong>{_linkify_urls(v)}</div>'
    )


def _render_body_blocks(escaped_body: str) -> str:
    lines = escaped_body.split("\n")
    blocks: list[str] = []
    kv_buffer: list[tuple[str, str]] = []
    btn_buffer: list[str] = []
    last_blank = False

    def flush_kv() -> None:
        nonlocal kv_buffer
        if kv_buffer:
            blocks.append(_render_kv_strip(kv_buffer))
            kv_buffer = []

    def flush_btns() -> None:
        nonlocal btn_buffer
        if btn_buffer:
            blocks.append('<div style="margin:10px 0 8px 0;">' + "".join(btn_buffer) + "</div>")
            btn_buffer = []

    for escaped_line in lines:
        s = escaped_line.strip()
        if not s:
            flush_kv()
            flush_btns()
            if not last_blank:
                blocks.append('<div style="height:6px;line-height:6px;">&nbsp;</div>')
                last_blank = True
            continue
        last_blank = False

        if s.startswith(("SCHED-TOKEN:", "EVAL-DECISION-TOKEN:")):
            continue

        m_btn = _POLICY_BTN_RE.match(escaped_line)
        if m_btn:
            flush_kv()
            label, url = m_btn.group(1), m_btn.group(2)
            if label.startswith("Yes"):
                btn_buffer.append(
                    f'<a href="{url}" style="display:inline-block;background-color:#0b2e6b;'
                    f'background:linear-gradient(135deg,#0b2e6b 0%,#1d4ed8 100%);color:#ffffff;'
                    f'text-decoration:none;font-weight:700;font-size:13.5px;padding:9px 20px;'
                    f'border-radius:999px;margin:3px 8px 3px 0;">&#10003;&nbsp; {label}</a>'
                )
            else:
                btn_buffer.append(
                    f'<a href="{url}" style="display:inline-block;background-color:#ffffff;color:#0a1f44;'
                    f'border:1.5px solid #cbd5e1;text-decoration:none;font-weight:700;font-size:13.5px;'
                    f'padding:8px 18px;border-radius:999px;margin:3px 6px 3px 0;">{label}</a>'
                )
            continue

        if _DIVIDER_RE.match(s):
            flush_kv()
            flush_btns()
            blocks.append('<hr style="border:none;border-top:1px solid #e2e8f0;margin:12px 0;">')
            continue

        if _SECTION_HEADING_RE.match(s):
            flush_kv()
            flush_btns()
            blocks.append(
                f'<div style="margin:12px 0 5px 0;padding-top:8px;border-top:1px solid #e2e8f0;'
                f'font-size:11px;font-weight:800;letter-spacing:0.8px;text-transform:uppercase;color:#0b2e6b;">'
                f'<span style="color:#f97316;margin-right:5px;">&#9632;</span>{escaped_line}</div>'
            )
            continue

        if _DEADLINE_RE.match(s):
            flush_kv()
            flush_btns()
            blocks.append(
                f'<div style="margin:10px 0;padding:8px 12px;background-color:#fffbeb;'
                f'border-left:4px solid #f97316;border-radius:0 8px 8px 0;'
                f'color:#9a3412;font-size:13px;line-height:1.48;">{_linkify_urls(escaped_line)}</div>'
            )
            continue

        m_kv = _KV_LINE_RE.match(escaped_line)
        if m_kv and not m_kv.group(2).lower().startswith(("http", "note", "please")):
            indent, key, sep, val = m_kv.groups()
            key_clean = key.strip().lower()
            val_s = val.strip()
            if not val_s:
                continue
            if key_clean in _CTA_LABELS and _URL_RE.fullmatch(val_s):
                flush_kv()
                is_secondary = key_clean in {
                    "decline", "request review", "request clarification", "open in dashboard", "recruiter dashboard"
                }
                if is_secondary:
                    btn_buffer.append(
                        f'<a href="{val_s}" style="display:inline-block;background-color:#ffffff;color:#0a1f44;'
                        f'border:1.5px solid #cbd5e1;text-decoration:none;font-weight:600;font-size:13px;'
                        f'padding:8px 16px;border-radius:999px;margin:3px 6px 3px 0;">{key.strip()}</a>'
                    )
                else:
                    btn_buffer.append(
                        f'<a href="{val_s}" style="display:inline-block;background-color:#0b2e6b;'
                        f'background:linear-gradient(135deg,#0b2e6b 0%,#1d4ed8 100%);color:#ffffff;'
                        f'text-decoration:none;font-weight:700;font-size:13.5px;padding:9px 20px;'
                        f'border-radius:999px;margin:3px 8px 3px 0;">{key.strip()} &rarr;</a>'
                    )
                continue
            flush_btns()
            kv_buffer.append((key.strip(), val_s))
            continue

        flush_kv()
        flush_btns()
        if s.startswith("- "):
            bullet_txt = s[2:].strip()
            blocks.append(
                f'<div style="margin:2px 0 2px 4px;font-size:13.8px;line-height:1.5;color:#1e293b;">'
                f'<span style="color:#f97316;font-weight:800;margin-right:7px;">&#8226;</span>{_linkify_urls(bullet_txt)}</div>'
            )
            continue

        blocks.append(
            f'<div style="margin:1px 0;font-size:13.8px;line-height:1.52;color:#1e293b;">{_linkify_urls(escaped_line)}</div>'
        )

    flush_kv()
    flush_btns()
    return "\n".join(blocks)


_CANDIDATE_TEMPLATE_KEYS = {
    "acknowledgement", "shortlist", "not_proceeding", "candidate_rejected", "application_status",
    "clarification_request", "invalid_resume", "missing_resume", "job_clarification", "job_role_info",
    "no_application_found", "withdrawal_ack", "withdrawal_which", "sched_candidate_offer",
    "sched_candidate_confirmation", "sched_candidate_confirmation_live", "sched_candidate_message",
    "sched_candidate_reminder", "sched_interview_reminder", "sched_interview_reminder_live",
    "phase3_interview_invitation", "candidate_selected", "candidate_policy_offer",
    "candidate_doc_verification", "candidate_doc_correction", "candidate_officially_onboarded",
    "candidate_onboarding_initiated", "candidate_onboarding_status",
    "p4_onboarding_invitation", "p4_onboarding_reminder", "p4_onboarding_reply",
}


def _render_candidate_formal_html(
    text: str,
    *,
    template_key: str = "",
    company_name: str = "VTAB Square",
) -> str:
    """Formal, left-aligned corporate email HTML for candidates with subtle professional symbols and no cards/boxes."""
    eyebrow, _, _, _ = _EMAIL_HEADERS.get(
        template_key,
        ("Recruitment Update", "", "", "Recruitment Team"),
    )
    stage_icon, _ = _STAGE_ICONS.get(eyebrow, ("&#9993;", "#0b2e6b"))
    escaped_body = html.escape(text.strip("\n"), quote=False)
    lines = escaped_body.split("\n")
    blocks: list[str] = []
    btn_buffer: list[str] = []
    last_blank = False

    def flush_btns() -> None:
        nonlocal btn_buffer
        if btn_buffer:
            blocks.append('<div style="margin:10px 0;">' + "".join(btn_buffer) + "</div>")
            btn_buffer = []

    for escaped_line in lines:
        s = escaped_line.strip()
        if not s:
            flush_btns()
            if not last_blank:
                blocks.append('<div style="height:8px;line-height:8px;">&nbsp;</div>')
                last_blank = True
            continue
        last_blank = False

        if s.startswith(("SCHED-TOKEN:", "EVAL-DECISION-TOKEN:")):
            continue

        m_btn = _POLICY_BTN_RE.match(escaped_line)
        if m_btn:
            label, url = m_btn.group(1), m_btn.group(2)
            if label.startswith("Yes"):
                btn_buffer.append(
                    f'<a href="{url}" style="display:inline-block;background-color:#0b2e6b;color:#ffffff;'
                    f'text-decoration:none;font-weight:600;font-size:13.5px;padding:8px 18px;'
                    f'border-radius:4px;margin:2px 8px 2px 0;">&#10003;&nbsp; {label}</a>'
                )
            else:
                btn_buffer.append(
                    f'<a href="{url}" style="display:inline-block;background-color:#ffffff;color:#334155;'
                    f'border:1px solid #cbd5e1;text-decoration:none;font-weight:600;font-size:13.5px;'
                    f'padding:7px 16px;border-radius:4px;margin:2px 6px 2px 0;">&#10005;&nbsp; {label}</a>'
                )
            continue

        flush_btns()

        if _DIVIDER_RE.match(s):
            blocks.append('<hr style="border:none;border-top:1px solid #e2e8f0;margin:14px 0;">')
            continue

        if _SECTION_HEADING_RE.match(s):
            blocks.append(
                f'<div style="margin:14px 0 4px 0;font-size:14px;font-weight:700;color:#0f172a;">'
                f'<span style="color:#0b2e6b;margin-right:6px;">&#9656;</span>{escaped_line}</div>'
            )
            continue

        m_kv = _KV_LINE_RE.match(escaped_line)
        if m_kv and not m_kv.group(2).lower().startswith(("http", "note", "please")):
            indent, key, sep, val = m_kv.groups()
            key_clean = key.strip().lower()
            val_s = val.strip()
            if not val_s:
                continue
            if key_clean in _CTA_LABELS and _URL_RE.fullmatch(val_s):
                blocks.append(
                    f'<div style="margin:10px 0;">'
                    f'<a href="{val_s}" style="display:inline-block;background-color:#0b2e6b;color:#ffffff;'
                    f'text-decoration:none;font-weight:600;font-size:13.5px;padding:8px 18px;'
                    f'border-radius:4px;">{key.strip()} &rarr;</a></div>'
                )
                continue
            blocks.append(
                f'<div style="margin:2px 0;font-size:14px;line-height:1.55;color:#1e293b;">'
                f'{indent}<span style="color:#0b2e6b;margin-right:5px;">&#9642;</span>'
                f'<strong style="color:#0f172a;">{key}{sep}</strong>{_linkify_urls(val)}</div>'
            )
            continue

        if s.startswith("- "):
            bullet_txt = s[2:].strip()
            blocks.append(
                f'<div style="margin:2px 0 2px 10px;font-size:14px;line-height:1.55;color:#1e293b;">'
                f'<span style="color:#0b2e6b;margin-right:6px;">&#8226;</span>{_linkify_urls(bullet_txt)}</div>'
            )
            continue

        blocks.append(
            f'<div style="margin:2px 0;font-size:14px;line-height:1.6;color:#1e293b;">{_linkify_urls(escaped_line)}</div>'
        )

    flush_btns()
    co_esc = html.escape(company_name, quote=False)
    eb_esc = html.escape(eyebrow, quote=False)
    body_html = "\n".join(blocks)
    return (
        '<div style="margin:0;padding:0;background-color:#ffffff;'
        'font-family:\'Plus Jakarta Sans\',\'Inter\',\'Segoe UI\',Roboto,Arial,Helvetica,sans-serif;color:#1e293b;">'
        '<div style="max-width:640px;margin:0;padding:10px 4px;background-color:#ffffff;text-align:left;">'
        '<div style="margin:0 0 12px 0;padding-bottom:10px;border-bottom:1px solid #e2e8f0;overflow:hidden;">'
        '<div style="display:inline-block;vertical-align:middle;background-color:#eef2ff;'
        'border:1px solid #e0e7ff;border-right:3px solid #4f46e5;border-radius:10px;padding:4px 14px 4px 5px;">'
        '<span style="display:inline-block;vertical-align:middle;width:24px;height:24px;line-height:24px;'
        'text-align:center;background-color:#3b4cca;background:linear-gradient(135deg,#4f46e5 0%,#312e81 100%);'
        'border-radius:7px;margin-right:8px;color:#fbbf24;font-size:12px;font-weight:900;">&#9672;</span>'
        f'<span style="font-size:13.5px;font-weight:800;color:#1e293b;vertical-align:middle;letter-spacing:0.6px;'
        f'text-transform:uppercase;">{co_esc}</span>'
        '</div>'
        f'<span style="display:inline-block;vertical-align:middle;margin-left:10px;font-size:12.5px;font-weight:600;color:#475569;">'
        f'{stage_icon}&nbsp; {eb_esc}</span>'
        '</div>'
        f'<div>{body_html}</div>'
        '<hr style="border:none;border-top:1px solid #e2e8f0;margin:18px 0 10px 0;">'
        f'<div style="font-size:12.5px;color:#64748b;line-height:1.5;">'
        f'<strong style="color:#0b2e6b;">&#9672;&nbsp; {co_esc}</strong> &middot; Recruitment &amp; Talent Acquisition</div>'
        '</div></div>'
    )


def render_email_html(
    text: str,
    *,
    subject: str = "",
    template_key: str = "",
    company_name: str = "VTAB Square",
) -> str:
    """Render formal corporate HTML for candidate emails and structured portal HTML for recruiter/admin emails."""
    if not (text or "").strip():
        return ""
    if template_key in _CANDIDATE_TEMPLATE_KEYS:
        return _render_candidate_formal_html(text, template_key=template_key, company_name=company_name)
    eyebrow, headline, subtitle, team_label = _EMAIL_HEADERS.get(
        template_key,
        ("Recruitment Update", subject.strip() or f"{company_name} Update", "Automated recruitment communication.", "Recruitment Team"),
    )
    icon_html, accent_color = _STAGE_ICONS.get(eyebrow, ("&#9670;", "#0b2e6b"))
    escaped_body = html.escape(text.strip("\n"), quote=False)
    body_html = _render_body_blocks(escaped_body)
    co_esc = html.escape(company_name, quote=False)
    eb_esc = html.escape(eyebrow, quote=False)
    hl_esc = html.escape(headline, quote=False)
    sub_esc = html.escape(subtitle, quote=False)
    team_esc = html.escape(team_label, quote=False)
    return (
        '<div style="margin:0;padding:0;background-color:#ffffff;'
        'font-family:\'Plus Jakarta Sans\',\'Inter\',\'Segoe UI\',Roboto,Arial,Helvetica,sans-serif;color:#1e293b;">'
        '<div style="max-width:620px;margin:0 auto;padding:14px 16px;background-color:#ffffff;">'
        '<div style="padding-bottom:10px;overflow:hidden;">'
        '<div style="display:inline-block;vertical-align:middle;background-color:#eef2ff;'
        'border:1px solid #e0e7ff;border-right:3px solid #4f46e5;border-radius:10px;padding:4px 14px 4px 5px;">'
        '<span style="display:inline-block;vertical-align:middle;width:26px;height:26px;line-height:26px;'
        'text-align:center;background-color:#3b4cca;background:linear-gradient(135deg,#4f46e5 0%,#312e81 100%);'
        'border-radius:7px;margin-right:9px;color:#fbbf24;font-size:13px;font-weight:900;">&#9672;</span>'
        f'<span style="font-size:14.5px;font-weight:800;color:#1e293b;vertical-align:middle;letter-spacing:0.6px;'
        f'text-transform:uppercase;">{co_esc}</span>'
        '</div>'
        f'<span style="float:right;font-size:10px;font-weight:800;letter-spacing:0.8px;text-transform:uppercase;'
        f'color:#ffffff;background-color:{accent_color};padding:4px 10px;border-radius:999px;margin-top:6px;">'
        f'{icon_html}&nbsp; {eb_esc}</span>'
        '</div>'
        '<div style="height:2px;background-color:#0b2e6b;background:linear-gradient(90deg,#0b2e6b 0%,#1d4ed8 65%,#f97316 100%);border-radius:2px;margin-bottom:14px;"></div>'
        '<div style="padding:12px 16px;background-color:#f8fafc;'
        'background:linear-gradient(135deg,#f8fafc 0%,#eff6ff 100%);border-left:4px solid #0b2e6b;'
        'border-radius:0 10px 10px 0;margin-bottom:14px;">'
        f'<h1 style="margin:0 0 3px 0;font-size:19px;line-height:1.25;font-weight:800;color:#0a1f44;letter-spacing:-0.2px;">{hl_esc}</h1>'
        f'<p style="margin:0;font-size:13px;line-height:1.45;color:#475569;">{sub_esc}</p>'
        '</div>'
        f'<div>{body_html}</div>'
        '<hr style="border:none;border-top:1px solid #e2e8f0;margin:16px 0 10px 0;">'
        '<div style="overflow:hidden;font-size:11.5px;color:#64748b;line-height:1.4;">'
        f'<span style="font-weight:700;color:#0a1f44;">{co_esc}</span> &middot; {team_esc}'
        '<span style="float:right;color:#94a3b8;">VTAB Square Recruitment</span>'
        '</div>'
        '</div></div>'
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
