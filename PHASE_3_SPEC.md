# VTAB Square -- Autonomous AI Recruitment Agent

## Phase 3: AI-Led Interview, Jitsi Meet, Live Answer Capture and Integrated Coding Assessment

### Codex implementation specification

**Prerequisite:** Phase 1 and Phase 2 are implemented, tested and
approved. Phase 3 begins only after a candidate has a confirmed
interview with a valid `interviews` record (Phase 2) and interview
schedule (`AppState.INTERVIEW_SCHEDULED`).

**Phase scope:** This phase contains only the interview experience:
Jitsi Meet session, AI interviewer, question delivery, candidate answer
capture, integrated coding assessment and passive proctor presence. It
does not implement resume intake, screening, scheduling, final hiring
decisions or offer management.

------------------------------------------------------------------------

# 1. Objective and boundaries

Build a secure interview experience in which:

1.  The candidate receives the confirmed interview invitation and Jitsi
    Meet link via the existing outbound email pipeline (`email_outbox` /
    Brevo / Gmail).
2.  The candidate opens a secure interview page associated with their
    application (`application_id`), interview round (`interview_round_id`),
    and Phase 2 `interviews` record (`interview_id`).
3.  The Jitsi Meet session opens within the interview page.
4.  The AI Interview Agent conducts the interview, presents questions
    and listens to candidate responses.
5.  Candidate answers are captured as audio/transcript and structured
    response records, with clear recording/transcription notice and
    consent.
6.  When the interview plan includes a coding assessment, the system
    launches an integrated code editor and sandbox in the same interview
    page, alongside the Jitsi session.
7.  The candidate writes and runs code in an isolated execution
    environment.
8.  A passive proctor can be present in the session to verify presence
    and provide operational oversight only. The proctor does not conduct
    the interview, score answers or make hiring decisions unless a
    separate approved process explicitly authorizes that.
9.  The system stores interview artifacts and produces a factual
    interview report for later authorized review in the Recruitment
    Dashboard (`/dashboard/{app_id}`).

**Phase 3 stops after the interview and any configured coding assessment
are completed, artifacts are persisted, and the interview report is made
available to authorized reviewers.** It must not make the final hiring
decision or send a rejection/offer email.

## 1.1 Important product and security clarification

Jitsi Meet is open-source software and can be self-hosted. Do not
describe it as a guaranteed zero-cost service: hosting, bandwidth, TURN
infrastructure, recording, monitoring and operations may incur costs.
Prefer a controlled self-hosted Jitsi deployment for production, or a
configured Jitsi provider for development/testing.

The code editor should appear in the same VTAB Square interview page as
the embedded Jitsi session. Do not assume a third-party Jitsi client can
safely host arbitrary code execution inside the Jitsi application window
itself. The integrated experience is a coordinated interview workspace
with a Jitsi video panel and a separate coding panel.

No technical measure can guarantee that a candidate cannot use external
assistance or another device. The product should reduce opportunities
for malpractice through transparent rules, isolated assessment
execution, randomized question variants where appropriate, audit
evidence and human review---not claim perfect prevention.

------------------------------------------------------------------------

# 2. Phase 3 architecture

``` text
Confirmed Interview (Phase 2: interviews + meeting_links + calendar_events)
        |
        v
Interview Invitation / Secure Candidate Link (email_outbox: Brevo / Gmail)
        |
        v
Candidate Token Validation + vtab_candidate_session + Consent + Device Check
        |
        v
VTAB Square Interview Workspace (served by FastAPI / app/web.py)
        |
        +------------------------------+
        |                              |
        v                              v
Embedded Jitsi Meet              Interview Control Panel
        |                              |
        |                              v
        |                       Master Interview Orchestrator
        |                              |
        |             +----------------+----------------+
        |             |                |                |
        |             v                v                v
        |        AI Interviewer   Question Bank    Interview State
        |             |
        |             v
        |      Speech / Live Audio
        |      - Ask question
        |      - Listen to answer
        |      - Clarify / repeat
        |      - Move to next question
        |             |
        |             v
        |      Transcript + Answer Capture
        |                              |
        |                              v
        |                       Coding Assessment Agent
        |                              |
        |                              v
        |                       Integrated Code Editor
        |                              |
        |                              v
        |                       Isolated Code Sandbox
        |                              |
        +------------------------------+
                       |
                       v
             Passive Proctor Presence
             (presence/operational oversight)
                       |
                       v
          Interview Artifacts + Audit Events
                       |
                       v
      SQLite (local/test) or PostgreSQL / Supabase + Private Storage
                       |
                       v
      Interview Report in Recruitment Dashboard (/dashboard/{app_id})
```

## 2.1 Core modules

-   **Interview Session Service:** Creates, opens, pauses, resumes and
    closes an interview session linked to a Phase 2 `interviews` record.
-   **Jitsi Integration Service:** Creates/validates room access and
    embeds Jitsi Meet in the candidate workspace.
-   **AI Interview Agent:** Delivers approved questions, listens, asks
    clarifying questions within policy and manages conversational flow.
-   **Question Plan Service:** Loads the approved role/round-specific
    interview plan and question sequence.
-   **Speech and Transcript Service:** Handles real-time audio
    interaction, speech-to-text/transcript capture and optional
    text-to-speech.
-   **Answer Capture Service:** Stores each answer against the correct
    question and interview session.
-   **Coding Assessment Service:** Presents coding tasks and manages
    test cases, execution requests and results.
-   **Sandbox Execution Service:** Executes untrusted candidate code in
    isolated, disposable environments.
-   **Proctor Presence Service:** Tracks whether the assigned proctor is
    present/connected and records operational events only.
-   **Interview Orchestrator:** Controls state, sequencing, time limits,
    interruptions and recovery, reusing `app/orchestrator.py` and
    `agent_tasks` / `workflow_events` patterns.
-   **Report Service:** Produces a factual transcript/answer/coding
    summary for authorized human review on the Recruitment Dashboard.

------------------------------------------------------------------------

# 3. Candidate journey

``` text
Candidate receives confirmed interview email (Phase 2 / Phase 3 invitation)
        |
        v
Opens secure interview link (/interview/candidate?token=...)
        |
        v
Validate token, candidate, application and Phase 2 interview record
(set vtab_candidate_session cookie; block access to /dashboard & /admin*)
        |
        v
Show interview instructions, privacy notice and consent
        |
        v
Device/browser checks
(camera, microphone, speakers, connectivity)
        |
        v
Candidate joins embedded Jitsi room
        |
        v
Proctor presence check (if configured)
        |
        v
AI interviewer introduces session and explains format
        |
        v
Ask question 1
        |
        v
Listen, transcribe and save answer
        |
        v
Continue through approved interview questions
        |
        +--> If coding assessment is configured:
        |       Open coding panel in same workspace
        |       Present task and constraints
        |       Candidate writes and runs code
        |       Save code versions, runs and test results
        |       Return to interview questions if configured
        |
        v
AI interviewer confirms completion
        |
        v
Candidate leaves session (candidate-only completion page; NO /dashboard links)
        |
        v
Persist final transcript, answers, code artifacts and events
        |
        v
Generate interview report for authorized reviewer in /dashboard/{app_id}
        |
        v
INTERVIEW_COMPLETED
```

------------------------------------------------------------------------

# 4. Jitsi Meet integration

## 4.1 Requirements

-   Embed Jitsi Meet in the VTAB Square interview workspace using the
    supported Jitsi integration approach (for example, Jitsi IFrame API
    or the supported SDK for the chosen deployment).
-   Use a unique room per interview session; room names must be
    unpredictable and not expose candidate personal data.
-   Configure authentication/token-based access where supported by the
    selected Jitsi deployment.
-   Use waiting-room/lobby controls where available.
-   Restrict room access to the candidate, assigned proctor and
    authorized interview participants.
-   Prevent unauthorized room reuse after the interview is closed.
-   Configure recording only if required, legally reviewed, disclosed
    and consented to.
-   Handle reconnects, network changes, browser permission failures and
    Jitsi service outages.
-   Keep the Jitsi room ID, provider event references and session
    timestamps in the database (linked to `meeting_links` /
    `interview_sessions`).
-   Do not put long-lived Jitsi admin secrets in frontend code.

## 4.2 Candidate workspace layout

The interview page should contain:

-   Jitsi video/audio panel.
-   AI interviewer status (listening, speaking, processing, paused).
-   Current question and question progress indicator, where showing
    progress is part of the approved interview format.
-   Captions/transcript visibility setting if supported.
-   Microphone/camera/network status.
-   Interview timer and remaining time where appropriate.
-   Coding editor panel when the assessment is active.
-   Run/submit controls and test-result area.
-   Clear help/technical-support control.
-   Consent and recording indicator.

The workspace must be responsive and accessible. Provide keyboard
navigation, readable contrast and clear error messages. Candidate-facing
workspace, completion, expired, and error pages must **never** render
links to `/dashboard`, `/admin/*`, or internal recruiter routes.

## 4.3 Jitsi failure scenarios

  -----------------------------------------------------------------------
  Scenario                            Required behaviour
  ----------------------------------- -----------------------------------
  Candidate cannot join               Show troubleshooting and retry;
                                      notify support if unresolved

  Microphone permission denied        Explain browser permission steps;
                                      allow retry

  Camera unavailable                  Follow configured interview policy;
                                      do not automatically fail candidate

  Network drops briefly               Preserve interview state and allow
                                      rejoin

  Candidate reconnects                Resume from last durable
                                      question/session state

  Jitsi service outage                Pause session, preserve state and
                                      offer authorized
                                      reschedule/recovery

  Proctor disconnects                 Record event; apply configured
                                      grace period and notify operator

  Unauthorized participant joins      Remove/block where deployment
                                      supports it; log security event

  Candidate opens expired link        Deny access and provide safe
                                      contact instructions (no
                                      `/dashboard` link)

  Room is reused or collision occurs  Reject and generate a unique
                                      session room

  Session ends unexpectedly           Persist partial artifacts and mark
                                      `INTERRUPTED`, not completed
  -----------------------------------------------------------------------

------------------------------------------------------------------------

# 5. AI Interview Agent

## 5.1 Responsibilities

-   Introduce itself as the AI interviewer.
-   Explain the interview structure, duration and interaction rules.
-   Ask questions from the approved interview plan.
-   Ask one question at a time unless the plan specifies otherwise.
-   Listen to candidate responses and capture them.
-   Ask neutral clarification questions when the answer is inaudible,
    incomplete or ambiguous.
-   Allow the candidate to request repetition or clarification.
-   Manage question timing and transitions.
-   Respect configured breaks and accessibility accommodations.
-   Avoid giving away expected answers or coaching the candidate.
-   Avoid inventing questions outside the approved question plan unless
    an authorized adaptive-question policy allows it.
-   End the interview politely and explain what happens next.

## 5.2 Question plan

Question plans must be stored as structured data and versioned. Each
plan should contain:

-   Job ID (`job_openings.id`) and interview round ID
    (`interview_rounds.id`).
-   Plan version and approval status.
-   Question ID and sequence.
-   Question text and optional spoken form.
-   Competency/skill being assessed.
-   Question type (technical, behavioural, situational, coding,
    role-specific).
-   Expected duration.
-   Follow-up/clarification rules.
-   Whether the question is mandatory.
-   Any rubric used by a later authorized evaluation stage.
-   Language and accessibility notes.

The AI must use the approved plan for the current application and round.
Do not let the model invent an unapproved assessment plan at runtime.

## 5.3 Interview conversation scenarios

  -----------------------------------------------------------------------
  Scenario                            Agent behaviour
  ----------------------------------- -----------------------------------
  Candidate asks to repeat question   Repeat the same question

  Candidate asks what a term means    Provide only permitted neutral
                                      clarification

  Candidate asks for the answer       Politely explain it cannot provide
                                      the answer

  Candidate answer is inaudible       Ask candidate to repeat; retain
                                      audio-quality warning

  Candidate pauses to think           Wait within configured timeout

  Candidate gives a very short answer Ask a neutral follow-up if the plan
                                      permits

  Candidate gives a long answer       Let them finish; then move on
                                      within time policy

  Candidate answers a different       Ask them to address the current
  question                            question or record the response as
                                      given

  Candidate asks an unrelated         Answer only from approved interview
  question                            information or defer to recruiter

  Candidate requests a break          Pause timer/session according to
                                      policy

  Candidate requests accommodation    Pause and route to authorized
                                      human; do not penalize

  Candidate switches language         Follow configured
                                      supported-language policy or
                                      request clarification

  Candidate becomes disconnected      Pause, persist state and resume
                                      after rejoin

  AI speech service fails             Switch to approved text fallback or
                                      pause/escalate

  Transcript confidence is low        Mark uncertain; do not fabricate
                                      words

  Candidate withdraws                 Stop interview, save permitted
                                      artifacts and close session as
                                      withdrawn

  Candidate refuses                   Follow disclosed policy: continue
  recording/transcription             only if a non-recorded alternative
                                      is approved, otherwise pause and
                                      escalate; never secretly record

  Candidate asks about privacy        Give approved privacy/retention
                                      explanation

  Interview time expires              Finish current answer safely,
                                      explain time limit and close
                                      according to policy
  -----------------------------------------------------------------------

## 5.4 AI voice and model integration

-   Use the approved Gemini Live API (`google-genai`) or another
    explicitly configured speech-capable provider through a backend
    adapter.
-   Keep API credentials on the server (`GEMINI_API_KEY` in `.env`).
-   Do not expose model API keys to the browser.
-   Support streaming audio/text and interruption handling where
    supported by the provider.
-   Separate question text, spoken audio, raw transcript and normalized
    transcript.
-   Store provider/session IDs and model/prompt versions for
    reproducibility.
-   Provide a text fallback if real-time speech is unavailable and the
    interview policy permits it (including `SIMULATION` mode where
    Gemini is `OFF`).
-   Apply bounded timeouts and retries; do not replay a question
    repeatedly without tracking the state.

------------------------------------------------------------------------

# 6. Answer capture, transcript and recording

## 6.1 What to capture

For each question, capture:

-   Interview session ID.
-   Question ID and plan version.
-   Start/end timestamps.
-   Raw transcript segment, where consented.
-   Normalized transcript, kept separately from the raw version.
-   Audio/video artifact references only if recording is explicitly
    enabled and consented.
-   Transcript confidence and recognition warnings.
-   Candidate correction/clarification if provided.
-   Whether the answer was complete, interrupted or timed out.
-   AI follow-up questions and candidate responses.
-   Any technical interruption during the answer.

Do not silently alter a candidate's words. Any transcript cleanup must
be stored as a separate derived representation with traceability to the
source transcript.

## 6.2 Recording and privacy

Before joining, clearly disclose:

-   Whether audio is streamed to an AI service.
-   Whether audio is stored.
-   Whether video is recorded or only used for live conferencing.
-   Whether transcription is enabled.
-   Who can access the transcript/recording.
-   Retention period and deletion/contact process.
-   Whether a human proctor is present.
-   What happens if the candidate does not consent.

Obtain the required consent before recording or transcription. Apply the
organization's legal/privacy review for relevant jurisdictions. Minimize
collection and restrict access. Never activate hidden recording or
covert monitoring.

## 6.3 Transcript quality and fairness

-   Mark low-confidence speech recognition.
-   Do not treat accent, speaking speed, disability-related speech
    patterns or audio quality as evidence of competence.
-   Provide reasonable accommodations and a non-voice alternative where
    policy requires.
-   Do not automatically fail a candidate because a transcript is
    incomplete.
-   Preserve original transcript segments for authorized review.

------------------------------------------------------------------------

# 7. Integrated coding assessment

## 7.1 User experience

When a coding round is configured, the candidate workspace displays:

-   Jitsi video/audio panel.
-   Coding problem statement.
-   Language selector limited to approved languages.
-   Code editor.
-   Run code button.
-   Submit solution button.
-   Console/output panel.
-   Visible sample test results.
-   Remaining time.
-   Save/restore draft state where appropriate.
-   Help/technical issue control.

The coding panel is part of the same VTAB Square interview workspace. It
is not an arbitrary executable embedded into the Jitsi room.

## 7.2 Assessment definition

Each coding assessment must be preconfigured and approved. Store:

-   Assessment ID and version.
-   Job (`job_openings.id`) and interview round (`interview_rounds.id`).
-   Problem statement and constraints.
-   Supported programming languages.
-   Time and memory limits.
-   Sample tests.
-   Hidden test cases stored server-side.
-   Allowed libraries.
-   Scoring rubric and test weights, if used.
-   Starter code.
-   Submission deadline.
-   Whether internet access is disabled.
-   Whether multiple attempts are allowed.

Do not let the AI invent hidden tests during the live session.
Assessment content and scoring rules must be versioned and approved
before the candidate starts.

## 7.3 Secure sandbox requirements

Candidate code is untrusted and must execute only in a strongly isolated
disposable environment.

-   Never execute candidate code in the FastAPI application process or
    on the host.
-   Use disposable containers or microVMs with a hardened runtime.
-   Run as a non-root user.
-   Disable outbound network access by default.
-   Do not mount host filesystem paths or application secrets.
-   Use read-only base filesystem where possible and a bounded temporary
    workspace.
-   Apply strict CPU, memory, process, file-size and wall-clock limits.
-   Enforce per-candidate and global concurrency limits.
-   Kill all child processes after timeout.
-   Destroy the execution environment after each run or assessment
    according to retention policy.
-   Prevent access to Docker socket, cloud metadata endpoints, internal
    services and other tenants.
-   Apply syscall/security profiles (e.g. seccomp/AppArmor or
    equivalent).
-   Keep hidden test cases and expected outputs on the server.
-   Return only permitted test feedback to the candidate.
-   Log execution metadata without exposing other candidates' code or
    results.

A container alone is not a complete security boundary. For production,
use a hardened sandbox provider or microVM-based isolation and conduct a
security review before executing untrusted code.

## 7.4 Coding execution flow

``` text
Assessment becomes active
  -> Load approved problem/version
  -> Candidate selects permitted language
  -> Candidate writes code
  -> Candidate clicks Run
  -> Backend validates session, assessment and rate limits
  -> Create isolated execution environment
  -> Execute with CPU/memory/time/network restrictions
  -> Run visible sample tests and approved hidden tests as configured
  -> Capture stdout/stderr/exit code/test outcomes
  -> Return permitted result to candidate
  -> Persist code snapshot and run metadata
  -> Candidate submits final solution
  -> Freeze final submission and record timestamp/hash
  -> Destroy sandbox
  -> Mark coding assessment completed
```

## 7.5 Coding assessment scenarios

  -----------------------------------------------------------------------
  Scenario                            Required behaviour
  ----------------------------------- -----------------------------------
  Candidate runs valid code           Execute in sandbox and return
                                      output

  Code has compile/syntax error       Return bounded error output; allow
                                      retry

  Infinite loop                       Kill at time limit and record
                                      timeout

  Memory exhaustion                   Terminate execution and record
                                      resource-limit result

  Candidate attempts network access   Block network and record security
                                      event

  Candidate attempts filesystem       Isolation must prevent host access;
  escape                              terminate and log

  Candidate attempts to read secrets  No secrets are mounted;
                                      terminate/log suspicious access

  Unsupported language                Reject and show supported language
                                      list

  Sandbox service unavailable         Preserve code; pause timer under
                                      policy and retry/escalate

  Run request submitted twice         Idempotently handle or create
                                      distinct numbered runs

  Candidate refreshes browser         Restore latest saved code/session
                                      state after reauthentication

  Candidate disconnects               Preserve code and assessment state;
                                      apply configured grace period

  Time expires                        Freeze submission; preserve latest
                                      saved code and mark timeout

  Candidate submits final solution    Freeze final snapshot and stop
                                      further edits

  Hidden tests fail                   Return only approved feedback; keep
                                      hidden test details private

  Candidate asks AI for solution      AI interviewer follows assessment
                                      policy and does not provide answers

  Proctor reports concern             Record an observation for human
                                      review; do not auto-accuse or
                                      auto-fail
  -----------------------------------------------------------------------

## 7.6 Malpractice prevention and integrity

The system should reduce opportunities for malpractice without claiming
it can fully prevent external assistance.

Permitted safeguards, subject to clear candidate notice and policy:

-   Randomized question order or equivalent approved variants.
-   Per-candidate assessment variants with comparable difficulty.
-   Server-side hidden test cases.
-   Disabled sandbox network access.
-   Time limits and submission timestamps.
-   Immutable code snapshots and execution logs.
-   Detect repeated identical submissions or unusual execution patterns
    for human review.
-   Proctor presence and manual incident notes.
-   Optional screen-sharing only if explicitly disclosed, consented and
    technically supported by the chosen conferencing arrangement.

Do not secretly inspect unrelated browser tabs, personal files, devices
or accounts. Do not use face recognition, emotion inference or automated
gaze-based cheating accusations. Do not automatically fail a candidate
based on a single anomaly. Flag evidence for authorized human review.

------------------------------------------------------------------------

# 8. Passive proctor presence

The proctor's role in this phase is **presence and operational oversight
only**.

The proctor may:

-   Join the Jitsi session as an authorized participant.
-   Confirm that the candidate and interviewer session are present.
-   Observe whether the session is functioning.
-   Report technical problems.
-   Record factual operational incidents (e.g. repeated disconnection or
    candidate unable to hear audio).
-   Escalate an incident to the authorized recruitment owner.

The proctor must not:

-   Ask interview questions on behalf of the AI.
-   Coach the candidate.
-   Score or evaluate candidate answers.
-   Make shortlist/rejection/hiring decisions.
-   Make unsupported accusations of malpractice.
-   Access candidate information outside the assigned interview.

Store proctor identity, join/leave timestamps and factual incident
notes. Make proctor presence visible to the candidate in the interview
instructions. If the proctor is absent, follow the configured policy:
wait for a grace period, continue only if the organization explicitly
permits it, or pause/escalate. Do not silently change the policy.

------------------------------------------------------------------------

# 9. Interview state machine

Use durable, validated states on `interview_sessions.status`:

``` text
INTERVIEW_READY
INVITATION_SENT
CANDIDATE_LINK_OPENED
IDENTITY_VERIFICATION_PENDING
CONSENT_PENDING
DEVICE_CHECK_PENDING
WAITING_FOR_PROCTOR
WAITING_FOR_PARTICIPANTS
JITSI_SESSION_JOINING
INTERVIEW_IN_PROGRESS
QUESTION_PRESENTED
ANSWER_CAPTURE_IN_PROGRESS
ANSWER_CAPTURED
INTERVIEW_PAUSED
INTERVIEW_RESUMING
CODING_ASSESSMENT_READY
CODING_ASSESSMENT_IN_PROGRESS
CODE_EXECUTION_PENDING
CODE_EXECUTION_RUNNING
CODE_EXECUTION_COMPLETED
CODING_SUBMISSION_FINALIZED
INTERVIEW_COMPLETING
INTERVIEW_COMPLETED
INTERVIEW_INTERRUPTED
INTERVIEW_WITHDRAWN
INTERVIEW_FAILED
ARTIFACTS_PENDING
REPORT_PENDING
REPORT_READY
```

Do not use one state to represent multiple independent facts. Jitsi
connection state, consent state, question state, coding assessment state
and proctor presence should be separately persisted and correlated to
the overall interview session.

Keep `applications.state` (`AppState` in `app/domain/states.py`)
synchronized only at coarse lifecycle milestones (starting from Phase 2's
`INTERVIEW_SCHEDULED`), and update the `applications` CHECK constraint
in the Phase 3 migration (`0004`) if any new `AppState` values (such as
`INTERVIEW_IN_PROGRESS`, `INTERVIEW_COMPLETED`, `INTERVIEW_INTERRUPTED`)
are added.

------------------------------------------------------------------------

# 10. Database additions for Phase 3

Reuse Phase 1 and Phase 2 tables (`job_openings`, `candidates`,
`applications`, `interview_rounds`, `interviews`, `interview_attendees`,
`calendar_events`, `meeting_links`, `email_outbox`, `agent_tasks`,
`workflow_events`, `schema_migrations`). Add migration `0004` (in both
SQLite and PostgreSQL/Supabase DDL) for:

  --------------------------------------------------------------------------
  Table                               Purpose
  ----------------------------------- --------------------------------------
  `interview_sessions`                Session, `application_id`,
                                      `interview_id`, `interview_round_id`,
                                      status, Jitsi room reference and
                                      timestamps

  `interview_participants`            Candidate, AI interviewer, proctor and
                                      authorized participants

  `interview_question_plans`          Approved versioned question plans

  `interview_questions`               Question text, order, type, competency
                                      and timing

  `interview_question_events`         Presented/repeated/skipped/completed
                                      events

  `interview_answers`                 Answer metadata and transcript
                                      references

  `transcript_segments`               Timestamped raw/derived transcript
                                      segments and confidence

  `recording_artifacts`               Optional consented audio/video
                                      recording references

  `interview_consents`                Notice version, consent choice,
                                      timestamp and scope

  `interview_device_checks`           Browser, microphone, camera and
                                      connectivity check results

  `proctor_sessions`                  Proctor identity, join/leave and
                                      presence state

  `proctor_incidents`                 Factual operational notes and
                                      escalation status

  `coding_assessments`                Approved assessment definition/version

  `coding_submissions`                Candidate final code snapshots and
                                      hashes

  `code_execution_runs`               Execution metadata, status, resource
                                      usage and output reference

  `code_test_results`                 Visible/hidden test result metadata
                                      with restricted visibility

  `sandbox_sessions`                  Disposable execution environment
                                      metadata and lifecycle

  `interview_artifacts`               Transcript/report/code artifact
                                      references

  `interview_reports`                 Factual summary for authorized review

  `interview_audit_events`            Immutable session and action history
  --------------------------------------------------------------------------

Every row must be linked to `application_id`, `interview_round_id`,
`interview_id` (Phase 2), and `interview_session_id` as applicable. Use
the configured storage backend (`local` in development/testing, private
S3/Supabase Storage with short-lived signed URLs in production) for
audio/video/transcript exports and code artifacts.

------------------------------------------------------------------------

# 11. API and service boundaries

Expose candidate-authenticated interview workspace/API endpoints and
recruiter-facing report endpoints such as:

``` text
GET  /interview/candidate?token=...
POST /api/interviews/{session_id}/join
POST /api/interviews/{session_id}/consent
POST /api/interviews/{session_id}/device-check
POST /api/interviews/{session_id}/pause
POST /api/interviews/{session_id}/resume
POST /api/interviews/{session_id}/complete

GET  /api/interviews/{session_id}/workspace
GET  /api/interviews/{session_id}/current-question
POST /api/interviews/{session_id}/answers
POST /api/interviews/{session_id}/transcript-segments

GET  /api/interviews/{session_id}/coding-assessment
POST /api/interviews/{session_id}/code-runs
POST /api/interviews/{session_id}/code-submissions
GET  /api/interviews/{session_id}/code-runs/{run_id}

POST /api/interviews/{session_id}/proctor/presence
POST /api/interviews/{session_id}/proctor/incidents

GET  /api/interviews/{session_id}/report
GET  /dashboard/{app_id}   (renders Phase 3 interview report panel)
```

These are illustrative route contracts; inspect `app/web.py` and adapt
without duplicating existing routes or breaking Phase 1/2 endpoints.

**Access-control alignment with `app/web.py`:**
-   Do **not** add a built-in `/login` gate or redirect on `/dashboard`
    or recruiter routes (recruiter authentication is managed separately
    by the project owner).
-   Keep `rbac_guard` enforcing strict candidate isolation: any request
    carrying `vtab_candidate_session` or a candidate token (`OFR-...`,
    `INT-...`) must be blocked (`403 Unauthorized Access`) from
    `/dashboard`, `/dashboard/*`, `/admin*`, `/activity-logs`,
    `/api/applications`, `/api/live-events`, `/documents/*`,
    `/emails/poll`, `/events/stream`, and `/api/interviews/{session_id}/report`.
-   Enforce signed single-purpose candidate session tokens, session
    ownership, CSRF/origin validation, rate limits, and request
    validation on all `/api/interviews/{session_id}/*` endpoints. Never
    trust a `session_id` alone as authorization.

------------------------------------------------------------------------

# 12. Security, privacy and operational requirements

-   Use short-lived, single-purpose candidate access tokens (bound to the
    candidate, application, and interview session).
-   Bind access to the correct candidate/application/interview session
    and enforce `rbac_guard` candidate-session isolation from internal
    dashboard/admin routes.
-   Keep Jitsi secrets, Gemini keys (`GEMINI_API_KEY`) and sandbox
    credentials on the server.
-   Encrypt sensitive data in transit and at rest.
-   Store recordings only if explicitly enabled and consented.
-   Keep transcript and recording retention configurable and documented.
-   Apply role-based access to candidate artifacts; never expose
    `/dashboard` links on candidate-facing pages.
-   Use private storage (`local` for dev/test, private buckets and
    expiring signed URLs for production).
-   Sanitize all transcript, code and report content before rendering.
-   Treat AI outputs and candidate code as untrusted.
-   Rate-limit audio, transcript and code execution endpoints.
-   Apply per-candidate and global sandbox concurrency limits.
-   Audit access to recordings, transcripts, code and reports.
-   Provide a kill switch to stop AI interviewing and code execution.
-   Never allow the sandbox to access production database credentials or
    internal network services.
-   Have legal/security review of recording, transcription, proctoring
    and candidate notice before production launch.

------------------------------------------------------------------------

# 13. Recovery and exception handling

  -----------------------------------------------------------------------
  Failure                             Required behaviour
  ----------------------------------- -----------------------------------
  Candidate link expired              Deny and request authorized reissue
                                      (no `/dashboard` link)

  Candidate fails identity validation Pause and route to support

  Consent declined                    Follow approved alternative/pause
                                      policy; do not record

  Browser lacks microphone            Explain and retry; offer approved
                                      alternative

  Jitsi unavailable                   Pause and preserve interview state

  Candidate disconnects               Persist state and allow configured
                                      rejoin window

  AI Live API unavailable             Use approved text fallback or
                                      pause/escalate

  Transcript service fails            Preserve available source data;
                                      mark transcript incomplete

  Question repeats due to retry       Use question event/idempotency key
                                      to avoid accidental duplicate
                                      progression

  Candidate asks for break            Pause timer/session according to
                                      policy

  Proctor disconnects                 Record and apply configured
                                      grace/continue/pause rule

  Sandbox unavailable                 Preserve code and pause/extend
                                      timer only according to policy

  Code execution times out            Terminate isolated run and report
                                      timeout

  Sandbox worker crashes              Mark run failed; retry safely with
                                      a fresh isolated environment

  Candidate refreshes page            Restore authorized session state
                                      and latest saved code

  Interview timer expires             Freeze according to policy and
                                      finalize partial artifacts

  Storage upload fails                Keep task pending; retry without
                                      losing source data

  Database outage                     Stop new side effects;
                                      persist/retry from durable queue

  Unauthorized access attempt         Deny (`403`), audit and alert

  Interview interrupted permanently   Preserve partial artifacts and mark
                                      `INTERVIEW_INTERRUPTED`
  -----------------------------------------------------------------------

------------------------------------------------------------------------

# 14. Testing and acceptance criteria

## 14.1 Jitsi and workspace tests

1.  Candidate opens a valid interview link.
2.  Expired/invalid link is rejected (with no `/dashboard` link).
3.  Candidate joins Jitsi successfully.
4.  Microphone permission denied and then recovered.
5.  Camera unavailable under configured policy.
6.  Candidate disconnects and rejoins.
7.  Jitsi service outage.
8.  Unauthorized participant attempts to join.
9.  Proctor joins, disconnects and rejoins.
10. Interview room is not reusable after closure.
11. Candidate session (`vtab_candidate_session` / token) is blocked
    (`403`) from `/dashboard`, `/admin*`, and `/api/interviews/*/report`.

## 14.2 AI interviewer and answer-capture tests

12. AI introduces itself and asks the first approved question.
13. Candidate asks to repeat a question.
14. Candidate gives a clear answer.
15. Candidate answer is inaudible.
16. Candidate pauses for a long time.
17. Candidate asks for the answer.
18. Candidate asks an unrelated question.
19. Candidate requests a break.
20. Candidate requests accommodation.
21. Candidate changes language.
22. AI speech service fails (text fallback works).
23. Transcript confidence is low.
24. Candidate withdraws.
25. Consent is declined.
26. Candidate requests correction of transcript.

## 14.3 Coding sandbox tests

27. Valid code compiles/runs.
28. Syntax error.
29. Infinite loop.
30. Memory exhaustion.
31. Network access attempt.
32. Filesystem escape attempt.
33. Secret/environment probing attempt.
34. Unsupported language.
35. Sandbox service outage.
36. Duplicate run request.
37. Browser refresh and code restore.
38. Candidate disconnects during code execution.
39. Time expires during assessment.
40. Final submission is frozen.
41. Hidden tests remain hidden from candidate.
42. Sandbox is destroyed after execution/assessment.
43. Two candidates' sandboxes cannot access each other.

## 14.4 Proctor, privacy and recovery tests

44. Proctor presence and absence policy.
45. Proctor records an operational incident.
46. Proctor cannot access an unassigned interview.
47. Recording/transcription consent is persisted.
48. Recording disabled means no recording artifact is created.
49. Unauthorized transcript/report access is denied.
50. Worker restart during interview.
51. Storage outage and recovery.
52. Database outage and recovery.
53. Global interview kill switch.
54. Partial interview is correctly marked interrupted.
55. Interview report is generated only after completion/authorized
    partial close.

## 14.5 Phase 3 acceptance criteria

Phase 3 is complete only when:

-   A confirmed Phase 2 interview (`interviews` record) can open in the
    VTAB Square workspace.
-   Jitsi Meet works with controlled room access.
-   Candidate notice and consent are handled before any configured
    recording/transcription.
-   The AI interviewer asks the approved questions in order.
-   Candidate answers are captured against the correct question with
    timestamps and confidence metadata.
-   Repetition, clarification, pause, disconnect and failure scenarios
    are handled.
-   Coding assessment appears in the same interview workspace.
-   Candidate code runs only in a strongly isolated sandbox with
    resource/network restrictions.
-   Final code submission and execution history are persisted.
-   Proctor presence is tracked as presence/operational oversight only.
-   The system does not make automatic malpractice accusations or final
    hiring decisions.
-   A factual interview report and artifacts are available to authorized
    reviewers in `/dashboard/{app_id}` (and blocked for candidates).
-   All existing Phase 1 and Phase 2 tests plus Phase 3 tests pass with
    no unresolved critical/high-severity defects.

------------------------------------------------------------------------

# 15. Codex execution instructions

## Before coding

1.  Inspect the existing repository, current Phase 1/2 implementation,
    `README.md`, `PHASE_2_SPEC.md`, `requirements.txt`, DB migrations
    (`0001`-`0003`) and tests.
2.  Confirm the Phase 2 `interviews`, `interview_rounds`, `candidates`,
    `applications`, and `meeting_links` / `calendar_events` metadata can
    be consumed.
3.  Map existing modules to this specification; reuse `app/orchestrator.py`,
    `app/db/`, `app/integrations/` (Brevo/Gmail), `app/scheduling/`,
    `app/web.py` (`rbac_guard`, SSE/live-events), and `app/logging_setup.py`.
4.  Identify missing infrastructure for Jitsi, speech streaming,
    transcript capture and isolated code execution.
5.  Propose a deployment design for Jitsi and the sandbox before
    implementation.
6.  Do not start executing untrusted code until the sandbox threat model
    and isolation tests are reviewed.
7.  Do not modify Phase 1/2 behaviour or remove/break `/dashboard`
    access (do not add a `/login` gate to `/dashboard`).

## Implementation order

1.  Interview session schema (`0004` migration + `--schema-sql`), state
    machine and secure candidate access (`INT-...` token + `rbac_guard`).
2.  Candidate interview workspace shell (no `/dashboard` links).
3.  Jitsi integration and room access.
4.  Consent, privacy notice and device checks.
5.  AI Interview Agent and approved question-plan loading.
6.  Real-time audio/speech and transcript capture (with text fallback).
7.  Per-question answer persistence and recovery.
8.  Coding assessment UI and approved assessment definitions.
9.  Isolated sandbox execution service and security tests.
10. Proctor presence and incident recording.
11. Interview artifact storage and factual report generation (rendered in
    `/dashboard/{app_id}`).
12. End-to-end tests and operational documentation.

## Operating modes

``` bash
python run.py --mode simulation --web
python run.py --mode test --web
python run.py --mode production --web
```

-   **Simulation:** Mock Jitsi, speech provider, proctor and sandbox;
    use synthetic candidate data (`gemini: OFF` supported via text
    fallback).
-   **Test:** Use a designated Jitsi test deployment, test model
    credentials and disposable test sandboxes; outbound emails use
    configured Brevo/Gmail.
-   **Production:** Require validated Jitsi authentication, reviewed
    sandbox isolation, approved privacy notice/consent, retention
    settings, monitoring and kill switches.

## Phase gate

-   Implement Phase 3 only after Phases 1 and 2 are approved.
-   Do not implement final hiring decisions or offer/rejection
    communications.
-   Demonstrate one complete AI-led interview with captured answers.
-   Demonstrate one coding assessment in the same workspace.
-   Demonstrate sandbox isolation and resource-limit enforcement.
-   Demonstrate proctor presence without proctor evaluation.
-   Demonstrate disconnect/recovery and partial-interview handling.
-   Provide a completion report with modules, migrations, configuration,
    tests, limitations, security review and deployment instructions.

## Required Codex completion report

1.  Implemented modules and repository structure.
2.  Database migrations (`0004`) and state machine.
3.  Jitsi deployment/configuration and access model.
4.  Speech/AI provider configuration.
5.  Consent and recording behaviour.
6.  Sandbox isolation design and security test evidence.
7.  Proctor permissions and boundaries.
8.  Local run/deployment instructions.
9.  Tests executed with pass/fail results.
10. Known limitations and unresolved risks.
11. Exact handoff state for the next phase.

------------------------------------------------------------------------

# 16. Final expected outcome

After Phase 3, a shortlisted candidate whose interview has been
scheduled can enter a secure VTAB Square interview workspace, join an
embedded Jitsi Meet session, complete an AI-led interview using approved
questions, have their answers captured with consent and traceability,
and complete a coding assessment in an integrated editor backed by an
isolated execution sandbox. A passive proctor may be present for
attendance and operational oversight only. The system stores the
interview artifacts and produces a factual report for authorized human
review on the Recruitment Dashboard.

**Phase 3 does not decide whether the candidate is hired or rejected.**
That decision belongs to a later, separately approved evaluation and
human decision phase.
