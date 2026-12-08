"""Isolated code execution sandbox for Phase 3 coding assessments.

Candidate code is untrusted and is NEVER executed in-process. Each run executes in a
disposable temporary workspace with scrubbed environment variables, disabled network
access, bounded wall-clock timeout, bounded stdout/stderr, and concurrency limits.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from app.config import Settings


@dataclass
class TestCaseOutcome:
    case_name: str
    is_hidden: bool
    passed: bool
    actual_output: str = ""
    error_message: str = ""


@dataclass
class SandboxRunResult:
    status: str  # COMPLETED | TIMEOUT | ERROR | BLOCKED
    exit_code: int | None
    stdout: str
    stderr: str
    duration_ms: int
    visible_passed: int
    visible_total: int
    hidden_passed: int
    hidden_total: int
    outcomes: list[TestCaseOutcome] = field(default_factory=list)
    security_flags: list[str] = field(default_factory=list)


_RUNNER_PREAMBLE = r'''
import builtins, json, os, socket, sys

_SANDBOX_ROOT = os.path.realpath(os.getcwd())
_SEC_FLAGS = []

def _blocked_socket(*args, **kwargs):
    _SEC_FLAGS.append("NETWORK_ACCESS_BLOCKED")
    raise PermissionError("Network access is disabled in the assessment sandbox.")

socket.socket = _blocked_socket
socket.create_connection = _blocked_socket
if hasattr(socket, "socketpair"):
    socket.socketpair = _blocked_socket

_orig_open = builtins.open
def _safe_open(file, mode="r", *args, **kwargs):
    if isinstance(file, (str, bytes, os.PathLike)):
        p = os.path.realpath(os.fspath(file))
        if not (p == _SANDBOX_ROOT or p.startswith(_SANDBOX_ROOT + os.sep)):
            _SEC_FLAGS.append("FILESYSTEM_ESCAPE_BLOCKED")
            raise PermissionError("Filesystem access outside sandbox workspace is disabled.")
    return _orig_open(file, mode, *args, **kwargs)

builtins.open = _safe_open

def _run_cases():
    with _orig_open("cases.json", "r", encoding="utf-8") as f:
        spec = json.load(f)
    with _orig_open("solution.py", "r", encoding="utf-8") as f:
        code = f.read()
    ns = {}
    compile(code, "solution.py", "exec")
    exec(code, ns)
    fn_name = spec.get("entrypoint", "solve")
    fn = ns.get(fn_name)
    results = []
    if not callable(fn):
        for c in spec.get("cases", []):
            results.append({"name": c["name"], "hidden": bool(c.get("hidden")), "passed": False,
                            "actual": "", "error": f"Function '{fn_name}' not defined."})
    else:
        for c in spec.get("cases", []):
            try:
                args = c.get("args", [])
                out = fn(*args) if isinstance(args, list) else fn(args)
                passed = (out == c.get("expected"))
                results.append({"name": c["name"], "hidden": bool(c.get("hidden")), "passed": bool(passed),
                                "actual": repr(out)[:300], "error": "" if passed else "Output mismatch"})
            except PermissionError as exc:
                results.append({"name": c["name"], "hidden": bool(c.get("hidden")), "passed": False,
                                "actual": "", "error": str(exc)})
            except Exception as exc:
                results.append({"name": c["name"], "hidden": bool(c.get("hidden")), "passed": False,
                                "actual": "", "error": f"{type(exc).__name__}: {exc}"})
    with _orig_open("results.json", "w", encoding="utf-8") as f:
        json.dump({"results": results, "security_flags": sorted(set(_SEC_FLAGS))}, f)

if __name__ == "__main__":
    _run_cases()
'''


ALL_LANGUAGE_CATALOG = [
    ("python", "Python"),
    ("javascript", "JavaScript (Node.js)"),
    ("java", "Java"),
    ("typescript", "TypeScript"),
    ("c", "C"),
    ("cpp", "C++"),
    ("csharp", "C#"),
    ("go", "Go"),
    ("php", "PHP"),
    ("ruby", "Ruby"),
    ("kotlin", "Kotlin"),
    ("swift", "Swift"),
    ("rust", "Rust"),
    ("r", "R"),
    ("scala", "Scala"),
    ("sql_postgresql", "SQL (PostgreSQL)"),
    ("sql_mysql", "SQL (MySQL)"),
    ("sql_sqlserver", "SQL (Microsoft SQL Server)"),
]


def detect_installed_runtimes() -> list[dict]:
    """Probe which language runtimes are actually installed and executable on this host."""
    probes = {
        "python": bool(sys.executable),
        "javascript": bool(shutil.which("node")),
        "java": bool(shutil.which("javac") and shutil.which("java")),
        "typescript": bool(shutil.which("tsc") and shutil.which("node")),
        "c": bool(shutil.which("gcc")),
        "cpp": bool(shutil.which("g++")),
        "csharp": False,  # requires full SDK project; probed only if explicitly enabled
        "go": bool(shutil.which("go")),
        "php": bool(shutil.which("php")),
        "ruby": bool(shutil.which("ruby")),
        "kotlin": bool(shutil.which("kotlinc") and shutil.which("java")),
        "swift": bool(shutil.which("swift")),
        "rust": bool(shutil.which("rustc")),
        "r": bool(shutil.which("Rscript")),
        "scala": bool(shutil.which("scala")),
        "sql_postgresql": True,
        "sql_mysql": True,
        "sql_sqlserver": True,
    }
    out: list[dict] = []
    for lang_id, label in ALL_LANGUAGE_CATALOG:
        ok = probes.get(lang_id, False)
        out.append({
            "id": lang_id,
            "label": label if ok else f"{label} (Runtime Unavailable)",
            "base_label": label,
            "executable": ok,
        })
    return out


class SandboxExecutionService:
    SUPPORTED_LANGUAGES = {"python", "javascript", "java", "sql_postgresql", "sql_mysql", "sql_sqlserver", "postgresql", "mysql", "sqlserver"}

    def __init__(self, settings: Settings):
        self.settings = settings
        self._sem = threading.BoundedSemaphore(max(1, settings.sandbox_max_concurrency))

    def _execute_sql(
        self,
        *,
        dialect: str,
        query: str,
        sample_tests: list[dict],
        hidden_tests: list[dict],
        timeout_seconds: int,
    ) -> SandboxRunResult:
        import re
        import sqlite3

        t0 = time.monotonic()
        raw_q = (query or "").strip()
        low = raw_q.lower()
        sec_flags: list[str] = []
        for bad in ("attach ", "pragma ", "load_extension", "sqlite_master", "xp_cmdshell", "into outfile"):
            if bad in low:
                sec_flags.append("SQL_FORBIDDEN_STATEMENT")
                return SandboxRunResult(
                    status="BLOCKED",
                    exit_code=1,
                    stdout="",
                    stderr=f"Blocked forbidden SQL construct: {bad.strip()}",
                    duration_ms=int((time.monotonic() - t0) * 1000),
                    visible_passed=0,
                    visible_total=len(sample_tests),
                    hidden_passed=0,
                    hidden_total=len(hidden_tests),
                    security_flags=sec_flags,
                )

        # Normalize common PostgreSQL / MySQL / SQL Server dialect syntax onto isolated SQLite sandbox
        norm = raw_q.replace("`", '"')
        norm = re.sub(r"\[([A-Za-z0-9_]+)\]", r'"\1"', norm)
        norm = re.sub(r"\bISNULL\s*\(", "COALESCE(", norm, flags=re.IGNORECASE)
        norm = re.sub(r"\bIFNULL\s*\(", "COALESCE(", norm, flags=re.IGNORECASE)
        norm = re.sub(r"\b(?:GETDATE|NOW)\s*\(\s*\)", "CURRENT_TIMESTAMP", norm, flags=re.IGNORECASE)
        m_top = re.match(r"^\s*SELECT\s+TOP\s+(\d+)\s+(.*)$", norm, flags=re.IGNORECASE | re.DOTALL)
        if m_top:
            norm = f"SELECT {m_top.group(2).rstrip(';')} LIMIT {m_top.group(1)}"

        conn = sqlite3.connect(":memory:")
        deadline = time.monotonic() + max(1, timeout_seconds)
        conn.set_progress_handler(lambda: 1 if time.monotonic() > deadline else 0, 10000)
        try:
            cur = conn.cursor()
            cur.executescript(
                """
                CREATE TABLE departments (id INTEGER PRIMARY KEY, name TEXT NOT NULL);
                INSERT INTO departments VALUES (1, 'Analytics'), (2, 'Engineering');

                CREATE TABLE employees (id INTEGER PRIMARY KEY, name TEXT NOT NULL, department_id INTEGER, salary REAL);
                INSERT INTO employees VALUES
                    (1, 'Asha', 1, 80000), (2, 'Rohan', 1, 90000),
                    (3, 'Kiran', 2, 110000), (4, 'Meera', 2, 120000);

                CREATE TABLE customers (id INTEGER PRIMARY KEY, name TEXT NOT NULL, city TEXT);
                INSERT INTO customers VALUES (1, 'Alice', 'Chennai'), (2, 'Bob', 'Bengaluru'), (3, 'Charlie', 'Mumbai');

                CREATE TABLE orders (id INTEGER PRIMARY KEY, customer_id INTEGER, amount REAL, status TEXT);
                INSERT INTO orders VALUES
                    (1, 1, 250.0, 'COMPLETED'), (2, 1, 200.0, 'COMPLETED'),
                    (3, 2, 200.0, 'COMPLETED'), (4, 3, 500.0, 'CANCELLED');
                """
            )
            stmts = [st.strip() for st in norm.split(";") if st.strip()]
            rows: list[list] = []
            cols: list[str] = []
            for st in stmts:
                cur.execute(st)
                if cur.description:
                    cols = [d[0] for d in cur.description]
                    rows = [list(r) for r in cur.fetchall()]
            conn.commit()
        except sqlite3.OperationalError as exc:
            dur = int((time.monotonic() - t0) * 1000)
            status = "TIMEOUT" if "interrupted" in str(exc).lower() else "ERROR"
            return SandboxRunResult(
                status=status,
                exit_code=1,
                stdout="",
                stderr=f"SQL ({dialect}) error: {exc}",
                duration_ms=dur,
                visible_passed=0,
                visible_total=len(sample_tests),
                hidden_passed=0,
                hidden_total=len(hidden_tests),
                security_flags=sec_flags,
            )
        finally:
            conn.close()

        dur = int((time.monotonic() - t0) * 1000)
        outcomes: list[TestCaseOutcome] = []
        vis_pass = hid_pass = 0
        for is_hid, cases in ((False, sample_tests), (True, hidden_tests)):
            for i, c in enumerate(cases):
                expected = c.get("expected_rows")
                passed = (rows == expected) if expected is not None else bool(rows)
                if is_hid:
                    if passed:
                        hid_pass += 1
                else:
                    if passed:
                        vis_pass += 1
                outcomes.append(
                    TestCaseOutcome(
                        case_name=str(c.get("name") or f"SQL Case {i + 1}"),
                        is_hidden=is_hid,
                        passed=passed,
                        actual_output="" if is_hid else json.dumps({"columns": cols, "rows": rows[:20]}),
                        error_message="" if (passed or is_hid) else "Result rows did not match expected output.",
                    )
                )
        return SandboxRunResult(
            status="COMPLETED",
            exit_code=0,
            stdout=json.dumps({"dialect": dialect, "columns": cols, "rows": rows[:50]}, indent=2),
            stderr="",
            duration_ms=dur,
            visible_passed=vis_pass,
            visible_total=len(sample_tests),
            hidden_passed=hid_pass,
            hidden_total=len(hidden_tests),
            outcomes=outcomes,
            security_flags=sec_flags,
        )

    def _execute_javascript(
        self,
        *,
        source_code: str,
        sample_tests: list[dict],
        hidden_tests: list[dict],
        entrypoint: str,
        timeout_seconds: int,
    ) -> SandboxRunResult:
        t0 = time.monotonic()
        node = shutil.which("node")
        if not node:
            return SandboxRunResult(
                status="ERROR",
                exit_code=1,
                stdout="",
                stderr="JavaScript runtime (node) is not installed on this host.",
                duration_ms=0,
                visible_passed=0,
                visible_total=len(sample_tests),
                hidden_passed=0,
                hidden_total=len(hidden_tests),
            )
        all_cases = [
            {"name": str(c.get("name") or f"Sample {i + 1}"), "args": c.get("args", []), "expected": c.get("expected"), "hidden": False}
            for i, c in enumerate(sample_tests)
        ] + [
            {"name": str(c.get("name") or f"Hidden {i + 1}"), "args": c.get("args", []), "expected": c.get("expected"), "hidden": True}
            for i, c in enumerate(hidden_tests)
        ]
        runner_js = f"""
const fs = require('fs');
const vm = require('vm');
const cases = JSON.parse(fs.readFileSync('cases.json', 'utf8'));
const code = fs.readFileSync('solution.js', 'utf8');
const sandbox = {{ console: console }};
vm.createContext(sandbox);
vm.runInContext(code, sandbox, {{ timeout: {timeout_seconds * 1000} }});
const fn = sandbox[{json.dumps(entrypoint)}];
const results = [];
for (const c of cases) {{
  if (typeof fn !== 'function') {{
    results.push({{ name: c.name, hidden: !!c.hidden, passed: false, actual: '', error: 'Function {entrypoint} not defined.' }});
    continue;
  }}
  try {{
    const out = fn(...(Array.isArray(c.args) ? c.args : [c.args]));
    const passed = JSON.stringify(out) === JSON.stringify(c.expected);
    results.push({{ name: c.name, hidden: !!c.hidden, passed, actual: JSON.stringify(out) || '', error: passed ? '' : 'Output mismatch' }});
  }} catch (e) {{
    results.push({{ name: c.name, hidden: !!c.hidden, passed: false, actual: '', error: String(e) }});
  }}
}}
fs.writeFileSync('results.json', JSON.stringify({{ results }}));
"""
        tmp_dir = tempfile.mkdtemp(prefix="vtab_js_")
        try:
            work = Path(tmp_dir)
            (work / "solution.js").write_text(source_code, encoding="utf-8")
            (work / "cases.json").write_text(json.dumps(all_cases), encoding="utf-8")
            (work / "runner.js").write_text(runner_js, encoding="utf-8")
            clean_env = {
                "PATH": os.environ.get("PATH", ""),
                "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""),
                "TEMP": tmp_dir,
                "TMP": tmp_dir,
            }
            proc = subprocess.run([node, "runner.js"], cwd=tmp_dir, env=clean_env, capture_output=True, text=True, timeout=timeout_seconds)
            dur = int((time.monotonic() - t0) * 1000)
            res_file = work / "results.json"
            if proc.returncode != 0 or not res_file.exists():
                return SandboxRunResult(
                    status="ERROR",
                    exit_code=proc.returncode,
                    stdout=proc.stdout[: self.settings.sandbox_max_output_bytes],
                    stderr=(proc.stderr or "JavaScript execution failed.")[: self.settings.sandbox_max_output_bytes],
                    duration_ms=dur,
                    visible_passed=0,
                    visible_total=len(sample_tests),
                    hidden_passed=0,
                    hidden_total=len(hidden_tests),
                )
            parsed = json.loads(res_file.read_text(encoding="utf-8"))
            outcomes: list[TestCaseOutcome] = []
            vis_pass = hid_pass = 0
            for item in parsed.get("results", []):
                hid = bool(item.get("hidden"))
                ok = bool(item.get("passed"))
                if hid:
                    if ok:
                        hid_pass += 1
                else:
                    if ok:
                        vis_pass += 1
                outcomes.append(
                    TestCaseOutcome(
                        case_name=str(item.get("name", "")),
                        is_hidden=hid,
                        passed=ok,
                        actual_output="" if hid else str(item.get("actual", "")),
                        error_message="" if hid else str(item.get("error", "")),
                    )
                )
            return SandboxRunResult(
                status="COMPLETED",
                exit_code=0,
                stdout=proc.stdout[: self.settings.sandbox_max_output_bytes],
                stderr=proc.stderr[: self.settings.sandbox_max_output_bytes],
                duration_ms=dur,
                visible_passed=vis_pass,
                visible_total=len(sample_tests),
                hidden_passed=hid_pass,
                hidden_total=len(hidden_tests),
                outcomes=outcomes,
            )
        except subprocess.TimeoutExpired:
            return SandboxRunResult(
                status="TIMEOUT",
                exit_code=None,
                stdout="",
                stderr=f"JavaScript execution timed out after {timeout_seconds}s.",
                duration_ms=int((time.monotonic() - t0) * 1000),
                visible_passed=0,
                visible_total=len(sample_tests),
                hidden_passed=0,
                hidden_total=len(hidden_tests),
            )
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    def _execute_java(
        self,
        *,
        source_code: str,
        sample_tests: list[dict],
        hidden_tests: list[dict],
        timeout_seconds: int,
    ) -> SandboxRunResult:
        t0 = time.monotonic()
        javac = shutil.which("javac")
        java = shutil.which("java")
        if not (javac and java):
            return SandboxRunResult(
                status="ERROR",
                exit_code=1,
                stdout="",
                stderr="Java JDK (javac/java) is not installed on this host; install JDK 17+ or enable Docker sandbox.",
                duration_ms=0,
                visible_passed=0,
                visible_total=len(sample_tests),
                hidden_passed=0,
                hidden_total=len(hidden_tests),
            )
        tmp_dir = tempfile.mkdtemp(prefix="vtab_java_")
        try:
            work = Path(tmp_dir)
            (work / "Solution.java").write_text(source_code, encoding="utf-8")
            clean_env = {
                "PATH": os.environ.get("PATH", ""),
                "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""),
                "TEMP": tmp_dir,
                "TMP": tmp_dir,
            }
            comp = subprocess.run([javac, "Solution.java"], cwd=tmp_dir, env=clean_env, capture_output=True, text=True, timeout=timeout_seconds)
            if comp.returncode != 0:
                return SandboxRunResult(
                    status="ERROR",
                    exit_code=comp.returncode,
                    stdout=comp.stdout,
                    stderr=comp.stderr or "Java compilation failed.",
                    duration_ms=int((time.monotonic() - t0) * 1000),
                    visible_passed=0,
                    visible_total=len(sample_tests),
                    hidden_passed=0,
                    hidden_total=len(hidden_tests),
                )
            run_p = subprocess.run([java, "-Xmx128m", "Solution"], cwd=tmp_dir, env=clean_env, capture_output=True, text=True, timeout=timeout_seconds)
            return SandboxRunResult(
                status="COMPLETED" if run_p.returncode == 0 else "ERROR",
                exit_code=run_p.returncode,
                stdout=run_p.stdout[: self.settings.sandbox_max_output_bytes],
                stderr=run_p.stderr[: self.settings.sandbox_max_output_bytes],
                duration_ms=int((time.monotonic() - t0) * 1000),
                visible_passed=0,
                visible_total=len(sample_tests),
                hidden_passed=0,
                hidden_total=len(hidden_tests),
            )
        except subprocess.TimeoutExpired:
            return SandboxRunResult(
                status="TIMEOUT",
                exit_code=None,
                stdout="",
                stderr=f"Java execution timed out after {timeout_seconds}s.",
                duration_ms=int((time.monotonic() - t0) * 1000),
                visible_passed=0,
                visible_total=len(sample_tests),
                hidden_passed=0,
                hidden_total=len(hidden_tests),
            )
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    def _detect_static_probing(self, source_code: str) -> list[str]:
        flags: list[str] = []
        lowered = source_code.lower()
        if "os.environ" in lowered or "getenv(" in lowered:
            flags.append("SECRET_ENV_PROBING")
        if "socket." in lowered or "urllib" in lowered or "requests." in lowered or "httpx" in lowered:
            flags.append("NETWORK_API_REFERENCED")
        if "../" in source_code or "..\\" in source_code or "/etc/passwd" in lowered:
            flags.append("FILESYSTEM_TRAVERSAL_REFERENCED")
        return flags

    def execute(
        self,
        *,
        language: str,
        source_code: str,
        sample_tests: list[dict],
        hidden_tests: list[dict],
        entrypoint: str = "solve",
        timeout_seconds: int | None = None,
    ) -> SandboxRunResult:
        lang = (language or "").strip().lower()
        if lang not in self.SUPPORTED_LANGUAGES:
            return SandboxRunResult(
                status="ERROR",
                exit_code=2,
                stdout="",
                stderr=f"Unsupported language '{language}'. Supported: {', '.join(sorted(self.SUPPORTED_LANGUAGES))}",
                duration_ms=0,
                visible_passed=0,
                visible_total=len(sample_tests),
                hidden_passed=0,
                hidden_total=len(hidden_tests),
            )
        timeout = min(max(1, timeout_seconds or self.settings.sandbox_timeout_seconds), 15)
        if lang.startswith("sql_") or lang in {"postgresql", "mysql", "sqlserver"}:
            return self._execute_sql(
                dialect=lang.replace("sql_", ""),
                query=source_code,
                sample_tests=sample_tests,
                hidden_tests=hidden_tests,
                timeout_seconds=timeout,
            )
        if lang == "java":
            return self._execute_java(
                source_code=source_code,
                sample_tests=sample_tests,
                hidden_tests=hidden_tests,
                timeout_seconds=timeout,
            )
        if lang == "javascript":
            return self._execute_javascript(
                source_code=source_code,
                sample_tests=sample_tests,
                hidden_tests=hidden_tests,
                entrypoint=entrypoint,
                timeout_seconds=timeout,
            )

        static_flags = self._detect_static_probing(source_code)
        timeout = min(max(1, timeout_seconds or self.settings.sandbox_timeout_seconds), 15)
        max_out = max(1024, self.settings.sandbox_max_output_bytes)

        all_cases = [
            {
                "name": str(c.get("name") or f"Sample {i + 1}"),
                "args": c.get("args", []),
                "expected": c.get("expected"),
                "hidden": False,
            }
            for i, c in enumerate(sample_tests)
        ] + [
            {
                "name": str(c.get("name") or f"Hidden {i + 1}"),
                "args": c.get("args", []),
                "expected": c.get("expected"),
                "hidden": True,
            }
            for i, c in enumerate(hidden_tests)
        ]

        acquired = self._sem.acquire(timeout=10)
        if not acquired:
            return SandboxRunResult(
                status="ERROR",
                exit_code=None,
                stdout="",
                stderr="Sandbox concurrency limit reached; please retry in a moment.",
                duration_ms=0,
                visible_passed=0,
                visible_total=len(sample_tests),
                hidden_passed=0,
                hidden_total=len(hidden_tests),
            )

        t0 = time.monotonic()
        tmp_dir = tempfile.mkdtemp(prefix="vtab_sbx_")
        try:
            work = Path(tmp_dir)
            (work / "solution.py").write_text(source_code, encoding="utf-8")
            (work / "cases.json").write_text(
                json.dumps({"entrypoint": entrypoint, "cases": all_cases}), encoding="utf-8"
            )
            (work / "runner.py").write_text(_RUNNER_PREAMBLE, encoding="utf-8")

            clean_env = {
                "PATH": os.environ.get("PATH", ""),
                "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""),
                "TEMP": tmp_dir,
                "TMP": tmp_dir,
                "PYTHONIOENCODING": "utf-8",
                "PYTHONDONTWRITEBYTECODE": "1",
            }

            if self.settings.sandbox_mode == "docker" and shutil.which("docker"):
                cmd = [
                    "docker", "run", "--rm",
                    "--network", "none",
                    "--read-only",
                    "--tmpfs", "/tmp:rw,noexec,nosuid,size=64m",
                    "--memory", f"{self.settings.sandbox_memory_mb}m",
                    "--cpus", "0.5",
                    "--pids-limit", "32",
                    "--user", "65534:65534",
                    "-v", f"{tmp_dir}:/workspace:rw",
                    "-w", "/workspace",
                    "python:3.12-slim",
                    "python", "-I", "/workspace/runner.py",
                ]
            else:
                cmd = [sys.executable, "-I", str(work / "runner.py")]

            proc = subprocess.Popen(
                cmd,
                cwd=tmp_dir,
                env=clean_env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            try:
                stdout, stderr = proc.communicate(timeout=timeout)
                rc = proc.returncode
            except subprocess.TimeoutExpired:
                proc.kill()
                stdout, stderr = proc.communicate()
                dur = int((time.monotonic() - t0) * 1000)
                return SandboxRunResult(
                    status="TIMEOUT",
                    exit_code=None,
                    stdout=(stdout or "")[:max_out],
                    stderr=f"Execution timed out after {timeout}s and was terminated.",
                    duration_ms=dur,
                    visible_passed=0,
                    visible_total=len(sample_tests),
                    hidden_passed=0,
                    hidden_total=len(hidden_tests),
                    security_flags=static_flags,
                )

            dur = int((time.monotonic() - t0) * 1000)
            stdout = (stdout or "")[:max_out]
            stderr = (stderr or "")[:max_out]

            res_file = work / "results.json"
            if rc != 0 or not res_file.exists():
                return SandboxRunResult(
                    status="ERROR",
                    exit_code=rc,
                    stdout=stdout,
                    stderr=stderr or "Code failed to compile or crashed during execution.",
                    duration_ms=dur,
                    visible_passed=0,
                    visible_total=len(sample_tests),
                    hidden_passed=0,
                    hidden_total=len(hidden_tests),
                    security_flags=static_flags,
                )

            parsed = json.loads(res_file.read_text(encoding="utf-8"))
            sec_flags = sorted(set(static_flags + parsed.get("security_flags", [])))
            outcomes: list[TestCaseOutcome] = []
            vis_pass = hid_pass = 0
            for item in parsed.get("results", []):
                hid = bool(item.get("hidden"))
                ok = bool(item.get("passed"))
                if hid:
                    if ok:
                        hid_pass += 1
                else:
                    if ok:
                        vis_pass += 1
                outcomes.append(
                    TestCaseOutcome(
                        case_name=str(item.get("name", "")),
                        is_hidden=hid,
                        passed=ok,
                        actual_output="" if hid else str(item.get("actual", "")),
                        error_message="" if hid else str(item.get("error", "")),
                    )
                )

            status = "BLOCKED" if any(f.endswith("_BLOCKED") for f in sec_flags) and vis_pass == 0 else "COMPLETED"
            return SandboxRunResult(
                status=status,
                exit_code=rc,
                stdout=stdout,
                stderr=stderr,
                duration_ms=dur,
                visible_passed=vis_pass,
                visible_total=len(sample_tests),
                hidden_passed=hid_pass,
                hidden_total=len(hidden_tests),
                outcomes=outcomes,
                security_flags=sec_flags,
            )
        finally:
            self._sem.release()
            shutil.rmtree(tmp_dir, ignore_errors=True)
