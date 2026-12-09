# VTAB Square Recruitment Application – Interview Workflow Improvements
## Phased Implementation Specification

### Objective
Upgrade the existing VTAB Square Recruitment Application (`vtab_recruitment_agent`) across interview slot scheduling, recruiter confirmation emails, resume-based AI question generation, video meeting reliability, participant-gated meeting timers, individual question timers, and 2-hour total interview duration—**without breaking** existing Phase 1–4, Live VTab/Jitsi interview, document verification, onboarding, or Supabase PostgreSQL functionality.

**Mandatory Rule:** Do **not** implement all phases in a single shot. Implement, test, and verify each phase independently before proceeding to the next phase.

---

### Existing Architecture & Guardrails (Inspect Before Coding)

Reuse existing modules, tables, and services rather than creating duplicate workflows:
- **Scheduling:** `app/scheduling/agent.py`, `app/scheduling/core.py`, `app/web_templates/scheduling_admin.html`, `app/web_templates/scheduling_candidate.html`, `config/templates/sched_*.{txt,html}`
- **Live Interview & Timers:** `app/interview/live_interview.py` (`VERBAL_TIMER_SECONDS`, `CODING_TIMER_SECONDS`, `record_presence`, `launch_question`, `submit_answer`, `end_interview`), `app/interview/live_routes.py`, `app/interview/jitsi.py` (`JitsiIntegrationService`)
- **UI Templates:** `app/web_templates/live_recruiter.html` (Screen 1), `app/web_templates/live_recruiter_monitor.html` (Screen 2), `app/web_templates/live_candidate.html` (Candidate Screen), `app/web_templates/_live_common.html`, `app/web_templates/dashboard.html`
- **Question Generation & LLM:** `app/interview/common_bank.py`, `app/interview/realistic_qa.py`, `app/integrations/llm.py` (`GeminiLLM` with `geo_blocked` fallback)
- **Email & Storage:** `app/agents/communication.py` (`EmailOutbox`, `allow_self_admin_mail`, `allow_self_scheduling_mail`), `app/integrations/storage.py` (Local / Supabase)
- **Database Constraints:** Preserve existing SQLite/PostgreSQL `CheckConstraint`s in `app/db/models.py` (`ck_application_state`, `ck_round_status`, `ck_interview_status`, `ck_outbox_status`, `ck_onboarding_reminder_count`). Any new column or table must be added via `app/db/session.py` migrations and `migrations/*.sql` cleanly for both SQLite and PostgreSQL (Supabase).

---

# PHASE 1 – Automated Interview Slot Scheduling

### 1. Default Interview Slots

Implement an automatic daily interview slot generator in `app/scheduling/` and `scheduling_admin.html`:

By default, every selectable interview date provides two fixed slots:

| Slot | Time |
|---|---|
| Morning | 11:00 AM – 1:00 PM |
| Afternoon | 3:30 PM – 5:00 PM |

Requirements:
- Auto-generate these two slots (`11:00–13:00` and `15:30–17:00` in the round's timezone, e.g. `Asia/Kolkata`) for each available date—recruiters should not need to manually type dates/times.
- Provide a calendar date picker (`<input type="date">`) in `scheduling_admin.html` / `/dashboard/{app_id}` to pick the interview date.
- Automatically display available slots for the selected date.
- Allow the recruiter to send available slots to the candidate with a single click (**Send Interview Slots**).

### 2. Automatic Slot Availability Management

Implement real-time slot availability across applications:
- Initially, both Morning and Afternoon slots are available for a date.
- Once Candidate A confirms/books the Morning slot (or holds a confirmed booking in `interviews` / `admin_availability_slots`), mark that slot unavailable so Candidate B only sees the Afternoon slot.
- If both slots on the selected date are booked, display:
  > *"No interview slots are available for today. Please select tomorrow's available slots."*
  and automatically surface the next available date(s).
- Prevent double-booking with database-level locking/uniqueness checks on confirmed slot time windows (`SELECT ... FOR UPDATE` on PostgreSQL / atomic conditional check in SQLite).

### 3. Candidate Slot Confirmation Workflow

1. Recruiter selects an interview date in the calendar UI.
2. System displays only currently available slots (Morning / Afternoon).
3. Recruiter clicks **Send Interview Slots** (sends `sched_candidate_offer` via `EmailOutbox`).
4. Candidate opens `/scheduling/candidate?token=...` and chooses:
   - **Yes, I'm Available** (selecting their preferred slot)
   - **No, I'm Not Available**
5. If **Yes**:
   - Do **not** permanently book the slot yet.
   - Notify the recruiter of the candidate's preferred slot.
   - Recruiter reviews and clicks **Confirm Interview** to permanently reserve the slot, create the `Interview` + `InterviewSession`, and send the final confirmation emails to both candidate and recruiter.
6. If **No**:
   - Notify the recruiter.
   - Allow the recruiter to pick another date and send fresh slots without breaking `SchedState` transitions.

---

# PHASE 2 – Candidate Profile Summary & Resume Attachment

Once an interview is finalized and confirmed, automatically send the recruiter confirmation email (`sched_interviewer_confirmation_live` / `EmailOutbox` category `INTERVIEWER`).

### Email Requirements

**Subject:** `Interview Confirmed – Candidate Profile & Resume`

Include in both `.txt` and `.html` templates:
1. Candidate full name (`Candidate.full_name`)
2. Candidate email address (`Candidate.email` / `Application.reply_to_addr`)
3. Applied job role (`JobOpening.title`)
4. Total work experience
5. Educational qualification
6. Technical skills
7. Previous company and experience details
8. Short AI-generated (or deterministic fallback) candidate profile summary
9. Confirmed interview date and time (with timezone)
10. Recruiter interview meeting link (`/interview/recruiter/{session_id}?token=...`)

### Resume Attachment
- Automatically fetch the candidate's primary uploaded `CandidateDocument` (`is_primary_resume=True`) from `ctx.storage` (`LocalStorage` or `SupabaseStorage`).
- Attach the original resume file (`.pdf`, `.docx`, etc.) directly to the recruiter confirmation `EmailOutbox` record via `attachment_paths` / `storage_key`.
- Ensure the attachment belongs strictly to the matching `application_id`.

---

# PHASE 3 – AI-Based Interview Question Generation

Replace static full-bank loading (`common_bank.py` / `realistic_qa.py`) with candidate-specific, resume-driven question generation (preserving existing `SessionQuestionSet` storage so questions are never regenerated on refresh).

### 1. Candidate-Based AI Analysis
Analyze `Candidate.profile` / `Application.profile_snapshot`, `CandidateDocument` extracted resume text, `JobOpening` requirements, and `RoleKnowledgeEntry` (`app/services/role_kb.py`):
- Applied job role & required skills
- Total work experience & seniority
- Technical skills, frameworks, tools, and databases
- Previous projects, responsibilities, and education

### 2. Question Generation Requirements (2-Hour Interview)
- Generate **15–20** targeted, non-duplicate questions per candidate interview.
- Balance Basic, Intermediate, and Advanced difficulties based on the candidate's actual experience level.
- Include challenging technical, real-world project, and coding questions—with deterministic fallback when Gemini is unavailable or `geo_blocked`.
- Persist the generated set (with reference answers / coding specs) in `SessionQuestionSet` for that `interview_session_id`.

### 3. Recruiter Screen – 4 Question Categories
Organize questions into 4 clear sections in `live_recruiter.html` (Screen 1) and `live_recruiter_monitor.html` (Screen 2):
- **Section 1 – Verbal Questions** (communication, introduction, past experience, conceptual explanations)
- **Section 2 – Technical Questions** (languages, frameworks, tools, databases, resume-specific stack)
- **Section 3 – Scenario-Based Questions** (real-world troubleshooting, architecture, production issues, decision-making)
- **Section 4 – Coding Questions** (practical programming problems, logic challenges, role-specific coding tasks)

### 4. Question Management
- Filter/view by category and difficulty level in the recruiter screens.
- Allow recruiters to review and select questions before/during the interview without dumping the entire static KB.

---

# PHASE 4 – Video Meeting Reliability Improvement

### Current Problem
Public `meet.jit.si` rooms can exhibit ads, external prompts, or accidental hangup/termination on third-party UI clicks during long 2-hour interviews.

### Required Changes
Upgrade `app/interview/jitsi.py` (`JitsiIntegrationService`) and `_live_common.html`:
1. Support production-grade **JaaS (Jitsi as a Service)** (`8x8.vc` with RS256 JWT via existing `jitsi_app_id` / `jitsi_private_key_file` / `jitsi_domain` config) or **self-hosted Jitsi** cleanly—removing reliance on public `meet.jit.si` for production/test modes when configured.
2. Disable external deep-linking, promotional banners, invite buttons, and third-party close/hangup triggers inside the embedded frame.
3. Keep unique per-interview rooms, single-session tab locking (`joinOnce`), separate recruiter/candidate tokens, and manual-only Mic/Camera/Raise Hand defaults intact.
4. Ensure `readyToClose` or transient iframe events do not prematurely end the backend `InterviewSession` unless the recruiter explicitly clicks **End Interview** (or proctoring violation threshold triggers).

---

# PHASE 5 – Interview Meeting Timer (Both-Participant Activation)

Update `app/interview/live_interview.py` and the frontend screens (`live_recruiter.html`, `live_recruiter_monitor.html`, `live_candidate.html`):
- **Recruiter joins alone:** Interview timer does **not** start.
- **Candidate joins alone:** Interview timer does **not** start.
- **Both Recruiter AND Candidate present** (verified via `InterviewParticipant` / `record_presence`):
  - Automatically record `live_started_at` (server-authoritative UTC timestamp) and emit `MEETING_STATUS_CHANGED` (`LIVE`).
  - Start the synchronized 120-minute interview countdown for both recruiter and candidate.
- **Reconnect / Refresh:** Preserve `live_started_at` in the database (`InterviewSession`) so browser refresh or temporary disconnects never reset or restart the timer.

---

# PHASE 6 – Individual Question Timer Updates

Update `VERBAL_TIMER_SECONDS` and `CODING_TIMER_SECONDS` in `app/interview/live_interview.py` (and matching UI displays):

| Question Category | Existing Timer | New Timer |
|---|---|---|
| Verbal / Technical / Scenario Questions | 20 seconds (`VERBAL_TIMER_SECONDS = 20`) | **3 minutes (`180` seconds)** |
| Coding Questions | 10 minutes (`CODING_TIMER_SECONDS = 600`) | **15 minutes (`900` seconds)** |

Requirements:
- Use server-authoritative `launched_at` and `expires_at` timestamps so refresh/reconnect never resets the countdown.
- Synchronize remaining time across Recruiter Screen 1, Screen 2, and Candidate Screen.
- When a question's timer expires, finalize its answer window and advance/notify cleanly according to the existing interview flow without breaking answer capture or AI evaluation.

---

# PHASE 7 – Total Interview Duration Update (120 Minutes)

Update total interview duration from **90 minutes** (or `45` default in `config.py` / `jobs.json` / UI) to **2 hours (120 minutes)** consistently across:
- `app/config.py` (`interview_duration_minutes = 120`)
- `config/jobs.json` and `InterviewRound.duration_minutes`
- Phase 1 default slot window (`11:00 AM – 1:00 PM` = 120 min) & scheduling validations
- `app/interview/live_interview.py` (`INTERVIEW_DURATION_MINUTES = 120`)
- Recruiter Dashboard, `live_recruiter.html`, `live_candidate.html`, and `_live_common.html`
- Ensure sessions do not auto-expire at 90 minutes and properly handle completion at 120 minutes.

---

# IMPLEMENTATION STRATEGY – MANDATORY

Execute strictly one phase at a time in this order:

| Phase | Scope | Gate / Verification |
|---|---|---|
| **1** | Automated daily slot scheduling & locking | Test double-booking prevention & Yes/No candidate flow |
| **2** | Recruiter confirmation email + profile summary + resume attachment | Verify `Interview Confirmed – Candidate Profile & Resume` email & attachment |
| **3** | Resume-based AI question generation (15–20 Qs, 4 categories) | Verify category split, difficulty balance, and `SessionQuestionSet` persistence |
| **4** | Production Jitsi (JaaS / self-hosted) reliability | Test independent recruiter & candidate joins with no ads/premature close |
| **5** | Both-participant meeting timer activation | Verify timer stays paused until both join, survives refresh |
| **6** | Question timers (3 min verbal / 15 min coding) | Verify 180s / 900s server-authoritative countdowns & sync |
| **7** | 120-minute (2-hour) total interview duration | Verify config, scheduling, live UI, and full pytest regression suite |

### Completion Report Required After Each Phase
1. Changes implemented & files modified
2. Database migrations / schema updates (SQLite + PostgreSQL)
3. API endpoints / templates updated
4. Automated & manual test results (`pytest` output)
5. Known issues or edge cases, if any