import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts import auto_merge_gate as gate  # noqa: E402

HEAD = "a" * 40
OTHER = "b" * 40

RENAME_DIFF = """diff --git a/src/app.py b/src/app.py
index 1234567..abcdef0 100644
--- a/src/app.py
+++ b/src/app.py
@@ -1,2 +1,2 @@
-def calc(value):
+def calculate(value):
     return value + 1
"""


def response(**overrides):
    data = {
        "review": "Renames a function.",
        "inline_findings": [],
        "merge_recommendation": "approve",
        "change_risk": "low",
        "policy_review_complete": True,
        "review_integrity": {"state": "complete", "reasons": []},
    }
    data.update(overrides)
    return data


def pr_data(**overrides):
    data = {
        "headRefOid": HEAD,
        "isDraft": False,
        "labels": [],
        "additions": 1,
        "deletions": 1,
        "files": [{"path": "src/app.py", "additions": 1, "deletions": 1}],
    }
    data.update(overrides)
    return data


def snapshot(paths=("src/app.py",)):
    return {"files": {path: "def calculate(value):\n" for path in paths}, "omitted": 0}


def decide(*, cobra=None, pr=None, diff=RENAME_DIFF, snap=None, current=HEAD, **limits):
    return gate.evaluate(
        cobra_response=response() if cobra is None else cobra,
        pr_data=pr_data() if pr is None else pr,
        diff=diff,
        snapshot=snapshot() if snap is None else snap,
        current_head_sha=current,
        **limits,
    )


def failed(decision):
    return {check["name"] for check in decision["checks"] if not check["passed"]}


def test_small_approved_rename_is_eligible():
    decision = decide()

    assert decision["eligible"] is True
    assert decision["head_sha"] == HEAD
    assert failed(decision) == set()


@pytest.mark.parametrize("value", ["needs_human_review", "request_changes", "APPROVE", None])
def test_only_an_approve_recommendation_passes(value):
    cobra = response(merge_recommendation=value)
    if value is None:
        del cobra["merge_recommendation"]

    assert failed(decide(cobra=cobra)) >= {"recommendation"}


@pytest.mark.parametrize("severity", ["critical", "high", "unknown", None])
def test_blocking_or_unknown_finding_severity_blocks(severity):
    cobra = response(inline_findings=[{"severity": "low"}, {"severity": severity}])

    assert failed(decide(cobra=cobra)) == {"findings"}


def test_medium_and_low_findings_do_not_block():
    cobra = response(inline_findings=[
        {"title": "Suggestion", "category": "bug", "confidence": 0.9, "message": "Inspect this.",
         "suggestion": "", "path": "src/app.py", "line": 1, "side": side, "severity": severity}
        for side, severity in (("LEFT", "medium"), ("RIGHT", "low"))
    ])

    assert decide(cobra=cobra)["eligible"] is True


def test_changed_head_sha_blocks():
    assert failed(decide(current=OTHER)) == {"head_sha"}


@pytest.mark.parametrize("current", ["", "HEAD", "A" * 40])
def test_invalid_current_head_sha_blocks(current):
    assert failed(decide(current=current)) == {"head_sha"}


def test_invalid_analyzed_head_sha_blocks():
    decision = decide(pr=pr_data(headRefOid="not-a-sha"))

    assert decision["head_sha"] is None
    assert "head_sha" in failed(decision)


@pytest.mark.parametrize(
    ("overrides", "name"),
    [
        ({"isDraft": True}, "ready"),
        ({"isDraft": None}, "ready"),
        ({"labels": [{"name": "Cobra:No-Auto-Merge"}]}, "opt_out"),
        ({"labels": "cobra"}, "opt_out"),
    ],
)
def test_draft_or_opt_out_blocks(overrides, name):
    assert failed(decide(pr=pr_data(**overrides))) == {name}


def test_too_many_files_blocks():
    paths = [f"src/m{i}.py" for i in range(3)]
    pr = pr_data(files=[{"path": path} for path in paths])

    decision = decide(pr=pr, snap=snapshot(paths), max_files=2)

    assert failed(decision) >= {"size"}


def test_too_many_changed_lines_blocks():
    assert failed(decide(pr=pr_data(additions=150, deletions=51))) >= {"size"}


@pytest.mark.parametrize("additions", [None, -1, True, "1"])
def test_invalid_size_metadata_blocks(additions):
    assert failed(decide(pr=pr_data(additions=additions))) >= {"size"}


@pytest.mark.parametrize(
    "path",
    [
        ".github/workflows/ci.yaml",
        "scripts/deploy.py",
        "pyproject.toml",
        "uv.lock",
        ".env.example",
        "services/api/requirements-dev.txt",
        "docker/Dockerfile.prod",
        "Makefile",
        "src/agent_cobra/prompts/code_review.md",
    ],
)
def test_sensitive_paths_block(path):
    pr = pr_data(files=[{"path": path}])

    assert failed(decide(pr=pr, snap=snapshot([path]))) >= {"paths"}


def test_sensitive_path_only_named_in_diff_blocks():
    diff = RENAME_DIFF.replace("+++ b/src/app.py", "+++ b/.github/workflows/ci.yaml")

    assert failed(decide(diff=diff)) >= {"paths"}


@pytest.mark.parametrize(
    "header",
    [
        "deleted file mode 100644",
        "rename from src/old.py\nrename to src/app.py",
        "old mode 100644\nnew mode 100755",
        "new file mode 120000",
        "Binary files a/logo.png and b/logo.png differ",
    ],
)
def test_structural_diff_changes_block(header):
    diff = RENAME_DIFF.replace("index 1234567..abcdef0 100644", header)

    assert failed(decide(diff=diff)) == {"diff"}


def test_added_line_that_looks_like_a_header_does_not_block():
    diff = RENAME_DIFF.replace("+def calculate(value):", "+deleted file mode = 1")

    assert decide(diff=diff)["eligible"] is True


def test_changed_file_missing_from_snapshot_blocks():
    assert failed(decide(snap=snapshot(["src/other.py"]))) == {"snapshot"}


@pytest.mark.parametrize(
    ("risk", "detail"),
    [
        ("medium", "Cobra rated the change as medium risk."),
        ("high", "Cobra rated the change as high risk."),
        ("LOW", "Cobra returned no valid change risk."),
        (["low"], "Cobra returned no valid change risk."),
        (None, "Cobra returned no valid change risk."),
    ],
)
def test_change_risk_other_than_low_blocks(risk, detail):
    cobra = response(change_risk=risk)
    if risk is None:
        del cobra["change_risk"]  # an older server that does not send it

    decision = decide(cobra=cobra)

    assert failed(decision) >= {"change_risk"}
    assert {c["name"]: c["detail"] for c in decision["checks"]}["change_risk"] == detail


def test_low_risk_does_not_override_path_restrictions():
    pr = pr_data(files=[{"path": "scripts/auto_merge_gate.py"}])
    diff = RENAME_DIFF.replace("src/app.py", "scripts/auto_merge_gate.py")
    snap = snapshot(["scripts/auto_merge_gate.py"])

    assert failed(decide(pr=pr, diff=diff, snap=snap)) >= {"paths"}


def test_snapshot_check_does_not_claim_the_file_was_read():
    detail = {c["name"]: c["detail"] for c in decide()["checks"]}["snapshot"]
    assert "available to Cobra's tools" in detail
    assert "read" not in detail


def read(path, start, end, status="ok"):
    return {"tool": "read_file", "status": status, "path": path, "lines": [start, end]}


FOUR_LINES = {"files": {"src/app.py": "a\nb\nc\nd\n"}, "omitted": 0}


@pytest.mark.parametrize(
    ("trace", "context"),
    [
        (None, "diff; file lines unknown"),
        ("not a list", "diff; file lines unknown"),
        ([1], "diff; file lines unknown"),
        ([], "diff only"),
        ([{"tool": "grep", "status": "ok"}], "diff only"),
        ([read("src/app.py", 1, 4, status="rejected")], "diff only"),
        ([read("src/app.py", 1, 2)], "diff + 2/4 lines"),
        ([read("src/app.py", 1, 2), read("src/app.py", 2, 3)], "diff + 3/4 lines"),
        ([read("src/app.py", 3, 4), read("src/app.py", 1, 2)], "diff + full file"),
        ([read("src/app.py", 1, 200)], "diff + full file"),
        # A read that returned no line in full adds nothing.
        ([{"tool": "read_file", "status": "ok", "path": "src/app.py", "lines": None}], "diff only"),
        # Malformed or old-server entries make coverage unknown, not "diff only".
        ([read("src/app.py", 0, 4)], "diff; file lines unknown"),
        ([read("src/app.py", True, 4)], "diff; file lines unknown"),
        ([read("src/app.py", 3, 2)], "diff; file lines unknown"),
        ([{"tool": "read_file", "status": "ok", "path": "src/app.py", "lines": [1]}],
         "diff; file lines unknown"),
        ([{"tool": "read_file", "status": "ok", "path": "src/app.py"}], "diff; file lines unknown"),
        ([{"tool": "read_file", "status": "ok", "lines": [1, 4]}], "diff; file lines unknown"),
        ({"tool": "read_file"}, "diff; file lines unknown"),
    ],
)
def test_coverage_reports_context_from_the_trace(trace, context):
    decision = decide(snap=FOUR_LINES, agent_trace=trace)

    assert decision["coverage"] == [
        {"path": "src/app.py", "snapshot": "yes", "context": context, "review": "not verifiable"}
    ]
    # Coverage is informational and never changes the decision.
    assert decision["eligible"] is True


def test_overlapping_reads_are_counted_once():
    text = "".join(f"{n}\n" for n in range(1, 201))
    snap = {"files": {"src/app.py": text}}
    trace = [read("src/app.py", 1, 100), read("src/app.py", 80, 200)]

    assert gate.covered_lines([(1, 100), (80, 200)], 200) == 200
    assert gate.covered_lines([(1, 100), (20, 50), (150, 160)], 200) == 111
    assert decide(snap=snap, agent_trace=trace)["coverage"][0]["context"] == "diff + full file"


def test_coverage_for_a_file_missing_from_the_snapshot():
    decision = decide(snap=snapshot(["src/other.py"]), agent_trace=[])
    assert decision["coverage"][0]["snapshot"] == "no"
    assert decision["coverage"][0]["context"] == "diff only"


def test_summary_escapes_paths_in_the_coverage_table():
    pr = pr_data(files=[{"path": "src/a|b`<x>.py"}])
    decision = decide(pr=pr, snap={"files": {}}, agent_trace=[])
    summary = gate.summary_markdown(decision)

    assert "| `src/a b  x .py` | no | diff only | not verifiable |" in summary
    assert "does not prove" in summary


def test_invalid_top_level_inputs_raise():
    with pytest.raises(gate.GateInputError):
        decide(cobra=[])
    with pytest.raises(gate.GateInputError):
        decide(pr=[])
    with pytest.raises(gate.GateInputError):
        decide(diff="  ")


def run_cli(tmp_path, cobra_text, current=HEAD, trace_text=None):
    files = {
        "cobra.json": cobra_text,
        "pr.json": json.dumps(pr_data()),
        "pr.diff": RENAME_DIFF,
        "snapshot.json": json.dumps(snapshot()),
    }
    extra = []
    if trace_text is not None:
        if trace_text != "missing":  # "missing": pass the option, but write no file
            files["trace.json"] = trace_text
        extra = ["--agent-trace", str(tmp_path / "trace.json")]
    for name, text in files.items():
        (tmp_path / name).write_text(text, encoding="utf-8")
    result = subprocess.run(
        [
            sys.executable, "-I", str(ROOT / "scripts" / "auto_merge_gate.py"),
            "--cobra-response", str(tmp_path / "cobra.json"),
            "--pr-metadata", str(tmp_path / "pr.json"),
            "--diff", str(tmp_path / "pr.diff"),
            "--snapshot", str(tmp_path / "snapshot.json"),
            "--current-head-sha", current,
            "--output", str(tmp_path / "decision.json"),
            "--github-output", str(tmp_path / "github-output"),
            "--summary", str(tmp_path / "summary.md"),
            *extra,
        ],
        capture_output=True, text=True, check=True,
    )
    return result, (tmp_path / "github-output").read_text(encoding="utf-8")


def test_cli_writes_eligible_outputs(tmp_path):
    result, outputs = run_cli(tmp_path, json.dumps(response()))

    assert outputs == f"eligible=true\nhead_sha={HEAD}\n"
    assert "Auto-merge gate: eligible" in result.stdout
    assert "| head_sha | pass |" in (tmp_path / "summary.md").read_text(encoding="utf-8")


def test_cli_fails_closed_on_unreadable_input(tmp_path):
    result, outputs = run_cli(tmp_path, "not json")

    assert outputs == "eligible=false\n"
    assert "input error" in result.stderr
    assert json.loads((tmp_path / "decision.json").read_text())["eligible"] is False


def test_cli_reports_coverage_from_the_agent_trace(tmp_path):
    trace = json.dumps([read("src/app.py", 1, 1)])
    result, outputs = run_cli(tmp_path, json.dumps(response()), trace_text=trace)

    assert outputs == f"eligible=true\nhead_sha={HEAD}\n"
    decision = json.loads((tmp_path / "decision.json").read_text())
    assert decision["coverage"][0]["context"] == "diff + full file"
    assert "### Coverage (informational)" in (tmp_path / "summary.md").read_text()


@pytest.mark.parametrize("trace_text", ["null", "not json", '{"a": 1}', "[1]", "", "missing"])
def test_cli_unusable_trace_only_makes_coverage_unknown(tmp_path, trace_text):
    _, outputs = run_cli(tmp_path, json.dumps(response()), trace_text=trace_text)

    assert outputs == f"eligible=true\nhead_sha={HEAD}\n"
    decision = json.loads((tmp_path / "decision.json").read_text())
    assert decision["coverage"][0]["context"] == "diff; file lines unknown"
