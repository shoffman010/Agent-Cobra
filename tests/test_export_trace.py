"""Tests for exporting audit runs into traces/ (scripts/export_trace.py)."""
import json
import sys

import pytest

from agent_cobra.review.audit import AuditLog
from scripts import export_trace

START = {"event": "review_started", "pr_number": 12, "model": "qwen3-coder:30b", "agent": True,
         "changed_files": ["src/chat.py"], "diff_sha256": "d" * 64, "snapshot_files": 39,
         "snapshot_omitted": 0}
REQUEST = {"event": "model_request", "round": 1, "messages": 2, "tools_offered": True,
           "format_enforced": False}
RESPONSE = {"event": "model_response", "round": 1, "content": "Check the callers.",
            "thinking": None, "tool_calls": [{"name": "grep", "arguments": {"text": "LIMIT"}}],
            "prompt_tokens": 5000, "output_tokens": 30, "duration_ms": 4000}
TOOL = {"event": "tool_call", "round": 1, "tool": "grep", "arguments": {"text": "LIMIT"},
        "status": "ok", "result": "src/api.py:70: if n <= LIMIT:", "result_sha256": "x"}
FINISHED = {"event": "review_finished", "result": {
    "review": "LIMIT = 0 rejects every request.",
    "inline_findings": [{"path": "src/chat.py", "line": 9, "severity": "high",
                         "title": "Limit of 0 rejects all requests"}]}}


def write_audit(directory, job, events):
    log = AuditLog(job, directory)
    for event in events:
        fields = {k: v for k, v in event.items() if k != "event"}
        log.record(event["event"], **fields)
    return log.path


def export(monkeypatch, capsys, audit_dir, out, *args):
    monkeypatch.setattr(sys, "argv", ["export_trace", "--audit-dir", str(audit_dir),
                                      "--out", str(out), *args])
    code, message = 0, ""
    try:
        export_trace.main()
    except SystemExit as exit_:
        # SystemExit("text") prints the text and exits 1 when run for real.
        code = exit_.code if isinstance(exit_.code, int) else 1
        message = exit_.code if isinstance(exit_.code, str) else ""
    captured = capsys.readouterr()
    return code, captured.out + captured.err + message


@pytest.fixture
def out(tmp_path):
    return tmp_path / "traces"


def test_export_writes_exact_events_readable_trace_and_index(audit_dir, out, monkeypatch, capsys):
    source = write_audit(audit_dir, "abc123", [START, REQUEST, RESPONSE, TOOL, FINISHED])

    code, printed = export(monkeypatch, capsys, audit_dir, out, "--job", "abc", "--name", "tool-demo")

    assert code == 0, printed
    assert (out / "tool-demo.jsonl").read_text() == source.read_text()  # byte-for-byte copy
    readable = (out / "tool-demo.md").read_text()
    assert readable.startswith("# Trace: tool-demo")
    assert "| PR | #12 |" in readable
    assert "| Outcome | **finished** |" in readable
    assert "| Model calls / tool calls | 1 / 1 |" in readable
    assert "| Tokens in / out | 5000 / 30 |" in readable
    assert "Check the callers." in readable                     # model text
    assert "src/api.py:70: if n <= LIMIT:" in readable          # full tool result
    assert "LIMIT = 0 rejects every request." in readable       # final review
    assert "- `src/chat.py:9` [high] Limit of 0 rejects all requests" in readable
    index = (out / "README.md").read_text()
    assert "| [tool-demo](tool-demo.md) | #12 | `qwen3-coder:30b` | finished | 1 |" in index


def test_index_lists_every_trace(audit_dir, out, monkeypatch, capsys):
    write_audit(audit_dir, "run1", [START, FINISHED])
    write_audit(audit_dir, "run2", [START, {"event": "review_cancelled", "reason": "kill switch"}])
    export(monkeypatch, capsys, audit_dir, out, "--job", "run1", "--name", "normal-run")
    export(monkeypatch, capsys, audit_dir, out, "--job", "run2", "--name", "killed-run")
    index = (out / "README.md").read_text()
    assert "[normal-run](normal-run.md)" in index and "| finished |" in index
    assert "[killed-run](killed-run.md)" in index and "| cancelled |" in index


def test_default_name_is_the_job_id(audit_dir, out, monkeypatch, capsys):
    write_audit(audit_dir, "demo-20261130-150000", [START, FINISHED])
    code, _ = export(monkeypatch, capsys, audit_dir, out, "--job", "demo-2026")
    assert code == 0
    assert (out / "demo-20261130-150000.md").exists()


@pytest.mark.parametrize(
    ("secret", "message"),
    [
        ("ghp_" + "a" * 36, "a GitHub token"),
        ("github_pat_" + "b" * 50, "a GitHub token"),
        ("AKIA" + "C" * 16, "an AWS access key"),
        ("-----BEGIN RSA PRIVATE KEY-----", "a private key"),
        ("Authorization: Bearer " + "z" * 30, "a bearer token"),
    ],
)
def test_runs_containing_secrets_are_not_exported(audit_dir, out, monkeypatch, capsys, secret, message):
    leaky = {**TOOL, "result": f"config = '{secret}'"}
    write_audit(audit_dir, "leak", [START, TOOL, leaky, FINISHED])

    code, printed = export(monkeypatch, capsys, audit_dir, out, "--job", "leak", "--name", "x")

    assert code == 1
    assert f"contains {message}" in printed
    assert secret not in printed  # the error names the kind of secret, never the value
    assert not out.exists()


def test_the_hosts_own_token_is_never_exported(audit_dir, out, monkeypatch, capsys):
    monkeypatch.setenv("COBRA_TOKEN", "host-review-token-4242")
    write_audit(audit_dir, "tok", [START, {**TOOL, "result": "host-review-token-4242"}, FINISHED])
    code, printed = export(monkeypatch, capsys, audit_dir, out, "--job", "tok", "--name", "x")
    assert code == 1
    assert "contains the value of COBRA_TOKEN" in printed
    assert "host-review-token-4242" not in printed


@pytest.mark.parametrize(
    ("events", "message"),
    [
        ([REQUEST, FINISHED], "start (review_started) is missing"),
        ([START, REQUEST, RESPONSE], "has no end yet"),
    ],
)
def test_incomplete_runs_are_not_exported(audit_dir, out, monkeypatch, capsys, events, message):
    write_audit(audit_dir, "partial", events)
    code, printed = export(monkeypatch, capsys, audit_dir, out, "--job", "partial", "--name", "x")
    assert code == 1
    assert message in printed
    assert not out.exists()


@pytest.mark.parametrize("bad_name", ["Tool Demo", "../escape", "a/b", "-start", "x" * 61])
def test_trace_names_are_safe(audit_dir, out, monkeypatch, capsys, bad_name):
    write_audit(audit_dir, "ok", [START, FINISHED])
    code, printed = export(monkeypatch, capsys, audit_dir, out, "--job", "ok", f"--name={bad_name}")
    assert code == 1 and "NAME must be" in printed
    assert not out.exists()


def test_code_with_backticks_cannot_break_the_markdown(audit_dir, out, monkeypatch, capsys):
    tricky = {**TOOL, "result": 'doc = """\n```\nnot the end\n```\n"""'}
    write_audit(audit_dir, "ticks", [START, tricky, FINISHED])
    export(monkeypatch, capsys, audit_dir, out, "--job", "ticks", "--name", "ticks")
    readable = (out / "ticks.md").read_text()
    assert '````\ndoc = """\n```\nnot the end\n```\n"""\n````' in readable


def test_exported_jsonl_is_valid_and_complete(audit_dir, out, monkeypatch, capsys):
    write_audit(audit_dir, "full", [START, REQUEST, RESPONSE, TOOL, FINISHED])
    export(monkeypatch, capsys, audit_dir, out, "--job", "full", "--name", "full")
    events = [json.loads(line) for line in (out / "full.jsonl").read_text().splitlines()]
    assert [e["event"] for e in events] == [
        "review_started", "model_request", "model_response", "tool_call", "review_finished"]
    assert [e["seq"] for e in events] == [1, 2, 3, 4, 5]
