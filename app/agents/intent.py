"""Email intent classification: deterministic rules first, Gemini only as a second opinion.

Low confidence or rule/model conflict -> MANUAL_REVIEW (never guessed routing).
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from app.config import Settings
from app.db.models import EmailMessage
from app.domain.schemas import EmailIntent, IntentClassification
from app.integrations.llm import LLMClient
from app.services.approvals import split_reply

I = EmailIntent
DOC_EXT = (".pdf", ".doc", ".docx")
DANGEROUS_EXT = (".exe", ".scr", ".js", ".vbs", ".bat", ".cmd", ".ps1", ".jar", ".msi", ".hta", ".lnk", ".iso",
                 ".docm", ".xlsm")

APPLY_RE = re.compile(r"\b(appl(y|ying|ication)|resume|cv|curriculum vitae|candidature|job opening|vacancy|position|"
                      r"interested in the role|considered for)\b", re.I)
WITHDRAW_RE = re.compile(r"\b(withdraw|withdrawing|withdrawal|cancel my application|no longer interested|"
                         r"remove my application)\b", re.I)
STATUS_RE = re.compile(r"\b(status of my application|application status|any update|update on my application|"
                       r"heard back|status update|where is my application)\b", re.I)
ROLE_RE = re.compile(r"\b(open (roles|positions)|any openings|vacancies|hiring for|job description|"
                     r"what roles|which roles|salary range for)\b", re.I)
SCHEDULE_RE = re.compile(r"\b(interview (slot|time|date)|reschedul|available on|availability for (the )?interview|"
                         r"calendar invite|meet link)\b", re.I)
SPAM_RE = re.compile(r"\b(lottery|bitcoin|crypto investment|wire transfer|verify your account|password expir|"
                     r"click here to claim|seo services|unsubscribe)\b", re.I)
BOUNCE_SENDERS = ("mailer-daemon@", "postmaster@", "no-reply@", "noreply@", "donotreply@", "do-not-reply@")


@dataclass
class IntentDecision:
    intent: EmailIntent | None
    confidence: float
    reasons: list[str] = field(default_factory=list)
    manual_review: bool = False


def classify(em: EmailMessage, attachments: list[str], *, settings: Settings, llm: LLMClient,
             linked_application: bool, known_candidate: bool, is_forwarder: bool) -> IntentDecision:
    sender = em.from_addr
    reasons: list[str] = []
    new_text, _ = split_reply(em.body_text or "")
    text = f"{em.subject}\n{new_text}"
    names = [a.lower() for a in attachments]
    has_doc = any(n.endswith(DOC_EXT) for n in names)
    headers = em.headers or {}

    # ---------------- hard rules (high precision)
    if sender == settings.mailbox:
        return IntentDecision(I.UNRELATED_EMAIL, 1.0, ["sent by the recruitment mailbox itself"])
    if sender in settings.approver_allowlist:
        if re.search(r"(?im)^\s*(DECISION|COMMAND)\s*:", new_text) or "APPROVAL-TOKEN:" in (em.body_text or ""):
            return IntentDecision(I.ADMIN_RECRUITMENT_INSTRUCTION, 1.0, ["allowlisted approver with instruction"])
        if not (is_forwarder and has_doc):
            return IntentDecision(I.ADMIN_RECRUITMENT_INSTRUCTION, 0.5,
                                  ["allowlisted approver but no DECISION/COMMAND line"], manual_review=True)
    if any(n.endswith(DANGEROUS_EXT) for n in names):
        return IntentDecision(I.SPAM_OR_SUSPICIOUS, 0.95, ["executable/macro attachment"])
    if sender.startswith(BOUNCE_SENDERS) or headers.get("auto_submitted", "no") not in ("", "no") \
            or headers.get("precedence") in ("bulk", "list", "junk") or headers.get("list_id"):
        return IntentDecision(I.UNRELATED_EMAIL, 0.95, ["automated/bulk/bounce message"])
    if SPAM_RE.search(text) and not has_doc:
        return IntentDecision(I.SPAM_OR_SUSPICIOUS, 0.85, ["spam keywords"])

    # ---------------- candidate rules
    rule: IntentDecision | None = None
    if WITHDRAW_RE.search(text) and (linked_application or known_candidate):
        rule = IntentDecision(I.WITHDRAWAL_REQUEST, 0.95, ["withdrawal wording from known candidate"])
    elif linked_application:
        if SCHEDULE_RE.search(text):
            rule = IntentDecision(I.INTERVIEW_SCHEDULING_REPLY, 0.85, ["scheduling wording in application thread"])
        elif has_doc:
            rule = IntentDecision(I.RESUME_OR_DOCUMENT_SUBMISSION, 0.95, ["document attached in application thread"])
        elif STATUS_RE.search(text):
            rule = IntentDecision(I.APPLICATION_STATUS_QUERY, 0.9, ["status wording in application thread"])
        else:
            rule = IntentDecision(I.CANDIDATE_REPLY, 0.9, ["reply in existing application thread"])
    elif has_doc and (APPLY_RE.search(text) or is_forwarder
                      or any(re.search(r"(resume|\bcv\b|curriculum)", n) for n in names)):
        rule = IntentDecision(I.NEW_APPLICATION, 0.95,
                              ["resume-type attachment + application wording" + (" (forwarded)" if is_forwarder else "")])
    elif attachments and APPLY_RE.search(text):
        rule = IntentDecision(I.NEW_APPLICATION, 0.9, ["attachment + application wording (file type checked later)"])
    elif has_doc:
        rule = IntentDecision(I.NEW_APPLICATION, 0.7, ["document attached but no explicit application wording"])
    elif STATUS_RE.search(text) and known_candidate:
        rule = IntentDecision(I.APPLICATION_STATUS_QUERY, 0.9, ["status wording from known candidate"])
    elif STATUS_RE.search(text):
        rule = IntentDecision(I.APPLICATION_STATUS_QUERY, 0.8, ["status wording, sender not yet known"])
    elif ROLE_RE.search(text):
        rule = IntentDecision(I.JOB_ROLE_QUERY, 0.85, ["open-roles wording"])
    elif re.search(r"\b(application|apply|applying)\b", em.subject or "", re.I):
        explicit = bool(re.search(r"\b(apply|applying|application)\b", new_text, re.I))
        rule = IntentDecision(I.NEW_APPLICATION, 0.85 if explicit else 0.7,
                              ["application wording without resume attachment"])

    thr = settings.intent_confidence_threshold
    if rule and rule.confidence >= 0.85:
        return rule

    # ---------------- second opinion from Gemini (structured, validated)
    if llm.active:
        content = (f"From: {sender}\nSubject: {em.subject}\nAttachments: {', '.join(attachments) or 'none'}\n"
                   f"Part of an existing application thread: {linked_application}\n\n{new_text[:6000]}")
        proposal = llm.generate_structured("intent_v1", content, IntentClassification)
        if proposal is None:
            reasons.append("Gemini output invalid/unavailable")
        else:
            if proposal.intent == I.ADMIN_RECRUITMENT_INSTRUCTION:
                # Only the deterministic allowlist may grant admin status.
                return IntentDecision(I.SPAM_OR_SUSPICIOUS if proposal.confidence > 0.8 else None, 0.4,
                                      ["model claimed admin instruction from non-allowlisted sender"],
                                      manual_review=True)
            if rule and proposal.intent != rule.intent:
                return IntentDecision(rule.intent, min(rule.confidence, proposal.confidence),
                                      rule.reasons + [f"model disagrees: {proposal.intent.value}"],
                                      manual_review=True)
            conf = max(proposal.confidence, rule.confidence) if rule else proposal.confidence
            dec = IntentDecision(proposal.intent, conf, (rule.reasons if rule else []) +
                                 [f"gemini: {proposal.rationale[:120]}"])
            dec.manual_review = conf < thr
            return dec
    if rule and rule.confidence >= thr:
        return rule
    if rule:
        rule.manual_review = True
        return rule
    if not attachments and not APPLY_RE.search(text):
        return IntentDecision(I.UNRELATED_EMAIL, 0.6, reasons + ["no recruitment signal"], manual_review=False)
    return IntentDecision(None, 0.0, reasons + ["no rule matched"], manual_review=True)
