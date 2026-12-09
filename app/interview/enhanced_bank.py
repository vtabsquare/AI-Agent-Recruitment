"""Enhanced Question Bank coverage across ALL job roles, ALL 7 categories, and ALL 3 difficulty levels.

Additive to ``app.interview.realistic_qa`` and ``app.interview.common_bank``:
* Guarantees every configured or custom role (Data Analyst, Data Scientist, Data Engineer, Power BI Developer,
  SQL Developer, Python/Java/Full Stack/Frontend/Backend/Software Engineer, QA Engineer, Business Analyst,
  Project Manager, DevOps Engineer, UI/UX Designer, HR Executive, or any newly created Admin KB role) has
  Basic, Intermediate, and Advanced questions across all 7 categories/scenarios.
* Every generated question carries: Expected Answer (``reference_answer``), ``detailed_explanation``,
  ``evaluation_criteria``, ``sample_answer``, ``expected_key_points``, and ``skills``.
"""
from __future__ import annotations

from dataclasses import dataclass

QUESTION_CATEGORIES: tuple[str, ...] = (
    "Verbal / Communication",
    "Technical",
    "Scenario-Based",
    "Coding / Practical",
    "Problem Solving",
    "Real-Time Industry Scenarios",
    "Role-Specific Knowledge",
)

DIFFICULTIES: tuple[str, ...] = ("BASIC", "INTERMEDIATE", "ADVANCED")


@dataclass(frozen=True)
class EnhancedQA:
    category: str
    difficulty: str
    competency: str
    question: str
    expected_answer: str
    detailed_explanation: str
    evaluation_criteria: str
    sample_answer: str
    skills: tuple[str, ...]
    key_points: tuple[str, ...]
    bank_type: str  # STANDARD | PRACTICAL
    question_mode: str = "VERBAL"  # VERBAL | CODING


# Role-specific domain profiles so every role gets tailored, realistic technical & scenario content.
_ROLE_PROFILES: list[tuple[tuple[str, ...], dict[str, str]]] = [
    (("data analyst", "analytics"), {
        "core_tools": "SQL, Python (pandas), Excel, Power BI / Tableau",
        "primary_artifact": "KPI dashboards, SQL analytical queries, and funnel/cohort reports",
        "opt_target": "slow SQL reporting queries and dashboard refresh latency",
        "opt_solution": "covering indexes, pre-aggregated summary tables, query plan analysis, and incremental refresh",
        "arch_topic": "a self-serve analytics layer with governed semantic metrics and row-level security",
        "incident": "a sudden 35% drop in daily revenue metrics on the executive dashboard",
        "code_prompt": "Write a SQL query using window functions (LAG and SUM OVER) to calculate day-over-day revenue change and 7-day rolling revenue.",
        "code_answer": "SELECT dt, rev, rev - LAG(rev) OVER (ORDER BY dt) AS dod_change, SUM(rev) OVER (ORDER BY dt ROWS BETWEEN 6 PRECEDING AND CURRENT ROW) AS rolling_7d FROM daily_rev ORDER BY dt;",
    }),
    (("data scientist", "machine learning", "ml "), {
        "core_tools": "Python, scikit-learn, PyTorch/XGBoost, SQL, MLflow",
        "primary_artifact": "predictive models, feature pipelines, and A/B experiment evaluations",
        "opt_target": "model inference tail latency and training-serving feature skew",
        "opt_solution": "feature store alignment, model quantization/ONNX export, batching, and drift monitoring",
        "arch_topic": "an end-to-end ML training, validation, shadow deployment, and drift rollback architecture",
        "incident": "a production churn model whose precision dropped by 18% after a holiday campaign",
        "code_prompt": "Write a Python function to compute precision, recall, and F1 score from y_true and y_pred without external libraries, handling zero division safely.",
        "code_answer": "def prf1(y_true, y_pred):\n    tp = sum(t == p == 1 for t, p in zip(y_true, y_pred))\n    fp = sum(t == 0 and p == 1 for t, p in zip(y_true, y_pred))\n    fn = sum(t == 1 and p == 0 for t, p in zip(y_true, y_pred))\n    prec = tp / (tp + fp) if (tp + fp) else 0.0\n    rec = tp / (tp + fn) if (tp + fn) else 0.0\n    f1 = 2 * prec * rec / (prec + rec) if (prec + rec) else 0.0\n    return round(prec, 4), round(rec, 4), round(f1, 4)",
    }),
    (("data engineer", "etl"), {
        "core_tools": "Python, Apache Spark, SQL, Airflow, Kafka, cloud data warehouses",
        "primary_artifact": "idempotent ETL/ELT pipelines, partitioned lakehouse tables, and streaming jobs",
        "opt_target": "Spark job skew and OOM failures on 500M-row daily joins",
        "opt_solution": "salted join keys, broadcast joins for small dimensions, partition pruning, and Parquet compaction",
        "arch_topic": "a multi-hop Bronze/Silver/Gold lakehouse supporting both CDC streaming and backfill reprocessing",
        "incident": "duplicate records appearing in downstream billing tables after an Airflow task retry",
        "code_prompt": "Write a SQL MERGE / upsert pattern (or CTE deduplication) that keeps only the latest record per user_id ordered by updated_at.",
        "code_answer": "WITH ranked AS (SELECT *, ROW_NUMBER() OVER (PARTITION BY user_id ORDER BY updated_at DESC) AS rn FROM staging_users) SELECT * FROM ranked WHERE rn = 1;",
    }),
    (("power bi", "bi developer"), {
        "core_tools": "Power BI Desktop, DAX, Power Query (M), Star Schema modeling, SQL",
        "primary_artifact": "semantic models, DAX measures, and row-level security (RLS) reports",
        "opt_target": "slow DirectQuery visuals and high memory consumption in a 4GB semantic model",
        "opt_solution": "star schema normalization, removing high-cardinality columns, DAX variables, and incremental refresh",
        "arch_topic": "an enterprise Power BI semantic model shared across Finance and Operations with dynamic RLS",
        "incident": "incorrect YoY DAX totals appearing when multiple slicers are filtered simultaneously",
        "code_prompt": "Write a DAX measure for Year-to-Date Sales and Prior Year Sales using CALCULATE and SAMEPERIODLASTYEAR.",
        "code_answer": "Sales YTD = TOTALYTD([Total Sales], 'Date'[Date])\nSales PY = CALCULATE([Total Sales], SAMEPERIODLASTYEAR('Date'[Date]))",
    }),
    (("sql developer", "database"), {
        "core_tools": "PostgreSQL / SQL Server, T-SQL / PL/pgSQL, query plans, indexing, transactions",
        "primary_artifact": "normalized schemas, stored procedures, and high-throughput transactional queries",
        "opt_target": "deadlocks and sequential scans on a 200M-row order_events table",
        "opt_solution": "composite covering indexes, lock-order consistency, keyset pagination, and table partitioning",
        "arch_topic": "a zero-downtime schema migration and read-replica routing strategy for a high-write OLTP database",
        "incident": "sudden connection pool exhaustion caused by long-running uncommitted transactions",
        "code_prompt": "Write a SQL query to find the top 3 highest-paid employees per department using DENSE_RANK().",
        "code_answer": "SELECT dept_id, emp_name, salary FROM (SELECT *, DENSE_RANK() OVER (PARTITION BY dept_id ORDER BY salary DESC) AS rnk FROM employees) t WHERE rnk <= 3;",
    }),
    (("python",), {
        "core_tools": "Python 3, FastAPI / Django, SQLAlchemy, pytest, asyncio, Docker",
        "primary_artifact": "REST APIs, background workers, data services, and automated test suites",
        "opt_target": "high p99 API latency and GIL/CPU bottlenecks in an async FastAPI service",
        "opt_solution": "eliminating N+1 queries with joinedload, connection pooling, async I/O, and worker multiprocessing",
        "arch_topic": "an idempotent transactional outbox and background task architecture for Python microservices",
        "incident": "a memory leak in a long-running Python worker process after deploying a PDF/AI integration",
        "code_prompt": "Write a Python decorator `retry(max_attempts=3)` that retries a function on Exception and re-raises after exhausting attempts.",
        "code_answer": "import functools\ndef retry(max_attempts=3):\n    def deco(fn):\n        @functools.wraps(fn)\n        def wrap(*a, **kw):\n            for i in range(max_attempts):\n                try: return fn(*a, **kw)\n                except Exception:\n                    if i == max_attempts - 1: raise\n        return wrap\n    return deco",
    }),
    (("java",), {
        "core_tools": "Java 17+, Spring Boot, JPA/Hibernate, JUnit 5, Maven/Gradle, Kafka",
        "primary_artifact": "Spring Boot microservices, domain entities, and concurrent batch processors",
        "opt_target": "JVM GC pauses and Hibernate N+1 queries under peak traffic",
        "opt_solution": "G1GC/ZGC tuning, EntityGraph/fetch joins, HikariCP sizing, and Caffeine/Redis caching",
        "arch_topic": "an event-driven Spring Boot architecture with Saga/outbox consistency and circuit breakers",
        "incident": "thread-pool starvation when a downstream payment service latency spikes to 10 seconds",
        "code_prompt": "Write a thread-safe Java method using ConcurrentHashMap.computeIfAbsent or ReentrantLock to count events per key.",
        "code_answer": "ConcurrentHashMap<String, LongAdder> counts = new ConcurrentHashMap<>();\nvoid record(String k) { counts.computeIfAbsent(k, _x -> new LongAdder()).increment(); }",
    }),
    (("full stack", "fullstack", "frontend", "backend", "react", "node", "software engineer"), {
        "core_tools": "TypeScript/JavaScript, React, Node.js/Python, REST/GraphQL, PostgreSQL, CI/CD",
        "primary_artifact": "full-stack web features, state management, API contracts, and responsive UIs",
        "opt_target": "large JS bundle size, unnecessary React re-renders, and slow API waterfalls",
        "opt_solution": "route-level code splitting, memoization, batched API endpoints, HTTP caching, and DB indexing",
        "arch_topic": "a multi-tenant web architecture with JWT/session security, RBAC, and real-time SSE/WebSockets",
        "incident": "users seeing stale cached permissions after an admin updates their role",
        "code_prompt": "Write a JavaScript/TypeScript `debounce(fn, waitMs)` function that delays invocation until `waitMs` after the last call.",
        "code_answer": "function debounce(fn, waitMs) {\n  let t = null;\n  return (...args) => { clearTimeout(t); t = setTimeout(() => fn(...args), waitMs); };\n}",
    }),
    (("qa", "test", "quality"), {
        "core_tools": "Playwright / Selenium, Pytest / JUnit, Postman / REST Assured, CI pipelines",
        "primary_artifact": "test plans, automated E2E/API regression suites, and defect triage reports",
        "opt_target": "flaky UI tests and a 45-minute CI regression pipeline",
        "opt_solution": "deterministic test data seeding, API-level setup, parallel sharding, and explicit state assertions",
        "arch_topic": "a shift-left test pyramid integrating contract tests, API suites, and targeted E2E smoke checks",
        "incident": "a critical checkout regression escaping into production despite 90% unit test coverage",
        "code_prompt": "Write a pytest parametrized test verifying boundary values (0, -1, 100, 101) for a score validator `is_valid_score(n)`.",
        "code_answer": "@pytest.mark.parametrize('val,exp', [(0, True), (100, True), (-1, False), (101, False)])\ndef test_score(val, exp):\n    assert is_valid_score(val) is exp",
    }),
    (("devops", "sre", "cloud"), {
        "core_tools": "Docker, Kubernetes, Terraform, GitHub Actions, AWS/GCP, Prometheus & Grafana",
        "primary_artifact": "IaC modules, zero-downtime CI/CD pipelines, and observability/alerting stacks",
        "opt_target": "slow Docker builds, CrashLoopBackOff pods, and high cloud egress/compute cost",
        "opt_solution": "multi-stage builds, resource requests/limits with HPA, spot/reserved instances, and pod disruption budgets",
        "arch_topic": "a multi-AZ Kubernetes deployment with blue/green rollouts, secret rotation, and SLO burn-rate alerts",
        "incident": "a misconfigured Terraform change threatening to recreate a stateful production database",
        "code_prompt": "Write a minimal multi-stage Dockerfile for a Python FastAPI service running as a non-root user.",
        "code_answer": "FROM python:3.12-slim AS base\nWORKDIR /app\nCOPY requirements.txt .\nRUN pip install --no-cache-dir -r requirements.txt\nCOPY . .\nRUN useradd -m appuser && USER appuser\nCMD [\"uvicorn\", \"app.main:app\", \"--host\", \"0.0.0.0\", \"--port\", \"8000\"]",
    }),
    (("business analyst", "project manager", "product"), {
        "core_tools": "BRD/PRD documentation, Jira, SQL/Excel, BPMN process flows, stakeholder workshops",
        "primary_artifact": "acceptance criteria, risk registers, sprint roadmaps, and KPI impact analyses",
        "opt_target": "scope creep and misaligned expectations across engineering and business stakeholders",
        "opt_solution": "RACI matrices, change-control gates, MoSCoW prioritization, and measurable acceptance criteria",
        "arch_topic": "an enterprise discovery-to-delivery governance model with dependency mapping and release readiness gates",
        "incident": "a key regulatory compliance requirement discovered two weeks before a fixed launch deadline",
        "code_prompt": "Given a backlog of 5 features with (value, effort_days) pairs, outline/write logic to rank them by value-per-day (WSJF/ROI).",
        "code_answer": "def rank_backlog(items):\n    return sorted(items, key=lambda x: x['value'] / max(x['effort_days'], 0.5), reverse=True)",
    }),
    (("ui/ux", "designer", "ux"), {
        "core_tools": "Figma, Design Systems, WCAG accessibility, User Research, Prototyping",
        "primary_artifact": "wireframes, interactive prototypes, component tokens, and usability test reports",
        "opt_target": "high form drop-off rates and inconsistent component styling across product teams",
        "opt_solution": "tokenized design systems, progressive disclosure, inline validation, and WCAG AA contrast audits",
        "arch_topic": "a multi-platform design token pipeline syncing Figma variables directly to frontend CSS/React components",
        "incident": "usability testing showing 60% of first-time users failing to complete a critical onboarding flow",
        "code_prompt": "Describe how you structure semantic design tokens (color, spacing, typography) for light/dark themes and accessible contrast.",
        "code_answer": "Separate primitive tokens (--blue-600) from semantic tokens (--bg-primary, --text-on-accent) and verify >= 4.5:1 contrast ratio per WCAG 2.1 AA.",
    }),
    (("hr", "recruit", "talent"), {
        "core_tools": "ATS workflows, structured interviewing, labor compliance, onboarding, HRIS analytics",
        "primary_artifact": "role scorecards, candidate pipelines, offer/onboarding checklists, and retention metrics",
        "opt_target": "high time-to-hire and candidate drop-off between offer acceptance and Day 1 joining",
        "opt_solution": "structured SLA gates, automated document verification, pre-boarding touchpoints, and funnel conversion tracking",
        "arch_topic": "a compliant, bias-mitigated structured hiring and automated onboarding framework across multiple departments",
        "incident": "a critical hire declining an accepted offer three days before their scheduled joining date",
        "code_prompt": "Explain how to calculate Offer Acceptance Rate and Time-to-Fill and use them to diagnose pipeline bottlenecks.",
        "code_answer": "Offer Acceptance Rate = (Accepted Offers / Total Offers Extended) * 100; Time-to-Fill = Avg days from requisition approval to offer acceptance.",
    }),
]


def _profile_for(role_title: str, skills: list[str] | None = None) -> dict[str, str]:
    tl = (role_title or "").lower()
    for keys, prof in _ROLE_PROFILES:
        if any(k in tl for k in keys):
            return prof
    sk = ", ".join(str(s) for s in (skills or [])[:5]) or "domain tools, structured workflows, and debugging"
    return {
        "core_tools": sk,
        "primary_artifact": f"deliverables, documentation, and production implementations for {role_title}",
        "opt_target": f"bottlenecks, quality defects, and operational overhead in {role_title} workflows",
        "opt_solution": "root-cause measurement, modular design, automation, and continuous verification",
        "arch_topic": f"a scalable, maintainable {role_title} delivery architecture with clear SLAs and observability",
        "incident": f"an unexpected production failure impacting key {role_title} deliverables right before a release",
        "code_prompt": f"Write or outline a practical function/procedure solving a core {role_title} validation or data-transformation task with edge-case handling.",
        "code_answer": "def validate_records(items):\n    return [x for x in (items or []) if x and x.get('id') and x.get('status') != 'INVALID']",
    }


def generate_role_matrix_questions(
    role_title: str,
    *,
    skills: list[str] | None = None,
) -> list[EnhancedQA]:
    """Return 21 structured questions (7 categories x 3 difficulty levels) tailored to ``role_title``."""
    role = (role_title or "Specialist").strip()
    p = _profile_for(role, skills)
    skill_list = tuple(dict.fromkeys([*(str(s).strip() for s in (skills or []) if str(s).strip()), p["core_tools"].split(",")[0].strip()]))[:5]
    if not skill_list:
        skill_list = (role,)
    tools = p["core_tools"]
    artifacts = p["primary_artifact"]

    templates: list[tuple[str, str, str, str, str, str, str, str, str]] = [
        # --- 1. Verbal / Communication ---
        ("Verbal / Communication", "BASIC", "communication", "STANDARD",
         f"How would you explain the main responsibilities of a {role} and the role of {tools} to a non-technical stakeholder?",
         f"Explain clearly that a {role} turns business goals into reliable {artifacts} using {tools}, focusing on measurable outcomes rather than jargon.",
         "Assesses clarity of communication, stakeholder empathy, and fundamental understanding of the role's purpose.",
         "Strong candidates connect tools to business value: 'My job is to ensure our team delivers accurate, timely outcomes using simple workflows stakeholders can trust.'",
         f"In simple terms, as a {role}, I use {tools} to build and maintain {artifacts} so teams can make faster, more reliable decisions without manual errors."),
        ("Verbal / Communication", "INTERMEDIATE", "stakeholder_alignment", "STANDARD",
         f"Describe a time you had to push back on an unrealistic timeline or unclear requirement in a {role} project. How did you align stakeholders?",
         "Clarify the impact, present concrete scope vs. timeline options backed by data, propose a phased delivery plan, and document the agreed decision.",
         "Evaluates structured negotiation, expectation management, and professional communication under pressure.",
         "Look for concrete trade-off framing (MVP now vs. full scope later) rather than passive agreement or confrontation.",
         "I broke the request into must-have and phase-2 deliverables, showed the risk of skipping validation, and aligned leadership on a 2-week phased release."),
        ("Verbal / Communication", "ADVANCED", "executive_communication", "STANDARD",
         f"How do you communicate a high-severity {role} failure ({p['incident']}) to executive leadership while simultaneously leading technical remediation?",
         "Provide concise, blameless status updates with blast radius, customer impact, containment ETA, and post-incident prevention steps without stalling the engineering response.",
         "Tests executive presence, incident communication discipline, separation of containment vs. root-cause analysis, and accountability.",
         "Candidate should cover cadence, impact-first framing, designating a comms lead vs. tech lead, and blameless postmortem.",
         "I separate incident command from stakeholder comms: share impact and mitigation ETA every 30 minutes with leadership, stabilize first, and follow up with a blameless RCA."),

        # --- 2. Technical ---
        ("Technical", "BASIC", "fundamentals", "STANDARD",
         f"What are the foundational concepts and core tools ({tools}) every {role} must master to build reliable {artifacts}?",
         f"Explain the core building blocks of {tools}, input validation, version control, and why structured standards prevent defects in {artifacts}.",
         "Verifies genuine foundational knowledge of the role's primary stack and best practices.",
         "Candidate names specific tools/concepts accurately and explains why each matters in daily work.",
         f"A {role} relies on {tools} to keep {artifacts} reproducible, validated, and easy to review across environments."),
        ("Technical", "INTERMEDIATE", "implementation", "STANDARD",
         f"How do you handle error handling, logging, and automated testing when building {artifacts} with {tools}?",
         "Use structured error handling (never silent swallows), correlation-ID logging, boundary/edge-case tests, and automated CI checks before deployment.",
         "Checks practical engineering rigor, observability habits, and test coverage.",
         "Look for specific test types (unit + integration) and actionable error context.",
         "I validate inputs at boundaries, emit structured logs with request IDs, and run automated unit and regression tests in CI on every change."),
        ("Technical", "ADVANCED", "optimization_architecture", "STANDARD",
         f"How would you diagnose and optimize {p['opt_target']} in a production {role} system?",
         f"Measure and profile bottlenecks first, then apply {p['opt_solution']}, and verify improvements with load/regression benchmarks.",
         "Tests deep technical mastery: measure-before-optimizing, trade-off analysis, and production-safe rollout.",
         "Candidate avoids guessing; specifies profiling metrics, concrete optimizations, and post-change verification.",
         f"First I profile latency and resource bottlenecks; then I apply {p['opt_solution']} and validate p95/p99 gains under realistic load."),

        # --- 3. Scenario-Based ---
        ("Scenario-Based", "BASIC", "triage", "PRACTICAL",
         f"A teammate hands you an undocumented {role} task where outputs do not match expectations. What are your first three steps?",
         "1) Reproduce the mismatch on a small sample; 2) Inspect recent changes, configs, and logs; 3) Verify inputs against expected schema/requirements before changing logic.",
         "Assesses methodical debugging habits vs. trial-and-error editing.",
         "Strong answers emphasize reproducing first and checking inputs/logs before touching code.",
         "I reproduce the issue locally, compare actual vs. expected inputs and logs, and isolate the exact step where the output diverges."),
        ("Scenario-Based", "INTERMEDIATE", "quality_reliability", "PRACTICAL",
         f"You discover malformed or partial upstream data entering your {role} workflow intermittently. How do you protect downstream {artifacts}?",
         "Add strict schema validation, quarantine/dead-letter invalid records with clear alerts, make retries idempotent, and avoid failing healthy records.",
         "Tests defensive design, idempotency, and graceful degradation.",
         "Look for quarantine/DLQ patterns and idempotency rather than ignoring errors.",
         "I enforce schema validation at ingestion, route bad records to a quarantine log with alerts, and keep processing idempotent for valid items."),
        ("Scenario-Based", "ADVANCED", "incident_response", "PRACTICAL",
         f"Scenario: Production experiences {p['incident']}. Walk through your end-to-end containment, root-cause isolation, and long-term prevention plan.",
         "Contain user/business impact (rollback or feature flag), isolate root cause via telemetry/diffs, verify data/state integrity, and add automated regression guards.",
         "Evaluates senior judgment under ambiguity, blast-radius reduction, and systemic prevention.",
         "Must prioritize containment/rollback before deep debugging and include concrete preventive controls.",
         "First contain impact via rollback/circuit-breaker, audit affected records, fix the verified root cause, and add automated pre-deploy checks."),

        # --- 4. Coding / Practical ---
        ("Coding / Practical", "BASIC", "practical_basics", "PRACTICAL",
         f"In {tools}, how do you structure small, readable, reusable modules/queries for {artifacts} and avoid duplicated logic?",
         "Keep functions/queries single-purpose, parameterize shared helpers, use clear naming, and separate configuration from logic.",
         "Checks clean-code habits and maintainability awareness.",
         "Candidate explains modularity, parameterization, and avoiding copy-paste logic.",
         "I extract repeated logic into parameterized helpers, keep functions focused on one responsibility, and validate inputs early."),
        ("Coding / Practical", "INTERMEDIATE", "practical_implementation", "CODING",
         f"[Intermediate Practical] {p['code_prompt']}",
         p["code_answer"],
         "Evaluates correct syntax, edge-case handling (nulls, zeros, ties), and clean structure.",
         "Working solution handling empty/edge inputs cleanly.",
         p["code_answer"]),
        ("Coding / Practical", "ADVANCED", "practical_scale", "PRACTICAL",
         f"How do you design a high-volume {role} implementation ({p['code_prompt'][:90]}...) so it scales safely under concurrency, memory limits, and partial failures?",
         f"Use streaming/chunking or set-based operations, idempotent keys, bounded retries with backoff, and {p['opt_solution']}.",
         "Tests ability to move beyond toy code to production-grade scale, concurrency, and failure safety.",
         "Look for complexity awareness, batching/streaming, idempotency, and resource bounds.",
         f"I avoid loading full datasets into memory, rely on idempotent batching/transactions, and apply {p['opt_solution']} to keep throughput predictable."),

        # --- 5. Problem Solving ---
        ("Problem Solving", "BASIC", "analytical_thinking", "PRACTICAL",
         f"When facing two possible ways to solve a {role} requirement, what criteria do you use to pick the right approach?",
         "Compare correctness, simplicity, maintainability, performance needs, and delivery timeline against actual project constraints.",
         "Checks structured decision-making rather than over-engineering.",
         "Balanced comparison of simplicity vs. scalability.",
         "I pick the simplest approach that meets correctness and SLA requirements without introducing unnecessary operational complexity."),
        ("Problem Solving", "INTERMEDIATE", "debugging_strategy", "PRACTICAL",
         f"An issue only reproduces intermittently in production and never locally for a {role} workflow. How do you narrow down the root cause?",
         "Compare environment parity (versions, configs, data volume, concurrency), add structured trace/correlation logs, and reproduce with production-like load/data.",
         "Evaluates systematic hypothesis testing for non-deterministic bugs.",
         "Candidate checks concurrency, data skew, timeouts, and environment drift.",
         "I compare configs and data distributions, inspect correlated logs across retries/concurrency, and build a minimal stress test to reproduce it."),
        ("Problem Solving", "ADVANCED", "complex_tradeoffs", "PRACTICAL",
         f"A critical {role} workflow must improve reliability and speed by 5x within fixed budget and zero downtime. How do you design the trade-offs?",
         f"Identify the 80/20 bottleneck via telemetry, apply {p['opt_solution']}, phase changes behind backward-compatible toggles, and verify with canary metrics.",
         "Tests strategic problem-solving under real business constraints (cost, uptime, speed).",
         "Look for phased rollout, measurable targets, and explicit cost/complexity trade-offs.",
         f"I focus on the highest-leverage bottleneck first using {p['opt_solution']}, roll out behind feature flags, and monitor error budgets continuously."),

        # --- 6. Real-Time Industry Scenarios ---
        ("Real-Time Industry Scenarios", "BASIC", "industry_workflow", "PRACTICAL",
         f"How do version control, peer review, and environment separation (dev/staging/prod) protect a {role} team in real projects?",
         "Git branches and peer reviews catch bugs early, while isolated dev/staging environments with separate secrets prevent accidental production impact.",
         "Verifies professional SDLC / team collaboration practices.",
         "Covers code/config review, secret isolation, and staging verification.",
         "Every change goes through PR review and staging validation with isolated configs before touching production."),
        ("Real-Time Industry Scenarios", "INTERMEDIATE", "compliance_security", "PRACTICAL",
         f"How do you handle sensitive PII, access control, and auditability in {artifacts} for an enterprise {role} team?",
         "Apply least-privilege RBAC, encrypt data in transit/at rest, mask PII in logs/non-prod, and maintain immutable audit trails.",
         "Tests security & compliance awareness required in real enterprise environments.",
         "Mentions least privilege, secret management, PII masking, and audit logs.",
         "I enforce least-privilege access, never log raw PII or secrets, and keep auditable records of every state or data change."),
        ("Real-Time Industry Scenarios", "ADVANCED", "architecture_scale", "PRACTICAL",
         f"Design {p['arch_topic']} for a fast-growing company. What failure modes, SLAs, and monitoring would you build in from day one?",
         f"Define clear component boundaries, SLAs/SLOs, automated failover/backpressure, {p['opt_solution']}, and end-to-end observability dashboards.",
         "Evaluates real-world enterprise architecture thinking, failure-mode analysis, and operational maturity.",
         "Candidate addresses data/service boundaries, failure recovery, observability, and cost/SLA balance.",
         f"I design {p['arch_topic']} with decoupled stages, explicit SLAs, automated health/drift alerts, and tested rollback paths."),

        # --- 7. Role-Specific Knowledge ---
        ("Role-Specific Knowledge", "BASIC", "domain_basics", "STANDARD",
         f"What makes {artifacts} genuinely useful and trustworthy for end users in a {role} position?",
         "Accuracy, clear definitions, consistent naming/formatting, timely updates, and verified edge-case handling.",
         "Tests domain awareness beyond just syntax/tools.",
         "Connects technical output to actual user/business trust.",
         f"Trustworthy {artifacts} combine validated inputs, transparent definitions, and consistent verification."),
        ("Role-Specific Knowledge", "INTERMEDIATE", "domain_practice", "STANDARD",
         f"What are the most common anti-patterns you see in {role} projects using {tools}, and how do you avoid them?",
         "Avoid undocumented manual steps, tight coupling, missing validation, and unindexed/unbounded operations; enforce automated checks and modular design.",
         "Tests real hands-on experience vs. purely theoretical knowledge.",
         "Names concrete domain mistakes and practical safeguards.",
         f"Common pitfalls in {role} work include skipping validation, manual hotfixes, and unmonitored edge cases; automated checks and modular design prevent them."),
        ("Role-Specific Knowledge", "ADVANCED", "domain_mastery", "STANDARD",
         f"As a senior/lead {role}, how do you establish technical standards, governance, and continuous improvement across a team working on {artifacts}?",
         "Define reusable templates/patterns, automated quality gates, peer-review checklists, clear ownership/runbooks, and blameless postmortems.",
         "Evaluates leadership, architectural governance, and ability to multiply team effectiveness.",
         "Balances high standards with developer velocity and practical mentorship.",
         "I establish shared templates, automated CI/quality gates, clear runbooks, and regular design reviews so quality scales with the team."),
    ]

    out: list[EnhancedQA] = []
    for cat, diff, comp, btype, q, ans, crit, expl, samp in templates:
        out.append(EnhancedQA(
            category=cat,
            difficulty=diff,
            competency=comp,
            question=q,
            expected_answer=ans,
            detailed_explanation=expl,
            evaluation_criteria=crit,
            sample_answer=samp,
            skills=skill_list,
            key_points=tuple(x.strip() for x in ans.replace(";", ".").split(".") if len(x.strip()) > 8)[:4] or (ans[:120],),
            bank_type=btype,
            question_mode="VERBAL",
        ))
    return out
