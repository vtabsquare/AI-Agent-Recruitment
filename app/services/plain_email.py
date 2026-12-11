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
    "request clarification", "open dashboard", "view resume", "download resume",
}

_DEADLINE_RE = re.compile(r"^(?:Please choose a slot within|Reminder:|Important:|Deadline:)", re.IGNORECASE)


def _format_premium_line(escaped_line: str) -> str:
    s = escaped_line.strip()
    if not s:
        return '<div style="height:10px;line-height:10px;">&nbsp;</div>'

    m_btn = _POLICY_BTN_RE.match(escaped_line)
    if m_btn:
        label, url = m_btn.group(1), m_btn.group(2)
        if label.startswith("Yes"):
            return (
                f'<div style="margin:10px 0 6px 0;">'
                f'<a href="{url}" style="display:inline-block;background-color:#0b2e6b;color:#ffffff;'
                f'text-decoration:none;font-weight:700;font-size:14px;padding:12px 24px;border-radius:8px;'
                f'margin-right:10px;">{label}</a></div>'
            )
        return (
            f'<div style="margin:6px 0 10px 0;">'
            f'<a href="{url}" style="display:inline-block;background-color:#ffffff;color:#0a1f44;'
            f'border:1.5px solid #cbd5e1;text-decoration:none;font-weight:700;font-size:14px;'
            f'padding:11px 22px;border-radius:8px;">{label}</a></div>'
        )

    if _DIVIDER_RE.match(s):
        return '<hr style="border:none;border-top:1px solid #e2e8f0;margin:16px 0;">'

    if _SECTION_HEADING_RE.match(s):
        return (
            f'<div style="margin:18px 0 8px 0;padding-top:12px;border-top:1px solid #e2e8f0;'
            f'font-size:12.5px;font-weight:700;letter-spacing:0.7px;text-transform:uppercase;color:#0b2e6b;">'
            f'{escaped_line}</div>'
        )

    if _DEADLINE_RE.match(s):
        return (
            f'<div style="margin:14px 0;padding:8px 14px;border-left:3px solid #f97316;'
            f'color:#9a3412;font-size:13.5px;line-height:1.55;">{_linkify_urls(escaped_line)}</div>'
        )

    m_kv = _KV_LINE_RE.match(escaped_line)
    if m_kv and not m_kv.group(2).lower().startswith(("http", "note", "please")):
        indent, key, sep, val = m_kv.groups()
        key_clean = key.strip().lower()
        val_s = val.strip()
        if not val_s:
            return ""
        if key_clean in _CTA_LABELS and _URL_RE.fullmatch(val_s):
            is_secondary = key_clean in {"decline", "request review", "request clarification", "open in dashboard", "recruiter dashboard"}
            if is_secondary:
                return (
                    f'<div style="margin:6px 0;">'
                    f'<a href="{val_s}" style="display:inline-block;background-color:#ffffff;color:#0a1f44;'
                    f'border:1.5px solid #cbd5e1;text-decoration:none;font-weight:600;font-size:13.5px;'
                    f'padding:9px 18px;border-radius:7px;">{key.strip()}</a></div>'
                )
            return (
                f'<div style="margin:10px 0;">'
                f'<a href="{val_s}" style="display:inline-block;background-color:#0b2e6b;color:#ffffff;'
                f'text-decoration:none;font-weight:700;font-size:14px;padding:11px 22px;border-radius:8px;">'
                f'{key.strip()}</a></div>'
            )
        return (
            f'<div style="margin:3px 0;font-size:14px;line-height:1.62;color:#1e293b;">'
            f'{indent}<strong style="color:#0a1f44;">{key}{sep}</strong>{_linkify_urls(val)}</div>'
        )

    return f'<div style="margin:2px 0;font-size:14.5px;line-height:1.7;color:#1e293b;">{_linkify_urls(escaped_line)}</div>'


def render_email_html(
    text: str,
    *,
    subject: str = "",
    template_key: str = "",
    company_name: str = "VTAB Square",
) -> str:
    """Universal, clean white-background email HTML with navy-blue & orange branding, editorial typography, and prominent buttons."""
    if not (text or "").strip():
        return ""
    eyebrow, headline, subtitle, team_label = _EMAIL_HEADERS.get(
        template_key,
        ("Recruitment Update", subject.strip() or f"{company_name} Update", "Automated recruitment communication.", "Recruitment Team"),
    )
    escaped_body = html.escape(text.strip("\n"), quote=False)
    lines = [_format_premium_line(line) for line in escaped_body.split("\n")]
    body_html = "\n".join(ln for ln in lines if ln != "")
    co_esc = html.escape(company_name, quote=False)
    eb_esc = html.escape(eyebrow, quote=False)
    hl_esc = html.escape(headline, quote=False)
    sub_esc = html.escape(subtitle, quote=False)
    team_esc = html.escape(team_label, quote=False)
    return (
        '<div style="margin:0;padding:0;background-color:#ffffff;'
        'font-family:-apple-system,BlinkMacSystemFont,\'Segoe UI\',Roboto,Arial,Helvetica,sans-serif;color:#1e293b;">'
        '<div style="max-width:640px;margin:0 auto;padding:28px 18px;background-color:#ffffff;">'
        '<div style="border-bottom:2px solid #0b2e6b;padding-bottom:14px;margin-bottom:22px;overflow:hidden;">'
        '<span style="display:inline-block;vertical-align:middle;width:13px;height:13px;background-color:#0b2e6b;'
        'border-top:3px solid #f97316;margin-right:9px;"></span>'
        f'<span style="font-size:17px;font-weight:800;color:#0a1f44;vertical-align:middle;letter-spacing:-0.2px;">{co_esc}</span>'
        f'<span style="float:right;font-size:12.5px;font-weight:600;color:#475569;padding-top:2px;">{team_esc}</span>'
        '</div>'
        f'<div style="font-size:11px;font-weight:700;letter-spacing:1.1px;text-transform:uppercase;color:#f97316;margin:0 0 6px 0;">{eb_esc}</div>'
        f'<h1 style="margin:0 0 8px 0;font-size:24px;line-height:1.24;font-weight:800;color:#0a1f44;">{hl_esc}</h1>'
        f'<p style="margin:0 0 18px 0;font-size:14.5px;line-height:1.55;color:#475569;">{sub_esc}</p>'
        '<hr style="border:none;border-top:1px solid #e2e8f0;margin:0 0 20px 0;">'
        f'<div>{body_html}</div>'
        '<hr style="border:none;border-top:1px solid #e2e8f0;margin:24px 0 14px 0;">'
        f'<div style="font-size:12px;color:#64748b;line-height:1.5;">{co_esc} &middot; Talent Acquisition &amp; Onboarding</div>'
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
