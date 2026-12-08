"""Structured console + file logging with standardized real-time terminal format and PII masking."""
from __future__ import annotations

import contextvars
import json
import logging
import os
import re
import sys
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

correlation_id_var: contextvars.ContextVar[str] = contextvars.ContextVar("correlation_id", default="-")
application_id_var: contextvars.ContextVar[str] = contextvars.ContextVar("application_id", default="-")
task_id_var: contextvars.ContextVar[str] = contextvars.ContextVar("task_id", default="-")
candidate_var: contextvars.ContextVar[str] = contextvars.ContextVar("candidate", default="-")

SUCCESS_LEVEL = 25
logging.addLevelName(SUCCESS_LEVEL, "SUCCESS")


def _log_success(self: logging.Logger, msg: str, *args, **kwargs) -> None:
    if self.isEnabledFor(SUCCESS_LEVEL):
        self._log(SUCCESS_LEVEL, msg, args, **kwargs)


logging.Logger.success = _log_success  # type: ignore[attr-defined]

_EMAIL_RE = re.compile(r"([A-Za-z0-9._%+-])[A-Za-z0-9._%+-]*(@[A-Za-z0-9.-]+\.[A-Za-z]{2,})")
_SECRET_RE = re.compile(r"(APPROVAL-TOKEN:\s*|token[\"'=:\s]+|key[\"'=:\s]+|password[\"'=:\s]+)([A-Za-z0-9._\-]{8,})", re.I)

_MASK_PII = True
_PID = os.getpid()


def mask(text: str) -> str:
    if not isinstance(text, str):
        text = str(text)
    text = _SECRET_RE.sub(lambda m: m.group(1) + "***", text)
    if _MASK_PII:
        text = _EMAIL_RE.sub(lambda m: m.group(1) + "***" + m.group(2), text)
    return text


@contextmanager
def log_context(
    correlation_id: str | None = None,
    application_id: str | None = None,
    task_id: str | None = None,
    candidate: str | None = None,
):
    tokens = []
    if correlation_id:
        tokens.append((correlation_id_var, correlation_id_var.set(correlation_id)))
    if application_id:
        tokens.append((application_id_var, application_id_var.set(application_id)))
    if task_id:
        tokens.append((task_id_var, task_id_var.set(str(task_id))))
    if candidate:
        tokens.append((candidate_var, candidate_var.set(candidate)))
    try:
        yield
    finally:
        for var, tok in reversed(tokens):
            var.reset(tok)


class _ContextFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        record.correlation_id = getattr(record, "correlation_id", None) or correlation_id_var.get()
        app_id = getattr(record, "app_id", None) or application_id_var.get()
        record.application_id = app_id or "-"
        record.task_id = task_id_var.get()
        record.candidate = getattr(record, "candidate", None) or candidate_var.get() or "-"
        record.module_tag = getattr(record, "module_tag", None) or record.name.replace("vtab.", "").upper()
        record.act_status = getattr(record, "act_status", None) or (
            "FAILED" if record.levelno >= logging.ERROR else ("WARNING" if record.levelno == logging.WARNING else "INFO")
        )
        record.duration_ms = getattr(record, "duration_ms", None)
        return True


class _PrettyFormatter(logging.Formatter):
    COLORS = {
        "DEBUG": "\033[37m",
        "INFO": "\033[36m",
        "SUCCESS": "\033[32m",
        "WARNING": "\033[33m",
        "ERROR": "\033[31m",
        "CRITICAL": "\033[41m",
    }

    def __init__(self, color: bool):
        super().__init__()
        self.color = color

    def format(self, record: logging.LogRecord) -> str:
        ts = datetime.fromtimestamp(record.created).strftime("%Y-%m-%d %H:%M:%S")
        level = record.levelname
        level_str = f"{self.COLORS.get(level, '')}{level:<7}\033[0m" if self.color else f"{level:<7}"
        mod = f"{getattr(record, 'module_tag', 'AGENT'):<10}"[:10]
        app_id = f"{getattr(record, 'application_id', '-'):<21}"[:21]
        cand = f"{mask(str(getattr(record, 'candidate', '-')))[:18]:<18}"
        msg = mask(record.getMessage())
        status = getattr(record, "act_status", "INFO")
        dur = getattr(record, "duration_ms", None)
        dur_str = f"{dur}ms" if dur is not None else "-"
        line = f"[{ts}] | {level_str} | {mod} | {app_id} | {cand} | {msg} | {status} | {dur_str}"
        if record.exc_info:
            line += "\n" + mask(self.formatException(record.exc_info))
        return line


class _JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "ts": datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(),
            "pid": _PID,
            "level": record.levelname,
            "module": getattr(record, "module_tag", record.name),
            "application_id": getattr(record, "application_id", "-"),
            "candidate": mask(str(getattr(record, "candidate", "-"))),
            "message": mask(record.getMessage()),
            "status": getattr(record, "act_status", "INFO"),
            "duration_ms": getattr(record, "duration_ms", None),
            "correlation_id": record.correlation_id,
            "task_id": record.task_id,
        }
        if record.exc_info:
            payload["exception"] = mask(self.formatException(record.exc_info))
        return json.dumps(payload, ensure_ascii=False)


class _FlushingStreamHandler(logging.StreamHandler):
    def emit(self, record: logging.LogRecord) -> None:
        super().emit(record)
        self.flush()


def setup_logging(level: str = "INFO", fmt: str = "pretty", log_file: Path | None = None, mask_pii: bool = True) -> None:
    global _MASK_PII
    _MASK_PII = mask_pii
    root = logging.getLogger("vtab")
    root.handlers.clear()
    root.setLevel(level)
    root.propagate = False
    console = _FlushingStreamHandler(sys.stdout)
    console.addFilter(_ContextFilter())
    console.setFormatter(_JsonFormatter() if fmt == "json" else _PrettyFormatter(color=sys.stdout.isatty()))
    root.addHandler(console)
    if log_file:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        fh = logging.FileHandler(log_file, encoding="utf-8")
        fh.addFilter(_ContextFilter())
        fh.setFormatter(_JsonFormatter())
        root.addHandler(fh)
    for noisy in ("googleapiclient", "google", "urllib3", "httpx", "google_genai", "uvicorn.access"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def get_logger(name: str) -> logging.Logger:
    return logging.getLogger(f"vtab.{name}")


_ACTIVITY_LOG = get_logger("activity")


def emit_activity(
    module: str,
    activity: str,
    status: str = "SUCCESS",
    *,
    level: str = "INFO",
    app_id: str | None = None,
    candidate: str | None = None,
    duration_ms: int | None = None,
) -> None:
    """Emit a standardized real-time activity event to the terminal and shared JSON log."""
    lvl = {
        "DEBUG": logging.DEBUG,
        "INFO": logging.INFO,
        "SUCCESS": SUCCESS_LEVEL,
        "WARNING": logging.WARNING,
        "ERROR": logging.ERROR,
    }.get(level.upper(), logging.INFO)
    extra = {
        "module_tag": module.upper(),
        "app_id": app_id or application_id_var.get() or "-",
        "candidate": candidate or candidate_var.get() or "-",
        "act_status": status.upper(),
        "duration_ms": duration_ms,
    }
    _ACTIVITY_LOG.log(lvl, activity, extra=extra)


def start_cross_process_tailer(log_file: Path | None, stop_event: threading.Event) -> threading.Thread | None:
    """Tail shared agent.log to display events emitted by separate processes (e.g. web <-> worker)."""
    if not log_file or not log_file.exists():
        return None

    def _tail() -> None:
        try:
            with log_file.open("r", encoding="utf-8", errors="replace") as f:
                f.seek(0, 2)
                while not stop_event.is_set():
                    line = f.readline()
                    if not line:
                        stop_event.wait(0.3)
                        continue
                    try:
                        rec = json.loads(line)
                    except Exception:
                        continue
                    if rec.get("pid") == _PID:
                        continue
                    ts = str(rec.get("ts", ""))[11:19] or datetime.now().strftime("%H:%M:%S")
                    lvl = f"{rec.get('level', 'INFO'):<7}"
                    mod = f"{str(rec.get('module', 'EXT')):<10}"[:10]
                    app_id = f"{str(rec.get('application_id', '-')):<21}"[:21]
                    cand = f"{str(rec.get('candidate', '-'))[:18]:<18}"
                    msg = rec.get("message", "")
                    st = rec.get("status", "INFO")
                    dur = f"{rec['duration_ms']}ms" if rec.get("duration_ms") is not None else "-"
                    sys.stdout.write(f"[{ts}] | {lvl} | {mod} | {app_id} | {cand} | {msg} | {st} | {dur}\n")
                    sys.stdout.flush()
        except Exception:
            pass

    t = threading.Thread(target=_tail, name="vtab-log-tailer", daemon=True)
    t.start()
    return t
