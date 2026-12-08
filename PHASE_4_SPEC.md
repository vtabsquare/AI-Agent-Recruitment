# VTAB Square -- Autonomous AI Recruitment Agent

## Phase 4: Evaluation Agent, Follow-up Agent and Recovery Agent

### Codex implementation specification

**Prerequisites:** Phase 1 (email intake, resume processing, role-based
screening, `role_kb` and outcome communication), Phase 2
(approval-driven scheduling via `scheduling_requests`, `interviews`,
Google Calendar and `email_outbox`) and Phase 3 (Live Jitsi Meet
interview, Verbal 20s / Coding 40s question banks, live answer/audio/code
capture, sandbox execution, proctoring and initial live/factual PDF
reports) are implemented, tested and approved.

**Phase 4 scope is limited to these three agents:**
1. **Evaluation Agent** --- uses Google Gemini (`app/integrations/llm.py` /
   `google-genai`) to perform holistic, rubric-based evaluation over
   completed Phase 3 interview evidence, persist a validated evaluation
   report PDF in private storage and email it with an approval request
   to the authorized admin.
2. **Follow-up Agent** --- handles the admin-approved onboarding
   invitation, candidate response tracking and **exactly one** reminder
   after 48 hours (two days) if the candidate has not responded.
3. **Recovery Agent** --- monitors application/service failures across
   all phases, attempts bounded safe recovery, verifies health/outcome
   and escalates unresolved bugs, crashes and exceptions to the
   authorized admin by email.

Do not rebuild the previous phases. Reuse existing records and services:
`applications`, `candidates`, `job_openings`, `interview_rounds`,
`interviews`, `interview_sessions`, `common_question_banks`,
`common_question_bank_items`, `interview_answers`, `transcript_segments`,
`coding_submissions`, `code_execution_runs`, `proctor_events`,
`recording_artifacts`, `interview_reports`, `interview_audit_events`,
`email_messages`, `email_outbox`, `agent_tasks`, `approval_requests`,
`workflow_events`, `app/services/role_kb.py`, `app/services/approvals.py`,
`app/services/events_bus.py`, `app/integrations/storage.py` and
`app/orchestrator.py`.

------------------------------------------------------------------------

# 1. Phase 4 objective and boundaries

Phase 4 begins when Phase 3 ends a live interview (`InterviewSession`
reaches `INTERVIEW_COMPLETED` or `REPORT_READY` with
`meeting_status == "LIVE_ENDED"`), all expected artifacts have been
persisted, and the Recruitment Dashboard reflects `"Interview Completed"`
/ `"COMPLETED"`.

The intended flow is:

``` text
Phase 3 live interview completed
(InterviewSession: INTERVIEW_COMPLETED / REPORT_READY, meeting_status: LIVE_ENDED)
        |
        v
Evaluation Agent
        |
        v
Load interview questions (CommonQuestionBankItem), answers (InterviewAnswer),
transcripts (TranscriptSegment), coding submissions/runs, proctor events,
Role KB / approved assessment rubric & existing Phase 3 InterviewReport
        |
        v
Gemini generates rubric-grounded, evidence-backed evaluation (Pydantic JSON)
        |
        v
Generate Phase 4 Evaluation Result PDF (private storage)
        |
        v
Email PDF + summary + secure HMAC approval links to authorized admin
        |
        v
Admin reviews result
        |
        +--> Does not approve onboarding
        |       -> Record decision / request review / close as instructed
        |
        +--> Approves onboarding (with validated onboarding details)
                |
                v
        Follow-up Agent sends onboarding invitation
        to candidate (via email_outbox)
                |
                v
        Wait for candidate response
                |
                +--> Candidate accepts -> record acceptance and notify admin
                |
                +--> Candidate declines/withdraws -> record and notify admin
                |
                +--> Candidate asks question -> answer only from approved
                |    onboarding information or route to admin
                |
                +--> No response after 48 hours (2 days)
                        |
                        v
                Send exactly ONE reminder
                        |
                        v
                Continue waiting
                        |
                        +--> Candidate responds -> process response
                        |
                        +--> Still no response -> notify admin;
                             do not send further reminders automatically

Recovery Agent runs across the application:
detect -> classify -> attempt safe recovery -> verify ->
resolve OR escalate to admin by email.
```

## 1.1 Phase 4 must not do

-   Do not conduct or repeat the interview.
-   Do not schedule or reschedule interviews.
-   Do not generate a Google Meet or Jitsi Meet link.
-   Do not break or bypass existing Phase 3 live per-question scoring,
    `live_report_pdf.py`, or `pdf_report.py`.
-   Do not mutate `Application.state`, `Interview.status`, or
    `InterviewRound.status` to values outside their database
    `CheckConstraint`s unless explicitly added via SQL migrations and
    `app/domain/states.py` (`AppState` + `TRANSITIONS`).
-   Do not make an autonomous final hiring decision.
-   Do not send an onboarding invitation before an authorized admin
    explicitly approves it.
-   Do not send repeated candidate reminders. The onboarding reminder
    limit is **exactly one** reminder, sent after 48 hours (two days)
    without a response.
-   Do not invent salary, start date, benefits, contract terms, work
    location or other onboarding details.
-   Do not let the Recovery Agent silently modify business data or make
    hiring decisions.
-   Do not automatically retry dangerous or non-idempotent actions
    without checking their prior outcome.

------------------------------------------------------------------------

# 2. Architecture

``` text
Completed Phase 3 Interview + Coding Assessment
(InterviewSession: INTERVIEW_COMPLETED / REPORT_READY)
                    |
                    v
             Master Orchestrator
         (app/orchestrator.py + AgentTask)
                    |
          +---------+----------+
          |                    |
          v                    v
    Evaluation Agent      Recovery Agent
          |                    |
          v                    v
    Evidence Collection   Error/Event Detection
  (Answers, Transcripts,   (Web, Worker, Integrations,
   Code Runs, Role KB)      Outbox, DB, Jitsi/Sandbox)
          |                    |
          v                    v
    Gemini Evaluation    Classify + Safe Retry
  (app/integrations/llm)  (Bounded Backoff/Circuit)
          |                    |
          v                    v
    Result PDF           Verify Recovery
  (Private Storage)            |
          |                    v
          v              Resolved? ---- No ----> Admin Escalation Email
    Admin Email                                 (Sanitized Diagnostics)
  (APPROVER_ALLOWLIST +
   HMAC Approval Links)
          |
          v
    Admin Approval
          |
          v
    Follow-up Agent
          |
          v
    Candidate Onboarding Email (email_outbox)
          |
          v
    Wait for Candidate Reply
          |
          +--> Accept / Decline / Question / Change / Withdraw
          |
          +--> No reply after 48 hours (2 days)
                    |
                    v
             Send ONE Reminder
          (reminder_count = 1 max)
                    |
                    v
             Wait for final response
                    |
                    v
             Still no response?
                    |
                    v
             Notify Admin and stop automated reminders
```

## 2.1 Agent responsibilities

| Agent | Responsibility | Authority boundary |
| :--- | :--- | :--- |
| **Evaluation Agent** | Aggregate completed Phase 3 interview evidence, run Gemini rubric evaluation, create result PDF and email it to authorized admin | Recommends; does not approve hiring or onboarding |
| **Follow-up Agent** | Send onboarding invitation after admin approval, track candidate response and send one reminder after 48 hours | Uses only admin-approved onboarding details |
| **Recovery Agent** | Detect failures across the app, attempt bounded safe recovery, verify outcome and email admin when unresolved | No hiring decisions; no unapproved destructive actions or code edits |

The Master Orchestrator (`app/orchestrator.py`) remains responsible for
event routing, context loading, state validation and durable `AgentTask`
execution.

------------------------------------------------------------------------

# 3. Evaluation Agent

## 3.1 Trigger

Start evaluation only when:

-   Phase 3 `InterviewSession.status` is `INTERVIEW_COMPLETED` or
    `REPORT_READY` (or `meeting_status == "LIVE_ENDED"`).
-   Required `InterviewAnswer` / `TranscriptSegment` artifacts are
    persisted or explicitly marked unavailable (e.g., unanswered 20s/40s
    timer expirations recorded by `live_interview.py`).
-   If coding questions were presented in the session, their
    `submitted_code`, `code_evaluation`, `CodingSubmission` and
    `CodeExecutionRun` metadata are persisted or marked incomplete.
-   The `Application`, `JobOpening` and `InterviewRound` can be
    identified.
-   An approved, versioned evaluation rubric exists (loaded from
    `RoleKnowledgeEntry` in `app/services/role_kb.py` or a dedicated
    versioned rubric record).
-   The evaluation has not already been completed for the same
    `interview_session_id` and artifact version.

If required artifacts are missing, do not fabricate an evaluation. Mark
the run incomplete and route it for human review or recovery.

## 3.2 Evidence the agent may use

-   Approved `JobOpening` description and `RoleKnowledgeEntry`
    competencies/weightages (`config/role_knowledge_base.json` /
    `app/services/role_kb.py`).
-   Assigned `CommonQuestionBank` / `CommonQuestionBankItem` (question
    text, `question_mode` `VERBAL` / `CODING`, difficulty, reference
    answer, `expected_key_points`, `coding_spec`) and bank version.
-   `InterviewAnswer` records (`raw_transcript`, `normalized_transcript`,
    `answer_source`, `score_out_of_10`, `semantic_match_pct`,
    `evaluation_result`, `ai_feedback`, `submitted_code`,
    `submitted_language`, `code_evaluation`).
-   `TranscriptSegment` confidence and recognition warnings.
-   `CodingSubmission` and `CodeExecutionRun` sandbox execution metadata
    and test outcomes (`app/interview/sandbox.py`).
-   `ProctorEvent` counts/flags and `InterviewAuditEvent` factual
    session timeline (duration, questions presented vs. answered).
-   Existing Phase 3 `InterviewReport` factual/live metrics.
-   Approved scoring rubric and its version.

Do not use unrelated personal characteristics, protected attributes,
appearance, accent, emotion inference or unsupported assumptions. Do not
treat speech-recognition confidence or connectivity problems as evidence
of low competence.

## 3.3 Gemini evaluation workflow

1.  Load the `Application`, `Candidate`, `JobOpening`, `InterviewRound`
    and `InterviewSession` context.
2.  Load the approved rubric and its version (pinned to the interview).
3.  Retrieve each presented `CommonQuestionBankItem` and its
    corresponding `InterviewAnswer` / `TranscriptSegment` evidence.
4.  Retrieve coding submission and sandbox execution evidence, if
    applicable.
5.  Identify missing, unanswered, or low-confidence evidence.
6.  Send a bounded, structured evaluation request to Google Gemini via
    `app/integrations/llm.py`.
7.  Require structured JSON output validated with Pydantic.
8.  Validate every criterion against the approved rubric.
9.  Check that the evaluation does not include unsupported claims or
    protected/irrelevant attributes.
10. Persist the evaluation output (`evaluation_runs`,
    `evaluation_criteria_results`), model name/version, prompt version,
    rubric version and evidence references.
11. Generate the Phase 4 evaluation PDF from the validated structured
    result (reusing ReportLab/PDF utilities from `app/interview/`).
12. Store the PDF in private storage (`app/integrations/storage.py`).
13. Enqueue the result PDF and summary email via `email_outbox`
    (`app/agents/communication.py`) to the authorized admin/reviewer
    (`APPROVER_ALLOWLIST`).
14. Record email delivery state and audit event (`WorkflowEvent` +
    `events_bus`).

Gemini must not invent evidence, answers, scores, test results or hiring
policy. If the model output is invalid, incomplete or inconsistent,
retry within a bounded limit or mark the evaluation
`EVALUATION_REVIEW_REQUIRED`.

## 3.4 Evaluation report structure

The PDF should contain:

1.  VTAB Square branding and report title.
2.  Candidate name and candidate/application reference (`CAN-...`,
    `APP-...`).
3.  Job title and interview round.
4.  Interview date and session reference (`IVW-...`).
5.  Evaluation rubric name/version.
6.  Executive summary.
7.  Competency-by-competency assessment.
8.  Evidence references/answer excerpts (`ANS-...`, `SUB-...`, `RUN-...`).
9.  Strengths demonstrated.
10. Areas requiring further clarification or development.
11. Coding assessment summary and execution outcomes/limitations, if
    applicable.
12. Missing evidence, unanswered questions and transcript-quality
    warnings.
13. Gemini-generated recommendation, clearly labelled as **Advisory Only
    (Not a Final Hiring Decision)**.
14. Human review and approval section.
15. Report generation timestamp and version.

Do not put private system prompts, API keys, hidden test cases,
confidential internal notes or unrelated candidate information in the
PDF.

## 3.5 Suggested structured output

``` json
{
  "application_id": "APP-...",
  "candidate_id": "CAN-...",
  "interview_session_id": "IVW-...",
  "job_id": "JOB-...",
  "rubric_id": "RUBRIC-...",
  "rubric_version": "v1",
  "overall_summary": "...",
  "criteria": [
    {
      "criterion_id": "TECHNICAL_KNOWLEDGE",
      "criterion_name": "Technical Knowledge",
      "assessment": "MEETS",
      "score": 8.0,
      "evidence_references": ["ANS-..."],
      "reasoning": "Assessment grounded in the recorded answer evidence"
    }
  ],
  "coding_assessment": {
    "included": true,
    "assessment": "MEETS",
    "test_summary": "...",
    "evidence_references": ["ANS-...", "RUN-..."]
  },
  "strengths": [],
  "development_areas": [],
  "missing_evidence": [],
  "transcript_warnings": [],
  "recommendation": "REVIEW_REQUIRED",
  "recommendation_rationale": "...",
  "human_decision_required": true
}
```

Scores should be nullable where the rubric does not define a defensible
score. A recommendation must never be presented as a final hiring
decision.

## 3.6 Evaluation outcomes and exceptions

| Scenario | Required behaviour |
| :--- | :--- |
| All interview artifacts available | Generate evaluation |
| Transcript partially missing | Evaluate only supported evidence and flag missing sections |
| Transcript confidence low | Flag uncertainty; do not infer what candidate said |
| Coding assessment not required | Mark `NOT_APPLICABLE` |
| Coding assessment required but missing | Mark `INCOMPLETE` and escalate/recover |
| Candidate code timed out | Use recorded execution result; do not invent a score |
| Gemini returns malformed JSON | Validate with Pydantic, retry boundedly, then escalate |
| Gemini service unavailable | Retry with backoff; preserve pending `AgentTask` |
| Evaluation rubric missing | Stop and ask admin/owner to configure approved rubric |
| Rubric changed after interview | Use the rubric version pinned to that interview |
| Duplicate evaluation event | Return existing evaluation or create a new version only when explicitly requested |
| PDF generation fails | Retry PDF generation without rerunning Gemini evaluation unnecessarily |
| PDF storage fails | Retry storage; keep evaluation result durable |
| Admin email fails | Retry the same `EmailOutbox` message; do not regenerate the evaluation |
| Admin recipient is unauthorized | Do not send; escalate configuration/security issue |
| Admin requests review | Mark `HUMAN_REVIEW_REQUIRED`; preserve existing report |

## 3.7 Evaluation states

``` text
EVALUATION_PENDING
EVIDENCE_COLLECTION_PENDING
EVIDENCE_VALIDATION_PENDING
EVALUATION_IN_PROGRESS
EVALUATION_VALIDATION_PENDING
EVALUATION_REVIEW_REQUIRED
EVALUATION_COMPLETED
PDF_GENERATION_PENDING
PDF_GENERATED
ADMIN_EMAIL_PENDING
ADMIN_EMAIL_SENT
ADMIN_REVIEW_PENDING
EVALUATION_FAILED
```

------------------------------------------------------------------------

# 4. Admin review and onboarding authorization

## 4.1 Admin result email

Send the PDF and a short email summary via `email_outbox` to the
authorized admin/reviewer (`APPROVER_ALLOWLIST` / job reviewers).
Include:

-   Candidate name and `application_id`.
-   Job title and interview round.
-   Interview completion date.
-   Concise evaluation summary and Phase 3 + Phase 4 scores.
-   Advisory recommendation.
-   Link to the private PDF/report on the Recruitment Dashboard
    (`/dashboard/{application_id}`).
-   Clear action required: approve onboarding, decline onboarding,
    request further review or request clarification.

Reuse `app/services/approvals.py` (`ApprovalRequest` + HMAC-signed
expiring action/review tokens) and verified allowlisted admin email
replies. Validate approver identity, `APPROVER_ALLOWLIST` membership,
`application_id`, report version, expiry and single-use replay
protection.

## 4.2 Admin decision outcomes

| Admin decision | Follow-up |
| :--- | :--- |
| Approves onboarding | Create authorized onboarding communication task |
| Declines onboarding | Record the decision; do not send onboarding invitation |
| Requests further review | Reopen human review task; preserve existing report |
| Requests clarification | Assign clarification task to authorized owner |
| No response | Send admin reminder/escalation according to configurable admin policy; do not contact candidate with onboarding invitation |
| Unauthorized/ambiguous response | Reject and escalate for verification |

The admin's decision is authoritative. Gemini's recommendation must
never substitute for it.

## 4.3 Onboarding details validation

Before sending the onboarding email, verify that all required details
are approved and available. Depending on VTAB Square policy these may
include:

-   Role/title.
-   Proposed start date.
-   Work location or remote arrangement.
-   Reporting manager/contact.
-   Required documents.
-   Onboarding instructions and secure document submission method.
-   Response deadline, if one is approved.
-   Contact details for questions.

If a detail is missing, do not invent it. Ask the admin to
provide/approve the missing information.

------------------------------------------------------------------------

# 5. Follow-up Agent --- onboarding invitation and candidate response

## 5.1 Trigger

The Follow-up Agent starts only after:

-   Admin has explicitly approved onboarding for the correct
    `application_id` and report version.
-   Candidate contact details are validated.
-   Required onboarding details and email template are approved.
-   No newer admin decision has superseded the approval.
-   No withdrawal or closure event exists.

## 5.2 Onboarding email

Send a professional onboarding invitation to the candidate via
`email_outbox` using approved content. The email should include only
confirmed details, next steps, any approved documents/instructions, how
to accept or decline, and a contact path for questions.

Do not describe the candidate as fully onboarded or employed until the
required acceptance and formal company process are complete.

Persist the exact `message_id`, `thread_id`, template version,
recipient, sent timestamp and `onboarding_request_id`.

## 5.3 Candidate response handling

Classify candidate responses (integrating with inbound Gmail /
simulation polling and `app/agents/intent.py`):

-   `ONBOARDING_ACCEPTED`
-   `ONBOARDING_DECLINED`
-   `QUESTION_OR_CLARIFICATION`
-   `REQUESTS_CHANGE`
-   `WITHDRAWAL`
-   `AMBIGUOUS_RESPONSE`
-   `NO_RESPONSE`

Actions:

| Candidate response | Agent action |
| :--- | :--- |
| Accepts onboarding | Record acceptance and notify admin |
| Declines | Record decline and notify admin; stop reminders |
| Asks a question | Answer only from approved onboarding details; otherwise route to admin |
| Requests change to start date/terms | Do not promise changes; ask admin for approval |
| Withdraws | Record withdrawal, stop follow-ups and notify admin |
| Ambiguous response | Ask one clear clarification or route to admin |
| No response after 48 hours (2 days) | Send **exactly one** reminder |
| Still no response after reminder | Notify admin and stop automated reminders |

## 5.4 Exact reminder rule

This is a mandatory business rule:

-   Start the response timer from the successful delivery/accepted-send
    event (`EmailOutbox.sent_at`) for the onboarding invitation, using
    the configured delivery evidence available from the email provider
    (Gmail / Brevo / SMTP / Simulation).
-   If no candidate response is recorded within **48 hours (two days)**,
    send one reminder.
-   The reminder must be idempotent and sent only once for that
    onboarding request.
-   If the candidate responds before the reminder is due, cancel the
    pending reminder task.
-   If the candidate responds after the reminder, process the response
    and stop further reminders.
-   If there is still no response after the single reminder, notify the
    admin and mark the request `AWAITING_ADMIN_DECISION` or
    `NO_RESPONSE_ESCALATED`.
-   Never send a second, third or recurring reminder automatically.
-   If email delivery failed or bounced, do not treat that as candidate
    silence; escalate the delivery failure to admin.

Suggested reminder text:

> We are following up on the onboarding invitation previously sent to
> you. Please let us know whether you would like to proceed or if you
> have any questions. If you have already responded, please disregard
> this reminder.

## 5.5 Follow-up states

``` text
ONBOARDING_APPROVAL_PENDING
ONBOARDING_APPROVED
ONBOARDING_EMAIL_PENDING
ONBOARDING_EMAIL_SENT
AWAITING_CANDIDATE_RESPONSE
REMINDER_SCHEDULED
REMINDER_SENT
CANDIDATE_ACCEPTED
CANDIDATE_DECLINED
CANDIDATE_QUESTION_PENDING
CANDIDATE_CHANGE_REQUESTED
CANDIDATE_WITHDRAWN
NO_RESPONSE_ESCALATED
AWAITING_ADMIN_DECISION
ONBOARDING_CLOSED
ONBOARDING_EMAIL_FAILED
```

Persist a `reminder_count` constrained by a database `CheckConstraint`
to `0` or `1` (`reminder_count IN (0, 1)`) for each onboarding request,
plus `reminder_due_at`, `reminder_sent_at`, an idempotency key in
`onboarding_reminders` (unique per `onboarding_request_id`), and the
associated `EmailOutbox` / message ID. Enforce the one-reminder rule at
the database level, not only via prompt instructions.

## 5.6 Follow-up scenarios

1.  Candidate accepts immediately.
2.  Candidate declines immediately.
3.  Candidate asks about start date.
4.  Candidate asks about salary or benefits not present in approved
    details.
5.  Candidate requests a start-date change.
6.  Candidate withdraws after receiving the invitation.
7.  Candidate replies before the 48-hour reminder.
8.  Candidate does not reply for 48 hours; one reminder is sent.
9.  Candidate replies after the reminder.
10. Candidate still does not reply after the reminder.
11. Candidate email bounces.
12. Outbound email provider fails.
13. Duplicate candidate reply is received.
14. Candidate replies in a different email thread.
15. Admin revokes onboarding approval before invitation is sent.
16. Admin changes onboarding details after invitation.
17. A stale reply arrives after the request is closed.
18. Candidate sends an ambiguous acceptance.

For changed terms, require fresh admin approval before sending revised
terms. Never treat a candidate question as acceptance.

------------------------------------------------------------------------

# 6. Recovery Agent --- application-wide failure detection and admin escalation

## 6.1 Purpose

The Recovery Agent operates across the recruitment application, not only
within Phase 4. It detects application/service errors, classifies them,
attempts safe recovery where appropriate, verifies whether recovery
succeeded and escalates unresolved issues to the authorized
admin/technical owner by email.

It must not pretend that it can repair every software bug autonomously.
It can recover known transient failures and gather diagnostic evidence.
Code defects, repeated crashes, data corruption, security incidents and
unknown failures must be escalated rather than patched blindly in
production.

## 6.2 Events monitored

-   Unhandled FastAPI / web application exceptions (`app/web.py`,
    `app/interview/live_routes.py`).
-   Backend/API crashes and worker termination (`run.py`,
    `app/orchestrator.py`).
-   Worker heartbeat loss.
-   Repeated `AgentTask` failures and dead-lettered tasks (`DEAD`).
-   Gmail, Brevo, SMTP, Gemini (`google-genai`), Jitsi, Google Calendar,
    local/object storage (`app/integrations/storage.py`) or email
    outbox outages.
-   SQLite / PostgreSQL database connection and migration failures.
-   Failed document parsing/OCR tasks (`app/documents/processing.py`,
    `app/integrations/ocr_scan.py`).
-   Failed evaluation/PDF generation (`live_report_pdf.py`,
    `pdf_report.py`, Phase 4 evaluation PDF).
-   Failed `EmailOutbox` delivery (`FAILED` / `DEAD`).
-   Failed onboarding reminder task.
-   Coding sandbox (`app/interview/sandbox.py`) failures and resource
    exhaustion.
-   Invalid state transitions (`WorkflowEvent` / `TRANSITIONS` /
    `INTERVIEW_TRANSITIONS`).
-   Queue backlog and dead-letter growth.
-   Repeated timeout/rate-limit errors.
-   Unexpected process restarts.
-   Storage capacity or configured resource thresholds.
-   Authentication/OAuth token expiry (`secrets/token.json`,
    `secrets/calendar_token.json`).
-   Suspected unauthorized access or security events (e.g., invalid HMAC
    tokens, repeated 403s on live interview endpoints).

Collect structured logs (`app/logging_setup.py`), error IDs, correlation
IDs, service/agent name, timestamp, mode/environment (`simulation`,
`test`, `production`), affected `application_id` / `session_id` /
`task_id` and safe diagnostic context. Do not include passwords, OAuth
tokens, API keys, full resume text, full candidate transcripts or other
unnecessary personal data in alert emails.

## 6.3 Recovery workflow

``` text
Application / Worker / Integration emits error
                    |
                    v
              Capture error event
                    |
                    v
       Classify severity and failure type
                    |
                    v
       Is this a known safe transient error?
              /                 \
            Yes                  No
             |                    |
             v                    v
      Retry with bounded      Preserve state,
      backoff and jitter      stop unsafe action
             |                    |
             v                    |
       Verify operation            |
          /       \                |
       Fixed     Still failing     |
         |            |            |
         v            v            v
   Mark resolved   Escalate to authorized admin
                        |
                        v
             Send diagnostic alert email
                        |
                        v
             Record acknowledgement/status
                        |
                        v
             Keep incident open until resolved
```

## 6.4 Safe automatic recovery examples

| Failure | Safe action |
| :--- | :--- |
| Temporary network timeout | Retry with bounded exponential backoff |
| Provider rate limit | Respect `Retry-After` and retry within limits |
| Expired OAuth token with refresh token | Attempt authorized token refresh |
| Worker unexpectedly exits | Supervisor restarts worker; verify health |
| Duplicate task delivery | Idempotency check and return existing result |
| PDF generation transient failure | Retry from persisted evaluation data |
| Email provider temporary failure | Retry same `EmailOutbox` row, not a new message |
| Database connection interruption | Reconnect and resume from durable `AgentTask` state |
| Jitsi/sandbox provider outage | Pause affected session/task and escalate if beyond threshold |
| Corrupted or invalid data | Do not auto-rewrite; quarantine and escalate |
| Code exception or unknown bug | Capture sanitized stack trace and context; escalate |
| Repeated process crash | Stop restart loop after configured threshold and escalate |
| Suspected security incident | Stop affected action, preserve evidence and alert security/admin |

Recovery retries must be bounded, observable and idempotent. Do not
automatically retry actions such as sending an email, creating a
calendar event or changing an application decision until the system
checks whether the original side effect already happened.

## 6.5 Severity levels

| Severity | Example | Behaviour |
| :--- | :--- | :--- |
| **SEV-1 Critical** | Production application unavailable, data integrity risk, suspected compromise | Immediate admin/technical owner email; pause affected unsafe operations |
| **SEV-2 High** | Core agent repeatedly failing, major provider outage | Escalate promptly after bounded recovery |
| **SEV-3 Medium** | Single workflow/task failing with safe fallback | Retry, monitor and notify if unresolved |
| **SEV-4 Low** | Recoverable isolated warning | Log and aggregate; alert only if repeated or policy threshold reached |

Thresholds and recipient lists must be configurable in `app/config.py`
(`.env`).

## 6.6 Admin escalation email

For unresolved incidents, send an email containing:

-   Severity and incident ID (`INC-...`).
-   Environment (`simulation` / `test` / `production`).
-   Affected service/agent.
-   First observed and latest occurrence timestamps.
-   Short sanitized error summary.
-   Correlation ID and affected workflow reference.
-   Number of retry attempts and recovery actions.
-   Current impact and whether processing is paused.
-   Suggested next diagnostic step.
-   Link to authorized dashboard/activity logs (`/activity-logs`), if
    available.
-   Whether human acknowledgement is required.

Never email secrets, access tokens, full candidate resumes, full
transcripts or raw sensitive payloads.

Example subject:

`[SEV-2] VTAB Square – Evaluation Agent repeatedly failing – INC-12345`

## 6.7 Recovery incident lifecycle

``` text
INCIDENT_DETECTED
INCIDENT_CLASSIFIED
RECOVERY_IN_PROGRESS
RECOVERY_VERIFICATION_PENDING
RECOVERED
ESCALATION_PENDING
ADMIN_NOTIFIED
ACKNOWLEDGED
RESOLUTION_IN_PROGRESS
RESOLVED
CLOSED
```

An incident remains open until the service is verified healthy or an
authorized owner closes it. Sending an alert email does not mean the
issue is resolved.

## 6.8 Recovery Agent safety boundaries

-   Do not edit source code or deploy unreviewed patches autonomously.
-   Do not run arbitrary shell commands generated by Gemini.
-   Do not drop/recreate databases or tables.
-   Do not delete candidate records, resumes, transcripts or interview
    artifacts to "fix" errors.
-   Do not change hiring, evaluation or onboarding decisions.
-   Do not bypass approval, authentication or access controls.
-   Do not repeatedly restart a crashing process without a restart
    limit/circuit breaker.
-   Do not include sensitive payloads in admin email.
-   Do not close an incident merely because a retry was attempted;
    verify health and outcome.
-   Require authorized human action for destructive recovery,
    migrations, credential changes or production deployment.

## 6.9 Recovery scenarios

1.  FastAPI application crashes.
2.  Background worker crashes.
3.  Worker heartbeat is missing.
4.  Gemini API unavailable.
5.  Gmail API unavailable or OAuth expires.
6.  Jitsi service unavailable.
7.  SQLite / PostgreSQL database connection fails.
8.  Storage (`app/integrations/storage.py`) upload fails.
9.  PDF generation fails.
10. Email provider (Gmail / Brevo / SMTP) rejects or bounces message.
11. `AgentTask` repeatedly fails.
12. Duplicate task/event arrives.
13. Database migration fails.
14. Invalid workflow state is detected.
15. Sandbox service (`app/interview/sandbox.py`) crashes.
16. Sandbox resource threshold is exceeded.
17. Configuration/environment variable is missing.
18. Repeated restart loop occurs.
19. Unexpected 5xx errors increase above threshold.
20. Suspected unauthorized access/security event occurs.
21. Data corruption or inconsistent records are detected.
22. A recovery action fails verification.
23. Admin alert email itself fails.
24. Multiple services fail simultaneously.

If the alert email channel is unavailable, persist the incident, retry
the alert through the configured fallback channel if one exists, and
expose the incident in logs/monitoring (`/activity-logs`). Do not
silently mark it as notified.

------------------------------------------------------------------------

# 7. Phase 4 data model

Reuse existing tables (`applications`, `candidates`, `job_openings`,
`interview_rounds`, `interviews`, `interview_sessions`,
`interview_answers`, `transcript_segments`, `coding_submissions`,
`code_execution_runs`, `interview_reports`, `approval_requests`,
`email_messages`, `email_outbox`, `agent_tasks`, `workflow_events`).
Add or extend in `app/db/models.py` and `migrations/`:

| Table | Purpose |
| :--- | :--- |
| `evaluation_runs` | Evaluation version, model/prompt/rubric versions, state and timestamps |
| `evaluation_criteria_results` | Per-criterion assessment and evidence references |
| `evaluation_reports` | Structured result, PDF storage reference and version |
| `admin_decision_requests` | Admin review/approval request, token hash and expiry (or extends `approval_requests`) |
| `admin_decisions` | Authorized decision, approver, timestamp and report version |
| `onboarding_requests` | Approved onboarding details, state, `reminder_count` (`CheckConstraint IN (0, 1)`) and candidate response deadline |
| `onboarding_responses` | Candidate acceptance/decline/question/change/withdrawal response |
| `onboarding_reminders` | Due time, sent state and message ID; unique constraint per `onboarding_request_id` enforcing max one |
| `recovery_incidents` | Incident type, severity, status, service and correlation ID |
| `recovery_attempts` | Attempt number, action, result and verification |
| `admin_alerts` | Alert email status, recipient, message ID and acknowledgement |

All records must reference the relevant `application_id` and, where
applicable, `interview_session_id`, `evaluation_run_id`,
`onboarding_request_id` or `incident_id`.

------------------------------------------------------------------------

# 8. Events and orchestration

Suggested events (persisted via `WorkflowEvent` / `events_bus` and
dispatched via `app/orchestrator.py`):

### Evaluation

-   `INTERVIEW_COMPLETED`
-   `EVALUATION_REQUESTED`
-   `EVALUATION_STARTED`
-   `EVALUATION_COMPLETED`
-   `EVALUATION_REVIEW_REQUIRED`
-   `EVALUATION_PDF_GENERATED`
-   `EVALUATION_EMAIL_SENT`
-   `ADMIN_ONBOARDING_APPROVED`
-   `ADMIN_ONBOARDING_DECLINED`

### Follow-up

-   `ONBOARDING_INVITATION_REQUESTED`
-   `ONBOARDING_INVITATION_SENT`
-   `ONBOARDING_RESPONSE_RECEIVED`
-   `ONBOARDING_ACCEPTED`
-   `ONBOARDING_DECLINED`
-   `ONBOARDING_CHANGE_REQUESTED`
-   `ONBOARDING_REMINDER_DUE`
-   `ONBOARDING_REMINDER_SENT`
-   `ONBOARDING_NO_RESPONSE_ESCALATED`

### Recovery

-   `INCIDENT_DETECTED`
-   `INCIDENT_CLASSIFIED`
-   `RECOVERY_ATTEMPTED`
-   `RECOVERY_VERIFIED`
-   `INCIDENT_ESCALATED`
-   `ADMIN_ALERT_SENT`
-   `INCIDENT_ACKNOWLEDGED`
-   `INCIDENT_RESOLVED`

The Orchestrator must route events idempotently and persist state before
scheduling follow-up work.

------------------------------------------------------------------------

# 9. APIs and restricted tool boundaries

Illustrative service interfaces:

``` python
get_completed_interview_evidence(interview_session_id)
get_approved_evaluation_rubric(job_id, interview_round_id)
run_gemini_evaluation(evaluation_run_id)
validate_evaluation_output(evaluation_run_id, output)
generate_evaluation_pdf(evaluation_run_id)
send_evaluation_to_admin(evaluation_run_id, admin_id)
record_admin_decision(decision_request_id, approver_id, decision)

create_onboarding_request(application_id, approved_details, admin_decision_id)
send_onboarding_invitation(onboarding_request_id)
classify_onboarding_reply(email_message_id)
record_onboarding_response(onboarding_request_id, response)
schedule_single_onboarding_reminder(onboarding_request_id, due_at)
send_onboarding_reminder(onboarding_request_id)
notify_admin_no_onboarding_response(onboarding_request_id)

capture_incident(error_event)
classify_incident(incident_id)
attempt_safe_recovery(incident_id)
verify_recovery(incident_id)
escalate_incident_to_admin(incident_id)
record_admin_incident_acknowledgement(incident_id, admin_id)
```

Gemini must not receive unrestricted database, filesystem, email or
infrastructure tools. Every tool action must be validated by
deterministic backend code.

------------------------------------------------------------------------

# 10. Security and privacy

-   Use server-side Gemini credentials (`GEMINI_API_KEY` in `.env`) and
    restricted service identities.
-   Use private storage (`app/integrations/storage.py`) and expiring
    signed/authenticated dashboard routes for result PDFs.
-   Ensure admins can access only candidates/applications within their
    authorization (`APPROVER_ALLOWLIST`).
-   Validate approver identity and report version.
-   Protect approval links against expiry, replay and guessing via
    `app/services/approvals.py`.
-   Sanitize PDF content and email HTML.
-   Avoid exposing hidden assessment tests or other candidates' data.
-   Encrypt candidate evaluation artifacts at rest (where configured) and
    in transit.
-   Apply documented retention and deletion policies.
-   Restrict incident logs and redact secrets/PII.
-   Audit every evaluation report access, admin decision, onboarding
    email and recovery action.
-   Do not use Gemini-generated content as a command to modify
    infrastructure.
-   Respect the existing global outbound email kill switch
    (`--pause-outbound` / `--resume-outbound`) and add a kill switch for
    automated recovery actions.

------------------------------------------------------------------------

# 11. Testing and acceptance criteria

## 11.1 Evaluation Agent tests

1.  Completed interview with all evidence.
2.  Missing transcript segment.
3.  Low-confidence transcript.
4.  Coding assessment included.
5.  Coding assessment not applicable.
6.  Coding assessment artifact missing.
7.  Gemini returns valid structured output.
8.  Gemini returns malformed output.
9.  Gemini service is unavailable.
10. Evaluation rubric missing.
11. Rubric version differs from current job rubric.
12. Duplicate evaluation trigger.
13. PDF generation fails.
14. PDF storage fails.
15. Admin email fails.
16. Unauthorized admin recipient.
17. Admin approves onboarding.
18. Admin declines onboarding.
19. Admin requests further review.
20. Expired/replayed/unauthorized admin approval.

## 11.2 Follow-up Agent tests

21. Admin approval triggers onboarding invitation.
22. No admin approval means no candidate onboarding email.
23. Candidate accepts immediately.
24. Candidate declines.
25. Candidate asks a question.
26. Candidate requests a change to start date/terms.
27. Candidate withdraws.
28. Candidate responds before 48 hours and reminder is cancelled.
29. No response after 48 hours triggers exactly one reminder.
30. Candidate responds after the reminder.
31. Candidate remains silent after the reminder; admin is notified and
    no second reminder is sent.
32. Reminder task is delivered twice; only one email is sent.
33. Candidate email bounces.
34. Onboarding email delivery fails.
35. Admin revokes approval before the email is sent.
36. Admin changes terms after invitation.
37. Candidate sends duplicate or stale response.

## 11.3 Recovery Agent tests

38. FastAPI crash/restart.
39. Worker crash/heartbeat loss.
40. Temporary network timeout.
41. Provider rate limit.
42. OAuth refresh succeeds/fails.
43. Database outage.
44. Storage outage.
45. Gemini outage.
46. Email provider outage.
47. PDF generation error.
48. Repeated task failure/dead-letter.
49. Duplicate event delivery.
50. Database migration failure.
51. Sandbox/Jitsi integration outage.
52. Repeated restart loop and circuit breaker.
53. Data corruption is detected and not auto-deleted.
54. Unknown bug is escalated without executing generated shell commands.
55. Admin alert delivery failure.
56. Recovery succeeds and health verification passes.
57. Recovery fails and admin escalation is sent.
58. Sensitive data is redacted from alert email.

*(All existing Phase 1, Phase 2, Phase 3 and Live Jitsi tests must
continue to pass with zero regressions.)*

## 11.4 Phase 4 acceptance criteria

Phase 4 is complete only when:

-   Gemini evaluates completed interview evidence against the correct
    approved rubric.
-   Evaluation output is validated and persisted with evidence/version
    references.
-   A PDF result report is generated and stored privately.
-   The report is emailed to the correct authorized admin.
-   No candidate onboarding invitation is sent without explicit admin
    approval.
-   Candidate onboarding email contains only approved details.
-   Candidate response is tracked correctly.
-   Exactly one reminder is sent after 48 hours without a response.
-   If there is still no response after the reminder, the admin is
    notified and automated reminders stop.
-   Candidate accept/decline/change/withdrawal outcomes are recorded and
    routed correctly.
-   Recovery Agent detects failures, performs only bounded safe
    recovery, verifies results and emails admin for unresolved
    incidents.
-   Recovery does not make hiring decisions, modify source code or
    perform destructive production operations.
-   Duplicate events and retries do not create duplicate PDFs,
    onboarding emails, reminders or admin alerts.
-   Critical tests pass and no unresolved critical/high-severity defects
    remain.

------------------------------------------------------------------------

# 12. Codex implementation instructions

## Before coding

1.  Inspect the completed Phase 1, Phase 2, Phase 3 and Live Jitsi
    repository implementation (`app/interview/live_interview.py`,
    `live_evaluator.py`, `live_report_pdf.py`, `pdf_report.py`,
    `app/services/role_kb.py`, `app/services/approvals.py`,
    `app/orchestrator.py`).
2.  Confirm interview answers, transcripts, coding submissions and test
    results are persisted and accessible through authorized services.
3.  Map existing event, `EmailOutbox`, `storage.py`, audit and
    `AgentTask` infrastructure.
4.  Reuse existing tables and services where possible; create SQL
    migrations in `migrations/` (plus `app/db/models.py` /
    `app/db/session.py` SQLite sync) only for missing Phase 4
    capabilities.
5.  Identify the authorized admin/reviewer source of truth
    (`APPROVER_ALLOWLIST` and `JobOpening.reviewers`).
6.  Confirm approved evaluation rubrics (`role_kb.py`) and onboarding
    email templates exist.
7.  Confirm email provider (`EmailOutbox` + Gmail / Brevo / SMTP)
    supports reliable outbox/retry and message/thread tracking.
8.  Do not alter prior phase behaviour unnecessarily.

## Implementation order

1.  Phase 4 event contracts and state transitions (preserving existing
    `CheckConstraint`s).
2.  Evaluation evidence retrieval and rubric loading (`RoleKnowledgeEntry`
    + Phase 3 `InterviewSession` artifacts).
3.  Gemini structured evaluation and Pydantic validation
    (`app/integrations/llm.py`).
4.  PDF report generation and private storage (`app/integrations/storage.py`).
5.  Admin result email and secure HMAC approval workflow
    (`app/services/approvals.py`).
6.  Onboarding details validation.
7.  Follow-up Agent onboarding email (`email_outbox`).
8.  Candidate reply classification and response persistence.
9.  Exactly-one reminder scheduler at 48 hours (`reminder_count` 0/1
    constraint).
10. Recovery Agent error/event intake and severity classification.
11. Safe retry, verification, circuit breaker and dead-letter handling.
12. Admin incident email and acknowledgement tracking.
13. End-to-end tests, audit review and documentation.

## Operating modes

``` bash
python run.py --mode simulation
python run.py --mode test
python run.py --mode production
```

-   **Simulation:** Synthetic interview artifacts, mocked Gemini/email
    and simulated clock; no real candidate messages.
-   **Test:** Test model/provider credentials, restricted test
    recipients and test storage.
-   **Production:** Approved rubric/templates, authorized admin list,
    configured retention, monitoring and global kill switches
    (`--pause-outbound` / `--resume-outbound`).

## Phase gate

-   Implement only the three Phase 4 agents: Evaluation, Follow-up and
    Recovery.
-   Do not implement a new interview, scheduling or coding engine.
-   Demonstrate evaluation PDF generation and admin delivery.
-   Demonstrate admin approval gating before onboarding.
-   Demonstrate candidate response handling and exactly one reminder at
    48 hours.
-   Demonstrate unresolved application failure escalation by email.
-   Demonstrate safe recovery without destructive autonomous changes.
-   Provide test results, migration summary, configuration guide and
    known limitations.

## Required Codex completion report

1.  Implemented modules and repository structure.
2.  Database migrations and event/state transitions.
3.  Gemini model/configuration and prompt versions.
4.  Evaluation PDF example and storage/access controls.
5.  Admin approval and onboarding email flow.
6.  Evidence that reminder count cannot exceed one.
7.  Recovery severity/retry/escalation configuration.
8.  Example sanitized admin incident email.
9.  Tests executed and pass/fail results.
10. Security/privacy considerations.
11. Known limitations and unresolved issues.
12. Exact handoff point for the next phase.

------------------------------------------------------------------------

# 13. Final expected outcome

After Phase 4, a completed Phase 3 interview is evaluated by the
Gemini-powered Evaluation Agent using the approved rubric and recorded
evidence. A validated result PDF is generated and emailed to the
authorized admin. Only after the admin approves onboarding does the
Follow-up Agent email the candidate. The system waits for a response
and, if none arrives within two days (48 hours), sends exactly one
reminder. If the candidate remains unresponsive, the admin is notified
and automated reminders stop.

The Recovery Agent monitors the application for crashes, bugs, failed
tasks and integration exceptions. It performs bounded, safe recovery
where possible, verifies whether the issue is resolved and escalates
unresolved incidents to the admin by email with sanitized diagnostic
details.

**Phase 4 ends with an admin-reviewed evaluation outcome, onboarding
response tracking and an operational recovery/escalation mechanism. It
does not autonomously finalize employment or make an unapproved hiring
decision.**
