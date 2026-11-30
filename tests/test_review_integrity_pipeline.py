"""Exercise model output through the queue, Actions client, publishing and both gates."""

import io
import json
from argparse import Namespace
from threading import Event
from unittest.mock import Mock

import pytest
from ollama import ChatResponse, Message

from agent_cobra.review.jobs import ReviewJobs
from agent_cobra.review.request import prepare_review
from agent_cobra.review.runner import run_prepared_review
from scripts import auto_merge_gate, merge_policy, request_review
from scripts.prepare_github_review import prepare_from_files

HEAD = "a" * 40
BASE = "b" * 40
PATH = "src/answer.py"
DIFF = f"diff --git a/{PATH} b/{PATH}\n--- a/{PATH}\n+++ b/{PATH}\n@@ -1 +1 @@\n-answer = 1\n+answer = 42\n"
SNAPSHOT = {"files": {PATH: "answer = 42\n"}, "omitted": 0}
TOKEN = "review-test-token"
CLEAN = {
    "review": "The change updates the answer.",
    "inline_findings": [],
    "merge_recommendation": "approve",
    "change_risk": "low",
}


def finding(**updates):
    return {
        "path": PATH, "line_ref": "R1", "title": "Check this", "category": "bug",
        "severity": "low", "confidence": 0.95, "message": "Inspect the answer.",
        "suggestion": "", **updates,
    }


def reply(content, reason="stop", **kwargs):
    return ChatResponse(
        done_reason=reason, done=True,
        message=Message(role="assistant", content=content, **kwargs),
    )


def run_pipeline(monkeypatch, tmp_path, *, model_reply, request_changes=None, backend_down=False,
                 alter_response=None):
    meta = {
        "headRefOid": HEAD, "baseRefOid": BASE, "files": [{"path": PATH}],
        "isDraft": False, "labels": [], "additions": 1, "deletions": 1,
    }
    submitted = {
        "diff": DIFF, "snapshot": SNAPSHOT, "dependencies": "", "files": [PATH],
        "repository": "example/project", "pr_number": 2, "review_format": "github_review",
        "report_change_risk": True, "policy_review": True, **(request_changes or {}),
    }
    if submitted["snapshot"] is None:
        del submitted["snapshot"]
    jobs = ReviewJobs()
    client = Mock()
    if isinstance(model_reply, (Exception, list)):
        client.chat.side_effect = model_reply
    else:
        client.chat.return_value = model_reply
    transports = []

    def transport(_url, token, method, path, _expected, body=None):
        assert token == TOKEN
        transports.append(method)
        if backend_down:
            raise ConnectionError("private connection detail")
        if method == "POST":
            prepared = prepare_review(json.loads(body), "example/project")
            return {"job_id": jobs.submit(lambda control: run_prepared_review(client, "test", prepared, control))}
        assert method == "GET"
        state = jobs.status(path.rsplit("/", 1)[-1])
        if alter_response is not None and state.get("status") == "succeeded":
            alter_response(state["result"])
        return state

    monkeypatch.setattr(request_review, "send_request", transport)
    monkeypatch.setattr(request_review, "sleep", lambda _: Event().wait(0.002))
    monkeypatch.setenv("COBRA_TOKEN", TOKEN)
    monkeypatch.setattr(request_review.sys, "argv", ["request_review.py", "--github-review"])
    monkeypatch.setattr(request_review.sys, "stdin", io.StringIO(json.dumps(submitted)))
    output = io.StringIO()
    try:
        with monkeypatch.context() as cli:
            cli.setattr(request_review.sys, "stdout", output)
            request_review.main()
    finally:
        jobs.close()
    result = json.loads(output.getvalue())

    # The workflow preserves integrity metadata and separates only the existing trace.
    trace = result.get("agent_trace")
    review = {key: value for key, value in result.items() if key != "agent_trace"}
    publication_input = tmp_path / "review.json"
    metadata = tmp_path / "pr.json"
    diff = tmp_path / "pr.diff"
    snapshot = tmp_path / "snapshot.json"
    manifest = tmp_path / "pr.manifest"
    comment = tmp_path / "comment.json"
    github_output = tmp_path / "policy-output"
    summary = tmp_path / "summary"
    publication_input.write_text(json.dumps(review), encoding="utf-8")
    metadata.write_text(json.dumps(meta), encoding="utf-8")
    diff.write_text(DIFF, encoding="utf-8")
    snapshot.write_text(json.dumps(submitted.get("snapshot")), encoding="utf-8")
    manifest.write_bytes(f":100644 100644 {BASE} {HEAD} M\0{PATH}\0".encode())

    warnings = prepare_from_files(publication_input, metadata, diff, comment)
    merge_policy.evaluate_files(Namespace(
        review=publication_input, metadata=metadata, snapshot=snapshot, diff=diff,
        manifest=manifest, github_output=github_output, summary=summary,
    ))
    outputs = dict(line.split("=", 1) for line in github_output.read_text().splitlines())
    verdict = merge_policy.publication(
        review_result="success", verdict=outputs["verdict"], head=HEAD, base=BASE,
        analyzed_head=outputs["analyzed_head"], analyzed_base=outputs["analyzed_base"],
        current_head=HEAD, current_base=BASE, publication_eligible=True,
    )
    gate = auto_merge_gate.evaluate_files(
        cobra_response_path=publication_input, pr_metadata_path=metadata,
        diff_path=diff, snapshot_path=snapshot, current_head_sha=HEAD,
    )
    published = json.loads(comment.read_text())
    assert published["event"] == "COMMENT"
    assert published["commit_id"] == HEAD
    assert transports.count("POST") == 1
    return result, published, warnings, verdict, gate, trace


@pytest.mark.parametrize(("output", "code"), [
    ("invalid", "invalid_model_json"),
    ('{"review":"truncated", "inline_findings": [', "invalid_model_json"),
    ('{"review":"first","review":"second","inline_findings":[]}', "duplicate_json_key"),
    ('{"review":"missing findings"}', "invalid_model_schema"),
    (json.dumps(CLEAN | {"unknown": True}), "invalid_model_schema"),
    ("", "empty_model_output"),
    ("   ", "empty_model_output"),
    (json.dumps(CLEAN | {"inline_findings": [finding(confidence=float("nan"))]}), "non_finite_json_number"),
    (json.dumps(CLEAN | {"inline_findings": [finding(confidence=float("inf"))]}), "non_finite_json_number"),
    (json.dumps(CLEAN | {"inline_findings": [finding(confidence=float("inf"))]}).replace("Infinity", "1e999"),
     "non_finite_json_number"),
])
def test_invalid_model_output_is_published_only_as_a_hold(monkeypatch, tmp_path, output, code):
    result, comment, _, verdict, gate, _ = run_pipeline(monkeypatch, tmp_path, model_reply=reply(output))
    assert result["review_integrity"]["state"] == "invalid"
    assert code in result["review_integrity"]["reasons"]
    assert not comment["comments"]
    assert "Human review required" in comment["body"]
    assert verdict is merge_policy.Verdict.NEEDS_HUMAN_REVIEW
    assert gate["eligible"] is False


@pytest.mark.parametrize(("bad_finding", "code"), [
    (finding(severity="emergency"), "invalid_finding_schema"),
    (finding(confidence=True), "invalid_finding_schema"),
    (finding(confidence=1.001), "invalid_finding_schema"),
    (finding(confidence=-0.001), "invalid_finding_schema"),
    (finding(confidence="0.9"), "invalid_finding_schema"),
    (finding(unexpected="value"), "invalid_finding_schema"),
    (finding(path="fabricated.py"), "invalid_finding_path"),
    (finding(line_ref="R999"), "invalid_finding_coordinate"),
    (finding(line_ref="R0"), "invalid_finding_coordinate"),
])
def test_valid_sibling_survives_invalid_finding_and_approval(monkeypatch, tmp_path, bad_finding, code):
    response = CLEAN | {"inline_findings": [finding(line_ref="L1"), bad_finding]}
    result, comment, _, verdict, gate, _ = run_pipeline(
        monkeypatch, tmp_path, model_reply=reply(json.dumps(response)),
    )
    assert result["review_integrity"] == {"state": "degraded", "reasons": [code]}
    assert result["merge_recommendation"] == "needs_human_review"
    assert [(item["path"], item["side"]) for item in comment["comments"]] == [(PATH, "LEFT")]
    assert verdict is merge_policy.Verdict.NEEDS_HUMAN_REVIEW
    assert not gate["eligible"]


@pytest.mark.parametrize(("updates", "state", "verdict", "eligible"), [
    ({}, "complete", merge_policy.Verdict.PASS, True),
    ({"merge_recommendation": "request_changes", "inline_findings": [finding(severity="high")]},
     "complete", merge_policy.Verdict.NEEDS_HUMAN_REVIEW, False),
    ({"inline_findings": [finding(severity="critical")]},
     "degraded", merge_policy.Verdict.NEEDS_HUMAN_REVIEW, False),
    ({"inline_findings": [finding(), finding(severity="critical")]},
     "degraded", merge_policy.Verdict.NEEDS_HUMAN_REVIEW, False),
    ({"merge_recommendation": None}, "degraded", merge_policy.Verdict.NEEDS_HUMAN_REVIEW, False),
    ({"change_risk": None}, "degraded", merge_policy.Verdict.NEEDS_HUMAN_REVIEW, False),
])
def test_publication_and_merge_authorization_are_independent(
    monkeypatch, tmp_path, updates, state, verdict, eligible,
):
    model = CLEAN | updates
    if updates.get("merge_recommendation", "") is None:
        del model["merge_recommendation"]
    result, comment, _, published, gate, _ = run_pipeline(
        monkeypatch, tmp_path, model_reply=reply(json.dumps(model)),
    )
    assert result["review_integrity"]["state"] == state
    assert published is verdict
    assert gate["eligible"] is eligible
    if updates.get("inline_findings"):
        assert len(comment["comments"]) == 1
        assert "LOW" not in comment["comments"][0]["body"]


@pytest.mark.parametrize(("changes", "reason", "code"), [
    ({"snapshot": None}, "stop", "missing_snapshot"),
    ({"snapshot": {"files": {}, "omitted": 0}}, "stop", "changed_file_missing_from_snapshot"),
    ({"snapshot": {"files": SNAPSHOT["files"]}}, "stop", "snapshot_coverage_incomplete"),
    ({"snapshot": {"files": SNAPSHOT["files"], "omitted": 1}}, "stop", "snapshot_coverage_incomplete"),
    ({"dependencies": None}, "stop", "dependency_context_incomplete"),
    ({}, "length", "model_output_truncated"),
    ({}, None, "model_completion_unconfirmed"),
])
def test_incomplete_execution_with_valid_json_cannot_authorize(monkeypatch, tmp_path, changes, reason, code):
    result, _, _, verdict, gate, _ = run_pipeline(
        monkeypatch, tmp_path, model_reply=reply(json.dumps(CLEAN), reason), request_changes=changes,
    )
    assert result["review_integrity"]["state"] == "degraded"
    assert code in result["review_integrity"]["reasons"]
    assert verdict is merge_policy.Verdict.NEEDS_HUMAN_REVIEW
    assert not gate["eligible"]


def test_rejected_tool_call_survives_in_trace_but_blocks_authorization(monkeypatch, tmp_path):
    call = Message.ToolCall(function=Message.ToolCall.Function(
        name="read_file", arguments={"path": "missing.py"},
    ))
    result, _, _, verdict, gate, trace = run_pipeline(
        monkeypatch, tmp_path, model_reply=[reply("", tool_calls=[call]), reply(json.dumps(CLEAN))],
    )
    assert result["review_integrity"]["state"] == "degraded"
    assert "tool_call_rejected" in result["review_integrity"]["reasons"]
    assert trace[0]["status"] == "rejected"
    assert "security_code" in trace[0]
    assert verdict is merge_policy.Verdict.NEEDS_HUMAN_REVIEW
    assert not gate["eligible"]


@pytest.mark.parametrize("backend_down", [False, True])
def test_model_or_backend_unavailable_becomes_structured_failure(monkeypatch, tmp_path, backend_down):
    result, comment, _, verdict, gate, _ = run_pipeline(
        monkeypatch, tmp_path, model_reply=ConnectionError("private model detail"), backend_down=backend_down,
    )
    code = "backend_unavailable" if backend_down else "backend_or_model_failure"
    assert result["review_integrity"] == {"state": "failed", "reasons": [code]}
    assert "private" not in comment["body"]
    assert verdict is merge_policy.Verdict.NEEDS_HUMAN_REVIEW
    assert not gate["eligible"]


def test_publisher_discards_a_host_fabricated_coordinate_and_both_gates_hold(monkeypatch, tmp_path):
    def fabricate(result):
        result["inline_findings"][0]["line"] = 9000

    result, comment, warnings, verdict, gate, _ = run_pipeline(
        monkeypatch, tmp_path,
        model_reply=reply(json.dumps(CLEAN | {"inline_findings": [finding()]})),
        alter_response=fabricate,
    )
    assert result["review_integrity"]["state"] == "complete"
    assert warnings
    assert "publication_discarded_findings" in comment["body"]
    assert not comment["comments"]
    assert verdict is merge_policy.Verdict.NEEDS_HUMAN_REVIEW
    assert not gate["eligible"]


def test_old_backend_cannot_authorize_merging(monkeypatch, tmp_path):
    result, comment, _, verdict, gate, _ = run_pipeline(
        monkeypatch, tmp_path, model_reply=reply(json.dumps(CLEAN)),
        alter_response=lambda data: data.pop("review_integrity"),
    )
    assert "missing_or_invalid_integrity" in result["review_integrity"]["reasons"]
    assert "Human review required" in comment["body"]
    assert verdict is merge_policy.Verdict.NEEDS_HUMAN_REVIEW
    assert not gate["eligible"]


def test_missing_trace_cannot_authorize_a_claimed_complete_review(monkeypatch, tmp_path):
    result, _, _, verdict, gate, _ = run_pipeline(
        monkeypatch, tmp_path, model_reply=reply(json.dumps(CLEAN)),
        alter_response=lambda data: data.pop("agent_trace"),
    )
    assert "missing_or_incomplete_tool_trace" in result["review_integrity"]["reasons"]
    assert verdict is merge_policy.Verdict.NEEDS_HUMAN_REVIEW
    assert not gate["eligible"]


def test_model_repair_remains_degraded_after_returning_valid_json(monkeypatch, tmp_path):
    result, _, _, verdict, gate, _ = run_pipeline(
        monkeypatch, tmp_path, model_reply=[reply("incomplete JSON"), reply(json.dumps(CLEAN))],
    )
    assert "model_output_required_repair" in result["review_integrity"]["reasons"]
    assert result["merge_recommendation"] == "needs_human_review"
    assert verdict is merge_policy.Verdict.NEEDS_HUMAN_REVIEW
    assert not gate["eligible"]
