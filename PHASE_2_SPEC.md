# VTAB Square – Autonomous AI Recruitment Agent
## Phase 2: Complete Approval-Driven Scheduling Agent
### Codex implementation specification

**Prerequisite:** Phase 1 must be implemented, tested, reviewed and approved before this phase begins. Reuse Phase 1's candidate, application, event, communication (`EmailOutbox`, `mail_base.py`), persistence, real-time logging (`emit_activity`), live SSE event bus (`events_bus.py`), and audit infrastructure. Do not rebuild those components.

### Phase 1 Baseline Alignment (Current Codebase State)
- **Automated Screening Entry**: Phase 1 no longer triggers manual approver emails (`approval_request`) or `APPROVAL_PENDING` for screening results. `evaluate_role_kb()` (`app/agents/screening.py`) and `handle_screen()` (`app/agents/pipeline.py`) automatically resolve screening outcomes:
  - **80%–100% (`Perfect Match`)**: Auto-accepted → `SHORTLIST_APPROVED` → candidate shortlist email → `SHORTLISTED_AWAITING_SCHEDULING`.
  - **60%–79% (`Partial Match`)**: Auto-accepted → `SHORTLIST_APPROVED` → candidate shortlist email → `SHORTLISTED_AWAITING_SCHEDULING`.
  - **Below 60% (`No Match`)**: Auto-rejected → `REJECTION_APPROVED` → candidate rejection email → `REJECTED`.
  - **Unreadable / Security-Flagged**: Held at `SCREENING_REVIEW` (`Manual Review Required`, no approver email sent).
- **Automatic Gmail Inbox Monitoring**: Inbound monitoring uses normal Gmail Inbox polling (`newer_than:1d` + `history.list(labelId="INBOX")`) with metadata-level filtering (`should_fetch`)—no manual Gmail label (`RESUME_TO_PROCESS`) is required.
- **Email Delivery Provider (Brevo + Gmail)**: Outbound transactional emails (scheduling requests, candidate slot offers, confirmations, reminders, and Phase 1 outcome emails) support **Brevo Transactional Email API** (`BREVO_API_KEY`) behind the `MailProvider` / outbox delivery interface, while preserving Gmail API for inbound mailbox monitoring and thread-aware fallback.
- **Real-Time Observability**: All scheduling state changes, emails, and calendar actions must emit standardized terminal logs (`emit_activity`) and live SSE dashboard events (`publish_status` / `unified_status`) for `app/web.py` (`/dashboard`, `/events/stream`, `/admin/logs`).

# PHASE 2 --- COMPLETE APPROVAL-DRIVEN SCHEDULING AGENT

## 8. Phase 2 objective and entry conditions

Implement the complete Scheduling Agent. **The admin/interviewer must
provide and approve availability before any slots are offered to the
candidate. Every candidate reschedule must trigger a fresh admin
availability request and approval.**

*(Note: While Phase 1 resume screening is fully automated by score without
approver emails, Phase 2 interview scheduling remains strictly
approval-driven—admin/interviewer availability approval is mandatory before
offering any interview slots to a candidate.)*

Phase 2 ends when the interview is booked, the Google Calendar event and
Google Meet link are verified, and invitations are sent to the candidate
and required interviewer/admin, or the scheduling workflow is safely
closed/escalated. Conducting the actual interview and evaluating
interview answers are later phases.

Start only when the application is in `SHORTLISTED_AWAITING_SCHEDULING`
(reached via Phase 1 automatic acceptance for 60%–100% scores or via
authorized recruiter decision in the web dashboard), the job is
active, the admin/interviewer is assigned, interview
duration/type/timezone/policy are configured, the candidate contact is
verified, and no active scheduling request exists for the same round.

## 9. Primary scheduling flow

``` text
SHORTLISTED_AWAITING_SCHEDULING
  -> Create scheduling request
  -> Email ADMIN asking for availability (via Brevo / configured mail provider)
  -> Wait for ADMIN response (via Gmail Inbox monitoring)
       -> No response: reminders -> alternate admin/escalation
       -> Declines/unavailable: request alternatives / alternate admin / hold
       -> Provides slots: validate and record admin-approved slots
  -> Send ONLY approved slots to CANDIDATE (via Brevo / configured mail provider)
  -> Wait for CANDIDATE response
       -> ACCEPT:
            validate exact offered slot and expiry
            recheck calendar availability
            create Google Calendar event
            generate and verify Google Meet link
            invite candidate + admin/interviewer
            persist booking and schedule reminders
            -> INTERVIEW_SCHEDULED
       -> RESCHEDULE:
            capture candidate preferred date/time/range/timezone
            create a NEW scheduling attempt
            ask ADMIN for availability AGAIN
            admin approves or suggests alternatives
            send revised approved slots to candidate
            repeat candidate response loop
       -> REJECT:
            close scheduling flow, record reason if supplied,
            notify recruitment owner; do not automatically reject job application
       -> NO RESPONSE:
            reminders -> escalate or policy-defined closure
       -> WITHDRAW:
            close application workflow, cancel relevant booked events,
            stop reminders and notify admin
       -> QUERY / AMBIGUOUS:
            answer from approved context or ask clarification
```

## 10. Scheduling Agent responsibilities

-   Understand admin and candidate scheduling emails.
-   Identify candidate, application, interview round and active
    scheduling request.
-   Request admin availability and parse exact slots/timezones.
-   Ask clarification for ambiguous availability.
-   Validate admin approval and calendar constraints.
-   Offer only approved slots to candidates.
-   Interpret accept, reschedule, reject, withdraw, query, ambiguous
    response and no response.
-   Capture candidate preferred date/time during rescheduling.
-   Ask admin for availability again for every rescheduling attempt.
-   Revalidate a selected slot immediately before booking.
-   Create/update/cancel Calendar events and generate Google Meet links.
-   Send confirmations, invitations and reminders via the configured
    outbound email provider (Brevo API or Gmail).
-   Maintain attempt history, audit trail, real-time terminal logs
    (`emit_activity`), and live web dashboard SSE status (`publish_status`).
-   Recover from partial failures without duplicate events/emails.

## 11. Admin availability workflow

Initial admin email must include candidate/application reference, role,
interview round/type, duration, buffer, requested date window,
candidate/company timezone, constraints and clear instructions to
provide exact dates, start/end times and timezone.

Admin response outcomes:

  -----------------------------------------------------------------------
  Admin response                      Agent action
  ----------------------------------- -----------------------------------
  Approves one slot                   Validate and offer it

  Approves multiple slots             Validate and offer all approved
                                      options

  Suggests alternatives               Validate and use approved
                                      alternatives

  Declines all options                Ask for alternatives or alternate
                                      admin

  Unavailable                         Request another date window or
                                      authorized alternate

  No response                         Remind, then escalate/alternate
                                      admin

  Vague date/time                     Ask for exact date/time/timezone

  Conflicting slots                   Ask for clarification

  Withdraws prior approval            Invalidate affected unbooked slots
                                      and notify candidate

  Changes duration                    Recalculate and request approval if
                                      needed

  Requests new interviewer            Verify reassignment and collect
                                      availability again
  -----------------------------------------------------------------------

Only an authorized admin can approve availability. Candidate email must
never count as admin approval.

## 12. Candidate slot offer and response handling

After admin approval, email the candidate only approved and still-valid
slots. Include timezone, duration, interview type, response
deadline/expiry and instructions. Do not reveal private admin calendar
details. Persist the exact offered slot IDs and expiry.

Classify candidate replies as:

`ACCEPT_SLOT`, `RESCHEDULE_REQUEST`, `REJECT_ALL_SLOTS`,
`WITHDRAW_APPLICATION`, `ASK_QUESTION`, `REQUEST_CLARIFICATION`,
`NO_RESPONSE`, `AMBIGUOUS_RESPONSE`, `UNRELATED_MESSAGE`.

AI may classify intent, but deterministic code must ensure the selected
slot belongs to the current unexpired approved offer.

## 13. Candidate acceptance path

1.  Identify exact approved slot and current request.
2.  Confirm acceptance is for that slot and offer has not expired.
3.  Recheck Calendar availability for all required interviewers.
4.  Verify application/job/round remains eligible.
5.  Atomically claim/lock slot to prevent concurrent booking.
6.  Create Google Calendar event.
7.  Generate Google Meet conference link.
8.  Verify event and Meet link.
9.  Add candidate and required interviewer/admin as attendees.
10. Send calendar invitation/confirmation.
11. Persist event ID, Meet URL, attendees, timezone, slot and delivery
    state.
12. Update interview/application state, emit real-time terminal/SSE
    updates, and schedule reminders.

Final state: `INTERVIEW_SCHEDULED`.

If the slot becomes unavailable, do not book it. Inform the candidate
and restart the admin availability request flow.

## 14. Mandatory reschedule loop

This is a critical business rule:

1.  Identify the active request and candidate's current offered slot.
2.  Extract preferred date, time, range, timezone and constraints.
3.  Ask the candidate to clarify if the preference is vague.
4.  Create a new scheduling attempt/request linked to the same
    application and interview round.
5.  Preserve all previous offers, approvals and responses.
6.  Email the admin asking for availability matching the candidate's
    preference.
7.  Wait for admin response and validate it.
8.  If admin suggests alternatives, offer only those admin-approved
    alternatives.
9.  Send revised approved slots to the candidate.
10. Wait for candidate response.
11. If accepted, revalidate and book event, generate Meet link and send
    invitations.
12. If candidate reschedules again, repeat from step 2 and ask admin
    again.
13. If candidate rejects, close scheduling.
14. If maximum attempts are reached, pause and escalate to an authorized
    admin; do not silently reject the candidate.

**Never bypass admin approval during rescheduling.** Do not offer a time
based only on candidate preference or the agent's own calendar lookup.
Old approval cannot be reused for a new preference unless the exact slot
remains valid and the admin explicitly reconfirms it.

## 15. Candidate rejection, withdrawal and no response

**Rejects all slots** - Close the scheduling workflow for the current
interview round. - Record reason if supplied. - Notify recruitment owner
and optionally send acknowledgement. - Do not automatically mark the job
application rejected unless an authorized recruitment decision says so.

**Withdraws** - Verify candidate/application identity. - Mark
application withdrawn. - Cancel future booked events belonging to that
application if policy permits. - Notify admin/interviewer. - Stop
reminders and pending tasks. - Preserve audit history.

**No response** - Send configurable reminders, e.g. 24, 48 and 72
hours. - Stop reminders if a reply, withdrawal, new request or expiry
occurs. - After configured limit, escalate or close only according to
approved policy. - Do not automatically reject solely due to silence
unless explicit company policy authorizes it.

## 16. Admin no-response and decline

-   Remind admin at configurable intervals.
-   Escalate to an alternate authorized admin/interviewer after the
    limit.
-   Notify hiring manager if no alternate exists.
-   Never send unapproved slots to the candidate.
-   If admin declines/unavailable, ask for alternatives, request
    authorized reassignment or put scheduling on hold.
-   If the job is paused/closed, stop scheduling and request
    instructions from the recruitment owner.

## 17. Complete scheduling scenario catalogue

### Admin-side

1.  Admin approves one slot.
2.  Admin approves multiple slots.
3.  Admin suggests alternatives.
4.  Admin declines all proposed dates.
5.  Admin is unavailable.
6.  Admin does not respond.
7.  Admin gives incomplete/vague availability.
8.  Admin gives conflicting availability.
9.  Admin withdraws previous approval.
10. Admin changes interview duration.
11. Admin requests alternate interviewer.
12. Admin becomes unavailable after candidate offer.

### Candidate-side

13. Candidate accepts one offered slot.
14. Candidate accepts in natural language.
15. Candidate accepts a slot not in current offer.
16. Candidate accepts after expiry.
17. Candidate rejects all slots.
18. Candidate reschedules with one preferred time.
19. Candidate provides multiple preferred times.
20. Candidate gives vague preference ("next week", "afternoon").
21. Candidate asks a question instead of choosing.
22. Candidate sends ambiguous response.
23. Candidate sends multiple replies quickly.
24. Candidate changes mind after accepting.
25. Candidate withdraws before booking.
26. Candidate withdraws after booking.
27. Candidate does not respond after reminders.
28. Candidate requests another timezone.
29. Candidate requests accommodation/alternative arrangement.
30. Candidate requests a different interviewer.

### Rescheduling loop

31. First reschedule request.
32. Repeated reschedule requests.
33. Admin approves preferred time.
34. Admin cannot support preferred time.
35. Admin proposes alternatives.
36. Candidate rejects alternatives.
37. Candidate accepts revised slot.
38. Candidate changes preference while admin approval is pending.
39. Candidate replies to an older reschedule email.
40. Maximum reschedule attempts reached.
41. Candidate requests original slot again; verify it is still valid and
    obtain fresh admin confirmation.

### Calendar/meeting

42. Slot becomes occupied between offer and acceptance.
43. Calendar API unavailable.
44. Calendar creation times out with unknown outcome.
45. Duplicate event creation attempt.
46. Event created but Meet link generation fails.
47. Meet link exists but confirmation email fails.
48. Wrong attendee added.
49. Interviewer deletes/modifies event manually.
50. Candidate cannot access Meet link.
51. Interview duration changes.
52. Candidate/interviewer timezone mismatch.
53. Daylight-saving transition affects slot.
54. Holiday/non-working-day conflict.
55. Calendar permission revoked.
56. Two booking processes compete for same slot.

### Multi-round/panel

57. Technical round followed by managerial round.
58. Different interviewer for each round.
59. Panel interview requires several interviewers.
60. One panel member unavailable.
61. Panel changes after confirmation.
62. One round rescheduled while another remains booked.
63. Candidate withdraws between rounds.
64. Job put on hold between rounds.

### System/security/recovery

65. Gmail OAuth expires.
66. Calendar OAuth expires.
67. Gemini unavailable.
68. Database unavailable.
69. Worker restarts during pending request.
70. Duplicate webhook/email event.
71. Outgoing email fails (Brevo API / Gmail fallback & retry).
72. Reminder task executes twice.
73. Unauthorized person attempts approval.
74. Prompt injection attempts to change policy.
75. Two workers process same request.
76. Stale reply arrives after closure.
77. Email sent but DB update fails.
78. DB update succeeds but email fails.
79. Calendar event cancelled externally.
80. Global pause/kill switch activated.

## 18. Scheduling state machine

Use explicit states and validated transitions in `app/domain/states.py`:

``` text
SCHEDULING_REQUIRED
SCHEDULING_REQUEST_CREATED
ADMIN_AVAILABILITY_REQUESTED
AWAITING_ADMIN_AVAILABILITY
ADMIN_REMINDER_PENDING
ADMIN_AVAILABILITY_RECEIVED
ADMIN_APPROVAL_PENDING
ADMIN_SLOTS_APPROVED
ADMIN_SLOTS_DECLINED
ADMIN_UNAVAILABLE
CANDIDATE_SLOTS_SENT
AWAITING_CANDIDATE_RESPONSE
CANDIDATE_ACCEPTED
CANDIDATE_RESCHEDULE_REQUESTED
CANDIDATE_REJECTED
CANDIDATE_WITHDRAWN
RESCHEDULE_PREFERENCE_CAPTURED
RESCHEDULE_ADMIN_AVAILABILITY_REQUESTED
RESCHEDULE_ADMIN_APPROVAL_PENDING
REVISED_SLOTS_SENT
BOOKING_IN_PROGRESS
BOOKING_RETRY_PENDING
MEET_LINK_PENDING
INVITATION_PENDING
INTERVIEW_SCHEDULED
NO_RESPONSE_ESCALATED
SCHEDULING_ON_HOLD
SCHEDULING_CLOSED
SCHEDULING_FAILED
```

Candidate acceptance, admin approval and calendar booking are separate
facts/events; never collapse them into one state. Update
`app/services/events_bus.py` (`unified_status`) so all new scheduling
states map cleanly to human-readable dashboard & terminal statuses.

## 19. Phase 2 database additions

  -----------------------------------------------------------------------
  Table                               Purpose
  ----------------------------------- -----------------------------------
  `interview_rounds`                  Round, type, order, duration and
                                      assigned interviewer(s)

  `scheduling_requests`               Each initial/reschedule request

  `scheduling_attempts`               Attempt number, parent request,
                                      reason and timestamps

  `admin_availability_requests`       Admin request and response status

  `admin_availability_slots`          Admin-provided slots, timezone and
                                      approval

  `candidate_slot_offers`             Exact approved slots offered,
                                      expiry and response

  `interviews`                        Confirmed interview/calendar
                                      metadata

  `interview_attendees`               Candidate, interviewer and panel
                                      participants

  `calendar_events`                   Google Calendar event IDs and sync
                                      status

  `meeting_links`                     Meet URL and generation status

  `scheduling_reminders`              Reminder schedule and
                                      delivery/cancellation status

  `scheduling_events`                 Immutable scheduling lifecycle
                                      events
  -----------------------------------------------------------------------

Link all records to `application_id`, `interview_round_id` and
`scheduling_request_id` where applicable.

## 20. Scheduling idempotency and concurrency

-   Every initial scheduling request has a unique ID.
-   Every reschedule creates a new attempt/request linked to the same
    interview round.
-   Admin approval references exact request and approved slot IDs.
-   Candidate offer references only approved slot IDs.
-   Acceptance references an unexpired offered slot.
-   Calendar booking uses a stable idempotency key.
-   Persist provider event ID as soon as known.
-   If Calendar times out, query for the event before retrying creation.
-   If event creation succeeds but email fails, retry only the email.
-   If event exists but DB persistence fails, reconcile by provider
    event ID/idempotency key before retry.
-   Closed/withdrawn requests cannot be reopened by stale replies
    without an authorized new action.
-   Never overwrite prior attempts with the latest slot.
-   Use row locks/unique constraints to prevent two workers booking the
    same interview/slot.

## 21. Admin, candidate emails & Brevo API integration

### Email content requirements

**Admin availability request:** candidate/application reference, role,
interview round, duration, format, requested date window,
candidate-preferred time for reschedules, timezone, exact reply format
and secure request reference.

**Candidate slot email:** role/round, approved date/time options,
timezone, duration, response deadline/expiry, instructions to
accept/reschedule/reject. Never expose private admin calendar details.

**Final confirmation:** confirmed date/time/timezone, duration, format,
Google Meet link, calendar invitation and joining instructions.

Validate every recipient against the application and assigned
interviewer records.

### Brevo API outbound email integration

Use Brevo's Transactional Email REST API (`POST https://api.brevo.com/v3/smtp/email`)
for reliable outbound email delivery while retaining Gmail API for
inbound mailbox monitoring and `EmailOutbox` idempotency:

-   **Environment variables** (add to `.env` / `.env.example` and
    `app/config.py` `Settings`):
    -   `BREVO_API_KEY`: Brevo API v3 key (secret; never logged or committed).
    -   `BREVO_SENDER_EMAIL`: Verified sender address in Brevo (defaults
        to `RECRUITMENT_MAILBOX` if unset).
    -   `BREVO_SENDER_NAME`: Display name (defaults to `COMPANY_NAME`).
    -   `EMAIL_PROVIDER`: `auto` | `brevo` | `gmail` (`auto` uses Brevo
        when `BREVO_API_KEY` is configured in `test`/`production` modes,
        and `SimMailProvider` in `simulation` mode).
-   **Adapter & safety rules**:
    -   Implement `BrevoMailSender` behind `app/integrations/` (preserving
        the `MailProvider` / `communication.py` outbox contract).
    -   Set `Reply-To` to `RECRUITMENT_MAILBOX` and preserve `In-Reply-To`
        / `References` headers so candidate & admin replies return to the
        monitored Gmail Inbox in the same thread.
    -   Enforce all existing safety guards before calling Brevo:
        1. `simulation` mode: never call Brevo; write to `var/sim/outbox`.
        2. `test` mode: enforce `TEST_RECIPIENT_ALLOWLIST` (`BLOCKED` if not allowlisted).
        3. Global kill switch: respect `OUTBOUND_EMAIL_ENABLED` and `OUTBOUND_PAUSED`.
        4. Idempotency: persist Brevo `messageId` in `EmailOutbox.provider_message_id`
           and retry transient HTTP `429`/`5xx` errors via `EmailOutbox` backoff.

## 22. Restricted scheduling tools

Expose only bounded tools to the model; validate every call in Python:

``` python
get_application_scheduling_context(application_id)
get_interview_round(interview_round_id)
request_admin_availability(scheduling_request_id)
parse_admin_availability(email_message_id)
validate_admin_slots(scheduling_request_id, slots)
approve_admin_slots(scheduling_request_id, slot_ids, approver_id)
send_candidate_slot_options(scheduling_request_id, slot_ids)
parse_candidate_scheduling_response(email_message_id)
capture_candidate_preference(scheduling_request_id, preference)
create_reschedule_attempt(parent_request_id, preference)
revalidate_calendar_slot(slot_id, attendees)
create_calendar_event(interview_id, slot_id)
generate_google_meet_link(calendar_event_id)
send_interview_confirmation(interview_id)
reschedule_calendar_event(interview_id, approved_slot_id)
cancel_calendar_event(interview_id, reason)
schedule_scheduling_reminder(request_id, recipient_type, due_at)
escalate_scheduling_request(request_id, reason)
close_scheduling_request(request_id, reason)
```

Never expose unrestricted database/email/calendar tools. The model
cannot invent an approver, recipient, event ID, slot ID or permission.

## 23. Phase 2 recovery matrix

  -----------------------------------------------------------------------
  Failure                             Recovery
  ----------------------------------- -----------------------------------
  Admin email fails (Brevo/Gmail)     Retry outbox; escalate if
                                      persistent

  Admin no response                   Reminder then alternate
                                      admin/escalation

  Candidate email fails (Brevo/Gmail) Retry same outbox message
                                      idempotently

  Candidate no response               Reminder then policy-based
                                      escalation/closure

  Slot becomes unavailable            Restart admin approval flow

  Calendar API timeout                Query for existing event before
                                      retry

  Meet link fails                     Retry conference creation or
                                      escalate

  Event created, email fails          Retry email only

  Duplicate event                     Reconcile canonical event and
                                      duplicates safely

  Database unavailable                Requeue; do not perform untracked
                                      side effects

  Worker restarts                     Resume from durable state/outbox

  Ambiguous reply                     Ask clarification

  Unauthorized approval               Reject, audit and notify owner

  Stale reply                         Match request ID/state; ignore or
                                      clarify

  Retry limit reached                 Dead-letter and escalate
  -----------------------------------------------------------------------

## 24. Phase 2 tests and acceptance criteria

Test:

1.  Admin approves one and multiple slots.
2.  Admin proposes alternatives, declines or does not respond.
3.  Admin sends vague/conflicting availability.
4.  Candidate accepts in structured and natural language.
5.  Candidate rejects all slots.
6.  Candidate reschedules with exact time, range and vague preference.
7.  Admin approves candidate preference.
8.  Admin cannot support preference and offers alternatives.
9.  Candidate accepts revised slot.
10. Candidate reschedules repeatedly; admin is asked again every time.
11. Candidate rejects after rescheduling.
12. Candidate no-response and admin no-response.
13. Candidate withdraws before/after booking.
14. Expired slot acceptance.
15. Slot conflict after offer.
16. Admin withdraws approval.
17. Interviewer reassignment.
18. Multi-interviewer/panel and multiple rounds.
19. Timezone and daylight-saving cases.
20. Calendar failure, Meet failure and Brevo/Gmail email failure.
21. Duplicate webhook, concurrent booking and worker restart.
22. Stale reply and unauthorized approval.
23. Maximum reschedule attempts.
24. Brevo API delivery adapter: `BREVO_API_KEY` header auth, `Reply-To`
    / threading headers, `TEST_RECIPIENT_ALLOWLIST` blocking, kill switch,
    and transient `429`/`5xx` retry without duplicate sends.

**Phase 2 acceptance criteria**

-   Admin approval is mandatory before every candidate slot offer.
-   Every reschedule requests admin availability again.
-   Candidate can book only an exact, valid, admin-approved slot.
-   Calendar is revalidated immediately before booking.
-   Calendar event and Meet link are verified.
-   Candidate and required interviewer/admin receive invitations via
    Brevo API (or configured mail provider).
-   Duplicate events and communications are prevented in retry
    scenarios.
-   Reject, withdrawal, no-response, ambiguity and escalation paths
    work.
-   Every attempt, approval and action is auditable and reflected in
    real-time terminal logs and the web dashboard.
-   Critical tests pass with no unresolved critical/high-severity
    defects.

### Phase 2 end-to-end demo

1.  Phase 1 application reaches `SHORTLISTED_AWAITING_SCHEDULING`
    (auto-accepted at 60%–100% screening score).
2.  Scheduling Agent creates a request and emails admin for
    availability.
3.  Admin provides slots.
4.  Agent validates and emails approved slots to candidate.
5.  Candidate replies: "Thursday works, but Wednesday doesn't."
6.  Agent creates a new reschedule attempt and asks admin for Thursday
    availability again.
7.  Admin approves Thursday at 11:00 AM.
8.  Agent sends the revised approved slot to candidate.
9.  Candidate accepts.
10. Agent revalidates availability, creates Calendar event and Meet
    link.
11. Agent sends invitations to candidate and interviewer.
12. Agent persists `INTERVIEW_SCHEDULED` and schedules reminders.

------------------------------------------------------------------------

# 25. Codex execution instructions

## Before coding each phase

1.  Inspect the existing repository, branches, README, requirements,
    environment examples, migrations and tests.
2.  Identify reusable Gmail, Brevo, Gemini, Supabase, Calendar, email,
    real-time logging (`emit_activity`), SSE (`events_bus.py`), and
    document-processing code.
3.  Produce a repository assessment mapping existing code to this
    specification.
4.  Identify destructive migrations and preserve existing data.
5.  Create a Git branch/backup before restructuring.
6.  Do not delete existing code simply because the architecture changes;
    reuse or archive it safely.

## Implementation discipline

-   Build one vertical slice at a time.
-   Create Pydantic schemas and migrations before connecting agent
    actions.
-   Keep provider integrations (Gmail, Brevo, Google Calendar, Gemini)
    behind adapters/interfaces.
-   Version prompts in source control.
-   Keep deterministic business rules outside prompts.
-   Add unit tests for every state transition/tool.
-   Add mocked integration tests for Gmail, Brevo API, Gemini, Supabase
    and Calendar.
-   Use synthetic resumes and test inboxes initially.
-   Never send real candidate emails in simulation mode.
-   Restrict test-mode recipients to `TEST_RECIPIENT_ALLOWLIST`.
-   Add structured logs with correlation, application and request IDs,
    and publish live dashboard events via `events_bus.py`.
-   Document every environment variable (`BREVO_API_KEY`, Calendar OAuth,
    etc.) and setup step in `.env.example` and `README.md`.
-   Do not claim a feature is complete until tests pass.

## Operating modes

``` bash
python run.py --mode simulation
python run.py --mode test
python run.py --mode production
```

-   **Simulation:** fixture emails/resumes and mocked integrations; no
    real email or calendar side effects.
-   **Test:** test mailbox/API credentials (Gmail + Brevo API),
    restricted test recipients (`TEST_RECIPIENT_ALLOWLIST`) and
    designated test calendar.
-   **Production:** approved credentials/policies, explicit
    configuration validation and global pause/kill switch.

## Phase gates

**Phase 1 gate** - Implement Phase 1 only. - Run migrations and tests. -
Demonstrate email → resume → candidate/application → automated screening
(80–100% / 60–79% accept, <60% reject) → candidate outcome email. -
Verify shortlisted applications stop at
`SHORTLISTED_AWAITING_SCHEDULING`. - Do not start Phase 2 until
explicitly reviewed and approved. - Provide a completion report with
modules, tests, limitations and setup instructions.

**Phase 2 gate** - Reuse Phase 1 event, candidate, application,
communication (`EmailOutbox` + Brevo/Gmail), logging, SSE, and
persistence layers. - Implement the complete Scheduling Agent and
scenario catalogue. - Demonstrate initial scheduling and at least two
repeated reschedule cycles. - Demonstrate candidate rejection,
candidate/admin no-response, slot conflict and partial Calendar/email
failure recovery. - Provide a completion report with modules, tests,
limitations and setup instructions.

## Required Codex completion report after each phase

1.  Implementation summary.
2.  Final repository/folder structure.
3.  Database migrations/schema summary.
4.  Environment variables (`BREVO_API_KEY`, Gmail/Calendar OAuth, etc.)
    and integration setup.
5.  Local run commands.
6.  Tests executed and pass/fail results.
7.  Reproducible test evidence/logs where useful.
8.  Known limitations and unresolved issues.
9.  Security considerations.
10. Exact handoff point for the next phase.

------------------------------------------------------------------------

## Phase 2 final deliverable

Provide a working, tested approval-driven scheduling workflow. Demonstrate initial scheduling and at least two repeated reschedule cycles, proving that every reschedule requests fresh admin availability and approval before updated slots are sent to the candidate.
