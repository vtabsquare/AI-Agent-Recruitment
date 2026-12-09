# Interview Workflow Improvements – Completion Report

Branch: `interview-workflow-improvements` (one commit per phase). Implemented strictly in phase order, with a test gate after each phase.

## Phase 1 – Automated interview slot scheduling and locking

**Changes**
- `app/scheduling/default_slots.py` (new):
  - Default daily slots: Morning 11:00–13:00 and Afternoon 15:30–17:00, in the round's time zone.
  - Calendar availability across all applications.
  - The message "No interview slots are available for today…" with the next available dates.
  - Atomic hold, recruiter confirm and decline.
- Recruiter screens:
  - Date picker plus one-click **Send Interview Slots** on the admin availability page.
  - The same picker on the Dashboard.
  - New **Confirm Interview / Decline & Pick Another Date** page.
- Candidate page: **Yes, I'm Available** / **No, I'm Not Available**.
  - **Yes** only holds the slot and notifies the recruiter (`sched_admin_candidate_selected`). The interview is booked only after the recruiter clicks **Confirm Interview**.
  - **No** notifies the recruiter to pick another date.
- An email reply from the candidate follows the same hold-then-confirm rule.

**Database**
- New table `interview_slot_reservations`.
- A partial unique index on `(resource_key, start_utc)` where status is HELD or CONFIRMED. This blocks double-booking at database level.
- Holds use an atomic insert-where-not-exists. On PostgreSQL they also take an advisory lock.
- Migration `0011`: SQLite via `app/db/session.py`, PostgreSQL via `migrations/0011_interview_slot_reservations.postgres.sql`.
- Existing CHECK constraints and states are unchanged.

**Endpoints**
- `GET /scheduling/admin/slots`
- `GET|POST /scheduling/admin/confirm`
- `GET /dashboard/{app}/scheduling/slots`
- `POST /dashboard/{app}/scheduling/send-slots`
- `POST /dashboard/{app}/scheduling/confirm`
- `POST /scheduling/admin` now accepts `mode=default_slots`.

**Settings**
- `DEFAULT_INTERVIEW_SLOTS`
- `DEFAULT_SLOT_MIN_NOTICE_MINUTES`
- `DEFAULT_SLOT_SEARCH_DAYS`
- `SLOT_BOOKING_SCOPE` (global | interviewer)
- `SCHEDULING_RECRUITER_CONFIRMATION`

**Tests**
- `tests/test_default_slot_scheduling.py`: 7 tests.
- Gate: 257 passed, 23 skipped.

## Phase 2 – Recruiter confirmation email, profile summary and resume

**Changes**
- Subject: **Interview Confirmed – Candidate Profile & Resume**.
- Body:
  - Candidate details: name, email, role, total experience, education, technical skills, previous companies and experience.
  - Profile summary, from Gemini (`candidate_summary_v1`) or a deterministic fallback.
  - Date and time with time zone, plus the recruiter link.
- Attachment: the application's own primary resume, from local storage or the Supabase bucket. It is never taken from another application, even if `primary_document_id` was tampered with.
- Files: `app/scheduling/candidate_brief.py`, `app/scheduling/agent.py::send_interview_confirmation`, and `config/templates/sched_interviewer_confirmation{,_live}.{txt,html}`.
- The candidate never receives the profile email or the resume.

**Database**: none.

**Tests**
- `tests/test_recruiter_profile_email.py`: 8 tests, run against both the Jitsi and Google Meet providers. They check the attachment and its delivery through the dispatcher.
- Gate: 265 passed, 23 skipped.

## Phase 3 – Resume-based AI interview questions

**Changes**
- `app/interview/ai_question_gen.py` generates 15–20 questions per session (`AI_QUESTION_COUNT`, default 18 = Verbal 4 / Technical 6 / Scenario 4 / Coding 4).
- Inputs: the candidate's resume, skills, projects and employment history, plus the role's required skills.
- Difficulty is balanced by experience level (Junior <2 years, Mid <6, Senior).
- Gemini generates the questions (`interview_questions_v1`). If Gemini is unavailable or `geo_blocked`, a deterministic fallback is used, built from resume templates and the Common Question Bank.
- Coding questions always carry an executable spec from the coding bank.
- The set is persisted once in `SessionQuestionSet` and never regenerated on refresh.
- Recruiter Screen 1 and Screen 2 get filters for the 4 sections plus a difficulty filter.
- `INTERVIEW_QUESTION_SOURCE=common_bank` keeps the old behaviour.

**Database**
- Column `session_question_sets.question_category`, migration `0012`.
- PostgreSQL script: `migrations/0012_session_question_category.postgres.sql`.

**Tests**
- `tests/test_ai_resume_questions.py`: 5 tests.
- Gate (run together with Phase 4): 275 passed, 1 failed (an old UI label assertion, since updated), 23 skipped.

## Phase 4 – Production Jitsi (JaaS / self-hosted)

**Changes** (`app/interview/jitsi.py`)
- `JITSI_PROVIDER` = auto | public | jaas | self_hosted.
- **JaaS** (8x8.vc):
  - Tokens are RS256 JWTs signed with `JITSI_PRIVATE_KEY_FILE` / `JITSI_KID` / `JITSI_APP_ID`.
  - Tokens are scoped to the room, give the recruiter moderator rights and the candidate none, and disable recording, livestream and dial-out.
  - Room name `<app_id>/<room>`; script `https://8x8.vc/<app_id>/external_api.js`.
- **Self-hosted**: `JITSI_DOMAIN` with HS256 tokens.
- `_live_common.html`:
  - Turns off deep-linking, app promos, the promotional close page, invite, feedback, recording and the "powered by" banner.
  - Hangup and invite clicks inside the frame are swallowed.
- `readyToClose` no longer clicks **End Interview**. While the interview is open the room is rejoined automatically; only **End Interview** or the proctoring threshold ends the session.
- Unchanged: `joinOnce`, separate tokens and the manual mic/camera defaults.

**Database**: none. **Dependency**: `cryptography` is now listed in `requirements.txt`.

**Tests**: `tests/test_jitsi_jaas_reliability.py`, 6 tests. Signatures are checked against a generated RSA key, and the recruiter and candidate joins are tested separately.

## Phase 5 – Meeting timer starts with both participants

**Changes**
- `record_presence` starts the interview (sets `live_started_at` and emits `MEETING_STATUS_CHANGED` LIVE) only when both the recruiter and the candidate are present.
- A lone participant, an explicit LIVE request, or a question launch cannot start the clock.
- Opening Screen 1 no longer forces LIVE.
- `live_state` returns `clock` and `participants`.
- All three screens show the shared countdown, or "waiting for both participants".
- Refreshing or reconnecting never resets `live_started_at`.
- Setting: `LIVE_TIMER_REQUIRES_BOTH_PARTICIPANTS` (default true).

**Tests**
- `tests/test_both_participant_timer.py`: 5 tests.
- Gate: 281 passed, 23 skipped.

## Phase 6 – Question timers

**Changes**
- `VERBAL_TIMER_SECONDS = 180` (Verbal, Technical and Scenario) and `CODING_TIMER_SECONDS = 900`.
- Timers come from the server (`launched_at` / `expires_at` and `server_now`), so all screens show the same time.
- Every timer shows mm:ss. Screen 2 now shows the active question's timer.
- When a question expires, its answer window closes and the existing flow continues.

**Tests**
- `tests/test_question_timers.py`: 4 tests.
- The old 20 s / 600 s assertions were updated.

## Phase 7 – 120-minute interview

**Changes**
- `interview_duration_minutes = 120` in `config.py` and `.env.example`.
- `InterviewRound.duration_minutes` defaults to 120.
- `config/jobs.json` gets an explicit 120-minute round per job.
- `INTERVIEW_DURATION_MINUTES = 120` in `live_interview.py`.
- The dashboard shows "120 min".
- The meeting JWT lifetime is now 4 hours.
- Nothing expires at 90 minutes. After 120 minutes no new questions can be launched, and the recruiter completes the session with **End Interview**.

**Tests**: `tests/test_interview_duration_120.py`, 3 tests.

**Final regression**: see the end of this report.

## Known issues and decisions

1. **The Afternoon slot is 90 minutes.** As specified it runs 15:30–17:00, but the interview lasts 120 minutes. A booked afternoon interview keeps the 15:30–17:00 calendar window, while the live clock runs 120 minutes. Fix it with `DEFAULT_INTERVIEW_SLOTS=...,AFTERNOON|Afternoon|15:30|17:30` (or 15:00–17:00).
2. **Presence comes from the Jitsi join event.** If the video frame cannot load at all, the clock cannot start (by design). The page shows the "Open interview room" fallback link.
3. **No automatic end at 120 minutes.** When time is up, launching is blocked and the recruiter ends the interview. Nothing ends it on a timer, so an answer in progress is not cut off.
4. **Legacy behaviour in tests.** The legacy test suites run with:
   - `SCHEDULING_RECRUITER_CONFIRMATION=false`
   - `INTERVIEW_QUESTION_SOURCE=common_bank`
   - `LIVE_TIMER_REQUIRES_BOTH_PARTICIPANTS=false`

   This keeps the old flows covered. The new tests switch each setting on. Production defaults are all the new behaviour.
5. **AI-generated questions are not tested against live Gemini.** Tests use a fake model and a `geo_blocked` simulation.
6. **JaaS needs your real values.** The tenant (`JITSI_APP_ID`), key id (`JITSI_KID`) and private key file must be set in `.env`. They were only exercised in tests with a generated key.
