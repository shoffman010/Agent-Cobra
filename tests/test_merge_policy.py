"""Regression tests for policy decisions and the status-publication boundary."""

import json
import re
from pathlib import Path
from unittest.mock import Mock

import pytest
from ollama import ChatResponse, Message

from agent_cobra.review.request import prepare_review
from agent_cobra.review.runner import run_prepared_review
from scripts.merge_policy import STATUS, Verdict, evaluate, publication

HEAD = "a" * 40
BASE = "b" * 40
OTHER = "c" * 40


def candidate(path="module.py", content="answer = 42"):
    return {
        "review": {
            "review": "The PR updates the answer.", "inline_findings": [],
            "merge_recommendation": "approve", "change_risk": "low", "policy_review_complete": True,
            "review_integrity": {"state": "complete", "reasons": []},
        },
        "metadata": {
            "headRefOid": HEAD, "baseRefOid": BASE, "files": [{"path": path}],
            "additions": 1, "deletions": 1,
        },
        "snapshot": {"files": {path: content}, "omitted": 0},
        "diff": f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n@@ -1 +1 @@\n-old\n+{content}\n",
        "manifest": f":100644 100644 {BASE} {HEAD} M\0{path}\0".encode(),
    }


def finding(severity):
    return {
        "path": "module.py", "line": 1, "side": "RIGHT", "severity": severity,
        "category": "bug", "confidence": 1.0, "title": "Possible defect",
        "message": "Inspect this change.", "suggestion": "",
    }


def final_verdict(**overrides):
    fields = {
        "review_result": "success", "verdict": "PASS", "head": HEAD, "base": BASE,
        "analyzed_head": HEAD, "analyzed_base": BASE, "current_head": HEAD,
        "current_base": BASE, "publication_eligible": True,
    }
    return publication(**(fields | overrides))


def test_clean_pr_passes():
    decision = evaluate(**candidate())
    assert decision.verdict is Verdict.PASS
    assert STATUS[final_verdict(verdict=decision.verdict.value)] == "success"


def test_verified_high_severity_syntax_error_blocks_despite_model_approval():
    decision = evaluate(**candidate(content="def broken(:"))
    assert decision.verdict is Verdict.BLOCK
    assert STATUS[final_verdict(verdict=decision.verdict.value)] == "failure"


def test_verified_environment_file_policy_violation_blocks():
    assert evaluate(**candidate(path="service/.env.production")).verdict is Verdict.BLOCK


def test_policy_allows_removing_prohibited_environment_file():
    data = candidate(path=".env")
    data["snapshot"]["files"].clear()
    data["metadata"]["additions"] = 0
    data["manifest"] = f":100644 000000 {BASE} {'0' * 40} D\0.env\0".encode()
    data["diff"] = "diff --git a/.env b/.env\n--- a/.env\n+++ /dev/null\n@@ -1 +0,0 @@\n-old\n"
    assert evaluate(**data).verdict is Verdict.PASS


@pytest.mark.parametrize("severity", ["critical", "high"])
def test_unverified_serious_finding_requires_human_review(severity):
    data = candidate()
    data["review"]["inline_findings"] = [finding(severity)]
    assert evaluate(**data).verdict is Verdict.NEEDS_HUMAN_REVIEW


def test_low_severity_does_not_override_a_request_for_changes():
    data = candidate()
    data["review"].update(inline_findings=[finding("low")], merge_recommendation="request_changes")
    assert evaluate(**data).verdict is Verdict.NEEDS_HUMAN_REVIEW


@pytest.mark.parametrize("review", [
    None,
    {"inline_findings": [], "policy_review_complete": True},
    {"review": "looks fine", "inline_findings": [], "policy_review_complete": False},
    {"review": "looks fine", "inline_findings": []},
    {"review": "looks fine", "inline_findings": [{"severity": "high"}], "policy_review_complete": True},
])
def test_malformed_or_incomplete_review_cannot_pass(review):
    assert evaluate(**(candidate() | {"review": review})).verdict is Verdict.NEEDS_HUMAN_REVIEW


@pytest.mark.parametrize("partial", [
    {"snapshot": {"files": {}, "omitted": 0}},
    {"snapshot": {"files": {"module.py": "answer = 42"}, "omitted": 1}},
    {"diff": "diff --git a/module.py b/module.py\nBinary files differ\n"},
    {"manifest": b""},
])
def test_incomplete_repository_evidence_cannot_pass(partial):
    assert evaluate(**(candidate() | partial)).verdict is Verdict.NEEDS_HUMAN_REVIEW


@pytest.mark.parametrize("overrides", [
    {"review_result": "timed_out"}, {"review_result": "failure"}, {"review_result": "cancelled"},
    {"review_result": "skipped"}, {"verdict": ""}, {"verdict": "success"},
    {"analyzed_head": ""}, {"analyzed_head": OTHER}, {"current_head": OTHER},
    {"current_base": OTHER}, {"analyzed_base": OTHER}, {"publication_eligible": False},
])
def test_missing_timeout_or_stale_output_cannot_publish_success(overrides):
    assert STATUS[final_verdict(**overrides)] == "error"


def test_mandatory_policy_workflow_is_independent_of_auto_merge():
    workflow = (Path(__file__).resolve().parents[1] / ".github/workflows/cobra-review.yaml").read_text()
    jobs = dict(re.findall(r"^  ([\w-]+):\n(.*?)(?=^  [\w-]+:\n|\Z)", workflow.split("\njobs:\n", 1)[1], re.M | re.S))
    assert all("COBRA_AUTO_MERGE" not in jobs[job] for job in ("policy-pending", "policy-publish"))
    assert "Evaluate mandatory merge policy" in jobs["review"].split("Evaluate auto-merge gate")[0]
    assert "COBRA_AUTO_MERGE" in jobs["merge-gate"]
    assert '"$POLICY_VERDICT" != PASS' in jobs["merge-gate"]
    assert '"$POLICY_HEAD" != "$HEAD_SHA"' in jobs["merge-gate"]


@pytest.mark.parametrize(("dependencies", "done_reason", "findings", "complete"), [
    ("", "stop", [], True),
    ("(more context omitted: size limit)\n", "stop", [], False),
    ("", "length", [], False),
    ("", "stop", [{"severity": "critical"}], False),
])
def test_runtime_reports_incomplete_review_even_if_it_can_return_a_comment(
    dependencies, done_reason, findings, complete,
):
    data = candidate()
    prepared = prepare_review({
        "diff": data["diff"], "review_format": "github_review", "policy_review": True,
        "repository": "example/project", "pr_number": 17, "files": ["module.py"],
        "snapshot": data["snapshot"], "dependencies": dependencies,
    }, "example/project")
    result = {
        "review": "Cobra review", "inline_findings": findings,
        "merge_recommendation": "approve", "change_risk": "low",
    }
    client = Mock()
    client.chat.return_value = ChatResponse(
        done_reason=done_reason, message=Message(role="assistant", content=json.dumps(result)),
    )

    response = run_prepared_review(client, "test-model", prepared)

    assert response["review"] == "Cobra review"
    assert response["policy_review_complete"] is complete


def test_truncated_file_read_records_coverage_and_holds_policy():
    data = candidate()
    data["snapshot"]["files"]["module.py"] = "answer = 42\n#" + "x" * 5000
    prepared = prepare_review({
        "diff": data["diff"], "review_format": "github_review", "policy_review": True,
        "repository": "example/project", "pr_number": 17, "files": ["module.py"],
        "snapshot": data["snapshot"], "dependencies": "",
    }, "example/project")
    tool_call = Message.ToolCall(function=Message.ToolCall.Function(
        name="read_file", arguments={"path": "module.py", "start_line": 1, "end_line": 2},
    ))
    review = json.dumps({"review": "Cobra review", "inline_findings": [], "merge_recommendation": "approve"})
    client = Mock()
    client.chat.side_effect = [
        ChatResponse(done_reason="stop", message=Message(role="assistant", tool_calls=[tool_call])),
        ChatResponse(done_reason="stop", message=Message(role="assistant", content=review)),
    ]

    result = run_prepared_review(client, "test-model", prepared)
    trace = result.pop("agent_trace")

    assert trace[0]["lines"] == [1, 1]
    assert result["policy_review_complete"] is False
    assert evaluate(**(data | {"review": result})).verdict is Verdict.NEEDS_HUMAN_REVIEW


def test_risk_opt_in_preserves_mandatory_attestation_and_optional_hold():
    data = candidate()
    prepared = prepare_review({
        "diff": data["diff"], "review_format": "github_review", "policy_review": True,
        "report_change_risk": True, "repository": "example/project", "pr_number": 17,
        "files": ["module.py"], "snapshot": data["snapshot"], "dependencies": "",
    }, "example/project")
    model_reply = {
        "review": "Cobra review", "inline_findings": [],
        "merge_recommendation": "approve", "change_risk": "high",
    }
    client = Mock()
    client.chat.return_value = ChatResponse(
        done_reason="stop", message=Message(role="assistant", content=json.dumps(model_reply)),
    )

    result = run_prepared_review(client, "test-model", prepared)
    result.pop("agent_trace")

    assert result["change_risk"] == "high"
    assert result["merge_recommendation"] == "needs_human_review"
    assert result["policy_review_complete"] is False
    assert result["review_integrity"]["reasons"] == ["approval_conflicts_with_risk"]
    assert evaluate(**(data | {"review": result})).verdict is Verdict.NEEDS_HUMAN_REVIEW
