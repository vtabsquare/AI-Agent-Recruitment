# Phase 4 — Evaluation, Follow-up and Recovery Agents: completion report

Status: implemented and tested in simulation mode. **245 passed, 66 skipped** (the 66 skips are the archived
legacy Phase 1 manual-approval tests, skipped before Phase 4 too). The 166 pre-existing tests still pass; 79 tests are
new.

Phase 4 starts **after** a Phase 3 / Live Jitsi interview is completed and its `InterviewReport` is persisted. It never
moves `Application`, `Interview` or `InterviewRound` outside their existing CHECK constraints. Phase 4 progress lives in
its own tables. The only Phase 4 application transition is `→ WITHDRAWN` when a candidate withdraws, which is already
an allowed transition.

---

## 1. Implemented modules and repository structure

| Area | File | Purpose |
|---|---|---|
| States | `app/domain/phase4_states.py` | `EvalState` (13), `OnboardingState` (16), `IncidentState` (11), allowed evaluation transitions, decision/response enums |
| Shared | `app/agents/p4_common.py` | event + audit + activity + live-status helper (`p4_event`), signed links, admin notices, **redaction** |
| Evaluation Agent | `app/agents/evaluation.py` | evidence collection, rubric pinning, Gemini structured evaluation + deterministic validation, persistence, PDF task, admin email, decision recording, expiry/reminder maintenance |
| PDF | `app/agents/evaluation_pdf.py` | dependency-free PDF (sections 1–10, "ADVISORY ONLY (NOT A FINAL HIRING DECISION)") |
| Admin email decisions | `app/agents/admin_email.py` | decisions by verified, allowlisted email reply (`EVAL-DECISION-TOKEN` + one `DECISION:` line) |
| Follow-up Agent | `app/agents/followup.py` | onboarding invitation after approval only, reply classification, **single reminder**, no-response escalation, bounces, revoke/revise |
| Recovery Agent | `app/agents/recovery.py` | detect → classify → bounded safe recovery → verify → resolve or escalate; health monitors; kill switch; restart circuit breaker |
| Web | `app/phase4_routes.py` | `/phase4/decision`, `/phase4/evaluation/report.pdf`, `/phase4/onboarding/action`, `/phase4/incident`, `/recovery/incidents`, exception/403 capture middleware |
| Prompt | `app/prompts/interview_evaluation_v1.txt` | versioned evaluation prompt |
| Rubrics | `config/evaluation_rubrics.json` | `RUBRIC-INTERVIEW-DEFAULT` v1 (5 weighted criteria, scale 10) |
| Templates | `config/templates/p4_*.txt` | admin evaluation, onboarding invitation / reminder / reply, admin notice, incident alert |
| Migration | `migrations/0010_phase4.postgres.sql`, `app/db/session.py` (`0010`) | 12 additive tables |
| Tests | `tests/test_phase4_{evaluation,followup,recovery}.py`, `tests/phase4_helpers.py` | spec tests 1–58 + extras |

Existing files changed (all additive):

- `app/db/models.py`: 12 new models.
- `app/config.py`: Phase 4 settings and validation.
- `app/agents/communication.py`:
  - new `PRE_SEND_HOOKS` and `ON_DEAD_HOOKS`;
  - recipient guards for the `EVALUATION` and `INCIDENT` categories;
  - the `CANDIDATE_ONBOARDING` category;
  - attachments can be read from private storage;
  - Phase 4 dead-lettered emails are escalated by Recovery instead of `operator_alert`.
- `app/integrations/llm.py`: `last_error` (`invalid_output` / `unavailable`) and a per-call model override.
- `app/services/approvals.py`: Phase 4 HMAC tokens (`sign_p4_token` / `verify_p4_token`).
- `app/orchestrator.py`:
  - task handlers;
  - rubric seeding;
  - dead-letter → incident;
  - Phase 4 maintenance;
  - heartbeat;
  - DB-outage capture;
  - restart circuit breaker;
  - migration-failure capture.
- `app/agents/pipeline.py`: Phase 4 inbound routing runs before scheduling routing.
- `app/interview/live_interview.py`: queues the evaluation when an interview ends (in a savepoint, so it never blocks the end).
- `app/web.py`: registers the routes and adds `/recovery/` to the RBAC-guarded paths.
- `run.py`: CLI flags.
- `.env.example`: Phase 4 settings.
- `tests/test_phase2_brevo_and_units.py`: the pinned migration list gains `"0010"`, the same way Phase 3 added `"0009"`.

### Flow

1. The interview ends.
2. `EVALUATE_INTERVIEW` task:
   1. Evidence is collected.
   2. Gemini runs with at most 2 attempts.
   3. The output is validated with Pydantic plus deterministic checks.
   4. The criteria are persisted.
3. `GENERATE_EVALUATION_PDF` task:
   1. The PDF is built and stored in private storage.
   2. An `AdminDecisionRequest` is created.
   3. A per-reviewer email is queued with the PDF attached and signed links. It goes through the outbox, and the run becomes `ADMIN_REVIEW_PENDING` only after the outbox confirms delivery.
4. An admin decision arrives via a link POST or an email reply.
5. On `APPROVE_ONBOARDING` with all required details, the `SEND_ONBOARDING_INVITATION` task:
   1. Sends the invitation.
   2. On confirmed send, starts the timer at `EmailOutbox.sent_at`.
   3. Schedules the single reminder.
6. The reply classifier handles responses, or maintenance sends the single reminder at +48 h.
7. With no response 48 h after the reminder, the admin is notified.

Evaluation and PDF are separate tasks. A task's DB transaction rolls back when the handler raises, so a PDF or storage
failure retries **without re-running Gemini**.

---

## 2. Database migrations and state transitions

Migration **0010** (`_m0010_phase4_agents`, plus `migrations/0010_phase4.postgres.sql` for Supabase) creates these tables:

| Table | Key constraints |
|---|---|
| `evaluation_rubrics` | unique `(rubric_id, version)`; approved versions are immutable (content hash) |
| `evaluation_runs` | unique `(interview_session_id, evaluation_version)`; status CHECK; rubric snapshot pinned |
| `evaluation_criteria_results` | unique `(evaluation_run_id, criterion_id)`; assessment CHECK |
| `evaluation_reports` | unique `(evaluation_run_id, report_version)`; `pdf_storage_key`, `pdf_sha256` |
| `admin_decision_requests` | status CHECK; `reminder_count IN (0,1)` |
| `admin_decisions` | decision CHECK; **unique `token_hash`** (single-use links) |
| `onboarding_requests` | state CHECK; **`ck_onboarding_reminder_count CHECK (reminder_count IN (0, 1))`** |
| `onboarding_responses` | unique `email_message_id`; response type CHECK |
| `onboarding_reminders` | **unique `onboarding_request_id`** + unique `idempotency_key` |
| `recovery_incidents`, `recovery_attempts`, `admin_alerts` | severity / status CHECKs; unique `(incident_id, attempt_number)`; unique `(incident_id, escalation_number, recipient)` |

### Evaluation states

`EVALUATION_PENDING → EVIDENCE_COLLECTION_PENDING → EVIDENCE_VALIDATION_PENDING → EVALUATION_IN_PROGRESS →
EVALUATION_VALIDATION_PENDING → EVALUATION_COMPLETED → PDF_GENERATION_PENDING → PDF_GENERATED → ADMIN_EMAIL_PENDING →
ADMIN_EMAIL_SENT → ADMIN_REVIEW_PENDING`.

Alternate paths:

- `EVALUATION_REVIEW_REQUIRED`: the rubric is missing, evidence is incomplete, or the model output is invalid.
- `IN_PROGRESS → EVIDENCE_VALIDATION_PENDING`: Gemini is unavailable; the task retries.

### Onboarding states

`ONBOARDING_APPROVED → ONBOARDING_EMAIL_PENDING → ONBOARDING_EMAIL_SENT → AWAITING_CANDIDATE_RESPONSE → REMINDER_SCHEDULED
→ REMINDER_SENT → NO_RESPONSE_ESCALATED`.

Response states: `CANDIDATE_ACCEPTED`, `CANDIDATE_DECLINED`, `CANDIDATE_QUESTION_PENDING`, `CANDIDATE_CHANGE_REQUESTED`,
`CANDIDATE_WITHDRAWN`, `AWAITING_ADMIN_DECISION`.

Other end states: `ONBOARDING_CLOSED` (revoked, superseded or blocked) and `ONBOARDING_EMAIL_FAILED` (bounce or delivery failure; this is **not** treated as silence).

### Incident states

`INCIDENT_DETECTED → INCIDENT_CLASSIFIED → RECOVERY_IN_PROGRESS → RECOVERY_VERIFICATION_PENDING → RESOLVED`.

If recovery is not possible: `ESCALATION_PENDING → ADMIN_NOTIFIED → ACKNOWLEDGED → RESOLVED/CLOSED`.

### Events

Every step writes a `WorkflowEvent`, an `audit()` row, an activity-log line and a live dashboard status. Events include:

- Evaluation: `EVALUATION_STARTED`, `EVALUATION_COMPLETED`, `EVALUATION_PDF_GENERATED`, `EVALUATION_EMAIL_SENT`, `EVALUATION_REPORT_ACCESSED`.
- Admin decisions: `ADMIN_ONBOARDING_APPROVED`.
- Onboarding: `ONBOARDING_INVITATION_SENT`, `ONBOARDING_RESPONSE_RECEIVED`, `ONBOARDING_REMINDER_SENT`, `ONBOARDING_REMINDER_CANCELLED`, `ONBOARDING_NO_RESPONSE_ESCALATED`.
- Incidents: `INCIDENT_DETECTED`, `INCIDENT_CLASSIFIED`, `RECOVERY_ATTEMPTED`, `RECOVERY_VERIFIED`, `INCIDENT_ESCALATED`, `ADMIN_ALERT_SENT`, `INCIDENT_ACKNOWLEDGED`, `INCIDENT_RESOLVED`.

---

## 3. Gemini model, configuration and prompt versions

- **Prompt:** `interview_evaluation_v1`, from `app/prompts/interview_evaluation_v1.txt`, is stored on every run (`prompt_version`).
- **Model:** `GEMINI_EVALUATION_MODEL`, falling back to `GEMINI_MODEL`. `model_provider` and `model_name` are stored per run.
- **Attempts:** `EVALUATION_MAX_LLM_ATTEMPTS=2` structured-output attempts per task run.
  - `unavailable` raises `GeminiUnavailable`, and the task retries with backoff (no fabricated result).
  - `invalid_output` after the bounded attempts sets `EVALUATION_REVIEW_REQUIRED`, notifies the admin and raises an incident.
- **Validation:** Pydantic `EvaluationOutput`, then `validate_evaluation_output`. It rejects:
  - wrong IDs, rubric or rubric version;
  - criteria that differ from the rubric;
  - evidence references that are not in the evidence package (hallucinated citations);
  - scores out of range or without evidence;
  - a score on `INSUFFICIENT_EVIDENCE`;
  - `CODING_ABILITY` scored without coding;
  - `human_decision_required=false`;
  - protected or irrelevant attributes (age, gender, religion, …).

  Recorded facts (missing evidence, transcript warnings, `INCOMPLETE` coding) are merged from the evidence and are never taken from the model.
- **Without Gemini:**
  - In **simulation** mode only, a deterministic rubric evaluator (`deterministic-rubric-v1`) stands in.
  - In test or production mode, evaluation goes to human review.
- **Rubric pinning:** a rubric version is pinned per interview via the first run's snapshot, so a later rubric change does not alter re-evaluations of that interview.

---

## 4. Evaluation PDF, storage and access control

- The PDF is stored via `app/integrations/storage.py` (local or Supabase private bucket) at
  `evaluations/{session}/evaluation_{run}_v{n}.pdf`, with a SHA-256 hash. It is never publicly linked.
- **Access:**
  - The PDF is attached to the admin email.
  - `/phase4/evaluation/report.pdf?token=` requires a signed, recipient-bound, expiring `VIEW` token issued to an authorized evaluation admin.
  - Responses send `Cache-Control: no-store`.
  - Every access is audited (`EVALUATION_REPORT_ACCESSED`).
- **Recipients:** only addresses that are in **both** `EVALUATION_ADMIN_ALLOWLIST` and `APPROVER_ALLOWLIST` (and, if set, the job's `authorized_reviewers`).
  - A misconfigured recipient raises a `SEV-2 SECURITY` incident and is not sent anything.
  - The outbox also refuses such a recipient (`ValueError`).

---

## 5. Admin approval and onboarding email flow

- Decision links are HMAC-signed (`P4|kind|ref|app|actor|ACTION|version|exp|nonce`), bound to the recipient, the report version and an expiry.
- **GET only shows a confirmation page** (mail scanners prefetch links). The decision is recorded by POST.
- Tokens are single-use: the `admin_decisions.token_hash` column is unique.
- `record_admin_decision` rejects, in order:
  - unknown request or decision (404 / 400);
  - an approver who is not allowlisted or not a reviewer (403, security event);
  - a replayed token (409, security event);
  - an already-decided request (409);
  - an expired request (410);
  - a stale report version (409);
  - a request superseded by a newer evaluation (409);
  - a withdrawn, closed or rejected application (409);
  - approval with missing onboarding details (422, lists the missing fields).
- **Email decisions:**
  - The sender must be allowlisted, pass DKIM/SPF/DMARC when `REQUIRE_SENDER_AUTH=true`, include exactly one valid `EVAL` token issued to that sender, and exactly one `DECISION:` line.
  - Optional `FIELD: value` lines carry onboarding details.
- **Onboarding invitation:**
  - Uses **only** the admin-approved details (`ONBOARDING_REQUIRED_FIELDS`); nothing is invented.
  - Re-validated at send time: feature flag, valid approval, application state, candidate address, newer decisions, complete details.
  - A `PRE_SEND` hook cancels a queued invitation if the approval was revoked or superseded meanwhile.
- **Revisions:** revised terms require a fresh admin approval (`REVISE` link). The new request supersedes the old one, and the old request's reminder is cancelled.
- **Replies:** handled by a rule-based classifier, in priority order: withdrawal > decline > change > question > accept > ambiguous.
  - Questions are answered only from approved details. Salary and other unapproved topics go to the admin.
  - An ambiguous reply gets one clarification, then goes to the admin.
  - Duplicate and stale replies are recorded but never flip a decision.
  - Any response cancels the pending reminder.

---

## 6. Evidence that the reminder count cannot exceed one

Five independent layers:

1. **DB CHECK:** `onboarding_requests.reminder_count IN (0, 1)` (`ck_onboarding_reminder_count`). Setting it to 2 raises `IntegrityError` (`test_29b_database_rejects_a_second_reminder`).
2. **One reminder row per request:** `onboarding_reminders.onboarding_request_id` is UNIQUE. A second row raises `IntegrityError` (same test).
3. **Atomic claim:** `UPDATE onboarding_reminders SET status='SENDING' WHERE status='SCHEDULED'` must affect exactly one row, then `UPDATE onboarding_requests SET reminder_count = reminder_count + 1 WHERE reminder_count = 0` must affect exactly one row. Otherwise nothing is sent (`test_32_reminder_task_delivered_twice_sends_one_email`).
4. **Idempotent outbox key:** `p4-onb-reminder:{onboarding_request_id}`. The `PRE_SEND` hook cancels the reminder if the candidate replied or the request closed before dispatch.
5. **The scheduler only selects `SCHEDULED` reminders.** `test_29_no_response_after_48h_sends_exactly_one_reminder` runs the scheduler at +47 h, +48 h, +49 h, +60 h, +72 h and +95 h. It sends exactly one email, `reminder_count == 1`, and the single reminder row ends as `SENT`.

The 48-hour timer starts at the provider-confirmed `EmailOutbox.sent_at`, not when the approval was given or the email was queued. The no-response escalation runs 48 h after the **reminder's** `sent_at`.

---

## 7. Recovery severity, retry and escalation configuration

### Classification

| Class | Typical signals | Severity |
|---|---|---|
| SECURITY | security-event threshold, unauthorized recipient | SEV-1 / SEV-2 |
| TRANSIENT | timeout, 429 / rate limit, 5xx, unavailable, connection reset | SEV-3 |
| AUTH | `invalid_grant`, 401, expired token | SEV-2 |
| DATA_INTEGRITY | integrity / constraint / inconsistent | SEV-1 / SEV-2 (quarantined) |
| CONFIG | missing configuration, migration failure | SEV-2 / SEV-1 |
| PROCESS | heartbeat lost, restart loop | SEV-2 |
| RESOURCE | low disk | SEV-2 |
| CODE_DEFECT | KeyError, TypeError, RuntimeError, … | SEV-2 |
| UNKNOWN | anything else | SEV-3 |

Severity is never downgraded automatically.

### Safe actions (bounded by `RECOVERY_MAX_ATTEMPTS=3`)

- **Re-queue a dead task:** only for the idempotent task types and only for `TRANSIENT` failures, with two more tries per attempt.
- **Retry the same outbox row:** only after asking the provider `was_sent()`. If the message already left, it is marked delivered and never sent twice.
- **OAuth token refresh.**
- **Wait for a supervisor restart:** for heartbeat loss.

Each action is verified after `RECOVERY_VERIFY_DELAY_SECONDS`, by checking that the task is DONE, the email SENT, the heartbeat fresh, `SELECT 1` succeeds, mail auth is OK, or a storage write/read/delete probe works.

### Never done

The agent never edits code, runs shell or generated commands, drops tables, deletes candidate data, changes hiring, evaluation or onboarding decisions, or bypasses approvals.

### Escalation

- **When:** at `RECOVERY_ALERT_MIN_SEVERITY=SEV-3` or worse. SEV-4 alerts only after `RECOVERY_SEV4_REPEAT_THRESHOLD` repeats.
- **Who:** `RECOVERY_ALERT_EMAILS`, falling back to `OPERATOR_ALERT_EMAIL`.
- **Cooldown:** `RECOVERY_ALERT_COOLDOWN_MINUTES=60`.
- **Confirmed delivery:** the incident becomes `ADMIN_NOTIFIED` only after the outbox confirms delivery.
- **Failed alert delivery:**
  - The alert becomes `FAILED` and the incident stays `ESCALATION_PENDING`.
  - A CRITICAL log line and a non-alertable `ALERT_DELIVERY_FAILED` incident are recorded.
  - Delivery is retried after a short cooldown.
- **Outbound paused:** `FALLBACK_LOGGED`.

### Monitors (each maintenance cycle)

Worker heartbeat, dead-letter growth, outbox backlog, sandbox failures, free disk space, onboarding data consistency,
ended interviews missing a report, the web 5xx rate, the security-event rate, restart loops (circuit breaker) and database outages.

A database outage is persisted after reconnect; the database cannot hold it while it is down, so it is logged at CRITICAL meanwhile.

### Kill switches

- `python run.py --pause-recovery` / `--resume-recovery` stops automatic actions; detection and escalation continue.
- `--reset-restart-circuit`.
- `--pause-outbound` (existing).

---

## 8. Example sanitized admin incident email

Generated by the real code path: a dead evaluation task whose error contained a Gemini API key and a candidate email
address, followed by a recovery attempt that failed verification.

```
Subject: [SEV-3] VTAB Square - Evaluation Agent - task dead lettered - INC-20261208-DE827C78

INCIDENT INC-20261208-DE827C78 (SEV-3) - human attention required

Environment             : simulation
Affected service/agent  : evaluation_agent
Incident type / class   : TASK_DEAD_LETTERED / TRANSIENT
First observed          : 2026-12-08 06:27:06 UTC
Latest occurrence       : 2026-12-08 06:27:06 UTC  (occurrences: 1)
Correlation ID          : -
Affected workflow       : application APP-20261208-7F3E9A12, task #1
Recovery attempts       : 1
Recovery actions        : REQUEUE_IDEMPOTENT_TASK=SUCCEEDED/FAILED
Current impact          : Single workflow affected; fallback/retry in place (recovery failed verification)
Processing paused       : no

Sanitized error summary:
Task EVALUATE_INTERVIEW #1 failed 6 time(s) and was dead-lettered: ReadTimeout: HTTPSConnectionPool(host='generativelanguage.googleapis.com'): read timed out (api_key=[REDACTED] while evaluating k***@example.org

Suggested next diagnostic step:
Check the provider/network status page; the agent retried with backoff. If it persists, verify connectivity and quotas, then use --retry-task / --retry-email.

Activity logs: http://127.0.0.1:8000/activity-logs
Acknowledge this incident: http://127.0.0.1:8000/phase4/incident?token=<signed, recipient-bound, 14-day token>
Human acknowledgement required: yes

Sending this alert does NOT resolve the incident. It stays open until the service is verified healthy or an
authorized owner closes it. No secrets, tokens, resumes or transcripts are included in this message.
```

What redaction covers:

- Removed: API keys (Gemini, Brevo, `sk-`), bearer tokens, `ya29.` OAuth tokens, JWTs, signed tokens, interview and
  recruiter link tokens, long hex strings, PostgreSQL URLs, and `password=`, `secret=` and `token=` values.
- Masked: email addresses, as `k***@domain`.
- Omitted from incident context: keys named `resume`, `transcript`, `body`, `answer` or `code`.

`test_58_sensitive_data_redacted_from_alert_email` checks both the stored incident and the emailed alert.

---

## 9. Tests executed and results

Command (from the project folder):

```powershell
python -m pytest -q
```

Result: **245 passed, 66 skipped, 0 failed** (about 3 min 40 s).

| Spec # | Test |
|---|---|
| 1–6 | `test_phase4_evaluation.py::test_01 … test_06` (all evidence, missing transcript, low confidence, coding included / not applicable / artifact missing) |
| 7–9 | `test_07` (valid Gemini), `test_08[malformed, hallucinated, protected]`, `test_09` (Gemini unavailable → backoff → recovers) |
| 10–12 | `test_10` (rubric missing), `test_11` (rubric pinned; older decision request superseded), `test_12` (duplicate trigger / duplicate task) |
| 13–15 | `test_13` (PDF generation error), `test_14` (storage failure → dead letter → safe requeue → verified), `test_15` (admin email failure never reported as sent) |
| 16–20 | `test_16` (unauthorized recipient), `test_17`/`17b`/`17c` (approve via link, missing details, email reply), `test_18`, `test_19`, `test_20`/`20b` (GET is side-effect free, tampered / forged / expired / replayed links, one reminder then expiry), `test_report_pdf_link_is_private_and_audited` |
| 21–37 | `test_phase4_followup.py::test_21 … test_37`, plus `test_29b` (DB rejects a second reminder), `test_35b` (revoke via signed link), the ambiguous-reply flow and a classification table |
| 38–58 | `test_phase4_recovery.py::test_38 … test_58`, plus the kill switch, incident acknowledgement and listing, and the security-event threshold. Spec 47 (PDF generation error) is covered by evaluation `test_13`. |

---

## 10. Security and privacy considerations

- **No autonomous hiring decisions.** The evaluation is advisory (`human_decision_required` is forced true). The candidate is never contacted about onboarding without an authorized admin's explicit approval.
- **Least privilege.** Evaluation results go only to authorized evaluation admins. Incident alerts go only to configured recovery recipients. Both are enforced again in the outbox.
- Signed, expiring, recipient-bound, **single-use** links. Confirmation pages are side-effect free. Invalid, replayed or unauthorized attempts are counted as security events, and a threshold raises a SEV-1 incident.
- Prompt-injection resistance: candidate content is passed to Gemini as data, every citation must exist in the evidence package, and protected attributes are rejected.
- Alerts and incident records are redacted. Resumes, transcripts and answers are never included.
- Private storage for PDFs. Access is audited and responses use `no-store`.
- The Recovery Agent cannot run commands, edit code, delete data or change decisions. Corrupted data is quarantined (flagged) and escalated, never rewritten.

---

## 11. Known limitations and unresolved issues

- **Gemini:** tested with a fake Gemini client (valid, malformed, hallucinated, protected-attribute and unavailable modes), **not against the live Gemini API**. Validate the prompt with real interviews before production.
- **PostgreSQL migration:** `migrations/0010_phase4.postgres.sql` was generated from the SQLAlchemy models but **not executed against a real PostgreSQL/Supabase database** in this session. The automatic SQLite migration path is tested.
- **Real email:** real Gmail and Brevo delivery, bounces and DKIM/SPF/DMARC were not exercised. Bounces are matched by mailer-daemon/postmaster sender plus the candidate address or message ID in the body.
- **Reply classification** is deterministic and rule-based, deliberately. Unusual phrasings fall back to a clarification, then to the admin.
- **5xx and security counters:** the 5xx counter is in-memory per process. The security-event window is stored in `integration_state`.
- **Restart-loop detection** counts long-running worker starts (`run_forever`). Web-process restarts are not counted.
- **Database outages** are persisted only after reconnect; while the database is down, only CRITICAL logs exist.
- **OAuth refresh** covers the Gmail token file. Brevo uses an API key and has nothing to refresh.
- **Spec table names:** the spec's `common_question_banks` and `proctor_events` tables do not exist. Evidence comes from `SessionQuestionSet`, `InterviewAnswer`, `TranscriptSegment`, `CodingSubmission`, `CodeExecutionRun`, `InterviewAuditEvent` and `InterviewReport`.
- **Environment:**
  - The repository's own `.venv` points to a Python interpreter that no longer exists on this machine; the tests were run in a fresh virtual environment built from `requirements.txt`.
  - The folder is not a git repository, so nothing was committed.

---

## 12. Handoff point for the next phase

Phase 4 ends when either of these happens:

- An onboarding request reaches a terminal or admin-owned state: `CANDIDATE_ACCEPTED`, `CANDIDATE_DECLINED`, `CANDIDATE_WITHDRAWN`, `ONBOARDING_CLOSED`, `NO_RESPONSE_ESCALATED`, `CANDIDATE_QUESTION_PENDING`, `CANDIDATE_CHANGE_REQUESTED` or `AWAITING_ADMIN_DECISION`.
- An evaluation ends in `EVALUATION_REVIEW_REQUIRED`, or a decision request ends `DECLINED` or `EXPIRED`.

A next phase (formal offer / joining) should:

- Start from `onboarding_requests` rows in `CANDIDATE_ACCEPTED`, using `approved_details` and the linked
  `admin_decisions` and `evaluation_runs` as the audited source of truth.
- Treat `NO_RESPONSE_ESCALATED` and the `*_PENDING` / `*_REQUESTED` states as human work queues.
- Reuse `recovery.capture_incident(...)` for its own failures, and `p4_event(...)` for events.

---

## Configuration guide

Minimum for production:

- `EVALUATION_ADMIN_ALLOWLIST`: every address must also be in `APPROVER_ALLOWLIST`.
- `RECOVERY_ALERT_EMAILS`: required in production.
- `GEMINI_API_KEY` and `LLM_ENABLED`: without them, every evaluation goes to human review.
- Check `config/evaluation_rubrics.json` with the hiring owners, and add a new version for any change.

All Phase 4 settings, with defaults, are in `.env.example` under "Phase 4".

CLI:

```powershell
python run.py --evaluate IVW-... [--new-version]
```

```powershell
python run.py --incidents [all]
```

```powershell
python run.py --ack-incident INC-... admin@example.com
```

```powershell
python run.py --pause-recovery
```

```powershell
python run.py --resume-recovery
```

```powershell
python run.py --reset-restart-circuit
```

Web: `/recovery/incidents` (add `?status=all` and/or `&fmt=json`). Decision, report, onboarding-action and incident
pages are reached through the signed links in the emails.
