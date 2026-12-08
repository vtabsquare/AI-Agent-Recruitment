# VTAB Square – Autonomous AI Recruitment Agent · Phase 1 + Phase 2

**Phase 1** handles intake and screening:
- Email → resume extraction → candidate/application → job match → automated screening by score.
- 60–100 % → shortlist; below 60 % → not-proceeding email; unreadable or flagged → manual review.

**Phase 2** is the approval-driven **Scheduling Agent**:
- The admin/interviewer **must provide and approve availability before anything is offered**.
- The candidate can only book an approved slot.
- **Every reschedule asks the admin again.**
- Booking happens through Google Calendar with a verified Google Meet link.
- Invitations go out via Brevo (or Gmail).
- Reminders, escalation and recovery are automatic.

Phase 2 ends at `INTERVIEW_SCHEDULED`, or with scheduling safely on hold or closed. Conducting and evaluating interviews is a later phase.

---

## 1. Quick start (VS Code)

```powershell
cd vtab_recruitment_agent
py -3.13 -m venv .venv
.venv\Scripts\activate
python run.py --demo        # installs requirements, creates .env, runs the full Phase 1 + Phase 2 demo
python -m pytest            # full test suite
```

`--demo` (simulation, no real email or calendar) runs the spec's Phase 2 demo with **two reschedule cycles**:

1. The application is screened and shortlisted automatically, and the Scheduling Agent emails the admin for availability.
2. The admin replies with `SLOT:` lines; the candidate receives **only those** options.
3. The candidate writes *"Tuesday works, but Monday doesn't."* → a new attempt is created and the **admin is asked again**. The admin approves Tuesday.
4. The candidate asks to move again → a third attempt is created and the **admin is asked again**. The admin approves Wednesday 15:00.
5. The candidate replies `1`. The agent re-checks the calendar, creates the event and Meet link, verifies both, and sends invitations → `INTERVIEW_SCHEDULED`. Reminders are scheduled.

| Command | Purpose |
|---|---|
| `python run.py` | Run the agent (mode from `APP_MODE`) |
| `python run.py --web` | Run the agent with the dashboard (`/dashboard`, `/events/stream`, `/activity-logs`) |
| `python run.py --auth` | Authorize the Gmail inbox (inbound) |
| `python run.py --auth-calendar` | **Phase 2:** authorize Google Calendar for booking |
| `python run.py --check` | Validate configuration and connections |
| `python run.py --status [APP_ID]` | Timeline, screening, emails, **scheduling attempts, offers, interview and Meet link** |
| `python run.py --pause-outbound` / `--resume-outbound` | Global kill switch for all outgoing email |
| `python run.py --sim-admin-reply "SLOT: 2026-12-10 11:00-11:45 IST"` | Simulation: answer the latest availability request |
| `python run.py --sim-candidate-reply cand@x.org "2"` | Simulation: answer the latest interview-options email |
| `python run.py --schema-sql` | PostgreSQL DDL; `migrations/0003_phase1_phase2_schema.postgres.sql` is also provided |

## 2. Operating modes

| Mode | Inbound | Outbound email | Calendar |
|---|---|---|---|
| simulation | `.eml` files in `var/sim/inbox` | `var/sim/outbox/*.eml` (never Brevo or Gmail) | `var/sim/calendar.json` |
| test | Gmail test inbox | Brevo or Gmail, **only** to `TEST_RECIPIENT_ALLOWLIST` (others `BLOCKED`) | Google Calendar (use a test calendar) |
| production | Gmail recruitment inbox | Brevo or Gmail, with kill switch | Google Calendar |

## 3. Phase 2 setup

**Upgrading an existing installation:** just start the agent. Migration `0003` adds the 12 scheduling tables, adds `email_outbox.scheduling_request_id` and widens the application-state constraint. All existing data is kept; this was tested against a Phase 1 database. Applications already at `SHORTLISTED_AWAITING_SCHEDULING` are picked up automatically.

### 3.1 `.env` (all variables are documented in `.env.example`)

```ini
SCHEDULING_ENABLED=true
SCHEDULING_ADMIN_ALLOWLIST=interviewer@yourco.com      # who may approve availability (default: APPROVER_ALLOWLIST)
HIRING_MANAGER_EMAIL=hiring.manager@yourco.com         # escalations (must also be a scheduling admin)
SCHEDULING_TIMEZONE=Asia/Kolkata
INTERVIEW_DURATION_MINUTES=45
WORKING_HOURS=09:00-19:00
WORKING_DAYS=mon,tue,wed,thu,fri
OFFER_EXPIRY_HOURS=72
MAX_RESCHEDULE_ATTEMPTS=3
EMAIL_PROVIDER=auto            # Brevo when BREVO_API_KEY is set
BREVO_API_KEY=xkeysib-...
BREVO_SENDER_EMAIL=careers@yourco.com   # a sender verified in Brevo
```

In **test mode**, put the candidate test address **and** the admin/interviewer addresses in `TEST_RECIPIENT_ALLOWLIST`. Any recipient not on that list is blocked.

### 3.2 Google Calendar + Meet
1. In the same Google Cloud project as Gmail, enable the **Google Calendar API**. Add the scopes `calendar.events` and `calendar.freebusy` to the consent screen.
2. Run `python run.py --auth-calendar` and sign in as the account that should own interview events. This is usually the recruitment mailbox or a recruiter. It creates `secrets/calendar_token.json`.
3. Set `GOOGLE_CALENDAR_ID` (default `primary`).
4. Interviewer busy checks use free/busy queries. That works for calendars the account can see, such as the same Google Workspace domain. Calendars it cannot see are treated as "unknown", and the admin's explicit approval is used.

### 3.3 Brevo (outbound)
- Create an API key under Brevo → SMTP & API, and verify the sender address.
- Emails go to `POST https://api.brevo.com/v3/smtp/email` with `Reply-To` set to `RECRUITMENT_MAILBOX`, so replies come back to the Gmail inbox the agent monitors. `In-Reply-To` and `References` headers are kept for threading.
- The outbox ID is sent as Brevo's `idempotencyKey`, so a retry after a crash does not produce a duplicate.
- HTTP 429/5xx errors are retried with backoff. 401/403 pauses sending (authentication). 400 goes straight to `DEAD` and raises an operator alert.

### 3.4 Interview rounds (optional, `config/jobs.json`)
With no configuration, a job gets one 45-minute video round. Its interviewer is the job's `authorized_reviewers` that are also scheduling admins, or else the first scheduling admin. Multi-round and panel interviews are configured like this:
```json
"interview_rounds": [
  {"key": "tech", "name": "Technical Interview", "order": 1, "duration_minutes": 60,
   "interviewers": ["lead@yourco.com", "dev@yourco.com"], "coordinator": "lead@yourco.com",
   "alternate_admins": ["backup@yourco.com"]},
  {"key": "mgr", "name": "Managerial Interview", "order": 2, "interviewers": ["manager@yourco.com"]}
]
```
The coordinator, and any alternate, must be in `SCHEDULING_ADMIN_ALLOWLIST`. Every interviewer is checked for availability and invited.

## 4. How scheduling works (email-only, no dashboard action needed)

**Admin availability email:** includes the candidate and application reference, role, round, type, duration, buffer, date window, timezones, constraints, the candidate's preference (for reschedules) and a signed single-use `SCHED-TOKEN`. The admin replies at the top of the email:

```
SLOT: 2026-12-10 11:00-11:45 IST
SLOT: 2026-12-11 15:00-15:45 Asia/Kolkata
```

Other replies the admin can send:

| Reply | Effect |
|---|---|
| `DECLINE: <reason>` | Asked again for alternatives; after a second decline, escalated to an alternate admin or put on hold |
| `UNAVAILABLE: <reason>` | Handed to an alternate admin; if there is none, put on hold and the hiring manager is notified |
| `REASSIGN: other@yourco.com` | Moved to another authorized interviewer |
| `DURATION: 60` | Changes the interview length (add `SLOT:` lines in the same reply) |
| `WITHDRAW: ALL` or `WITHDRAW: SLT-...` | Cancels earlier approval. Withdrawing one slot re-offers the remaining ones; withdrawing all tells the candidate and asks the admin again |

Every slot is validated before it can be offered. The checks are:
- an exact date, time and timezone
- minimum notice and maximum horizon
- interview length
- working days and hours
- holidays
- daylight-saving gaps and overlaps
- overlap with other slots in the same reply
- the interviewers' calendars

Only valid slots are approved and offered, and the admin gets an itemized accepted/rejected reply. Vague text (for example "Thursday afternoon") produces a request for exact times. If Gemini is enabled, it may propose slots from free text, but the admin must reply `CONFIRM` before anything is offered.

**Candidate options email:** lists numbered approved slots in the candidate's timezone, the response deadline, and how to accept, reschedule or decline. The candidate can reply in any of these ways:

| Candidate reply | Result |
|---|---|
| `2` or "Option 2 works" or "Wednesday 3pm is perfect" | **Accept.** The agent checks the exact unexpired offered slot, re-checks calendars and books |
| "Thursday works, but Wednesday doesn't" / "could we do Friday at 2pm?" | **Reschedule.** A new attempt is created and the admin is asked again with the preference |
| "next week sometime" | A vague preference: the candidate is asked for specific dates and times |
| `DECLINE` | Scheduling closes and the owner is notified. The application is **not** rejected |
| "withdraw my application" | The application is withdrawn, any booked event is cancelled, and the admin is notified |
| "show times in PST" | The same approved slots are re-sent in that timezone |
| A question, an accommodation request or a request for a different interviewer | Forwarded to the admin; the offer stays open |
| A reply to an older offer email | Detected as stale, never booked; the current options are re-sent |

**No response:**
- Admin: reminders at 24 h and 48 h, then escalation to an alternate admin, or a hold with notification.
- Candidate: reminders, then escalation (or closure, depending on policy). Silence never rejects anyone.

**Admin commands** (email from a scheduling admin):

| Command | Effect |
|---|---|
| `COMMAND: RESUME_SCHEDULING APP-…` | Restarts scheduling from a hold |
| `COMMAND: CLOSE_SCHEDULING APP-…` | Closes the active scheduling request |
| `COMMAND: CANCEL_INTERVIEW APP-…` | Cancels the booked interview |
| `COMMAND: NEXT_ROUND APP-…` | Starts scheduling the next configured round |
| `COMMAND: SET_PANEL APP-… a@x,b@y` | Changes the panel and updates event attendees |

## 5. Completion report – Phase 2

### 5.1 Implementation summary
| Module | Responsibility |
|---|---|
| `app/scheduling/core.py` | Spec §22 tools: `get_application_scheduling_context`, `get_interview_round`, `request_admin_availability`, `validate_admin_slots`, `approve_admin_slots`, `send_candidate_slot_options`, `schedule_scheduling_reminder`, `escalate_scheduling_request`, `close_scheduling_request`; the scheduling state transitions; the scheduling event log |
| `app/scheduling/agent.py` | Inbound routing (before Phase 1 intent), admin and candidate reply handling, `capture_candidate_preference`, `create_reschedule_attempt`, booking (`revalidate_calendar_slot`, `create_calendar_event`, `generate_google_meet_link`, `reschedule_calendar_event`, `cancel_calendar_event`, `send_interview_confirmation`), withdrawal, admin commands, maintenance (reminders, expiry, escalation, paused jobs, calendar sync) |
| `app/scheduling/parsing.py` | Strict `SLOT:` parsing, signed `SCHED-TOKEN`, deterministic candidate reply classification, preference extraction (optional Gemini fallback, validated against the offer) |
| `app/scheduling/timeutil.py` | Timezones, aliases, DST gap and overlap rejection, formatting |
| `app/integrations/calendar.py` | Google Calendar + Meet adapter (idempotent `vtabKey`, find-before-retry) and a simulation calendar with fault injection |
| `app/integrations/brevo.py` | Brevo sender plus a routed provider (Gmail inbound, Brevo outbound) |
| Changes to existing files | `states.py` (3 application states + 29 scheduling states and transitions), `models.py` (12 tables), `session.py` (migration 0003), `communication.py` (on-sent hooks, scheduling recipient checks, permanent-error handling), `pipeline.py` (routing, withdrawal hook), `orchestrator.py` (3 task types and maintenance), `events_bus.py` (status labels), `gmail_client.py` (pre-filter for scheduling replies), `web.py` and `dashboard.html` (Interview Scheduling panel; record deletion also cleans scheduling rows), `run.py`, `config.py` |

### 5.2 Folder structure (new or changed)
```
app/scheduling/{core,agent,parsing,timeutil}.py   app/integrations/{brevo,calendar}.py
app/prompts/{availability_v1,scheduling_reply_v1}.txt
config/templates/sched_*.txt (11 templates)        migrations/0003_phase1_phase2_schema.postgres.sql
tests/test_phase2_scheduling.py  tests/test_phase2_brevo_and_units.py  tests/phase2_helpers.py
tests/legacy/ (archived manual-approval tests, skipped with reason)
```

### 5.3 Database (migration 0003)
The 12 new tables are:
- `interview_rounds`
- `scheduling_requests` (one per initial or reschedule attempt, linked by `parent_request_id`)
- `scheduling_attempts`
- `admin_availability_requests` (token hash, status, reminders)
- `admin_availability_slots` (UTC times, timezone, approver, invalid reason)
- `candidate_slot_offers` (exact slot IDs, expiry, response)
- `interviews` (unique `booking_key`)
- `interview_attendees`
- `calendar_events` (unique idempotency key, provider event ID)
- `meeting_links`
- `scheduling_reminders` (unique key, claimed atomically)
- `scheduling_events` (immutable audit)

Earlier attempts, offers and approvals are never overwritten.

### 5.4 Environment and integrations
See §3 and `.env.example`, Phase 2 section.

### 5.5 Run commands
See §1.

### 5.6 Tests
`python -m pytest` result: **126 passed, 66 skipped**.
- **84 new Phase 2 tests:**
  - spec §24 items 1–24 (each test is named after its item)
  - the Brevo adapter: auth header, Reply-To and threading headers, 429/5xx retry, 400/401 mapping, kill switch, test allowlist, no duplicate sends
  - calendar timeout with unknown outcome
  - Meet failure: retried, and escalated when it keeps failing
  - email failure after booking (only the email is retried)
  - calendar permission revoked
  - duplicate inbound email, double acceptance, worker restart
  - stale reply, unauthorized, spoofed or replayed approvals, prompt injection
  - an event deleted outside the agent, a wrong attendee, job paused, panel and multi-round, timezone and DST, duration change
  - migration of a Phase 1 database
- **Your 42 existing tests still pass.**
  - Phase 1 boundary tests now run with scheduling off.
  - Two tests were updated for the automated flow: the kill switch, and test-mode blocking.
- **Skipped:** my original manual-approver Phase 1 suite (now `tests/legacy/`) and one rule that only applied to the manual-approval design. These were already failing against your automated screening before Phase 2; each skip carries its reason.

### 5.7 Evidence
Run `python run.py --demo`, then `python run.py --status <APP_ID>`. The output shows the 3 attempts (INITIAL plus 2 RESCHEDULE), 3 admin availability requests, 3 offers, 1 interview with a Meet link, and the complete state history.

### 5.8 Known limitations
- Live Google Calendar, Meet and Brevo were **not** exercised in this build. They are covered by adapters and mocked tests; run test mode with a test calendar first.
- Free/busy only covers calendars the authorized account can see. Others rely on the admin's approval.
- Meet links need a Google Workspace or Gmail account that is allowed to create Meet conferences.
- Brevo `was_sent` can't search by Message-ID, so crash recovery relies on Brevo's `idempotencyKey`.
- The "accept" detection in natural language is deterministic. It accepts only when exactly one offered option matches; anything else asks the candidate to confirm.
- Single worker process, as in Phase 1.
- Email templates are drafts (`sched-v1`) awaiting VTAB Square approval.
- The spec says Brevo should be used for outbound mail while Gmail stays the inbound reader. That is implemented as `EMAIL_PROVIDER=auto`.

### 5.9 Security
- Slots are only approved by allowlisted scheduling admins who pass DKIM/SPF/DMARC (`REQUIRE_SENDER_AUTH`) and the assigned admin for that request.
- The admin's token is HMAC-signed, expiring, single-use and replay-checked.
- Candidate emails can never approve.
- The model can't invent slots, recipients, event IDs or permissions. All reply parsing is deterministic and Gemini output is validated.
- The quoted part of replies is ignored.
- Recipients are validated against the application and round records.
- Calendar attendees are enforced to the validated list.
- Test mode uses an allowlist, and there is a kill switch.
- Secrets live only in `.env` and `secrets/` (both git-ignored).

### 5.10 Handoff for the next phase
An interview is `SCHEDULED`, with its calendar event ID, Meet URL, attendees and reminders. The next phase (conducting and evaluating the interview) starts from `interviews` and the application state `INTERVIEW_SCHEDULED`. `COMMAND: NEXT_ROUND` already starts later rounds.
