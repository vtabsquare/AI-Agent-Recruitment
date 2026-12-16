"""Engine/session management and the versioned migration runner."""
from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Iterator

from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.schema import CreateIndex, CreateTable

from app.db import models
from app.logging_setup import get_logger

log = get_logger("db")


class Database:
    def __init__(self, url: str):
        if url.startswith("sqlite:///"):
            Path(url[len("sqlite:///"):]).parent.mkdir(parents=True, exist_ok=True)
            self.engine: Engine = create_engine(url, future=True, connect_args={"check_same_thread": False, "timeout": 30})

            @event.listens_for(self.engine, "connect")
            def _pragmas(dbapi_conn, _):  # noqa: ANN001
                cur = dbapi_conn.cursor()
                cur.execute("PRAGMA foreign_keys=ON")
                cur.execute("PRAGMA journal_mode=WAL")
                cur.close()
        else:
            if url.startswith("postgresql://"):
                url = "postgresql+psycopg://" + url[len("postgresql://"):]
            self.engine = create_engine(
                url,
                future=True,
                pool_pre_ping=True,
                pool_size=10,
                max_overflow=20,
                pool_recycle=300,
                pool_timeout=15,
                connect_args={"connect_timeout": 10},
            )
        self.SessionLocal = sessionmaker(bind=self.engine, expire_on_commit=False, future=True)

    @contextmanager
    def session(self) -> Iterator[Session]:
        s = self.SessionLocal()
        try:
            yield s
            s.commit()
        except Exception:
            s.rollback()
            raise
        finally:
            s.close()

    def dispose(self) -> None:
        self.engine.dispose()


# --------------------------------------------------------------------------- migrations
def _m0001_initial(engine: Engine) -> None:
    """Create all Phase 1 tables (idempotent: only missing tables are created)."""
    models.Base.metadata.create_all(engine)


def _m0002_outbox_html(engine: Engine) -> None:
    """Add body_html column to email_outbox if missing."""
    cols = {c["name"] for c in inspect(engine).get_columns("email_outbox")}
    if "body_html" not in cols:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE email_outbox ADD COLUMN body_html TEXT NOT NULL DEFAULT ''"))


def _rebuild_application_state_check(engine: Engine) -> None:
    """Widen applications.state CHECK constraint to include the Phase 2 states (data preserved)."""
    from sqlalchemy import MetaData
    from sqlalchemy.schema import CreateTable as _CT
    values = ",".join(f"'{s.value}'" for s in models.AppState)
    if engine.dialect.name == "postgresql":
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE applications DROP CONSTRAINT IF EXISTS ck_application_state"))
            conn.execute(text(f"ALTER TABLE applications ADD CONSTRAINT ck_application_state CHECK (state IN ({values}))"))
        return
    if engine.dialect.name != "sqlite":
        log.warning("Unknown dialect %s: applications state constraint not rebuilt", engine.dialect.name)
        return
    with engine.connect() as conn:
        ddl = conn.exec_driver_sql(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='applications'").scalar() or ""
    if "SCHEDULING_IN_PROGRESS" in ddl:
        return  # already current (fresh database)
    table = models.Application.__table__
    md = MetaData()
    for ref in ("candidates", "job_openings"):  # referenced tables must exist in the target metadata
        models.Base.metadata.tables[ref].to_metadata(md)
    new_table = table.to_metadata(md, name="applications__p2new")
    old_cols = {c["name"] for c in inspect(engine).get_columns("applications")}
    cols = ", ".join(f'"{c.name}"' for c in table.columns if c.name in old_cols)
    with engine.connect() as conn:
        conn.exec_driver_sql("PRAGMA foreign_keys=OFF")
        conn.commit()
        try:
            conn.exec_driver_sql("DROP TABLE IF EXISTS applications__p2new")
            conn.exec_driver_sql(str(_CT(new_table).compile(dialect=engine.dialect)))
            conn.exec_driver_sql(f"INSERT INTO applications__p2new ({cols}) SELECT {cols} FROM applications")
            before = conn.exec_driver_sql("SELECT COUNT(*) FROM applications").scalar()
            after = conn.exec_driver_sql("SELECT COUNT(*) FROM applications__p2new").scalar()
            if before != after:
                raise RuntimeError(f"row count mismatch while migrating applications ({before} != {after})")
            conn.exec_driver_sql("DROP TABLE applications")
            conn.exec_driver_sql("ALTER TABLE applications__p2new RENAME TO applications")
            for idx in table.indexes:
                conn.exec_driver_sql(str(CreateIndex(idx).compile(dialect=engine.dialect))
                                     .replace("CREATE INDEX", "CREATE INDEX IF NOT EXISTS", 1))
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.exec_driver_sql("PRAGMA foreign_keys=ON")
            conn.commit()


def _m0003_phase2_scheduling(engine: Engine) -> None:
    """Phase 2: 12 scheduling tables, outbox.scheduling_request_id, wider application state constraint."""
    models.Base.metadata.create_all(engine)  # creates only the missing (new) tables
    cols = {c["name"] for c in inspect(engine).get_columns("email_outbox")}
    if "scheduling_request_id" not in cols:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE email_outbox ADD COLUMN scheduling_request_id VARCHAR(64)"))
    _rebuild_application_state_check(engine)


def _m0004_phase3_interview(engine: Engine) -> None:
    """Phase 3: 20 AI interview, Jitsi, coding sandbox & report tables."""
    models.Base.metadata.create_all(engine)


def _add_col_if_missing(engine: Engine, table: str, col: str, ddl_type: str) -> None:
    cols = {c["name"] for c in inspect(engine).get_columns(table)}
    if col not in cols:
        with engine.begin() as conn:
            conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {col} {ddl_type}"))


def _m0005_role_banks_and_reports(engine: Engine) -> None:
    """Phase 3 Update: Role question bank columns, session_question_sets, session_coding_tasks, and PDF report fields."""
    models.Base.metadata.create_all(engine)
    _add_col_if_missing(engine, "interview_questions", "bank_type", "VARCHAR(24) NOT NULL DEFAULT 'STANDARD'")
    _add_col_if_missing(engine, "interview_questions", "difficulty", "VARCHAR(24) NOT NULL DEFAULT 'INTERMEDIATE'")
    _add_col_if_missing(engine, "interview_questions", "skills", "TEXT NOT NULL DEFAULT '[]'")
    _add_col_if_missing(engine, "interview_questions", "is_active", "BOOLEAN NOT NULL DEFAULT 1")
    _add_col_if_missing(engine, "interview_questions", "version", "INTEGER NOT NULL DEFAULT 1")
    _add_col_if_missing(engine, "coding_assessments", "difficulty", "VARCHAR(24) NOT NULL DEFAULT 'INTERMEDIATE'")
    _add_col_if_missing(engine, "coding_assessments", "question_type", "VARCHAR(24) NOT NULL DEFAULT 'CODING'")
    _add_col_if_missing(engine, "coding_assessments", "entrypoint", "VARCHAR(64) NOT NULL DEFAULT 'solve'")
    _add_col_if_missing(engine, "coding_assessments", "is_active", "BOOLEAN NOT NULL DEFAULT 1")
    _add_col_if_missing(engine, "interview_reports", "evaluation", "TEXT NOT NULL DEFAULT '{}'")
    _add_col_if_missing(engine, "interview_reports", "recruiter_review", "TEXT NOT NULL DEFAULT '{}'")
    _add_col_if_missing(engine, "interview_reports", "pdf_storage_key", "VARCHAR(512) NOT NULL DEFAULT ''")


def _m0006_set_a_b_selections(engine: Engine) -> None:
    """Phase 3 Set A/B: question_set columns & candidate_question_set_selections table."""
    models.Base.metadata.create_all(engine)
    _add_col_if_missing(engine, "interview_sessions", "selected_set", "VARCHAR(8) NOT NULL DEFAULT 'A'")
    _add_col_if_missing(engine, "interview_sessions", "question_bank_version", "INTEGER NOT NULL DEFAULT 1")
    _add_col_if_missing(engine, "interview_question_plans", "question_set", "VARCHAR(8) NOT NULL DEFAULT 'A'")
    _add_col_if_missing(engine, "coding_assessments", "question_set", "VARCHAR(8) NOT NULL DEFAULT 'A'")


def _m0007_jitsi_live_interview_workflow(engine: Engine) -> None:
    """Live Jitsi interview: meeting status, launch/check state, KB reference answers & AI semantic scores.

    Purely additive (nullable / defaulted columns) so Phase 1-3 data and code keep working on SQLite and PostgreSQL.
    """
    models.Base.metadata.create_all(engine)
    pg = engine.dialect.name == "postgresql"
    json_t = "JSON" if pg else "TEXT"
    ts_t = "TIMESTAMP"
    for col, ddl in [
        ("meeting_status", "VARCHAR(32) NOT NULL DEFAULT 'SCHEDULED'"),
        ("recruiter_token_hash", "VARCHAR(128)"),
        ("active_question_id", "VARCHAR(64)"),
        ("tab_switch_count", "INTEGER NOT NULL DEFAULT 0"),
        ("live_started_at", ts_t),
        ("live_ended_at", ts_t),
    ]:
        _add_col_if_missing(engine, "interview_sessions", col, ddl)
    for col, ddl in [("reference_answer", "TEXT"), ("expected_key_points", json_t)]:
        _add_col_if_missing(engine, "interview_questions", col, ddl)
    for col, ddl in [
        ("answer_source", "VARCHAR(16)"),
        ("audio_artifact_id", "VARCHAR(64)"),
        ("semantic_match_pct", "FLOAT"),
        ("score_out_of_10", "INTEGER"),
        ("evaluation_result", "VARCHAR(16)"),
        ("ai_feedback", "TEXT"),
        ("evaluation_mode", "VARCHAR(24)"),
        ("evaluated_at", ts_t),
        ("recruiter_note", "TEXT"),
        ("recruiter_override_score", "INTEGER"),
    ]:
        _add_col_if_missing(engine, "interview_answers", col, ddl)
    for col, ddl in [
        ("reference_answer", "TEXT"),
        ("expected_key_points", json_t),
        ("live_status", "VARCHAR(16)"),
        ("launched_at", ts_t),
        ("recruiter_checked", "BOOLEAN NOT NULL DEFAULT FALSE"),
        ("recruiter_checked_at", ts_t),
    ]:
        _add_col_if_missing(engine, "session_question_sets", col, ddl)


def _m0008_live_timer_and_pdf_attachments(engine: Engine) -> None:
    """15s question expiry timestamp + PDF attachment support on EmailOutbox and InterviewSession."""
    models.Base.metadata.create_all(engine)
    pg = engine.dialect.name == "postgresql"
    json_t = "JSON" if pg else "TEXT"
    _add_col_if_missing(engine, "session_question_sets", "expires_at", "TIMESTAMP")
    _add_col_if_missing(engine, "interview_sessions", "live_report_pdf_path", "VARCHAR(512)")
    _add_col_if_missing(engine, "email_outbox", "attachment_paths", json_t)


def _m0009_verbal_and_coding_live(engine: Engine) -> None:
    """Role-based Verbal & Coding questions, coding specs, code submissions, and independent selection."""
    models.Base.metadata.create_all(engine)
    pg = engine.dialect.name == "postgresql"
    json_t = "JSON" if pg else "TEXT"
    for tbl in ("interview_questions", "session_question_sets"):
        _add_col_if_missing(engine, tbl, "question_mode", "VARCHAR(16) NOT NULL DEFAULT 'VERBAL'")
        _add_col_if_missing(engine, tbl, "programming_language", "VARCHAR(32)")
        _add_col_if_missing(engine, tbl, "coding_spec", json_t)
    _add_col_if_missing(engine, "session_question_sets", "is_selected", "BOOLEAN NOT NULL DEFAULT TRUE")
    _add_col_if_missing(engine, "interview_answers", "submitted_code", "TEXT")
    _add_col_if_missing(engine, "interview_answers", "submitted_language", "VARCHAR(32)")
    _add_col_if_missing(engine, "interview_answers", "code_evaluation", json_t)


def _m0010_phase4_agents(engine: Engine) -> None:
    """Phase 4: evaluation, admin decision, onboarding follow-up and recovery tables.

    Purely additive: only the 12 new tables are created (existing Phase 1-3 tables, data and CHECK constraints are
    untouched). ``onboarding_requests.reminder_count`` carries CHECK (reminder_count IN (0, 1)) and
    ``onboarding_reminders.onboarding_request_id`` is UNIQUE, enforcing the one-reminder rule in the database.
    """
    tables = [models.Base.metadata.tables[t] for t in (
        "evaluation_rubrics", "evaluation_runs", "evaluation_criteria_results", "evaluation_reports",
        "admin_decision_requests", "admin_decisions", "onboarding_requests", "onboarding_responses",
        "onboarding_reminders", "recovery_incidents", "recovery_attempts", "admin_alerts")]
    models.Base.metadata.create_all(engine, tables=tables)


def _m0012_question_category(engine: Engine) -> None:
    """Phase 3: section of each persisted interview question (VERBAL / TECHNICAL / SCENARIO / CODING). Additive."""
    _add_col_if_missing(engine, "session_question_sets", "question_category", "VARCHAR(16)")


def _m0014_question_category_width(engine: Engine) -> None:
    """Review Update Part 1: 5 question sections (EXPERIENCE_PROJECT is 18 chars) - widen the column to 32.

    Widening a VARCHAR is non-destructive on PostgreSQL; SQLite does not enforce VARCHAR length.
    """
    _add_col_if_missing(engine, "session_question_sets", "question_category", "VARCHAR(32)")
    if engine.dialect.name == "postgresql":
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE session_question_sets ALTER COLUMN question_category TYPE VARCHAR(32)"))


def _m0011_interview_slot_reservations(engine: Engine) -> None:
    """Automated daily slots: cross-application slot reservations with a partial UNIQUE index (double-booking lock).

    Purely additive (one new table); no existing table, column or CHECK constraint is touched.
    """
    models.Base.metadata.create_all(engine, tables=[models.Base.metadata.tables["interview_slot_reservations"]])


def _m0013_email_threads(engine: Engine) -> None:
    """Email Thread Consolidation: email_threads table + candidate_id / email_thread_id on email_outbox."""
    models.Base.metadata.create_all(engine, tables=[models.Base.metadata.tables["email_threads"]])
    _add_col_if_missing(engine, "email_outbox", "candidate_id", "VARCHAR(64)")
    _add_col_if_missing(engine, "email_outbox", "email_thread_id", "VARCHAR(64)")


def _m0015_candidate_policy_agreements(engine: Engine) -> None:
    """Dynamic Candidate-Specific Policy Agreements: versioned candidate_policy_agreements table."""
    models.Base.metadata.create_all(engine, tables=[models.Base.metadata.tables["candidate_policy_agreements"]])


def _m0016_candidate_offer_letters(engine: Engine) -> None:
    """Automated Offer Letter Generation & Decision Tracking: candidate_offer_letters table."""
    models.Base.metadata.create_all(engine, tables=[models.Base.metadata.tables["candidate_offer_letters"]])


def _m0017_performance_indexes(engine: Engine) -> None:
    """Add composite indexes on hot outbox, application, and scheduling reminder queries."""
    stmts = (
        "CREATE INDEX IF NOT EXISTS idx_email_outbox_status_next_attempt ON email_outbox (status, next_attempt_at)",
        "CREATE INDEX IF NOT EXISTS idx_email_outbox_app_tpl ON email_outbox (application_id, template_key)",
        "CREATE INDEX IF NOT EXISTS idx_applications_created_at ON applications (created_at DESC)",
        "CREATE INDEX IF NOT EXISTS idx_sched_rem_status_due ON scheduling_reminders (status, due_at)",
    )
    with engine.begin() as conn:
        for stmt in stmts:
            conn.execute(text(stmt))


MIGRATIONS: list[tuple[str, str, Callable[[Engine], None]]] = [
    ("0001", "Phase 1 initial schema (16 tables + constraints)", _m0001_initial),
    ("0002", "Add body_html column to email_outbox", _m0002_outbox_html),
    ("0003", "Phase 2 scheduling tables + scheduling application states", _m0003_phase2_scheduling),
    ("0004", "Phase 3 AI interview, Jitsi, coding sandbox & report tables", _m0004_phase3_interview),
    ("0005", "Phase 3 role question banks, session sets, coding tasks & PDF reports", _m0005_role_banks_and_reports),
    ("0006", "Phase 3 Set A/B question banks & candidate set selections", _m0006_set_a_b_selections),
    ("0007", "Live Jitsi interview workflow, Common Question Bank answers & AI semantic scoring",
     _m0007_jitsi_live_interview_workflow),
    ("0008", "15s live question display timer & recruiter evaluation PDF email attachments",
     _m0008_live_timer_and_pdf_attachments),
    ("0009", "Role-based Verbal & Coding live interview integration", _m0009_verbal_and_coding_live),
    ("0010", "Phase 4 Evaluation, Follow-up (onboarding) and Recovery Agent tables", _m0010_phase4_agents),
    ("0011", "Automated daily interview slots + slot reservation lock", _m0011_interview_slot_reservations),
    ("0012", "Resume-based AI interview question sections", _m0012_question_category),
    ("0013", "Email thread consolidation (email_threads + outbox thread columns)", _m0013_email_threads),
    ("0014", "Five interview question sections (wider question_category)", _m0014_question_category_width),
    ("0015", "Dynamic candidate-specific policy agreements (versioned)", _m0015_candidate_policy_agreements),
    ("0016", "Automated offer letter generation and decision tracking", _m0016_candidate_offer_letters),
    ("0017", "Performance indexes on outbox, applications, and scheduling reminders", _m0017_performance_indexes),
]


def run_migrations(db: Database) -> list[str]:
    """Apply pending migrations. Never drops or rewrites existing data (safe under concurrent startups)."""
    from sqlalchemy.exc import IntegrityError

    models.SchemaMigration.__table__.create(db.engine, checkfirst=True)
    applied: list[str] = []
    is_pg = db.engine.dialect.name == "postgresql"
    lock_conn = db.engine.connect() if is_pg else None
    try:
        if lock_conn is not None:
            lock_conn.execute(text("SELECT pg_advisory_lock(88421013)"))
            lock_conn.commit()
        with db.session() as s:
            done = {m.version for m in s.query(models.SchemaMigration).all()}
        for version, desc, fn in MIGRATIONS:
            if version in done:
                continue
            with db.session() as s:
                if s.get(models.SchemaMigration, version) is not None:
                    done.add(version)
                    continue
            log.info("Applying migration %s: %s", version, desc)
            fn(db.engine)
            try:
                with db.session() as s:
                    if s.get(models.SchemaMigration, version) is None:
                        s.add(models.SchemaMigration(version=version, description=desc))
                        applied.append(version)
            except IntegrityError:
                log.info("Migration %s was concurrently recorded by another instance - continuing", version)
    finally:
        if lock_conn is not None:
            try:
                lock_conn.execute(text("SELECT pg_advisory_unlock(88421013)"))
                lock_conn.commit()
            except Exception:
                pass
            lock_conn.close()
    missing = set(models.Base.metadata.tables) - set(inspect(db.engine).get_table_names())
    if missing:
        raise RuntimeError(f"Schema incomplete after migrations, missing tables: {sorted(missing)}")
    return applied


def schema_sql(dialect_name: str = "postgresql") -> str:
    """Render the schema as SQL DDL (e.g. to paste into the Supabase SQL editor)."""
    from sqlalchemy.dialects import postgresql, sqlite
    dialect = postgresql.dialect() if dialect_name.startswith("postgres") else sqlite.dialect()
    parts = ["-- VTAB Square recruitment agent - Phase 1 + Phase 2 schema (generated)\n"]
    for table in models.Base.metadata.sorted_tables:
        parts.append(str(CreateTable(table).compile(dialect=dialect)).strip() + ";\n")
        for idx in table.indexes:
            parts.append(str(CreateIndex(idx).compile(dialect=dialect)).strip() + ";\n")
    return "\n".join(parts)
