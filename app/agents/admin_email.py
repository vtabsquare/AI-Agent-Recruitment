"""Phase 4: evaluation decisions submitted by verified, allowlisted admin email replies."""
from __future__ import annotations

import re

from sqlalchemy.orm import Session

from app.agents.p4_common import log, notify_admins
from app.context import AppContext
from app.db.models import EmailMessage
from app.domain.phase4_states import ADMIN_DECISIONS
from app.services.approvals import P4_TOKEN_RE, sender_authenticated, split_reply, verify_p4_token

DECISION_LINE = re.compile(r"(?im)^\s*DECISION\s*:\s*([A-Z_]+)\s*\.?\s*$")
NOTE_LINE = re.compile(r"(?im)^\s*NOTE\s*:\s*(.+)$")
FIELD_LINE = re.compile(r"(?im)^\s*(ROLE_TITLE|START_DATE|WORK_LOCATION|REPORTING_CONTACT|REQUIRED_DOCUMENTS|"
                        r"ONBOARDING_INSTRUCTIONS|DOCUMENT_SUBMISSION_METHOD|CONTACT_EMAIL|RESPONSE_DEADLINE)\s*:\s*(.+)$")


def _result(s: Session, ctx: AppContext, em: EmailMessage, ok: bool, msg: str, app_id: str | None) -> None:
    if em.from_addr not in ctx.settings.approver_allowlist:
        return  # never answer unknown senders
    notify_admins(s, ctx, title=("Decision recorded" if ok else "Decision NOT recorded") + f" - {app_id or '-'}",
                  body=msg, key=f"email-decision:{em.id}", recipients=[em.from_addr])


def handle_eval_decision_email(ctx: AppContext, s: Session, em: EmailMessage) -> None:
    from app.agents import recovery
    from app.agents.evaluation import record_admin_decision
    st = ctx.settings
    em.processing_status = "PROCESSED"
    new_text, _ = split_reply(em.body_text or "")
    tokens = list(dict.fromkeys(P4_TOKEN_RE.findall(em.body_text or "")))
    if em.from_addr not in st.approver_allowlist:
        em.processing_status = "REJECTED_INSTRUCTION"
        recovery.note_security_event(s, ctx, "UNAUTHORIZED_DECISION_EMAIL", "evaluation decision email from a "
                                                                            "non-allowlisted sender")
        return
    if st.require_sender_auth and not sender_authenticated(em.auth_results, em.from_addr):
        em.processing_status = "REJECTED_INSTRUCTION"
        recovery.note_security_event(s, ctx, "UNAUTHENTICATED_DECISION_EMAIL", "decision email failed DKIM/SPF/DMARC")
        _result(s, ctx, em, False, "Your decision email could not be verified (DKIM/SPF/DMARC) and was ignored. "
                                   "Please use the secure link in the evaluation email.", None)
        return
    if len(tokens) != 1:
        _result(s, ctx, em, False, "Reply to exactly one evaluation email and keep its EVAL-DECISION-TOKEN line.", None)
        return
    info = verify_p4_token(st.approval_secret, tokens[0], check_expiry=False)
    if info is None or info.kind != "EVAL" or info.actor != em.from_addr:
        em.processing_status = "REJECTED_INSTRUCTION"
        recovery.note_security_event(s, ctx, "INVALID_DECISION_TOKEN", "invalid/foreign evaluation decision token")
        _result(s, ctx, em, False, "The decision token is invalid or was issued to a different reviewer.", None)
        return
    decisions = {d.upper() for d in DECISION_LINE.findall(new_text)}
    if len(decisions) != 1 or next(iter(decisions)) not in ADMIN_DECISIONS:
        em.processing_status = "REJECTED_INSTRUCTION"
        _result(s, ctx, em, False, f"Ambiguous or unknown decision {sorted(decisions) or '(none)'}. Allowed: "
                                   f"{', '.join(ADMIN_DECISIONS)} - exactly one DECISION line.", info.application_id)
        return
    decision = next(iter(decisions))
    note = (NOTE_LINE.search(new_text).group(1).strip() if NOTE_LINE.search(new_text) else "")
    details = {k.lower(): v.strip() for k, v in FIELD_LINE.findall(new_text)}
    res = record_admin_decision(s, ctx, info.ref_id, em.from_addr, decision, report_version=info.version,
                                source="EMAIL", token=f"email:{em.provider_message_id or em.id}", note=note,
                                details=details)
    log.info("Email decision %s on %s by %s -> %s", decision, info.ref_id, em.from_addr, res.message)
    em.application_id = info.application_id
    _result(s, ctx, em, res.ok, res.message, info.application_id)
