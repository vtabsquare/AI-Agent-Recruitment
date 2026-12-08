# VTAB Square – Customized Jitsi Meet & Live AI Interview Workflow Requirements

**Document Status:** Requirement Specification for Manager Review & Engineering Implementation (Claude / Codex)  
**Target Codebase:** `vtab_recruitment_agent`  
**Constraint:** Extend the existing Phase 1, Phase 2, and Phase 3 codebase. **Do not rebuild the application or break existing workflows.**

---

## 1. Project Overview

VTAB Square's recruitment platform already automates resume intake and scoring (Phase 1), interview slot scheduling and calendar booking (Phase 2), and an initial AI interview workspace with Jitsi/coding modules (Phase 3). Currently, however, Phase 2 scheduling generates and emails a **Google Meet** link (`https://meet.google.com/...`) as the final interview room, and Phase 3 separates role question banks into **Set A** and **Set B** while running a self-paced candidate flow.

This specification defines the complete upgrade to replace Google Meet with a **customized, role-aware Jitsi Meet live interview system** featuring:

1. **Google Meet Replacement:** Automated generation of a customized Jitsi Meet room during interview scheduling, with separate authenticated **Candidate** and **Recruiter** join links.
2. **Candidate Screen:** Customized Jitsi video room on the left (`Mic`, `Video`, `Raise Hand`), real-time `Answer` panel on the right (displays the active question pushed by the recruiter, supports typed and voice-recorded + Speech-to-Text answers, and includes a `Submit` button), plus tab-switch / window-leave monitoring and violation handling.
3. **Recruiter Screen 1 (Live Interview & Scoring):** Opens alongside Screen 2 when the recruiter clicks the Recruiter Link. Displays `Live Monitoring` (`Live` while active, `Live Ended` once closed), the Jitsi `Meeting Video Screen` (`Mic`, `Video`, `Raise Hand`), the `Generated question` container with an orange `Launch Button` to push questions one by one to the candidate, and the real-time `Scoring System` container on the right.
4. **Recruiter Screen 2 (Question Checklist & Audit Trail):** Opens simultaneously with Recruiter Screen 1. Displays `Live Monitoring` (`Live` / `Live Ended`), the complete one-by-one interview question checklist with checkboxes for recruiter tracking, and a live `Audit trail` container on the right.
5. **Common Question Bank:** Consolidates Set A and Set B into a single unified **Common Question Bank** per job role while preserving existing question generation, approval, versioning, and knowledge-base reference answers.
6. **AI Semantic Answer Evaluation:** Automatically compares each submitted candidate answer against the knowledge-base reference answer and awards scores (`9/10` at ≥90%, `8/10` at 80–89%, `7/10` at 70–79% as `Correct`; `0/10` and `Wrong` below 70%), persisting results and generating a final AI Evaluation Report.

---

## 2. Existing Application Analysis

A static analysis of `vtab_recruitment_agent` confirms the following existing architecture and integration points:

### 2.1 Calendar & Google Meet Coupling (Phase 2)
- **`app/integrations/calendar.py`**:
  - `CalendarProvider` (protocol) defines `ensure_meet(self, event_id: str, key: str) -> dict`.
  - `GoogleCalendarProvider.ensure_meet` requests `conferenceData` (`hangoutsMeet`) and `event_summary` reads `ev.get("hangoutLink")` into `meet_url`.
  - `SimCalendarProvider.ensure_meet` generates simulated `https://meet.google.com/sim-...` URLs.
- **`app/scheduling/agent.py`**:
  - Lines `830–860` & `895`: Calls `ctx.calendar.ensure_meet(...)`, validates `(ev.get("meet_url") or "").startswith("https://meet.google.com/")`, and writes `ev["meet_url"]` to `MeetingLink.url` (`mlink.url`) and `Interview.meet_url` (`iv.meet_url`).
  - Lines `924`, `1134`, `1293`: Embeds `iv.meet_url` into confirmation emails and interview payloads.
- **`app/db/models.py`**:
  - `Interview` (`meet_url`, `calendar_event_id`, `status`) and `MeetingLink` (`url`, `provider_event_id`, `status`).
- **`app/web.py`**:
  - Lines `335`, `1732`, `1838`, `1890`, `1950`: Exposes `meet_url` in dashboard and API responses.

### 2.2 Jitsi & Interview Workspace Infrastructure (Phase 3)
- **`app/interview/jitsi.py`**:
  - `JitsiJoinConfig` and `JitsiIntegrationService` already exist for deterministic room naming and optional HS256 JWT generation using `jitsi_domain`, `jitsi_app_id`, and `jitsi_jwt_secret` from `app/config.py`.
- **`app/db/models.py`**:
  - Already provides `InterviewSession`, `InterviewQuestionPlan`, `InterviewQuestion`, `InterviewAnswer`, `TranscriptSegment`, `RecordingArtifact`, `InterviewAuditEvent`, and `InterviewReport`.
- **`app/web.py`**:
  - `rbac_guard` blocks candidate tokens (`OFR-`, `INT-`, `PRC-`, `vtab_candidate_session`) from recruiter/admin routes (`/dashboard`, `/admin*`, `/api/applications`, `/api/interviews/*/report`).
  - Existing routes include `/interview/candidate` and `/api/interviews/{session_id}/*`, plus Server-Sent Events (SSE) for real-time updates.

### 2.3 Question Bank Structure (Current Set A / Set B)
- **`app/interview/question_bank.py`** & **`app/db/models.py`**:
  - Currently splits role question plans into `question_set = "A" | "B"` (`IQP-{job_id}-A-V1`, `IQP-{job_id}-B-V1`) and uses `CandidateQuestionSetSelection` and `SessionQuestionSet`.
  - Knowledge-base reference answers and rubric/key points are generated and stored alongside questions.

---

## 3. Jitsi Meet Integration Requirements

### 3.1 Replace Google Meet in Scheduling
1. **Calendar Event Creation Without Google Meet Requirement:**
   - Continue creating Google Calendar (or SimCalendar) events for time-blocking and calendar invites in `app/integrations/calendar.py` and `app/scheduling/agent.py`.
   - Remove the hard assertion requiring `meet_url.startswith("https://meet.google.com/")` in `app/scheduling/agent.py` (line `839`).
   - Instead of calling `hangoutsMeet` / `ensure_meet` as the primary meeting room, provision the interview room via `JitsiIntegrationService` as soon as the interview slot is confirmed.
2. **Room Provisioning & Persistence:**
   - Generate a unique, unguessable Jitsi room name per `Interview` / `InterviewSession` (e.g., `vtab-{interview_id}-{short_hash}`).
   - Store the customized **Candidate Interview URL** (`/interview/candidate?token=...`) and **Recruiter Interview URL** (`/interview/recruiter/{session_id}?token=...`) in `Interview` / `InterviewSession` / `MeetingLink`.
   - Populate `Interview.meet_url` (or `MeetingLink.url`) with the role-appropriate link or room URL so existing Phase 2 email templates and dashboard views remain compatible, while ensuring:
     - **Candidate Confirmation Email** sends **only** the Candidate Interview Link.
     - **Recruiter / Calendar Notification** includes the Recruiter Interview Link (never exposing recruiter/moderator privileges to the candidate).

### 3.2 Customized Jitsi Interface & Authentication
- Embed Jitsi Meet via the **Jitsi Meet External API (`external_api.js`)** inside the custom VTAB Square Candidate and Recruiter pages rather than redirecting users to a raw external `meet.jit.si` tab.
- Hide redundant default Jitsi chrome/toolbars where VTAB Square renders custom controls (`Mic`, `Video`, `Raise Hand`) so the UI matches the wireframes cleanly.
- **JWT / Role Permissions (`app/interview/jitsi.py`):**
  - **Recruiter JWT (`moderator: true`):** Full moderator rights (mute/unmute awareness, room control, end meeting).
  - **Candidate JWT (`moderator: false`):** Standard participant rights; cannot kick/mute the recruiter or access recruiter-only screens.
  - Validate both workspace session tokens (`INT-...` for Candidate, `REC-...` / authenticated recruiter session for Recruiter) server-side before issuing Jitsi join configs.

---

## 4. Candidate Screen Design and Functionality

### 4.1 Wireframe Layout (Reference: Screenshot 1)
```text
+--------------------+
|  Candidate Screen  |
+--------------------+
+---------------------------------------------------+  +----------------------+
|                                                   |  |                      |
|                                                   |  |                      |
|               Meeting Video Screen                |  |        Answer        |
|                   (Jitsi Meet)                    |  |  - Active Question   |
|                                                   |  |  - Typed Answer Box  |
|                                                   |  |  - Voice Record/STT  |
|                                                   |  |  - Tab-Switch Alert  |
+---------------------------------------------------+  |                      |
+-------------+  +-------------+  +-------------+      +----------------------+
|     Mic     |  |    Video    |  | Raise Hand  |              +--------------+
+-------------+  +-------------+  +-------------+              | Submit button|
                                                               +--------------+
```

### 4.2 Functional Requirements
1. **Top-Left Badge:** `Candidate Screen` header badge plus session/role metadata.
2. **Left – Meeting Video Screen:**
   - Embedded Jitsi Meet video container showing live video/audio between Candidate and Recruiter.
   - Directly beneath the video container: three custom action buttons synced with Jitsi External API:
     - **Mic:** Toggles audio mute/unmute (`api.executeCommand('toggleAudio')`) and reflects live mute state.
     - **Video:** Toggles camera on/off (`api.executeCommand('toggleVideo')`) and reflects live camera state.
     - **Raise Hand:** Toggles raise-hand state (`api.executeCommand('toggleRaiseHand')`) and notifies the Recruiter Screen.
3. **Right – Answer Container:**
   - **Waiting State:** Before the recruiter launches a question, display `"Waiting for the recruiter to launch the next question..."`.
   - **Active Question State:** As soon as the recruiter clicks `Launch Button` on Recruiter Screen 1, immediately display the launched question text, question number, and skill/category tag.
   - **Typed Answer Input:** Multi-line textarea where the candidate can type or edit their answer.
   - **Voice Recording & Speech-to-Text (STT):**
     - Record audio via `MediaRecorder` API (WebM/Opus or WAV) and provide live or post-stop transcription (Web Speech API / backend Whisper or Gemini audio transcription) that populates/appends to the answer text.
     - Upload and persist the audio artifact in `RecordingArtifact` linked to `(session_id, question_id)`.
   - **Submit Button (Bottom-Right):**
     - Validates non-empty text or voice answer, disables double-submit, sends `POST /api/interviews/{session_id}/answers`, saves the answer against the launched `question_id`, and **immediately pushes the submitted answer to Recruiter Screen 1** via real-time SSE/WebSocket.
     - Clears/locks the active question input until the recruiter launches the next question (preserving a read-only confirmation of submission).
4. **Tab-Switch & Window-Focus Monitoring:**
   - Listen to `document.visibilitychange`, `window.blur`, and fullscreen/focus exit events.
   - **Immediate Warning Banner / Modal:** Display a clear warning: *"Warning: Switching browser tabs or leaving the interview window is monitored and may disconnect or terminate your interview."*
   - **Violation Handling:**
     - Log every `TAB_SWITCH` / `WINDOW_BLUR` event with timestamp to `InterviewAuditEvent` and broadcast a live alert to Recruiter Screen 2 (`Audit trail`) and Recruiter Screen 1 (`Live Monitoring`).
     - Maintain a configurable violation counter (e.g., `1–2` warnings -> visible warning banner; `>= 3` violations -> configurable auto-flag or recruiter-triggered/automatic session termination notice).

---

## 5. Recruiter Screen 1 Requirements (Live Interview & Scoring)

### 5.1 Wireframe Layout (Reference: Screenshot 2)
```text
+--------------------+                                     +--------------------+
| Recruiters Screen  |            [Live / Live Ended] ---> |  Live Monitoring   |
+--------------------+                                     +--------------------+
+-------------------------------------------+   +-------------------------------+
|                                           |   |                               |
|           Meeting Video Screen            |   |                               |
|               (Jitsi Meet)                |   |                               |
|                                           |   |                               |
+-------------------------------------------+   |        Scoring System         |
+------------+  +------------+  +-----------+   |  - Current Question           |
|    Mic     |  |   Video    |  |Raise Hand |   |  - Candidate Submitted Answer |
+------------+  +------------+  +-----------+   |  - AI Semantic Match (%)      |
+-------------------------------------------+   |  - Result: Correct / Wrong    |
|                                           |   |  - Question Score: X / 10     |
|        Generated question                 |   |  - Cumulative Total Score     |
|   (Displays current / next question)      |   |                               |
|                          +--------------+ |   |                               |
|                          |Launch Button | |   |                               |
|                          +--------------+ |   +-------------------------------+
+-------------------------------------------+
```

### 5.2 Functional Requirements
1. **Top-Left Badge:** `Recruiters Screen` (Screen 1 – Live Interview & Scoring).
2. **Top-Right – Live Monitoring Indicator:**
   - Displays a prominent status pill above/beside `Live Monitoring`:
     - **`Live`** (green/pulsing) when the Jitsi meeting is active (`MEETING_LIVE` / participants joined).
     - **`Live Ended`** (red/slate) when the meeting has ended, disconnected, or been closed by the recruiter.
   - Also reflects candidate tab-switch alerts if triggered.
3. **Top-Left – Meeting Video Screen & Controls:**
   - Embedded Jitsi Meet video container with `Mic`, `Video`, and `Raise Hand` controls directly below, wired to Jitsi External API.
   - Includes a secondary `End Interview` control (with confirmation) to transition the session to `Live Ended` and trigger final report generation.
4. **Bottom-Left – Generated Question Container & Orange Launch Button:**
   - Displays questions generated by the existing application for the candidate's applied job role (from the unified Common Question Bank + candidate-specific context), shown one at a time with Previous/Next navigation or sequential queue selector.
   - **Orange `Launch Button`:**
     - Clicking `Launch Button` calls `POST /api/interviews/{session_id}/questions/{question_id}/launch`.
     - Immediately pushes the question to the **Candidate Screen** `Answer` container in real time.
     - Records a `QUESTION_LAUNCHED` event in the **Audit Trail** (Recruiter Screen 2) and updates the checklist state.
5. **Right – Scoring System Container:**
   - Updates automatically in real time as soon as the candidate clicks `Submit`:
     - **Candidate Answer:** Displays the submitted text (and audio playback / STT transcript if voice-recorded).
     - **AI Match Percentage:** Semantic similarity percentage (`0%–100%`) against the knowledge-base reference answer.
     - **Result Badge:** `Correct` (green, if `>= 70%`) or `Wrong` (red, if `< 70%`).
     - **Question Marks:** `9/10`, `8/10`, `7/10`, or `0/10` per the scoring rubric (Section 8).
     - **Running Total Score:** Cumulative score across all evaluated questions (e.g., `24 / 30` and percentage).
   - Optional recruiter override/note field preserved for human-in-the-loop review without altering the raw AI score audit record.

---

## 6. Recruiter Screen 2 Requirements (Question Checklist & Audit Trail)

### 6.1 Wireframe Layout (Reference: Screenshot 3)
```text
+--------------------+                                     +--------------------+
| Recruiters Screen  |            [Live / Live Ended] ---> |  Live Monitoring   |
+--------------------+                                     +--------------------+
+-------------------------------------------+   +-------------------------------+
|                                           |   |                               |
|                                           |   |                               |
|     Live Question One-by-One List         |   |                               |
|   [x] Q1. ...                             |   |          Audit trail          |
|   [x] Q2. ...                             |   |  - Timestamps                 |
|   [ ] Q3. ...                             |   |  - Question Launched          |
|   [ ] Q4. ...                             |   |  - Question Checked/Completed |
|   ...                                     |   |  - Candidate Answer Submitted |
|   (Recruiter ticks checkbox after asking) |   |  - AI Score Recorded          |
|                                           |   |  - Tab-Switch Violations      |
+-------------------------------------------+   +-------------------------------+
```

### 6.2 Functional Requirements
1. **Simultaneous Launch with Recruiter Screen 1:**
   - When the recruiter clicks the **Recruiter Interview Link**, the application opens **Recruiter Screen 1** and **Recruiter Screen 2** simultaneously (e.g., Screen 1 opens in the primary tab and automatically opens Screen 2 in a synchronized companion window/tab via `window.open('/interview/recruiter/{session_id}/monitor?token=...', '_blank')`, with a fallback `"Open Question Checklist & Audit Trail"` button if popup blockers intervene).
   - Both screens share the same `session_id` and stay synchronized in real time via SSE/WebSocket.
2. **Top-Right – Live Monitoring Indicator:**
   - Identical synchronized `Live` / `Live Ended` indicator as Recruiter Screen 1.
3. **Left – One-by-One Question Checklist:**
   - Lists all interview questions selected for the session sequentially (`Q1`, `Q2`, `Q3`, ...).
   - Each row includes:
     - Question index, difficulty badge, and question text.
     - Status pill (`Pending`, `Launched`, `Answered`, `Completed`).
     - **Recruiter Checkbox:** Allows the recruiter to tick/untick each question after asking or completing it (`POST /api/interviews/{session_id}/questions/{question_id}/check`).
   - **Purpose:** Tracking and reminder aid only—ticking a checkbox does not alter AI evaluation scores, though it logs a `QUESTION_CHECKED` audit event.
4. **Right – Audit Trail Container:**
   - Real-time chronological feed (newest on top or auto-scrolling bottom with timestamps in UTC + local time) recording:
     - Meeting lifecycle (`MEETING_STARTED` / `Live`, `MEETING_ENDED` / `Live Ended`)
     - Recruiter actions (`QUESTION_LAUNCHED`, `QUESTION_CHECKED`, `QUESTION_UNCHECKED`)
     - Candidate actions (`ANSWER_SUBMITTED`, `VOICE_RECORDING_UPLOADED`)
     - Evaluation events (`AI_SCORE_COMPUTED`)
     - Proctoring events (`TAB_SWITCH_WARNING`, `TAB_SWITCH_VIOLATION`)

---

## 7. Common Question Bank Requirements (Removing Set A / Set B Separation)

### 7.1 Consolidation Rules
1. **Single Common Question Bank per Job Role:**
   - Deprecate the Set A / Set B split in active interview assembly and Admin UI selection. Every job role (`Data Analyst`, `Senior Data Analyst`, `Data Engineer`, `Python Developer`, `Java Developer`, `Software Engineer`, and any admin-configured role) maintains **one unified Common Question Bank**.
2. **Preserve Existing Generation & Knowledge Base Answers:**
   - Retain the existing role-aware question generation logic (`app/interview/question_bank.py`), difficulty balancing (`Basic`, `Intermediate`, `Advanced`), approval/deactivation controls, and version history.
   - Ensure every question in the Common Question Bank stores a structured **knowledge-base reference answer** (`reference_answer`) and `expected_key_points` so the AI Evaluation Engine can perform accurate semantic comparison.
3. **Backward Compatibility:**
   - Do **not** drop `candidate_question_set_selections` or `session_question_sets` tables, and keep existing `question_set` columns nullable/defaulted (`"COMMON"`) so historical Phase 3 sessions and tests do not break.
   - Existing Set A and Set B questions for a role can be unified into the role's Common Question Bank (deduplicated by normalized prompt text) via additive migration/sync helper.
   - Shuffle and select non-duplicate questions per candidate session from the Common Question Bank, combining role fundamentals, practical scenarios, and candidate-resume/project-tailored questions.

---

## 8. AI Answer Evaluation and Scoring Logic

### 8.1 Semantic Comparison Pipeline
When the candidate submits an answer (typed text or STT transcript from voice recording) for a launched question:
1. Retrieve the question's `reference_answer` and `expected_key_points` from the Common Question Bank / `InterviewQuestion`.
2. Compute **Semantic Similarity / Correctness Score (`0%` to `100%`)** using the configured Gemini LLM (`gemini_api_key` in `app/config.py`) with a structured JSON prompt comparing meaning, technical accuracy, and coverage of key concepts (not naive exact-string matching).
   - Include a deterministic fallback scorer (keyword + key-point overlap / embedding cosine similarity) when `mode="test"` or if the LLM API is temporarily unavailable, logging `evaluation_mode` (`llm_semantic` vs `fallback`).

### 8.2 Mandatory Scoring Rubric (Out of 10)
| Semantic Match Percentage | Result Status | Marks Awarded (Out of 10) | Notes |
|---|---|---|---|
| **90% – 100%** | **Correct** | **9 / 10** | High semantic alignment with reference answer |
| **80% – 89%** | **Correct** | **8 / 10** | Strong conceptual match with minor omissions |
| **70% – 79%** | **Correct** | **7 / 10** | Acceptable passing match meeting core threshold |
| **< 70% (0% – 69%)** | **Wrong** | **0 / 10** | Below 70% passing threshold; zero marks awarded |

> **Threshold Rule:** Any answer scoring **≥ 70%** is marked **`Correct`** and awarded marks out of 10 (`>=90% -> 9/10`, `80–89% -> 8/10`, `70–79% -> 7/10`). Any answer scoring **< 70%** is marked **`Wrong`** and awarded **`0/10`**.

### 8.3 Persistence
Store on each `InterviewAnswer` record:
- `raw_answer_text` (typed or STT transcript)
- `audio_artifact_id` (if voice recorded)
- `semantic_match_pct` (float `0.0–100.0`)
- `score_out_of_10` (`9`, `8`, `7`, or `0`)
- `evaluation_result` (`"Correct"` or `"Wrong"`)
- `ai_feedback` (brief rationale explaining matched/missing concepts)
- `evaluated_at` (UTC timestamp)

---

## 9. Real-Time Communication Architecture

All three active views (**Candidate Screen**, **Recruiter Screen 1**, **Recruiter Screen 2**) must stay synchronized in real time with sub-second latency.

### 9.1 Transport Mechanism
- Use **Server-Sent Events (SSE)** (`GET /api/interviews/{session_id}/events?token=...&role=candidate|recruiter`) backed by an in-process async pub/sub hub (`SessionEventBroker` keyed by `session_id`), matching the existing SSE pattern in `app/web.py` (or optional WebSocket upgrade if desired later).
- Use REST `POST` endpoints for state-mutating commands (launch question, submit answer, toggle checkbox, log tab-switch, update meeting status) so every event is **persisted in the database first** before broadcasting to connected clients.

### 9.2 Event Types & Fan-Out
| Event Name | Triggered By | Consumed By | Payload Summary |
|---|---|---|---|
| `MEETING_STATUS_CHANGED` | Jitsi `videoConferenceJoined` / `videoConferenceLeft` / `End Interview` | Recruiter Screen 1 & 2 | `status`: `"LIVE"` or `"LIVE_ENDED"`, `timestamp` |
| `QUESTION_LAUNCHED` | Recruiter clicks `Launch Button` (Screen 1) | Candidate Screen, Recruiter Screen 2 | `question_id`, `order_index`, `prompt`, `category`, `difficulty` |
| `ANSWER_SUBMITTED` | Candidate clicks `Submit` | Recruiter Screen 1, Recruiter Screen 2 | `answer_id`, `question_id`, `answer_text`, `audio_url`, `submitted_at` |
| `ANSWER_EVALUATED` | AI Evaluation Engine finishes scoring | Recruiter Screen 1, Recruiter Screen 2 | `question_id`, `semantic_match_pct`, `score_out_of_10`, `result` (`Correct`/`Wrong`), `total_score`, `max_score` |
| `QUESTION_CHECKED` | Recruiter ticks/unticks checkbox (Screen 2) | Recruiter Screen 1, Recruiter Screen 2 | `question_id`, `is_checked`, `checked_at` |
| `PROCTOR_ALERT` | Candidate switches tab / loses focus | Recruiter Screen 1, Recruiter Screen 2 | `event_type` (`TAB_SWITCH`), `violation_count`, `timestamp` |
| `AUDIT_EVENT` | Any persisted audit action | Recruiter Screen 2 (`Audit trail`) | `event_id`, `actor`, `action`, `details`, `created_at` |

### 9.3 Reconnection & State Hydration
- On initial page load or SSE reconnect (`Last-Event-ID`), each screen fetches `GET /api/interviews/{session_id}/live-state` to hydrate the current meeting status, currently launched question, submitted answers & scores, checklist states, and full audit trail.

---

## 10. Database and Backend Changes

All schema updates must be implemented as an **additive migration (`0007_jitsi_live_interview_workflow`)** in `app/db/session.py` compatible with both **SQLite** and **PostgreSQL / Supabase**.

### 10.1 Schema Additions (`app/db/models.py`)
1. **`interview_sessions` (extend existing table):**
   - `meeting_status`: `String(32)` default `"SCHEDULED"` (`"SCHEDULED"`, `"LIVE"`, `"LIVE_ENDED"`)
   - `jitsi_room_name`: `String(128)` nullable
   - `recruiter_token`: `String(256)` nullable (or hashed/signed reference for Recruiter Screen 1 & 2 auth)
   - `active_question_id`: `String(64)` nullable
   - `tab_switch_count`: `Integer` default `0`
2. **`interview_questions` (extend existing table):**
   - `question_set`: default `"COMMON"` (keep existing `"A"`/`"B"` readable for legacy rows)
   - `reference_answer`: `Text` nullable (knowledge-base reference answer)
   - `expected_key_points`: `JSON` / `Text` nullable
   - `launched_at`: `DateTime` nullable
   - `recruiter_checked`: `Boolean` default `False`
   - `recruiter_checked_at`: `DateTime` nullable
3. **`interview_answers` (extend existing table):**
   - `semantic_match_pct`: `Float` nullable
   - `score_out_of_10`: `Integer` nullable
   - `evaluation_result`: `String(16)` nullable (`"Correct"` | `"Wrong"`)
   - `ai_feedback`: `Text` nullable
   - `audio_artifact_id`: `String(64)` nullable
4. **`interview_audit_events`:**
   - Reuse existing `InterviewAuditEvent` table for `QUESTION_LAUNCHED`, `QUESTION_CHECKED`, `ANSWER_SUBMITTED`, `AI_SCORE_COMPUTED`, `TAB_SWITCH`, `MEETING_LIVE`, and `MEETING_ENDED`.

### 10.2 New / Updated Backend Endpoints (`app/web.py`)
- `GET /interview/candidate?token=INT-...` -> Renders customized **Candidate Screen** (Screenshot 1).
- `GET /interview/recruiter/{session_id}?token=...` -> Renders **Recruiter Screen 1** (Screenshot 2) and auto-opens Screen 2.
- `GET /interview/recruiter/{session_id}/monitor?token=...` -> Renders **Recruiter Screen 2** (Screenshot 3).
- `GET /api/interviews/{session_id}/live-state` -> Full state snapshot for hydration.
- `GET /api/interviews/{session_id}/events` -> SSE stream for real-time updates.
- `POST /api/interviews/{session_id}/meeting-status` -> Updates `LIVE` / `LIVE_ENDED`.
- `POST /api/interviews/{session_id}/questions/{question_id}/launch` -> Launches question to candidate.
- `POST /api/interviews/{session_id}/questions/{question_id}/check` -> Toggles recruiter checklist checkbox.
- `POST /api/interviews/{session_id}/answers` -> Saves candidate answer (+ optional audio/STT), triggers AI semantic evaluation, pushes score to Recruiter Screen 1.
- `POST /api/interviews/{session_id}/proctor-event` -> Logs tab-switch / window-leave events.
- `POST /api/interviews/{session_id}/end` -> Marks meeting `LIVE_ENDED` and generates final AI Evaluation Report.

---

## 11. Audit Trail Implementation

- Every significant action during the interview is appended to `interview_audit_events` (`InterviewAuditEvent`) with:
  - `session_id`, `actor_role` (`RECRUITER` | `CANDIDATE` | `AI_SYSTEM`), `event_type`, `question_id` (optional), `payload_json`, and `created_at` (UTC).
- **Mandatory Tracked Events:**
  1. `MEETING_STARTED` (`Live`) and `MEETING_ENDED` (`Live Ended`)
  2. `QUESTION_LAUNCHED` (includes question index & prompt summary)
  3. `QUESTION_CHECKED` / `QUESTION_UNCHECKED` (recruiter checklist tracking)
  4. `ANSWER_SUBMITTED` (text and/or voice recording reference)
  5. `AI_SCORE_COMPUTED` (`semantic_match_pct`, `score_out_of_10`, `Correct`/`Wrong`)
  6. `TAB_SWITCH_WARNING` / `TAB_SWITCH_VIOLATION` (includes cumulative count)
- **Recruiter Screen 2** renders this stream live on the right (`Audit trail` container) and allows filtering by event category (`All`, `Questions`, `Answers & Scores`, `Proctoring`).

---

## 12. AI Evaluation Report Generation

When the interview concludes (`Live Ended` / `POST /api/interviews/{session_id}/end`):
1. Aggregate all evaluated answers for the session:
   - Total Questions Presented, Questions Answered, Total Score (`sum(score_out_of_10)`), Maximum Possible Score (`answered_or_launched * 10`), Overall Percentage, and Overall Recommendation (`Strong Hire` / `Proceed` / `Hold` / `Reject` based on configurable threshold).
2. Store a structured `InterviewReport` record in the database (`app/db/models.py`) containing:
   - Candidate metadata & applied job role
   - Per-question breakdown: Question, Reference Answer summary, Candidate Answer, Semantic Match %, Result (`Correct`/`Wrong`), Marks (`/10`), AI Feedback
   - Proctoring summary (tab-switch count & audit highlights)
   - Recruiter checklist completion summary
3. Generate the PDF performance report via `app/interview/pdf_report.py` and make it accessible on the Recruiter Dashboard (`/dashboard/{app_id}` and `/api/interviews/{session_id}/report`) while continuing to respect `rbac_guard` so candidates cannot access recruiter reports.

---

## 13. Complete Interview Workflow (End-to-End)

```text
[Phase 1: Application & AI Resume Screening]
   |
   v
[Phase 2: Slot Selection & Confirmation]
   |-- Creates Calendar Event (time block)
   |-- Provisions Jitsi Meet Room via JitsiIntegrationService
   |-- Generates Common Question Bank session plan for candidate's job role
   |-- Sends Candidate Email -----> Candidate Interview Link (/interview/candidate?token=INT-...)
   |-- Sends Recruiter Notice ----> Recruiter Interview Link (/interview/recruiter/{session_id}?token=...)
   |
   +--> Candidate clicks Candidate Link
   |      -> Opens Candidate Screen (Jitsi Video Left + Answer Box Right + Mic/Video/Raise Hand)
   |
   +--> Recruiter clicks Recruiter Link
          -> Opens Recruiter Screen 1 (Jitsi Video + Generated Question + Launch + Scoring System)
          -> Simultaneously opens Recruiter Screen 2 (Question Checklist + Live Audit Trail)
          -> Live Monitoring flips from Scheduled -> "Live"
   |
   v
[Live Interview Loop (Repeats for each question)]
   1. Recruiter reviews question in Generated Question box -> clicks orange "Launch Button" (Screen 1)
   2. Question appears immediately on Candidate Screen (Answer container) + logged in Audit Trail (Screen 2)
   3. Candidate types or records voice answer -> clicks "Submit button"
   4. Answer saved to DB -> AI compares with KB reference answer -> computes Match % & Score (/10)
   5. Recruiter Screen 1 "Scoring System" updates live with Answer, Match %, Correct/Wrong, Marks, Total
   6. Recruiter asks/reviews question -> ticks checkbox on Recruiter Screen 2 -> logged in Audit Trail
   |
   v
[Interview End]
   -> Recruiter clicks End Interview / Jitsi session closes -> Live Monitoring shows "Live Ended"
   -> Final AI Evaluation Report & PDF generated and stored in DB -> accessible in Recruiter Dashboard
```

---

## 14. Testing and Validation Checklist

1. **Google Meet Replacement Verification:**
   - Confirm Phase 2 booking succeeds without requiring `https://meet.google.com/` and generates valid Jitsi room + separate Candidate and Recruiter links.
2. **RBAC & Link Separation:**
   - Verify Candidate token (`INT-...`) cannot open `/interview/recruiter/*`, `/dashboard`, or `/api/interviews/*/report` (`403 Forbidden`).
   - Verify Candidate Jitsi JWT has `moderator: false` and Recruiter JWT has `moderator: true`.
3. **Real-Time Sync (Candidate <-> Screen 1 <-> Screen 2):**
   - Clicking `Launch Button` on Screen 1 pushes the question to Candidate Screen in `< 1s`.
   - Clicking `Submit` on Candidate Screen persists the answer, runs AI evaluation, and updates Screen 1 `Scoring System` and Screen 2 `Audit trail` in `< 2s`.
   - Ticking a checkbox on Screen 2 persists `recruiter_checked = True` and logs `QUESTION_CHECKED` in `Audit trail`.
4. **Live Monitoring State:**
   - Shows `Live` when the Jitsi meeting is active and transitions cleanly to `Live Ended` when terminated.
5. **Voice Recording & Tab-Switch Proctoring:**
   - Voice recording saves `RecordingArtifact` and transcribes text into the Answer box.
   - Switching tabs triggers the Candidate warning UI and logs a `TAB_SWITCH` event on Recruiter Screen 2.
6. **AI Scoring Rubric Accuracy:**
   - Verify semantic scores map strictly: `92% -> 9/10 Correct`, `84% -> 8/10 Correct`, `70% -> 7/10 Correct`, `69% -> 0/10 Wrong`.
7. **Common Question Bank:**
   - Verify no Set A / Set B split is forced for new interviews and every role draws from its unified Common Question Bank with reference answers intact.
8. **Report Persistence:**
   - Verify `InterviewReport` and PDF generation complete on session end and are downloadable from the Recruiter Dashboard.

---

## 15. Step-by-Step Implementation Plan

1. **Step 1 – Database Migration (`0007`):** Add `meeting_status`, `jitsi_room_name`, `active_question_id`, `tab_switch_count`, `reference_answer`, `expected_key_points`, `recruiter_checked`, `semantic_match_pct`, `score_out_of_10`, and `evaluation_result` columns in `app/db/models.py` and `app/db/session.py`.
2. **Step 2 – Common Question Bank Consolidation:** Update `app/interview/question_bank.py` to serve a unified Common Question Bank per role (merging/preserving Set A & Set B items cleanly and ensuring `reference_answer` is populated).
3. **Step 3 – Scheduling & Jitsi Link Provisioning:** Update `app/scheduling/agent.py` and `app/integrations/calendar.py` to provision Jitsi rooms via `app/interview/jitsi.py` instead of requiring Google Meet, and dispatch separate Candidate & Recruiter links.
4. **Step 4 – AI Semantic Evaluator:** Implement the semantic evaluation service (`evaluate_answer_against_kb`) enforcing the `>=90% -> 9/10`, `80–89% -> 8/10`, `70–79% -> 7/10`, `<70% -> 0/10 Wrong` rubric.
5. **Step 5 – Real-Time SSE Hub & API Endpoints:** Add `SessionEventBroker` and the new `/api/interviews/{session_id}/*` endpoints in `app/web.py`.
6. **Step 6 – UI Templates (Candidate, Recruiter 1, Recruiter 2):** Build `candidate_interview.html`, `recruiter_interview.html`, and `recruiter_monitor.html` matching the three wireframe layouts, Jitsi External API controls, voice recording/STT, tab-switch monitoring, and simultaneous Screen 1 + Screen 2 opening.
7. **Step 7 – Final Report & End-to-End Tests:** Wire `InterviewReport` + `pdf_report.py` on interview completion and add automated pytest coverage for scheduling, RBAC, SSE events, scoring thresholds, and report generation.

---

## 16. Existing Functionality Preservation Checklist

- [ ] **Phase 1 Preserved:** Email intake, resume parsing, job-role matching, AI resume scoring, and Recruiter Dashboard (`/dashboard`) continue to work unchanged.
- [ ] **Phase 2 Preserved:** Candidate slot selection, timezone formatting, Google Calendar / SimCalendar event creation, and email outbox/notifications remain intact (only the meeting room provider switches from Google Meet to customized Jitsi Meet).
- [ ] **Phase 3 Preserved:** Existing `InterviewSession`, `InterviewQuestion`, `InterviewAnswer`, `InterviewAuditEvent`, `InterviewReport`, `RecordingArtifact`, and `pdf_report.py` remain backward-compatible; historical records and existing coding assessment capabilities are not broken.
- [ ] **RBAC Preserved:** `rbac_guard` continues to restrict `/dashboard`, `/admin*`, and recruiter/report endpoints from candidate tokens.
- [ ] **Dual Database Support Preserved:** All new migrations and queries work identically on SQLite (local/test) and PostgreSQL/Supabase (production).
