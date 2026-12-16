#!/usr/bin/env python
"""VTAB Square - Autonomous AI Recruitment Agent (Phase 1) - single launcher.

    python run.py                         # start the agent (mode from APP_MODE in .env)
    python run.py --mode simulation       # fixture mailbox folder, no real email
    python run.py --mode test             # real Gmail test inbox, only allowlisted recipients
    python run.py --mode production       # real mailbox, full validation
    python run.py --demo                  # end-to-end Phase 1 demo (simulation)
    python run.py --help                  # all commands
"""
from __future__ import annotations

import argparse
import importlib.util
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
os.chdir(ROOT)
sys.path.insert(0, str(ROOT))

REQUIRED_MODULES = {"pydantic": "pydantic", "sqlalchemy": "SQLAlchemy", "dotenv": "python-dotenv",
                    "httpx": "httpx", "pypdf": "pypdf", "docx": "python-docx", "pypdfium2": "pypdfium2",
                    "googleapiclient": "google-api-python-client", "google_auth_oauthlib": "google-auth-oauthlib",
                    "google.genai": "google-genai", "fastapi": "fastapi", "uvicorn": "uvicorn",
                    "multipart": "python-multipart", "jinja2": "Jinja2", "tzdata": "tzdata"}


def _bootstrap() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    if sys.version_info < (3, 11):
        sys.exit(f"Python 3.11+ is required (3.12+ recommended); you are running {sys.version.split()[0]}")
    missing = []
    for mod, pkg in REQUIRED_MODULES.items():
        try:
            if importlib.util.find_spec(mod) is None:
                missing.append(pkg)
        except ModuleNotFoundError:
            missing.append(pkg)
    if missing:
        print(f"[setup] Missing packages: {', '.join(missing)}")
        if os.environ.get("AUTO_INSTALL_DEPS", "true").lower() in ("1", "true", "yes"):
            print("[setup] Installing requirements.txt into this Python environment ...")
            r = subprocess.run([sys.executable, "-m", "pip", "install", "-r", str(ROOT / "requirements.txt")])
            if r.returncode != 0:
                sys.exit("[setup] pip install failed - run: python -m pip install -r requirements.txt")
        else:
            sys.exit("Run: python -m pip install -r requirements.txt")
    env = ROOT / ".env"
    if not env.exists():
        shutil.copy(ROOT / ".env.example", env)
        print("[setup] Created .env from .env.example (simulation mode). Edit .env to configure mailboxes.")
    from dotenv import load_dotenv
    load_dotenv(env, override=False)


def _parse() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="VTAB Square recruitment agent - Phase 1",
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--mode", choices=["simulation", "test", "production"], help="overrides APP_MODE in .env")
    g = p.add_argument_group("run")
    g.add_argument("--once", action="store_true", help="process everything available now, then exit")
    g.add_argument("--web", action="store_true", help="start the Career Application Form & Recruitment Dashboard")
    g.add_argument("--host", default="127.0.0.1", help="web server bind host (default: 127.0.0.1)")
    g.add_argument("--port", type=int, default=8000, help="web server port (default: 8000)")
    g.add_argument("--demo", action="store_true", help="run the scripted Phase 1 demo (simulation mode)")
    g.add_argument("--demo-decision", default="SHORTLIST", choices=["SHORTLIST", "REJECT"])
    g = p.add_argument_group("setup")
    g.add_argument("--auth", action="store_true", help="authorize the Gmail mailbox (OAuth, opens a browser)")
    g.add_argument("--check", action="store_true", help="validate configuration and connections, then exit")
    g.add_argument("--migrate", action="store_true", help="apply database migrations, then exit")
    g.add_argument("--schema-sql", action="store_true", help="print PostgreSQL DDL (for the Supabase SQL editor)")
    g.add_argument("--sync-jobs", action="store_true", help="reload config/jobs.json, then exit")
    g = p.add_argument_group("operate")
    g.add_argument("--status", nargs="?", const="__all__", metavar="APP_ID", help="show applications / one timeline")
    g.add_argument("--pause-outbound", action="store_true", help="global kill switch: hold all outgoing email")
    g.add_argument("--resume-outbound", action="store_true", help="release the outbound kill switch")
    g.add_argument("--retry-task", type=int, metavar="TASK_ID", help="re-queue a dead-lettered task")
    g.add_argument("--retry-email", metavar="OUTBOX_ID", help="re-queue a DEAD outbox email")
    g = p.add_argument_group("phase 4 (evaluation / onboarding / recovery)")
    g.add_argument("--evaluate", metavar="SESSION_ID", help="queue the Evaluation Agent for a completed interview")
    g.add_argument("--new-version", action="store_true", help="with --evaluate: create a new evaluation version")
    g.add_argument("--incidents", nargs="?", const="open", choices=["open", "all"], help="list recovery incidents")
    g.add_argument("--pause-recovery", action="store_true", help="kill switch: stop automatic recovery actions")
    g.add_argument("--resume-recovery", action="store_true", help="re-enable automatic recovery actions")
    g.add_argument("--reset-restart-circuit", action="store_true", help="close the restart-loop circuit breaker")
    g.add_argument("--ack-incident", nargs=2, metavar=("INCIDENT_ID", "ADMIN_EMAIL"), help="acknowledge an incident")
    g = p.add_argument_group("simulation helpers")
    g.add_argument("--sim-apply", metavar="EMAIL", help="drop a synthetic 'Application - Data Analyst' email")
    g.add_argument("--sim-approve", nargs=2, metavar=("APP_ID", "DECISION"),
                   help="drop a simulated approver reply (SHORTLIST/REJECT/REQUEST_MORE_INFORMATION/HUMAN_REVIEW)")
    g.add_argument("--question", default="", help="question text for --sim-approve REQUEST_MORE_INFORMATION")
    g.add_argument("--sim-admin-reply", metavar="TEXT",
                   help='reply to the latest scheduling email as the first scheduling admin, e.g. '
                        '"SLOT: 2026-12-10 11:00-11:45 IST"')
    g.add_argument("--sim-candidate-reply", nargs=2, metavar=("CANDIDATE_EMAIL", "TEXT"),
                   help='reply to the latest interview-options email as the candidate, e.g. "2"')
    p.add_argument("--auth-calendar", action="store_true",
                   help="authorize Google Calendar for interview booking (OAuth, opens a browser)")
    return p.parse_args()


def _print_status(ctx, app_id: str) -> None:
    from sqlalchemy import select
    from app.db.models import Application, Candidate, EmailOutbox, JobOpening, ScreeningResult, WorkflowEvent
    with ctx.db.session() as s:
        if app_id == "__all__":
            apps = s.scalars(select(Application).order_by(Application.created_at.desc()).limit(50)).all()
            if not apps:
                print("No applications yet.")
                return
            print(f"\n{'APPLICATION':<24} {'STATE':<34} {'JOB':<20} {'CANDIDATE':<30} CREATED (UTC)")
            for a in apps:
                c = s.get(Candidate, a.candidate_id) if a.candidate_id else None
                print(f"{a.id:<24} {a.state:<34} {(a.job_id or '-'):<20} "
                      f"{((c.full_name or c.email) if c else '-')[:29]:<30} {a.created_at:%Y-%m-%d %H:%M}")
            print()
            return
        a = s.get(Application, app_id)
        if not a:
            print("Unknown application", app_id)
            return
        job = s.get(JobOpening, a.job_id) if a.job_id else None
        print(f"\n{a.id}  state={a.state}  job={job.title if job else '-'}  contact={a.reply_to_addr}")
        if a.review_reason:
            print(f"review reason: {a.review_reason}")
        print("\nTimeline:")
        for e in s.scalars(select(WorkflowEvent).where(WorkflowEvent.application_id == a.id)
                           .order_by(WorkflowEvent.id)):
            arrow = f"{e.from_state or ''} -> {e.to_state}" if e.to_state else ""
            print(f"  {e.occurred_at:%H:%M:%S} {e.event_type:<32} {arrow:<55} by {e.actor}")
        sr = s.scalar(select(ScreeningResult).where(ScreeningResult.application_id == a.id,
                                                    ScreeningResult.superseded.is_(False)))
        if sr:
            from app.agents.screening import criteria_table
            from app.domain.schemas import ScreeningReport
            rep = ScreeningReport.model_validate(sr.report)
            print(f"\nScreening {sr.id}: suggested={rep.suggested_outcome} score={rep.weighted_score}\n")
            print(criteria_table(rep))
        print("\nEmails:")
        for o in s.scalars(select(EmailOutbox).where(EmailOutbox.application_id == a.id).order_by(EmailOutbox.created_at)):
            print(f"  {o.created_at:%H:%M:%S} {o.template_key:<30} -> {o.to_addr:<35} {o.status}")
        from app.scheduling.core import get_application_scheduling_context, round_tz
        from app.scheduling.timeutil import fmt_range
        sc = get_application_scheduling_context(s, a.id)
        if sc.get("requests"):
            print("\nScheduling attempts (Phase 2):")
            for r in sc["requests"]:
                pref = (r.candidate_preference or {}).get("summary", "")
                print(f"  #{r.attempt_number} {r.kind:<10} {r.status:<32} admin={r.assigned_admin}"
                      f"{'  pref: ' + pref if pref else ''}")
            print("\nOffers:")
            for o in sc["offers"]:
                print(f"  {o.id} {o.status:<22} options={len(o.options)} selected={o.selected_slot_id or '-'}")
            for iv in sc["interviews"]:
                rnd = next(x for x in sc["rounds"] if x.id == iv.interview_round_id)
                print(f"\nInterview {iv.id} [{iv.status}] {rnd.name}: {fmt_range(iv.start_utc, iv.end_utc, round_tz(rnd))}"
                      f"\n  Meet: {iv.meet_url}  Calendar event: {iv.calendar_event_id}")
            print("\nScheduling events:")
            for e in sc["events"]:
                arrow = f"{e.from_status} -> {e.to_status}" if e.to_status else ""
                print(f"  {e.occurred_at:%H:%M:%S} {e.event_type:<34} {arrow}")
        print()


def main() -> None:
    _bootstrap()
    args = _parse()
    from app.config import Mode, Settings
    from app.logging_setup import setup_logging

    if args.demo or args.sim_apply or args.sim_approve or args.sim_admin_reply or args.sim_candidate_reply:
        args.mode = args.mode or "simulation"
    settings = Settings.from_env(args.mode)
    setup_logging(settings.log_level, settings.log_format, settings.log_file, settings.log_mask_pii)
    from app.logging_setup import get_logger
    log = get_logger("run")

    if args.schema_sql:
        from app.db.session import schema_sql
        print(schema_sql("postgresql"))
        return
    if args.auth:
        from app.integrations.gmail_client import run_oauth_flow
        run_oauth_flow(settings)
        return
    if args.auth_calendar:
        from app.integrations.calendar import run_calendar_oauth
        run_calendar_oauth(settings)
        return

    errors = settings.validate_for_mode()
    print(f"\n=== VTAB Square Recruitment Agent - Phase 1 + Phase 2 | mode: {settings.mode.value.upper()} ===")
    print(f"    email out: {settings.outbound_provider}   calendar: "
          f"{settings.calendar_backend if settings.scheduling_enabled else 'scheduling disabled'}"
          f"   scheduling admins: {', '.join(settings.scheduling_admins) or '-'}")
    print(f"    mailbox : {settings.mailbox if settings.mode != Mode.SIMULATION else str(settings.sim_inbox_dir) + ' (simulation folder)'}")
    print(f"    database: {settings.database_url.split('@')[-1]}")
    print(f"    storage : {settings.storage_backend}   gemini: {'ON' if settings.llm_active else 'OFF (deterministic only)'}"
          f"   ocr: {settings.ocr_provider}")
    print(f"    outbound: {'ENABLED' if settings.outbound_email_enabled else 'DISABLED (kill switch)'}"
          f"{'  (TEST allowlist: ' + ', '.join(settings.test_recipient_allowlist) + ')' if settings.mode == Mode.TEST else ''}\n")
    if errors:
        for e in errors:
            log.error("CONFIG: %s", e)
        sys.exit("Configuration invalid - fix .env and retry (see README).")

    from app.context import build_context
    from app.orchestrator import Orchestrator
    ctx = build_context(settings)
    orch = Orchestrator(ctx)
    orch.startup()

    if args.migrate or args.sync_jobs:
        print("Done.")
        return
    if args.check:
        from app.integrations.mail_base import MailAuthError
        try:
            ctx.mail.fetch_new({"history_id": None} if settings.mode != Mode.SIMULATION else {})
            print("Mailbox connection: OK")
        except MailAuthError as e:
            print(f"Mailbox connection: AUTH REQUIRED - {e}")
        print(f"Gemini: {'configured' if ctx.llm.active else 'not active'}; storage: OK; database: OK")
        return
    if args.pause_outbound or args.resume_outbound:
        from app.services.settings_store import OUTBOUND_PAUSED, set_setting
        with ctx.db.session() as s:
            set_setting(s, OUTBOUND_PAUSED, bool(args.pause_outbound), "cli")
        print("Outbound email", "PAUSED" if args.pause_outbound else "RESUMED")
        return
    if args.pause_recovery or args.resume_recovery or args.reset_restart_circuit:
        from app.agents import recovery
        from app.services.settings_store import set_setting
        with ctx.db.session() as s:
            if args.reset_restart_circuit:
                set_setting(s, recovery.RESTART_CIRCUIT, False, "cli")
                print("Restart-loop circuit breaker reset")
            else:
                recovery.set_recovery_paused(s, bool(args.pause_recovery), "cli")
                print("Automatic recovery actions", "PAUSED" if args.pause_recovery else "RESUMED",
                      "(detection and escalation continue)")
        return
    if args.ack_incident:
        from app.agents import recovery
        with ctx.db.session() as s:
            print(recovery.record_admin_incident_acknowledgement(s, ctx, args.ack_incident[0],
                                                                 args.ack_incident[1].lower()))
        return
    if args.incidents:
        from sqlalchemy import select
        from app.db.models import RecoveryIncident
        from app.domain.phase4_states import INCIDENT_OPEN
        with ctx.db.session() as s:
            q = select(RecoveryIncident).order_by(RecoveryIncident.last_seen_at.desc()).limit(100)
            if args.incidents == "open":
                q = q.where(RecoveryIncident.status.in_([x.value for x in INCIDENT_OPEN]))
            rows = s.scalars(q).all()
            for i in rows:
                print(f"{i.id}  {i.severity}  {i.status:<30} {i.service}/{i.incident_type} x{i.occurrence_count} "
                      f"attempts={i.recovery_attempts}  {i.summary[:90]}")
            if not rows:
                print("No incidents.")
        return
    if args.evaluate:
        from app.agents.evaluation import request_evaluation
        with ctx.db.session() as s:
            run = request_evaluation(s, ctx, args.evaluate, new_version=args.new_version, actor="cli",
                                     reason="operator request")
            print(f"Evaluation run {run.id} v{run.evaluation_version}: {run.status}" if run
                  else "Evaluation not queued (disabled or unknown session)")
        return
    if args.retry_task:
        from app.db.models import AgentTask, utcnow
        with ctx.db.session() as s:
            t = s.get(AgentTask, args.retry_task)
            if not t or t.status != "DEAD":
                sys.exit("Task not found or not DEAD")
            t.status, t.attempts, t.next_run_at = "PENDING", 0, utcnow()
        print(f"Task {args.retry_task} re-queued (note: an application in PROCESSING_FAILED stays there; "
              "re-send the email or close it)")
        return
    if args.retry_email:
        from app.db.models import EmailOutbox, utcnow
        with ctx.db.session() as s:
            o = s.get(EmailOutbox, args.retry_email)
            if not o or o.status not in ("DEAD", "BLOCKED"):
                sys.exit("Outbox email not found or not DEAD/BLOCKED")
            o.status, o.attempts, o.next_attempt_at = "PENDING", 0, utcnow()
        print("Email re-queued")
        return
    if args.status:
        _print_status(ctx, args.status)
        return

    from app import simtools
    if args.sim_apply:
        raw, _ = simtools.build_eml(sender=args.sim_apply, sender_name="Demo Candidate", to=settings.mailbox,
                                    subject="Application – Data Analyst",
                                    body="Hello,\nPlease find my resume attached for the Data Analyst role.\nRegards",
                                    attachments=[("Resume.pdf", simtools.make_pdf(simtools.DEMO_RESUME))])
        print("Dropped:", simtools.drop_into_inbox(settings.sim_inbox_dir, raw, "application"))
        return
    if args.sim_approve:
        app_id, decision = args.sim_approve
        p = simtools.make_approver_reply(settings.sim_outbox_dir, settings.sim_inbox_dir, settings.approver_allowlist[0],
                                         decision.upper(), app_id, question=args.question)
        print("Dropped approver reply:", p)
        return
    if args.sim_admin_reply:
        admin = settings.scheduling_admins[0]
        p = simtools.reply_to_latest(settings.sim_outbox_dir, settings.sim_inbox_dir, sender=admin,
                                     subject_contains="[VTAB Scheduling]", to=admin,
                                     text=args.sim_admin_reply.replace("\\n", "\n"))
        print("Dropped admin reply:", p)
        return
    if args.sim_candidate_reply:
        email, text = args.sim_candidate_reply
        p = simtools.reply_to_latest(settings.sim_outbox_dir, settings.sim_inbox_dir, sender=email.lower(),
                                     subject_contains="Interview", to=email.lower(), text=text)
        print("Dropped candidate reply:", p)
        return

    if args.demo:
        _demo(ctx, orch, settings, args.demo_decision)
        return
    if args.web:
        import asyncio
        import uvicorn
        from app.web import create_app

        if sys.platform == "win32":
            asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

        print(f"Recruitment Dashboard : http://{args.host}:{args.port}/dashboard")
        print(f"Admin Knowledge Base  : http://{args.host}:{args.port}/admin/kb\n")
        uvicorn.run(
            create_app(ctx, orch),
            host=args.host,
            port=args.port,
            log_level="warning",
            access_log=False,
            timeout_keep_alive=65,
            timeout_graceful_shutdown=15,
        )
        return
    if args.once:
        orch.run_until_idle()
        _print_status(ctx, "__all__")
        return
    orch.run_forever()


def _demo(ctx, orch, settings, decision: str) -> None:
    """Phase 1 + Phase 2 end-to-end demo (spec 'Phase 2 end-to-end demo', with TWO reschedule cycles)."""
    from datetime import timedelta
    from sqlalchemy import select
    from app import simtools
    from app.config import Mode
    from app.db.models import Application, utcnow
    if settings.mode != Mode.SIMULATION:
        sys.exit("--demo only runs in simulation mode")
    cand = "priya.raman.demo@example.org"
    admin = settings.scheduling_admins[0]

    def state():
        with ctx.db.session() as s:
            a = s.scalars(select(Application).where(Application.reply_to_addr == cand)
                          .order_by(Application.created_at.desc())).first()
            return (a.id, a.state) if a else (None, None)

    def workdays(n):
        d, out = utcnow().date(), []
        while len(out) < n:
            d += timedelta(days=1)
            if d.weekday() < 5:
                out.append(d)
        return out

    def step(text):
        print(f"\n{'=' * 100}\n{text}\n{'=' * 100}")

    days = workdays(6)
    d1, d2, d3 = days[2], days[3], days[4]
    step("STEP 1  Candidate emails 'Application – Data Analyst' with Resume.pdf")
    raw, _ = simtools.build_eml(sender=cand, sender_name="Priya Raman", to=settings.mailbox,
                                subject="Application – Data Analyst",
                                body="Dear Hiring Team,\nPlease find attached my resume for the Data Analyst position.\n"
                                     "Regards,\nPriya",
                                attachments=[("Resume.pdf", simtools.make_pdf(simtools.DEMO_RESUME))])
    simtools.drop_into_inbox(settings.sim_inbox_dir, raw, "demo-application")
    orch.run_until_idle()
    app_id, st = state()
    print(f"\n   -> {app_id}: {st}  (Phase 1 auto-screened; Scheduling Agent asked {admin} for availability)")
    if st != "SCHEDULING_IN_PROGRESS":
        _print_status(ctx, app_id)
        sys.exit("Demo stopped: application did not reach scheduling (check screening result above)")

    step(f"STEP 2  Admin {admin} replies with availability on {d1:%A %d %b}")
    simtools.reply_to_latest(settings.sim_outbox_dir, settings.sim_inbox_dir, sender=admin,
                             subject_contains="[VTAB Scheduling]", to=admin,
                             text=f"SLOT: {d1} 11:00-11:45 IST\nSLOT: {d1} 15:00-15:45 IST")
    orch.run_until_idle()

    step(f"STEP 3  Candidate: \"{d2:%A} works, but {d1:%A} doesn't.\"  -> reschedule attempt #1, admin asked AGAIN")
    simtools.reply_to_latest(settings.sim_outbox_dir, settings.sim_inbox_dir, sender=cand,
                             subject_contains="Interview time options", to=cand,
                             text=f"{d2:%A} works, but {d1:%A} doesn't.")
    orch.run_until_idle()

    step(f"STEP 4  Admin approves {d2:%A} 11:00 AM -> revised slot sent to candidate")
    simtools.reply_to_latest(settings.sim_outbox_dir, settings.sim_inbox_dir, sender=admin,
                             subject_contains="[VTAB Scheduling]", to=admin, text=f"SLOT: {d2} 11:00-11:45 IST")
    orch.run_until_idle()

    step(f"STEP 5  Candidate asks to move again: \"Sorry - could we do {d3:%A} at 3pm instead?\"  -> attempt #2")
    simtools.reply_to_latest(settings.sim_outbox_dir, settings.sim_inbox_dir, sender=cand,
                             subject_contains="Interview time options", to=cand,
                             text=f"Sorry, something came up - could we do {d3:%A} at 3pm instead?")
    orch.run_until_idle()

    step(f"STEP 6  Admin approves {d3:%A} 15:00")
    simtools.reply_to_latest(settings.sim_outbox_dir, settings.sim_inbox_dir, sender=admin,
                             subject_contains="[VTAB Scheduling]", to=admin, text=f"SLOT: {d3} 15:00-15:45 IST")
    orch.run_until_idle()

    step("STEP 7  Candidate accepts: \"1\"  -> revalidate calendar, create event + Google Meet, send invitations")
    simtools.reply_to_latest(settings.sim_outbox_dir, settings.sim_inbox_dir, sender=cand,
                             subject_contains="Interview time options", to=cand, text="1")
    orch.run_until_idle()
    _print_status(ctx, app_id)
    print(f"Simulated emails: {settings.sim_outbox_dir}\nSimulated calendar: {settings.sim_calendar_file}")
    print(f"Final state: {state()[1]}")


if __name__ == "__main__":
    main()
