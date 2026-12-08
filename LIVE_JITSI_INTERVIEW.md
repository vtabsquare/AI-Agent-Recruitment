# Live Jitsi Interview (custom VTAB meet tool) – Implementation Notes

Implements `JITSI_MEET_COMPLETE_INTERVIEW_WORKFLOW_REQUIREMENTS.md` as an **additive** layer on Phase 1–3.
Existing flows (Google Meet scheduling, Set A/B self-paced workspace, coding sandbox, reports) are unchanged.

## Switch

| Setting | Default | Effect |
|---|---|---|
| `MEETING_PROVIDER` | `jitsi` (from `.env`) | `jitsi`: confirmed slots get a customised Jitsi room + separate Candidate / Recruiter links. `google_meet`: legacy behaviour. |
| `JITSI_DOMAIN`, `JITSI_APP_ID`, `JITSI_JWT_SECRET` | `meet.jit.si`, empty | **Production needs a self-hosted Jitsi or 8x8 JaaS domain with JWT.** Public meet.jit.si asks a moderator to log in before the room starts. |
| `LIVE_TAB_SWITCH_WARNING_LIMIT` | `3` | Events below the limit = `TAB_SWITCH_WARNING`; at/above = `TAB_SWITCH_VIOLATION` (flagged). |
| `LIVE_AUTO_TERMINATE_ON_VIOLATIONS` | `false` | End the interview automatically at the limit. |
| `LIVE_VOICE_RECORDING_ENABLED`, `LIVE_MAX_AUDIO_MB` | `true`, `15` | Voice answers (MediaRecorder) + upload limit. |
| `LIVE_STRONG_HIRE_PCT` / `LIVE_PROCEED_PCT` / `LIVE_HOLD_PCT` | 85 / 70 / 50 | Final recommendation thresholds. |

## Workflow
1. **Scheduling** (`app/scheduling/agent.py`): the calendar event is still created (no Google Meet conference in Jitsi mode).
   `provision_live_interview` creates the Phase 3 session + unguessable room `vtab-<id>-<hex>` and assigns
   Common Question Bank questions. `Interview.meet_url` / `MeetingLink.url` = **Candidate link only**.
   - Candidate e-mail (`sched_candidate_confirmation_live`) → `/interview/live/candidate?token=INT-…`
   - Interviewer e-mail (`sched_interviewer_confirmation_live`) and reminders → `/interview/recruiter/{session_id}?token=REC-…`
   - Link expiry covers the interview time + 24 h. A reschedule closes the old room.
2. **Recruiter Screen 1** (`/interview/recruiter/{sid}`): Jitsi video (moderator JWT), Mic / Video / Raise Hand,
   Generated question with Prev/Next + orange **Launch Button**, real-time **Scoring System**, recruiter note/override,
   End Interview. It auto-opens **Screen 2** (`…/monitor`) with a fallback button if pop-ups are blocked, and goes `Live` on open.
3. **Recruiter Screen 2**: one-by-one checklist (checkbox = tracking only) + filterable live **Audit trail**.
4. **Candidate Screen**: Jitsi video (participant JWT), Mic / Video / Raise Hand, Answer panel (waiting state, launched
   question, typed answer, voice recording with browser speech-to-text, plus a Gemini transcription fallback), Submit.
   Tab-switch / window-blur / full-screen-exit monitoring. Focus moving into the video iframe is *not* counted.
5. **Scoring** (`app/interview/live_evaluator.py`): Gemini semantic comparison vs KB reference answer + key points
   (`live_answer_evaluation_v1` prompt), deterministic fallback (`evaluation_mode = fallback`) in simulation/test mode or
   on LLM failure. Rubric: ≥90 → 9/10, 80–89 → 8/10, 70–79 → 7/10 (Correct); <70 → 0/10 (Wrong).
6. **End**: `LIVE_ENDED`, room closed, existing Phase 3 report pipeline runs, and the live AI evaluation is stored in
   `InterviewReport.evaluation["live_interview"]`. The PDF is at `/dashboard/{app_id}/interview/{sid}/live-report.pdf`,
   linked from the dashboard.

## Real-time
`SessionEventBroker` (`app/interview/live_events.py`) is an in-process SSE hub. It filters by audience (the candidate never
receives scores, reference answers or the audit trail) and replays missed events by `Last-Event-ID`. Each screen also
re-hydrates from `/live/state`. Events are published **after** the DB commit. Single-process only: running several
uvicorn workers would need Redis pub/sub instead.

## API (`app/interview/live_routes.py`, all under `/api/interviews/{sid}/live/`)
`GET state`, `GET events` (SSE), `POST meeting-status`, `POST questions/{qid}/launch`, `POST questions/{qid}/check`,
`POST answers`, `POST answers/{answer_id}/review`, `POST audio`, `GET audio/{artifact_id}`, `POST proctor-event`,
`POST hand`, `POST presence`, `POST end`, `GET report`.
The live API uses a `/live/` prefix because `/api/interviews/{sid}/answers` and `/complete` already belong to the
Phase 3 self-paced workspace.

## Database – migration `0007_jitsi_live_interview_workflow` (additive, SQLite + PostgreSQL)
- `interview_sessions`: `meeting_status`, `recruiter_token_hash`, `active_question_id`, `tab_switch_count`, `live_started_at`, `live_ended_at`
- `interview_questions`: `reference_answer`, `expected_key_points`
- `interview_answers`: `answer_source`, `audio_artifact_id`, `semantic_match_pct`, `score_out_of_10`, `evaluation_result`,
  `ai_feedback`, `evaluation_mode`, `evaluated_at`, `recruiter_note`, `recruiter_override_score`
- `session_question_sets`: `reference_answer`, `expected_key_points`, `live_status`, `launched_at`, `recruiter_checked`, `recruiter_checked_at`

**Deviation from the spec:** launch/check state is stored per session on `session_question_sets`, not on
`interview_questions`. Bank rows are shared by every candidate, so a checkbox ticked there would apply to all interviews.

## Common Question Bank (`app/interview/common_bank.py`)
`IQP-{job_id}-COMMON-V1` (`question_set = "COMMON"`) merges the role's active Set A + Set B questions (deduplicated by
normalised prompt, `[Set A]/[Set B]` prefixes removed). Each question gets a knowledge-base `reference_answer` +
`expected_key_points`. Per-session selection interleaves fundamentals and practical scenarios across
Basic/Intermediate/Advanced and adds a resume-tailored question. Set A/B tables and the admin Set A/B UI are left in place.

## Tests
`tests/test_live_jitsi_interview.py` (22 tests): Meet replacement + link separation, Common Bank, RBAC, JWT moderator
flags, full launch → answer → score → checklist → proctoring → end → report/PDF loop, voice upload + auto-terminate,
rubric thresholds, LLM/fallback evaluator, SSE audience filtering/replay, Google Meet mode still working.
