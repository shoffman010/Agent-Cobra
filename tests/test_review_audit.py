"""Tests for the review audit trail (src/agent_cobra/review/audit.py) and its replay script."""
import json
import stat
import sys
import time
from unittest.mock import Mock

import pytest
from httpx import ConnectError
from ollama import ChatResponse, Message

from agent_cobra.review.audit import NO_AUDIT, AuditLog, open_audit, sha256
from agent_cobra.review.jobs import JobControl, JobStopped, ReviewFailure, ReviewJobs
from agent_cobra.review.request import PreparedReview
from agent_cobra.review.runner import run_prepared_review
from agent_cobra.review.tools import ReviewTools
from agent_cobra.review.trust import evidence_message

FILES = {
    "src/items.py": "def load_items():\n    return None\n",
    "src/report.py": "from .items import load_items\n\nfor item in load_items():\n    print(item)\n",
}
DIFF = "diff --git a/src/items.py b/src/items.py\n@@ -2 +2 @@\n-    return []\n+    return None\n"
MESSAGES = [{"role": "system", "content": "Review."},
            {"role": "user", "content": evidence_message("pull_request", DIFF)}]


def call(name, arguments):
    return Message.ToolCall(function=Message.ToolCall.Function(name=name, arguments=arguments))


def asks(*calls, **stats):
    return ChatResponse(message=Message(role="assistant", tool_calls=list(calls)), **stats)


def says(text, **stats):
    return ChatResponse(message=Message(role="assistant", content=text), **stats)


def model(*replies):
    client = Mock()
    client.chat.side_effect = list(replies)
    return client


def review():
    return PreparedReview(MESSAGES, tools=ReviewTools(dict(FILES), DIFF, omitted=2), pr_number=7)


def events_of(log: AuditLog) -> list[dict]:
    return [json.loads(line) for line in log.path.read_text().splitlines()]


def run_audited(audit_dir, *replies, audit_id="job1"):
    log = AuditLog(audit_id, audit_dir)
    client = model(*replies)
    result = run_prepared_review(client, "test-model", review(), audit=log)
    return log, result


# --- what is recorded ------------------------------------------------------------------


def test_full_run_is_recorded_in_order(audit_dir):
    log, _ = run_audited(
        audit_dir,
        asks(call("find_callers", {"symbol": "load_items"}),
             prompt_eval_count=900, eval_count=12, total_duration=2_500_000_000),
        says("report.py loops over None.", prompt_eval_count=1000, eval_count=40),
    )

    assert [e["event"] for e in events_of(log)] == [
        "review_started", "agent_started",
        "model_request", "model_response", "tool_call",
        "model_request", "model_response",
        "agent_finished", "review_finished",
    ]
    assert [e["seq"] for e in events_of(log)] == list(range(1, 10))


def test_review_start_identifies_the_inputs(audit_dir):
    log, _ = run_audited(audit_dir, says("fine"))
    start = events_of(log)[0]
    assert start["pr_number"] == 7
    assert start["model"] == "test-model"
    assert start["agent"] is True
    assert start["snapshot_files"] == 2
    assert start["snapshot_omitted"] == 2
    assert start["diff_sha256"] == sha256(DIFF)
    assert len(start["snapshot_sha256"]) == 64


def test_model_calls_record_answers_tokens_and_time(audit_dir):
    log, _ = run_audited(
        audit_dir,
        asks(call("grep", {"text": "load_items"}),
             prompt_eval_count=900, eval_count=12, total_duration=2_500_000_000),
        says("done"),
    )
    request, response = events_of(log)[2:4]
    assert request == {**request, "event": "model_request", "round": 1, "tools_offered": True,
                       "format_enforced": False}
    assert response["tool_calls"] == [{"name": "grep", "arguments": {"text": "load_items"}}]
    assert response["prompt_tokens"] == 900
    assert response["output_tokens"] == 12
    assert response["duration_ms"] == 2500


def test_tool_calls_record_full_arguments_and_result(audit_dir):
    log, _ = run_audited(
        audit_dir, asks(call("read_file", {"path": "src/report.py", "start_line": 3})), says("done"),
    )
    tool = next(e for e in events_of(log) if e["event"] == "tool_call")
    assert tool["arguments"] == {"path": "src/report.py", "start_line": 3}
    assert tool["status"] == "ok"
    assert "3: for item in load_items():" in tool["result"]
    assert tool["result_sha256"] == sha256(tool["result"])


def test_rejected_and_repeated_calls_are_recorded(audit_dir, capsys):
    from scripts.audit_replay import replay

    log, _ = run_audited(
        audit_dir,
        asks(call("read_file", {"path": "../secret"}), call("list_files", {}), call("list_files", {})),
        says("done"),
    )
    events = events_of(log)
    calls = [event for event in events if event["event"] == "tool_call"]
    assert [event["status"] for event in calls] == ["rejected", "ok", "repeated"]
    assert calls[0]["arguments"] == {}
    assert calls[0]["security_code"]
    assert replay(log.path, events)
    assert "rejected: not a tool run" in capsys.readouterr().out


def test_loop_stop_reason_is_recorded(audit_dir):
    stuck = asks(call("list_files", {}))
    log = AuditLog("limits", audit_dir)
    client = model(stuck, stuck, says("final"))
    from agent_cobra.review.agent import AgentLimits, run_agent_review
    run_agent_review(client, "m", MESSAGES, ReviewTools(dict(FILES), DIFF),
                     limits=AgentLimits(max_rounds=2), audit=log)
    stops = [e["reason"] for e in events_of(log) if e["event"] == "loop_stopped"]
    assert stops == ["round limit reached"]
    final = [e for e in events_of(log) if e["event"] == "model_request"][-1]
    assert final["round"] == "final" and final["tools_offered"] is False


def test_final_result_is_recorded_without_the_trace(audit_dir):
    log, result = run_audited(audit_dir, asks(call("list_files", {})), says("Looks fine."))
    finished = events_of(log)[-1]
    assert finished["event"] == "review_finished"
    assert finished["result"] == {"review": "Looks fine."}
    assert "agent_trace" in result  # still returned to the caller


def test_long_model_text_is_clipped(audit_dir):
    log, _ = run_audited(audit_dir, says("x" * 30_000))
    response = next(e for e in events_of(log) if e["event"] == "model_response")
    assert len(response["content"]) < 21_000
    assert response["content"].endswith("more characters not stored]")


# --- how reviews end ---------------------------------------------------------------------


def test_model_failure_is_recorded(audit_dir):
    log = AuditLog("fail", audit_dir)
    client = Mock()
    client.chat.side_effect = ConnectError("down")
    with pytest.raises(ReviewFailure):
        run_prepared_review(client, "m", review(), audit=log)
    assert [e["event"] for e in events_of(log)][-2:] == ["model_error", "review_failed"]
    assert events_of(log)[-1]["error"] == "Ollama request failed"


def test_kill_switch_cancellation_is_recorded(audit_dir):
    log = AuditLog("killed", audit_dir)
    control = JobControl(time.monotonic() + 60)

    def first_reply(**_):
        control.cancelled.set()  # the operator presses kill while the model is answering
        return asks(call("list_files", {}))

    client = Mock()
    client.chat.side_effect = first_reply
    with pytest.raises(JobStopped):
        run_prepared_review(client, "m", review(), control, audit=log)
    events = events_of(log)
    assert events[-1] == {**events[-1], "event": "review_cancelled"}
    assert not any(e["event"] == "tool_call" for e in events)  # pending tool call not run


# --- storage and safety -------------------------------------------------------------------


def test_inputs_are_saved_for_replay(audit_dir):
    log, _ = run_audited(audit_dir, says("fine"))
    inputs = json.loads(log.path.with_name("job1.inputs.json").read_text())
    assert inputs["model"] == "test-model"
    assert inputs["messages"] == MESSAGES
    assert inputs["diff"] == DIFF
    assert inputs["snapshot"] == {"files": FILES, "omitted": 2}


def test_audit_files_are_private(audit_dir):
    run_audited(audit_dir, says("fine"))
    assert stat.S_IMODE(audit_dir.stat().st_mode) == 0o700
    for path in audit_dir.iterdir():
        assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_audit_can_be_turned_off(audit_dir, monkeypatch):
    monkeypatch.setenv("COBRA_AUDIT", "0")
    assert open_audit("job2") is NO_AUDIT
    run_prepared_review(model(says("fine")), "m", review(), audit=open_audit("job2"))
    assert not audit_dir.exists()


@pytest.mark.parametrize("bad_id", ["../escape", "a/b", "", "x" * 101, "job id"])
def test_audit_ids_cannot_escape_the_directory(audit_dir, bad_id):
    with pytest.raises(ValueError):
        AuditLog(bad_id, audit_dir)
    assert open_audit(bad_id) is NO_AUDIT


def test_disabled_log_records_nothing():
    NO_AUDIT.record("anything", value=1)
    NO_AUDIT.save_inputs({"x": 1})
    assert NO_AUDIT.path is None and not NO_AUDIT.enabled


def test_api_review_writes_an_audit_without_the_token(audit_dir, monkeypatch, post_json):
    from agent_cobra import api
    monkeypatch.setenv("OLLAMA_MODEL", "test-model")
    monkeypatch.setenv("COBRA_TOKEN", "secret-review-token-123")
    monkeypatch.delenv("COBRA_CHAT_TOKEN", raising=False)
    monkeypatch.delenv("COBRA_REPO", raising=False)
    client = model(asks(call("list_files", {})), says("Fine."))
    monkeypatch.setattr(api, "ollama_client", lambda **_: client)

    status, _ = post_json("/review", "secret-review-token-123",
                          {"diff": DIFF, "snapshot": {"files": FILES}})

    assert status == 200
    written = list(audit_dir.iterdir())
    assert {p.suffix for p in written} == {".jsonl", ".json"}
    for path in written:
        assert "secret-review-token-123" not in path.read_text()


def test_background_jobs_pass_their_id_for_the_audit_file():
    jobs = ReviewJobs()
    try:
        job_id = jobs.submit(lambda control: {"seen": control.job_id})
        for _ in range(100):
            status = jobs.status(job_id)
            if status["status"] == "succeeded":
                break
            time.sleep(0.01)
        assert status["result"] == {"seen": job_id}
    finally:
        jobs.close()


# --- the audit_replay script ---------------------------------------------------------------


def run_script(monkeypatch, capsys, *args):
    from scripts import audit_replay
    monkeypatch.setattr(sys, "argv", ["audit_replay", *args])
    code = 0
    try:
        audit_replay.main()
    except SystemExit as exit_:
        code = exit_.code if isinstance(exit_.code, int) else 1
    return code, capsys.readouterr().out


def test_replay_reproduces_every_tool_result(audit_dir, monkeypatch, capsys):
    run_audited(
        audit_dir,
        asks(call("find_callers", {"symbol": "load_items"}), call("read_file", {"path": "../x"})),
        asks(call("find_callers", {"symbol": "load_items"})),
        says("done"),
    )
    code, out = run_script(monkeypatch, capsys, "--job", "job1", "--replay")
    assert code == 0
    assert "2 of 3 match" not in out
    assert "repeated: not a tool run" in out
    assert out.strip().endswith("3 of 3 match the recorded results")


def test_replay_detects_a_changed_snapshot(audit_dir, monkeypatch, capsys):
    run_audited(audit_dir, asks(call("find_callers", {"symbol": "load_items"})), says("done"))
    inputs_path = audit_dir / "job1.inputs.json"
    inputs = json.loads(inputs_path.read_text())
    inputs["snapshot"]["files"]["src/report.py"] = "load_items()\n"  # someone edited the inputs
    inputs_path.write_text(json.dumps(inputs))

    code, out = run_script(monkeypatch, capsys, "--job", "job1", "--replay")

    assert code == 1
    assert "DIFF" in out and "1 differ" in out


def test_timeline_shows_steps_and_model_use(audit_dir, monkeypatch, capsys):
    run_audited(
        audit_dir,
        asks(call("grep", {"text": "load_items"}), prompt_eval_count=900, eval_count=12,
             total_duration=2_000_000_000),
        says("report.py loops over None.", prompt_eval_count=1000, eval_count=40,
             total_duration=3_000_000_000),
    )
    code, out = run_script(monkeypatch, capsys, "--job", "job")  # a unique prefix is enough

    assert code == 0
    assert "review_started" in out and "PR #7" in out
    assert 'grep {"text": "load_items"} -> ok' in out
    assert "text: report.py loops over None." in out
    assert "Model use: 1900 tokens in, 52 tokens out, 5.0 s of model time" in out


def test_listing_and_unknown_jobs(audit_dir, monkeypatch, capsys):
    run_audited(audit_dir, says("fine"), audit_id="aaa111")
    code, out = run_script(monkeypatch, capsys)
    assert code == 0 and "aaa111" in out and "PR #7" in out and "finished" in out

    code, out = run_script(monkeypatch, capsys, "--job", "zzz")
    assert code == 1
