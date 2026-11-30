"""Append-only audit trail for reviews: every model call, tool call and outcome.

Each review gets two files in the audit directory (COBRA_AUDIT_DIR, default ./audit):

    <id>.jsonl        one JSON object per line, in order: what happened
    <id>.inputs.json  the review's inputs (prompt, diff, snapshot), needed to replay it

A human can read the .jsonl to reconstruct the run, and scripts/audit_replay.py can
re-run the logged tool calls against the saved inputs to check they give the same results.

The files stay on the host (the directory is git-ignored and owner-only). They contain
the reviewed code and the prompts, but never tokens or request headers.
"""
import hashlib
import json
import os
import re
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock

AUDIT_DIR_ENV = "COBRA_AUDIT_DIR"
DEFAULT_AUDIT_DIR = "audit"
MAX_TEXT_CHARS = 20_000  # model text kept per event; tool results are already capped
_AUDIT_ID = re.compile(r"[A-Za-z0-9_-]{1,100}")


def sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def snapshot_fingerprint(files: dict[str, str]) -> str:
    """One hash for the whole snapshot, independent of dict order."""
    digest = hashlib.sha256()
    for path in sorted(files):
        digest.update(path.encode("utf-8") + b"\0" + sha256(files[path]).encode() + b"\n")
    return digest.hexdigest()


def clip(text: str | None, limit: int = MAX_TEXT_CHARS) -> str | None:
    if text is None or len(text) <= limit:
        return text
    return text[:limit] + f"\n[audit: {len(text) - limit} more characters not stored]"


def audit_directory() -> Path:
    return Path(os.getenv(AUDIT_DIR_ENV, "").strip() or DEFAULT_AUDIT_DIR)


class AuditLog:
    """Writes audit events for one review. A log without a path records nothing."""

    def __init__(self, audit_id: str | None = None, directory: Path | None = None) -> None:
        self.audit_id = audit_id
        self._events: Path | None = None
        self._inputs: Path | None = None
        self._seq = 0
        self._lock = Lock()
        if audit_id is None:
            return
        if not _AUDIT_ID.fullmatch(audit_id):
            raise ValueError("Invalid audit id")
        directory = directory if directory is not None else audit_directory()
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._events = directory / f"{audit_id}.jsonl"
        self._inputs = directory / f"{audit_id}.inputs.json"

    @property
    def enabled(self) -> bool:
        return self._events is not None

    @property
    def path(self) -> Path | None:
        return self._events

    def record(self, event: str, **fields: object) -> None:
        """Append one event. Never raises: auditing must not break a review."""
        if self._events is None:
            return
        with self._lock:
            self._seq += 1
            entry = {
                "seq": self._seq,
                "time": datetime.now(UTC).isoformat(timespec="milliseconds"),
                "event": event,
                **fields,
            }
            try:
                line = json.dumps(entry, ensure_ascii=False, default=str) + "\n"
                _append_private(self._events, line)
            except OSError:
                pass

    def save_inputs(self, inputs: dict) -> None:
        """Store what replay needs. Written once, before the review starts."""
        if self._inputs is None:
            return
        try:
            _write_private(self._inputs, json.dumps(inputs, ensure_ascii=False))
        except OSError:
            pass


NO_AUDIT = AuditLog()


def open_audit(audit_id: str) -> AuditLog:
    """The audit log for one review, or NO_AUDIT when auditing is off or unavailable.

    Auditing is on by default; set COBRA_AUDIT=0 to turn it off.
    """
    if os.getenv("COBRA_AUDIT", "1").strip() == "0":
        return NO_AUDIT
    try:
        return AuditLog(audit_id)
    except (OSError, ValueError):
        return NO_AUDIT  # a broken audit directory must not stop reviews


def _append_private(path: Path, text: str) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as handle:
        handle.write(text)
        handle.flush()


def _write_private(path: Path, text: str) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(text)


def response_stats(response: object) -> dict:
    """Token counts and timing from an Ollama chat response, when present."""
    def number(name: str) -> int | None:
        value = getattr(response, name, None)
        return value if isinstance(value, int) and not isinstance(value, bool) else None

    total_ns = number("total_duration")
    return {
        "prompt_tokens": number("prompt_eval_count"),
        "output_tokens": number("eval_count"),
        "duration_ms": round(total_ns / 1_000_000) if total_ns is not None else None,
    }


def tool_calls_of(message: object) -> list[dict]:
    calls = getattr(message, "tool_calls", None) or []
    return [
        {"name": call.function.name, "arguments": dict(call.function.arguments)
         if hasattr(call.function.arguments, "items") else call.function.arguments}
        for call in calls
    ]
