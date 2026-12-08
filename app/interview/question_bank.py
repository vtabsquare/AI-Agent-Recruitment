"""Role-Based Question Bank (Set A & Set B: 50 Standard + 50 Practical + Coding/SQL Bank each) & Candidate Selector.

Generates and persists Set A and Set B ONCE per job role in the database, reuses approved
questions across candidates, supports admin CRUD + versioning + explicit regeneration, and prepares
shuffled, balanced, duplicate-free candidate-specific interview sets persisted per session.
"""
from __future__ import annotations

import random
import uuid
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import (
    Application,
    CodingAssessment,
    InterviewQuestion,
    InterviewQuestionPlan,
    JobOpening,
    SessionCodingTask,
    SessionQuestionSet,
)
from app.services.role_kb import get_role_kb as get_role


def _build_bank_a_questions(job_title: str, skills: list[str], exp_level: str, *, question_set: str = "A") -> list[dict]:
    """Generate 50 role-specific standard technical questions (15 Basic, 20 Intermediate, 15 Advanced)."""
    skill_cycle = skills or [job_title, "Data Structures", "Databases", "APIs", "Testing"]
    if question_set == "A":
        templates = {
            "BASIC": [
                "[Set A] Explain the core purpose and key concepts of {skill} in a {role} workflow.",
                "[Set A] What are the most common data types or structures you work with in {skill}?",
                "[Set A] How do you validate inputs and handle common errors when using {skill}?",
                "[Set A] What is the difference between synchronous and asynchronous or batch vs streaming processing in {skill}?",
                "[Set A] Explain how version control and reproducibility apply when building {role} deliverables with {skill}.",
            ],
            "INTERMEDIATE": [
                "[Set A] How do you optimize performance and reduce bottlenecks when working with {skill} at scale?",
                "[Set A] Describe the trade-offs between different architectural or implementation patterns in {skill} for a {role}.",
                "[Set A] How do you write automated unit and integration tests for components built with {skill}?",
                "[Set A] Explain how indexing, caching, or partitioning improves efficiency in {skill}.",
                "[Set A] How do you manage configuration, secrets, and environment parity across dev, test, and production for {skill}?",
            ],
            "ADVANCED": [
                "[Set A] For a {exp} {role}, how would you design a fault-tolerant, observable system centered on {skill}?",
                "[Set A] Explain how concurrency, locking, or memory management behaves under heavy load in {skill}.",
                "[Set A] How do you diagnose and prevent subtle data consistency or race-condition bugs in {skill}?",
                "[Set A] What security vulnerabilities are most relevant to {skill}, and how do you mitigate them by design?",
                "[Set A] How would you benchmark and systematically refactor a legacy {skill} pipeline without downtime?",
            ],
        }
    else:
        templates = {
            "BASIC": [
                "[Set B] Which fundamental principles of {skill} should every {role} master first, and why?",
                "[Set B] Compare two common approaches or tools used with {skill} in a {role} project.",
                "[Set B] How do you structure maintainable, readable code or schemas when working with {skill}?",
                "[Set B] What logging and health-check signals should accompany a {skill} component?",
                "[Set B] Explain how dependency management and packaging work for {skill} in {role} environments.",
            ],
            "INTERMEDIATE": [
                "[Set B] How do you design idempotent, retry-safe operations in {skill} for a {role}?",
                "[Set B] Explain memory vs throughput trade-offs when processing large inputs in {skill}.",
                "[Set B] How do you mock external dependencies and verify edge cases when testing {skill}?",
                "[Set B] What monitoring metrics and alerts are essential for a production {skill} workload?",
                "[Set B] How do you handle schema or API backward compatibility in {skill}?",
            ],
            "ADVANCED": [
                "[Set B] As a {exp} {role}, how do you architect multi-region or high-availability failover for {skill}?",
                "[Set B] Deep-dive into profiling and eliminating tail-latency spikes in {skill}.",
                "[Set B] How do you enforce least-privilege access control and auditability in {skill}?",
                "[Set B] Describe how you would decompose a monolithic {skill} service into modular boundaries.",
                "[Set B] How do you design zero-downtime migrations and rollback strategies for {skill}?",
            ],
        }

    diffs = (["BASIC"] * 15) + (["INTERMEDIATE"] * 20) + (["ADVANCED"] * 15)
    out: list[dict] = []
    for idx, diff in enumerate(diffs):
        sk = skill_cycle[idx % len(skill_cycle)]
        tpl = templates[diff][(idx // len(skill_cycle)) % len(templates[diff])]
        text = tpl.format(skill=sk, role=job_title, exp=exp_level)
        if idx >= len(skill_cycle) * len(templates[diff]):
            text = f"{text} (Topic #{idx + 1})"
        out.append({
            "question_text": text,
            "bank_type": "STANDARD",
            "difficulty": diff,
            "competency": sk.lower().replace(" ", "_"),
            "skills": [sk],
            "clarification_notes": f"Focus on concrete {sk} concepts relevant to {job_title}.",
        })
    return out


def _build_bank_b_questions(job_title: str, skills: list[str], responsibilities: list[str], *, question_set: str = "A") -> list[dict]:
    """Generate 50 role-specific practical scenario-based questions (15 Basic, 20 Intermediate, 15 Advanced)."""
    skill_cycle = skills or [job_title, "SQL", "Python", "System Design", "Debugging"]
    resp_cycle = responsibilities or ["delivering reliable production solutions"]
    if question_set == "A":
        templates = {
            "BASIC": [
                "[Set A] Scenario: A stakeholder reports unexpected results in a {skill} output. Walk through your first three diagnostic checks.",
                "[Set A] Scenario: You inherit an undocumented {skill} module for {resp}. How do you safely understand and verify it?",
                "[Set A] Scenario: A dataset or payload arrives with missing or malformed fields in {skill}. How do you handle it cleanly?",
            ],
            "INTERMEDIATE": [
                "[Set A] Scenario: A {skill} job that previously ran in 2 minutes now takes 40 minutes after data grew 5x. How do you investigate and fix it?",
                "[Set A] Scenario: During {resp}, an upstream dependency intermittently times out. How do you design retries and idempotency using {skill}?",
                "[Set A] Scenario: Two team members disagree on how to structure a {skill} component for maintainability. How do you evaluate and resolve it?",
            ],
            "ADVANCED": [
                "[Set A] Scenario: Production alerts show silent data drift or partial failures in a critical {skill} workflow during {resp}. What is your end-to-end recovery plan?",
                "[Set A] Scenario: You must migrate a high-traffic {skill} workload with zero data loss and strict rollback capability. Walk through your rollout plan.",
                "[Set A] Scenario: A security audit flags potential injection or privilege-escalation risk in a {skill} integration. How do you remediate and verify?",
            ],
        }
    else:
        templates = {
            "BASIC": [
                "[Set B] Scenario: A new teammate's {skill} change passes locally but fails in CI during {resp}. How do you triage it?",
                "[Set B] Scenario: You need to add validation and clear error reporting to an existing {skill} workflow. What steps do you take?",
                "[Set B] Scenario: A dashboard or report powered by {skill} shows stale numbers after a schedule change. How do you trace the root cause?",
            ],
            "INTERMEDIATE": [
                "[Set B] Scenario: Memory usage spikes steadily during a long-running {skill} batch for {resp}. How do you isolate and fix the leak or skew?",
                "[Set B] Scenario: Product asks for a new feature in {skill} under a tight deadline without breaking existing consumers. How do you scope and deliver it?",
                "[Set B] Scenario: Duplicate records appear downstream after a network blip in {skill}. How do you deduplicate and prevent recurrence?",
            ],
            "ADVANCED": [
                "[Set B] Scenario: A peak-traffic event causes cascading timeouts across {skill} and downstream services during {resp}. How do you stabilize and redesign it?",
                "[Set B] Scenario: Compliance requires strict audit trails and PII redaction across your {skill} pipeline. How do you implement and verify this?",
                "[Set B] Scenario: You are asked to cut cloud/compute cost by 40% for a {skill} platform without degrading SLA. What is your engineering plan?",
            ],
        }

    diffs = (["BASIC"] * 15) + (["INTERMEDIATE"] * 20) + (["ADVANCED"] * 15)
    out: list[dict] = []
    for idx, diff in enumerate(diffs):
        sk = skill_cycle[idx % len(skill_cycle)]
        resp = resp_cycle[idx % len(resp_cycle)]
        tpl = templates[diff][(idx // len(skill_cycle)) % len(templates[diff])]
        text = tpl.format(skill=sk, resp=resp)
        if idx >= len(skill_cycle) * len(templates[diff]):
            text = f"{text} (Case #{idx + 1})"
        out.append({
            "question_text": text,
            "bank_type": "PRACTICAL",
            "difficulty": diff,
            "competency": f"practical_{sk.lower().replace(' ', '_')}",
            "skills": [sk],
            "clarification_notes": "Explain your step-by-step reasoning, trade-offs, and verification steps.",
        })
    return out


def _default_coding_bank(
    job_id: str, job_title: str, skills: list[str], langs: list[str], dialects: list[str], *, question_set: str = "A"
) -> list[dict]:
    """Reusable role-specific coding + SQL questions (distinct sets for Set A and Set B)."""
    sql_langs = [f"sql_{d}" for d in (dialects or ["postgresql", "mysql", "sqlserver"])]
    code_langs = list(dict.fromkeys([l for l in (langs or ["python", "javascript", "java"]) if l] + ["python", "javascript"]))
    low_skills = " ".join(s.lower() for s in skills) + " " + job_title.lower()
    include_sql = ("sql" in low_skills or "data" in low_skills or "analyst" in low_skills or "engineer" in low_skills or bool(dialects))

    if question_set == "A":
        coding_items = [
            {
                "key": "two_sum",
                "title": f"{job_title} [Set A]: Two Sum Indices",
                "difficulty": "BASIC",
                "question_type": "CODING",
                "entrypoint": "solve",
                "supported_languages": code_langs,
                "problem_statement": "Write `solve(nums, target)` returning 0-based indices `[i, j]` (`i < j`) where `nums[i] + nums[j] == target`.",
                "constraints": "2 <= len(nums) <= 10^4; O(n) time preferred.",
                "starter_code": {
                    "python": "def solve(nums, target):\n    seen = {}\n    for i, x in enumerate(nums):\n        if target - x in seen:\n            return [seen[target - x], i]\n        seen[x] = i\n    return []\n",
                    "javascript": "function solve(nums, target) {\n  const seen = new Map();\n  for (let i = 0; i < nums.length; i++) {\n    const need = target - nums[i];\n    if (seen.has(need)) return [seen.get(need), i];\n    seen.set(nums[i], i);\n  }\n  return [];\n}\n",
                },
                "sample_tests": [
                    {"name": "Sample 1", "args": [[2, 7, 11, 15], 9], "expected": [0, 1]},
                    {"name": "Sample 2", "args": [[3, 2, 4], 6], "expected": [1, 2]},
                ],
                "hidden_tests": [
                    {"name": "Hidden 1", "args": [[3, 3], 6], "expected": [0, 1]},
                    {"name": "Hidden 2", "args": [[-5, 1, 8, 12], 7], "expected": [0, 3]},
                ],
            },
            {
                "key": "freq_top",
                "title": f"{job_title} [Set A]: Top Frequent Element",
                "difficulty": "BASIC",
                "question_type": "CODING",
                "entrypoint": "solve",
                "supported_languages": code_langs,
                "problem_statement": "Write `solve(items)` that returns the most frequent integer in `items` (tie-break by smallest integer).",
                "constraints": "1 <= len(items) <= 10^4.",
                "starter_code": {
                    "python": "def solve(items):\n    counts = {}\n    for x in items:\n        counts[x] = counts.get(x, 0) + 1\n    return min(counts, key=lambda k: (-counts[k], k))\n",
                    "javascript": "function solve(items) {\n  const c = new Map();\n  for (const x of items) c.set(x, (c.get(x) || 0) + 1);\n  let best = items[0], bestC = -1;\n  for (const [k, v] of c.entries()) {\n    if (v > bestC || (v === bestC && k < best)) { best = k; bestC = v; }\n  }\n  return best;\n}\n",
                },
                "sample_tests": [{"name": "Sample 1", "args": [[1, 2, 2, 3]], "expected": 2}],
                "hidden_tests": [{"name": "Hidden 1", "args": [[4, 4, 2, 2]], "expected": 2}],
            },
            {
                "key": "dedup_preserve",
                "title": f"{job_title} [Set A]: Deduplicate Preserving Order",
                "difficulty": "INTERMEDIATE",
                "question_type": "CODING",
                "entrypoint": "solve",
                "supported_languages": code_langs,
                "problem_statement": "Write `solve(records)` returning a new list with duplicate values removed while preserving first-seen order.",
                "constraints": "0 <= len(records) <= 10^4.",
                "starter_code": {
                    "python": "def solve(records):\n    seen = set()\n    out = []\n    for r in records:\n        if r not in seen:\n            seen.add(r)\n            out.append(r)\n    return out\n",
                    "javascript": "function solve(records) {\n  const seen = new Set(), out = [];\n  for (const r of records) { if (!seen.has(r)) { seen.add(r); out.push(r); } }\n  return out;\n}\n",
                },
                "sample_tests": [{"name": "Sample 1", "args": [["a", "b", "a", "c"]], "expected": ["a", "b", "c"]}],
                "hidden_tests": [{"name": "Hidden 1", "args": [[1, 1, 2, 1, 3]], "expected": [1, 2, 3]}],
            },
            {
                "key": "merge_intervals",
                "title": f"{job_title} [Set A]: Merge Overlapping Windows",
                "difficulty": "ADVANCED",
                "question_type": "CODING",
                "entrypoint": "solve",
                "supported_languages": code_langs,
                "problem_statement": "Write `solve(intervals)` that merges all overlapping `[start, end]` intervals and returns them sorted.",
                "constraints": "0 <= len(intervals) <= 10^4.",
                "starter_code": {
                    "python": "def solve(intervals):\n    if not intervals:\n        return []\n    intervals = sorted(intervals)\n    merged = [list(intervals[0])]\n    for s, e in intervals[1:]:\n        if s <= merged[-1][1]:\n            merged[-1][1] = max(merged[-1][1], e)\n        else:\n            merged.append([s, e])\n    return merged\n",
                    "javascript": "function solve(intervals) {\n  if (!intervals.length) return [];\n  const arr = [...intervals].sort((a, b) => a[0] - b[0] || a[1] - b[1]);\n  const m = [[...arr[0]]];\n  for (let i = 1; i < arr.length; i++) {\n    if (arr[i][0] <= m[m.length - 1][1]) m[m.length - 1][1] = Math.max(m[m.length - 1][1], arr[i][1]);\n    else m.push([...arr[i]]);\n  }\n  return m;\n}\n",
                },
                "sample_tests": [{"name": "Sample 1", "args": [[[1, 3], [2, 6], [8, 10]]], "expected": [[1, 6], [8, 10]]}],
                "hidden_tests": [{"name": "Hidden 1", "args": [[[1, 4], [4, 5]]], "expected": [[1, 5]]}],
            },
        ]
        sql_items = [
            {
                "key": "sql_dept_salary",
                "title": f"{job_title} [Set A] SQL: Department Headcount & Avg Salary",
                "difficulty": "BASIC",
                "question_type": "SQL",
                "entrypoint": "sql",
                "supported_languages": sql_langs,
                "problem_statement": (
                    "Query tables `employees(id, name, department_id, salary)` and `departments(id, name)` "
                    "to return `(department_name, employee_count, avg_salary)` ordered by `department_name` ASC."
                ),
                "constraints": "Read-only SELECT query; round `avg_salary` to 2 decimals.",
                "starter_code": {
                    d: "SELECT d.name AS department_name, COUNT(e.id) AS employee_count, ROUND(AVG(e.salary), 2) AS avg_salary\nFROM departments d\nJOIN employees e ON e.department_id = d.id\nGROUP BY d.id, d.name\nORDER BY d.name ASC;\n"
                    for d in sql_langs
                },
                "sample_tests": [{"name": "Department Summary", "expected_rows": [["Analytics", 2, 85000.0], ["Engineering", 2, 115000.0]]}],
                "hidden_tests": [{"name": "Exact Aggregation", "expected_rows": [["Analytics", 2, 85000.0], ["Engineering", 2, 115000.0]]}],
            },
            {
                "key": "sql_top_customers",
                "title": f"{job_title} [Set A] SQL: Customer Total Spend",
                "difficulty": "INTERMEDIATE",
                "question_type": "SQL",
                "entrypoint": "sql",
                "supported_languages": sql_langs,
                "problem_statement": (
                    "Query `customers(id, name, city)` and `orders(id, customer_id, amount, status)` "
                    "to return `(name, total_spend)` for `COMPLETED` orders only, ordered by `total_spend` DESC, `name` ASC."
                ),
                "constraints": "Exclude CANCELLED orders.",
                "starter_code": {
                    d: "SELECT c.name, SUM(o.amount) AS total_spend\nFROM customers c\nJOIN orders o ON o.customer_id = c.id\nWHERE o.status = 'COMPLETED'\nGROUP BY c.id, c.name\nORDER BY total_spend DESC, c.name ASC;\n"
                    for d in sql_langs
                },
                "sample_tests": [{"name": "Completed Orders", "expected_rows": [["Alice", 450.0], ["Bob", 200.0]]}],
                "hidden_tests": [{"name": "Excludes Cancelled", "expected_rows": [["Alice", 450.0], ["Bob", 200.0]]}],
            },
        ]
    else:
        # Set B: completely distinct coding & SQL problems
        coding_items = [
            {
                "key": "valid_parens",
                "title": f"{job_title} [Set B]: Valid Parentheses",
                "difficulty": "BASIC",
                "question_type": "CODING",
                "entrypoint": "solve",
                "supported_languages": code_langs,
                "problem_statement": "Write `solve(s)` returning `True`/`true` if brackets `()[]{}` in string `s` are balanced and properly nested.",
                "constraints": "0 <= len(s) <= 10^4.",
                "starter_code": {
                    "python": "def solve(s):\n    pairs = {')':'(', ']':'[', '}':'{'}\n    st = []\n    for ch in s:\n        if ch in pairs:\n            if not st or st.pop() != pairs[ch]:\n                return False\n        else:\n            st.append(ch)\n    return not st\n",
                    "javascript": "function solve(s) {\n  const pairs = { ')': '(', ']': '[', '}': '{' };\n  const st = [];\n  for (const ch of s) {\n    if (pairs[ch]) { if (!st.length || st.pop() !== pairs[ch]) return false; }\n    else st.push(ch);\n  }\n  return st.length === 0;\n}\n",
                },
                "sample_tests": [{"name": "Sample 1", "args": ["()[]{}"], "expected": True}, {"name": "Sample 2", "args": ["(]"], "expected": False}],
                "hidden_tests": [{"name": "Hidden 1", "args": ["{[()]}"], "expected": True}],
            },
            {
                "key": "max_subarray",
                "title": f"{job_title} [Set B]: Maximum Subarray Sum",
                "difficulty": "INTERMEDIATE",
                "question_type": "CODING",
                "entrypoint": "solve",
                "supported_languages": code_langs,
                "problem_statement": "Write `solve(nums)` returning the maximum contiguous subarray sum in non-empty integer list `nums`.",
                "constraints": "1 <= len(nums) <= 10^4; O(n) Kadane's algorithm.",
                "starter_code": {
                    "python": "def solve(nums):\n    cur = best = nums[0]\n    for x in nums[1:]:\n        cur = max(x, cur + x)\n        best = max(best, cur)\n    return best\n",
                    "javascript": "function solve(nums) {\n  let cur = nums[0], best = nums[0];\n  for (let i = 1; i < nums.length; i++) {\n    cur = Math.max(nums[i], cur + nums[i]);\n    best = Math.max(best, cur);\n  }\n  return best;\n}\n",
                },
                "sample_tests": [{"name": "Sample 1", "args": [[-2, 1, -3, 4, -1, 2, 1, -5, 4]], "expected": 6}],
                "hidden_tests": [{"name": "Hidden 1", "args": [[5, 4, -1, 7, 8]], "expected": 23}],
            },
            {
                "key": "group_anagrams",
                "title": f"{job_title} [Set B]: Group Anagrams Count",
                "difficulty": "INTERMEDIATE",
                "question_type": "CODING",
                "entrypoint": "solve",
                "supported_languages": code_langs,
                "problem_statement": "Write `solve(words)` returning the number of distinct anagram groups in `words`.",
                "constraints": "0 <= len(words) <= 10^4.",
                "starter_code": {
                    "python": "def solve(words):\n    return len({''.join(sorted(w)) for w in words})\n",
                    "javascript": "function solve(words) {\n  return new Set(words.map(w => w.split('').sort().join(''))).size;\n}\n",
                },
                "sample_tests": [{"name": "Sample 1", "args": [["eat", "tea", "tan", "ate", "nat", "bat"]], "expected": 3}],
                "hidden_tests": [{"name": "Hidden 1", "args": [["abc", "bca", "xyz"]], "expected": 2}],
            },
            {
                "key": "moving_avg",
                "title": f"{job_title} [Set B]: Sliding Window Sum",
                "difficulty": "ADVANCED",
                "question_type": "CODING",
                "entrypoint": "solve",
                "supported_languages": code_langs,
                "problem_statement": "Write `solve(nums, k)` returning a list of sums for every contiguous window of size `k`.",
                "constraints": "1 <= k <= len(nums) <= 10^4.",
                "starter_code": {
                    "python": "def solve(nums, k):\n    w = sum(nums[:k])\n    out = [w]\n    for i in range(k, len(nums)):\n        w += nums[i] - nums[i - k]\n        out.append(w)\n    return out\n",
                    "javascript": "function solve(nums, k) {\n  let w = 0;\n  for (let i = 0; i < k; i++) w += nums[i];\n  const out = [w];\n  for (let i = k; i < nums.length; i++) { w += nums[i] - nums[i - k]; out.push(w); }\n  return out;\n}\n",
                },
                "sample_tests": [{"name": "Sample 1", "args": [[1, 2, 3, 4, 5], 3], "expected": [6, 9, 12]}],
                "hidden_tests": [{"name": "Hidden 1", "args": [[10, 20, 30], 2], "expected": [30, 50]}],
            },
        ]
        sql_items = [
            {
                "key": "sql_high_earners",
                "title": f"{job_title} [Set B] SQL: Employees Above 85000",
                "difficulty": "BASIC",
                "question_type": "SQL",
                "entrypoint": "sql",
                "supported_languages": sql_langs,
                "problem_statement": (
                    "Query `employees(id, name, department_id, salary)` to return `(name, salary)` "
                    "for employees with `salary > 85000` ordered by `salary` DESC."
                ),
                "constraints": "Read-only SELECT query.",
                "starter_code": {
                    d: "SELECT name, salary FROM employees WHERE salary > 85000 ORDER BY salary DESC;\n"
                    for d in sql_langs
                },
                "sample_tests": [{"name": "High Earners", "expected_rows": [["Meera", 120000.0], ["Kiran", 110000.0], ["Rohan", 90000.0]]}],
                "hidden_tests": [{"name": "Exact Filter", "expected_rows": [["Meera", 120000.0], ["Kiran", 110000.0], ["Rohan", 90000.0]]}],
            },
            {
                "key": "sql_city_orders",
                "title": f"{job_title} [Set B] SQL: Completed Order Count by City",
                "difficulty": "INTERMEDIATE",
                "question_type": "SQL",
                "entrypoint": "sql",
                "supported_languages": sql_langs,
                "problem_statement": (
                    "Query `customers(id, name, city)` and `orders(id, customer_id, amount, status)` "
                    "to return `(city, order_count)` for `COMPLETED` orders ordered by `city` ASC."
                ),
                "constraints": "Exclude CANCELLED orders.",
                "starter_code": {
                    d: "SELECT c.city, COUNT(o.id) AS order_count\nFROM customers c\nJOIN orders o ON o.customer_id = c.id\nWHERE o.status = 'COMPLETED'\nGROUP BY c.city\nORDER BY c.city ASC;\n"
                    for d in sql_langs
                },
                "sample_tests": [{"name": "City Counts", "expected_rows": [["Bengaluru", 1], ["Chennai", 2]]}],
                "hidden_tests": [{"name": "Exact Counts", "expected_rows": [["Bengaluru", 1], ["Chennai", 2]]}],
            },
        ]
    return coding_items + (sql_items if include_sql else [])


def ensure_role_question_bank(
    s: Session,
    *,
    job_id: str,
    interview_round_id: str | None = None,
    question_set: str = "A",
    force_regenerate: bool = False,
) -> tuple[InterviewQuestionPlan, list[CodingAssessment]]:
    """Generate and persist Set A or Set B (50 Standard + 50 Practical + Coding/SQL bank) ONCE per role."""
    qset = "B" if str(question_set).strip().upper() == "B" else "A"
    job = s.get(JobOpening, job_id)
    role_cfg = get_role(s, job_id)
    job_title = (role_cfg.title if role_cfg else (job.title if job else job_id))
    exp_level = role_cfg.experience_level if role_cfg else "Mid-Level"
    skills = role_cfg.all_keywords if role_cfg else []
    resps = role_cfg.responsibilities if role_cfg else []
    langs = role_cfg.programming_languages if role_cfg else ["python", "javascript", "java"]
    dialects = role_cfg.sql_dialects if role_cfg else ["postgresql", "mysql", "sqlserver"]

    plan = s.scalar(
        select(InterviewQuestionPlan)
        .where(
            InterviewQuestionPlan.job_id == job_id,
            InterviewQuestionPlan.question_set == qset,
            InterviewQuestionPlan.approval_status == "APPROVED",
        )
        .order_by(InterviewQuestionPlan.version.desc())
    )
    existing_qs: list[InterviewQuestion] = []
    if plan is not None:
        existing_qs = list(
            s.scalars(select(InterviewQuestion).where(InterviewQuestion.plan_id == plan.id)).all()
        )

    total_existing = len(existing_qs)
    if force_regenerate and plan is not None:
        plan.version += 1
        for q in existing_qs:
            q.is_active = False
        existing_qs = []

    if plan is None or len(existing_qs) < 50:
        if plan is None:
            plan = InterviewQuestionPlan(
                id=f"IQP-{job_id}-{qset}-V1",
                job_id=job_id,
                question_set=qset,
                interview_round_id=interview_round_id,
                version=1,
                approval_status="APPROVED",
                title=f"{job_title} – Set {qset} Question Bank (50 Standard + 50 Practical)",
                has_coding_assessment=True,
            )
            s.add(plan)
            s.flush()

        existing_texts = {q.question_text for q in existing_qs if q.is_active}
        seq = total_existing if force_regenerate else len(existing_qs)
        for item in (
            _build_bank_a_questions(job_title, skills, exp_level, question_set=qset)
            + _build_bank_b_questions(job_title, skills, resps, question_set=qset)
        ):
            if item["question_text"] in existing_texts:
                continue
            seq += 1
            s.add(
                InterviewQuestion(
                    id=f"IQ-{plan.id}-V{plan.version}-{seq}",
                    plan_id=plan.id,
                    sequence=seq,
                    question_text=item["question_text"],
                    spoken_form=item["question_text"],
                    competency=item["competency"],
                    question_type="technical" if item["bank_type"] == "STANDARD" else "situational",
                    expected_duration_seconds=180,
                    clarification_notes=item["clarification_notes"],
                    mandatory=True,
                    language="en",
                    bank_type=item["bank_type"],
                    difficulty=item["difficulty"],
                    skills=item["skills"],
                    is_active=True,
                    version=plan.version,
                )
            )
        s.flush()

    assessments = list(
        s.scalars(
            select(CodingAssessment)
            .where(
                CodingAssessment.job_id == job_id,
                CodingAssessment.question_set == qset,
                CodingAssessment.approval_status == "APPROVED",
            )
            .order_by(CodingAssessment.created_at.asc())
        ).all()
    )
    existing_titles = {a.title for a in assessments}
    for item in _default_coding_bank(job_id, job_title, skills, langs, dialects, question_set=qset):
        if item["title"] in existing_titles:
            continue
        ca = CodingAssessment(
            id=f"CA-{job_id}-{qset}-{item['key'].upper()}-V1",
            job_id=job_id,
            question_set=qset,
            interview_round_id=interview_round_id,
            version=1,
            title=item["title"],
            problem_statement=item["problem_statement"],
            constraints=item["constraints"],
            supported_languages=item["supported_languages"],
            starter_code=item["starter_code"],
            sample_tests=item["sample_tests"],
            hidden_tests=item["hidden_tests"],
            time_limit_seconds=5,
            memory_limit_mb=128,
            network_disabled=True,
            approval_status="APPROVED",
            difficulty=item["difficulty"],
            question_type=item["question_type"],
            entrypoint=item["entrypoint"],
            is_active=True,
        )
        s.add(ca)
        assessments.append(ca)
    s.flush()
    return plan, [a for a in assessments if a.is_active]


def ensure_both_sets_for_role(s: Session, *, job_id: str, interview_round_id: str | None = None) -> dict[str, dict]:
    """Ensure both Set A and Set B exist for a job role and return summary stats for each."""
    out: dict[str, dict] = {}
    for qset in ("A", "B"):
        plan, assessments = ensure_role_question_bank(s, job_id=job_id, interview_round_id=interview_round_id, question_set=qset)
        qs = list(
            s.scalars(
                select(InterviewQuestion).where(InterviewQuestion.plan_id == plan.id, InterviewQuestion.is_active == True)  # noqa: E712
            ).all()
        )
        std_cnt = sum(1 for q in qs if q.bank_type == "STANDARD")
        prac_cnt = sum(1 for q in qs if q.bank_type == "PRACTICAL")
        diff_dist = {
            "BASIC": sum(1 for q in qs if q.difficulty == "BASIC"),
            "INTERMEDIATE": sum(1 for q in qs if q.difficulty == "INTERMEDIATE"),
            "ADVANCED": sum(1 for q in qs if q.difficulty == "ADVANCED"),
        }
        out[qset] = {
            "set": qset,
            "plan_id": plan.id,
            "version": plan.version,
            "approval_status": plan.approval_status,
            "standard_count": std_cnt,
            "practical_count": prac_cnt,
            "coding_count": len(assessments),
            "difficulty_distribution": diff_dist,
        }
    return out


def prepare_candidate_session_questions(
    s: Session,
    *,
    session_id: str,
    application_id: str,
    interview_round_id: str,
    job_id: str,
    question_set: str = "A",
    verbal_count: int | None = None,
    coding_count: int | None = None,
) -> tuple[list[SessionQuestionSet], list[SessionCodingTask]]:
    """Select & persist candidate-specific verbal + coding questions from Set A or Set B ONCE per session."""
    existing_v = list(
        s.scalars(
            select(SessionQuestionSet)
            .where(SessionQuestionSet.interview_session_id == session_id)
            .order_by(SessionQuestionSet.sequence.asc())
        ).all()
    )
    existing_c = list(
        s.scalars(
            select(SessionCodingTask)
            .where(SessionCodingTask.interview_session_id == session_id)
            .order_by(SessionCodingTask.sequence.asc())
        ).all()
    )
    if existing_v or existing_c:
        return existing_v, existing_c

    qset = "B" if str(question_set).strip().upper() == "B" else "A"
    plan, assessments = ensure_role_question_bank(
        s, job_id=job_id, interview_round_id=interview_round_id, question_set=qset
    )
    role_cfg = get_role(s, job_id)
    v_target = verbal_count if verbal_count is not None else (role_cfg.verbal_question_count if role_cfg else 15)
    c_target = coding_count if coding_count is not None else (role_cfg.coding_question_count if role_cfg else 5)

    app = s.get(Application, application_id)
    prof = (app.profile_snapshot if app and isinstance(app.profile_snapshot, dict) else {}) or {}
    cand_skills = [str(x).lower() for x in (prof.get("skills") or [])]
    cand_projects = prof.get("projects") or prof.get("project_highlights") or []
    exp_years = prof.get("total_experience_years")

    active_qs = list(
        s.scalars(
            select(InterviewQuestion)
            .where(InterviewQuestion.plan_id == plan.id, InterviewQuestion.is_active == True)  # noqa: E712
        ).all()
    )

    rng = random.Random(session_id)

    def _rank_key(q: InterviewQuestion) -> tuple[int, float]:
        q_sk = " ".join(str(x).lower() for x in (q.skills or [])) + " " + q.question_text.lower()
        overlap = sum(1 for cs in cand_skills if cs and cs in q_sk)
        return (-overlap, rng.random())

    by_diff: dict[str, list[InterviewQuestion]] = {"BASIC": [], "INTERMEDIATE": [], "ADVANCED": []}
    for q in active_qs:
        by_diff.setdefault(q.difficulty or "INTERMEDIATE", []).append(q)
    for lst in by_diff.values():
        lst.sort(key=_rank_key)

    selected: list[tuple[str, InterviewQuestion | None, str, str, str, str]] = []
    seen_texts: set[str] = set()

    if cand_skills or cand_projects:
        top_sk = ", ".join((prof.get("skills") or [])[:4]) or (role_cfg.title if role_cfg else job_id)
        proj_txt = (
            f"Based on your background in {top_sk}"
            + (f" ({exp_years} yrs experience)" if exp_years else "")
            + ", walk through a specific project where you solved a challenging problem and explain your design choices."
        )
        selected.append(("CANDIDATE_SPECIFIC", None, f"CAND-{session_id}-1", proj_txt, "INTERMEDIATE", "candidate_project_experience"))
        seen_texts.add(proj_txt)

    tiers = ["BASIC", "INTERMEDIATE", "ADVANCED"]
    tier_idx = 0
    while len(selected) < v_target and any(by_diff.values()):
        d = tiers[tier_idx % 3]
        tier_idx += 1
        pool = by_diff.get(d) or next((by_diff[t] for t in tiers if by_diff[t]), [])
        if not pool:
            break
        q = pool.pop(0)
        if q.question_text in seen_texts:
            continue
        seen_texts.add(q.question_text)
        src = "BANK_A" if q.bank_type == "STANDARD" else "BANK_B"
        selected.append((src, q, q.id, q.question_text, q.difficulty or "INTERMEDIATE", q.competency))

    v_rows: list[SessionQuestionSet] = []
    for i, (src, q_obj, qid, qtext, diff, comp) in enumerate(selected, start=1):
        row = SessionQuestionSet(
            interview_session_id=session_id,
            application_id=application_id,
            interview_round_id=interview_round_id,
            sequence=i,
            source_type=src,
            question_id=qid,
            question_text=qtext,
            difficulty=diff,
            competency=comp,
            clarification_notes=(q_obj.clarification_notes if q_obj else "Focus on your real-world project details."),
            presented=(i == 1),
        )
        s.add(row)
        v_rows.append(row)

    _qtype_ord = {"CODING": 0, "SQL": 1}
    _diff_ord = {"BASIC": 0, "INTERMEDIATE": 1, "ADVANCED": 2}
    c_pool = sorted(
        assessments,
        key=lambda ca: (
            _qtype_ord.get(ca.question_type or "CODING", 2),
            _diff_ord.get(ca.difficulty or "INTERMEDIATE", 1),
            0 if ("TWO_SUM" in ca.id or "VALID_PARENS" in ca.id) else 1,
            ca.id,
        ),
    )
    c_selected = c_pool[: min(max(0, c_target), len(c_pool))]
    c_rows: list[SessionCodingTask] = []
    for i, ca in enumerate(c_selected, start=1):
        langs = ca.supported_languages or ["python"]
        def_lang = langs[0]
        starter = (ca.starter_code or {}).get(def_lang, "")
        task = SessionCodingTask(
            interview_session_id=session_id,
            application_id=application_id,
            interview_round_id=interview_round_id,
            sequence=i,
            assessment_id=ca.id,
            title=ca.title,
            difficulty=ca.difficulty or "INTERMEDIATE",
            question_type=ca.question_type or "CODING",
            latest_language=def_lang,
            draft_code=starter,
            is_submitted=False,
        )
        s.add(task)
        c_rows.append(task)
    s.flush()
    return v_rows, c_rows


def add_admin_question(
    s: Session,
    *,
    job_id: str,
    question_text: str,
    bank_type: str = "STANDARD",
    difficulty: str = "INTERMEDIATE",
    competency: str = "general",
    question_set: str = "A",
) -> InterviewQuestion:
    qset = "B" if str(question_set).strip().upper() == "B" else "A"
    plan, _ = ensure_role_question_bank(s, job_id=job_id, question_set=qset)
    plan.version += 1
    existing = list(s.scalars(select(InterviewQuestion).where(InterviewQuestion.plan_id == plan.id)).all())
    next_seq = max((q.sequence for q in existing), default=0) + 1
    q = InterviewQuestion(
        id=f"IQ-{job_id}-{qset}-CUSTOM-{uuid.uuid4().hex[:6].upper()}",
        plan_id=plan.id,
        sequence=next_seq,
        question_text=question_text.strip(),
        spoken_form=question_text.strip(),
        competency=competency or "general",
        question_type="technical" if bank_type == "STANDARD" else "situational",
        bank_type=bank_type.upper(),
        difficulty=difficulty.upper(),
        is_active=True,
        version=plan.version,
    )
    s.add(q)
    s.flush()
    return q
