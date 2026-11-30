#!/usr/bin/env python3
"""Decide whether a reviewed PR may be queued for GitHub auto-merge.

The model's merge_recommendation is advisory. This script makes the decision
from conditions that can be checked without trusting the model:

1. Cobra recommended "approve".
2. Cobra reported no critical or high finding.
3. The change is small and avoids files or diff features that need a human.
4. The analyzed head SHA is still the PR's current head SHA.

The workflow separately requires a published mandatory policy PASS for this head.
GitHub enforces the repository’s required checks and branch protection.
This script uses only the standard library, makes no network requests and never
receives a GitHub token. Any invalid input makes the PR ineligible.
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import re
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

SHA_RE = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
APPROVE = "approve"
BLOCKING_SEVERITIES = {"critical", "high"}
KNOWN_SEVERITIES = {"critical", "high", "medium", "low"}
OPT_OUT_LABEL = "cobra:no-auto-merge"
DEFAULT_MAX_FILES = 10
DEFAULT_MAX_CHANGED_LINES = 200

# Changes to these paths affect CI, dependencies, configuration or the agent
# itself. They always need a human, however small they are.
SENSITIVE_PREFIXES = (
    ".github/",
    "scripts/",
    "src/agent_cobra/prompts/",
)
SENSITIVE_NAMES = (
    "Makefile",
    "cobra.ps1",
    "pyproject.toml",
    "setup.py",
    "setup.cfg",
    "package.json",
    ".gitleaks.toml",
    ".pre-commit-config.yaml",
    ".gitignore",
    ".gitattributes",
    ".gitmodules",
    ".python-version",
    "CODEOWNERS",
    "SAFETY.md",
    "AGENTS.md",
    "CLAUDE.md",
)
SENSITIVE_NAME_PATTERNS = (
    "*.lock",
    "*-lock.json",
    "*-lock.yaml",
    ".env*",
    "requirements*.txt",
    "Dockerfile*",
)
# Diff header lines that indicate a structural change rather than an edit.
COMPLEX_DIFF_HEADERS = (
    ("deleted file mode", "deletes a file"),
    ("rename from", "renames or moves a file"),
    ("copy from", "copies a file"),
    ("old mode", "changes file permissions"),
    ("new file mode 120000", "adds a symlink"),
    ("new file mode 160000", "adds a submodule"),
    ("index 0000000..0000000 160000", "changes a submodule"),
    ("Binary files", "changes a binary file"),
    ("GIT binary patch", "changes a binary file"),
)


@dataclass
class Check:
    name: str
    passed: bool
    detail: str


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        decision = evaluate_files(
            cobra_response_path=args.cobra_response,
            pr_metadata_path=args.pr_metadata,
            diff_path=args.diff,
            snapshot_path=args.snapshot,
            current_head_sha=args.current_head_sha,
            max_files=args.max_files,
            max_changed_lines=args.max_changed_lines,
        )
    except GateInputError as exc:
        # Fail closed: an unreadable input never produces an eligible decision.
        print(f"::warning::Auto-merge gate input error: {exc}", file=sys.stderr)
        decision = {
            "eligible": False,
            "head_sha": None,
            "checks": [asdict(Check("inputs", False, str(exc)))],
        }

    write_json(args.output, decision)
    if args.github_output is not None:
        append_text(args.github_output, github_output_lines(decision))
    if args.summary is not None:
        append_text(args.summary, summary_markdown(decision))

    verdict = "eligible" if decision["eligible"] else "not eligible"
    print(f"Auto-merge gate: {verdict}")
    return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--cobra-response", type=Path, required=True)
    parser.add_argument("--pr-metadata", type=Path, required=True)
    parser.add_argument("--diff", type=Path, required=True)
    parser.add_argument("--snapshot", type=Path, required=True)
    parser.add_argument("--current-head-sha", required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--github-output", type=Path)
    parser.add_argument("--summary", type=Path)
    parser.add_argument("--max-files", type=positive_int, default=DEFAULT_MAX_FILES)
    parser.add_argument(
        "--max-changed-lines", type=positive_int, default=DEFAULT_MAX_CHANGED_LINES
    )
    return parser.parse_args(argv)


def positive_int(value: str) -> int:
    if not re.fullmatch(r"[1-9][0-9]{0,5}", value):
        raise argparse.ArgumentTypeError("expected a positive integer")
    return int(value)


def evaluate_files(
    *,
    cobra_response_path: Path,
    pr_metadata_path: Path,
    diff_path: Path,
    snapshot_path: Path,
    current_head_sha: str,
    max_files: int = DEFAULT_MAX_FILES,
    max_changed_lines: int = DEFAULT_MAX_CHANGED_LINES,
) -> dict[str, Any]:
    try:
        diff = diff_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise GateInputError("cannot read PR diff") from exc
    return evaluate(
        cobra_response=load_json(cobra_response_path, "Cobra response"),
        pr_data=load_json(pr_metadata_path, "PR metadata"),
        diff=diff,
        snapshot=load_json(snapshot_path, "snapshot"),
        current_head_sha=current_head_sha,
        max_files=max_files,
        max_changed_lines=max_changed_lines,
    )


def evaluate(
    *,
    cobra_response: object,
    pr_data: object,
    diff: str,
    snapshot: object,
    current_head_sha: str,
    max_files: int = DEFAULT_MAX_FILES,
    max_changed_lines: int = DEFAULT_MAX_CHANGED_LINES,
) -> dict[str, Any]:
    if not isinstance(cobra_response, dict):
        raise GateInputError("Cobra response must be a JSON object")
    if not isinstance(pr_data, dict):
        raise GateInputError("PR metadata must be a JSON object")
    if not isinstance(diff, str) or not diff.strip():
        raise GateInputError("PR diff is empty")

    head_sha = pr_data.get("headRefOid")
    valid_head = isinstance(head_sha, str) and bool(SHA_RE.fullmatch(head_sha))

    checks = [
        check_recommendation(cobra_response),
        check_findings(cobra_response),
        *check_complexity(pr_data, diff, snapshot, max_files, max_changed_lines),
        check_head_sha(head_sha if valid_head else None, current_head_sha),
    ]
    return {
        "eligible": all(check.passed for check in checks),
        "head_sha": head_sha if valid_head else None,
        "checks": [asdict(check) for check in checks],
    }


def check_recommendation(cobra_response: dict[str, Any]) -> Check:
    recommendation = cobra_response.get("merge_recommendation")
    if recommendation == APPROVE:
        return Check("recommendation", True, "Cobra recommended approve.")
    if isinstance(recommendation, str) and recommendation in {
        "needs_human_review",
        "request_changes",
    }:
        return Check("recommendation", False, f"Cobra recommended {recommendation}.")
    return Check("recommendation", False, "Cobra returned no valid recommendation.")


def check_findings(cobra_response: dict[str, Any]) -> Check:
    findings = cobra_response.get("inline_findings")
    if not isinstance(findings, list):
        return Check("findings", False, "Inline findings are missing or invalid.")

    blocking = unknown = 0
    for finding in findings:
        severity = finding.get("severity") if isinstance(finding, dict) else None
        if not isinstance(severity, str) or severity not in KNOWN_SEVERITIES:
            unknown += 1
        elif severity in BLOCKING_SEVERITIES:
            blocking += 1

    if blocking:
        return Check("findings", False, f"{blocking} critical or high finding(s).")
    if unknown:
        return Check("findings", False, f"{unknown} finding(s) with an unknown severity.")
    return Check("findings", True, f"{len(findings)} finding(s), none critical or high.")


def check_complexity(
    pr_data: dict[str, Any],
    diff: str,
    snapshot: object,
    max_files: int,
    max_changed_lines: int,
) -> list[Check]:
    checks: list[Check] = []

    if pr_data.get("isDraft") is False:
        checks.append(Check("ready", True, "The PR is ready for review."))
    else:
        checks.append(Check("ready", False, "The PR is a draft or its state is unknown."))

    labels = label_names(pr_data.get("labels"))
    if labels is None:
        checks.append(Check("opt_out", False, "PR labels are missing or invalid."))
    elif OPT_OUT_LABEL in labels:
        checks.append(Check("opt_out", False, f"The PR has the {OPT_OUT_LABEL} label."))
    else:
        checks.append(Check("opt_out", True, f"No {OPT_OUT_LABEL} label."))

    paths = changed_paths(pr_data)
    checks.append(check_size(pr_data, paths, max_files, max_changed_lines))

    diff_paths, structural = scan_diff_headers(diff)
    if paths is None:
        checks.append(Check("paths", False, "The changed file list is invalid."))
    else:
        sensitive = sum(1 for path in set(paths) | diff_paths if is_sensitive_path(path))
        if sensitive:
            checks.append(
                Check("paths", False, f"{sensitive} changed file(s) need manual review.")
            )
        else:
            checks.append(Check("paths", True, "No sensitive files changed."))

    if structural:
        checks.append(Check("diff", False, "The diff " + ", ".join(structural) + "."))
    else:
        checks.append(Check("diff", True, "Only in-place text edits and new text files."))

    checks.append(check_snapshot(snapshot, paths))
    return checks


def check_size(
    pr_data: dict[str, Any],
    paths: list[str] | None,
    max_files: int,
    max_changed_lines: int,
) -> Check:
    additions = pr_data.get("additions")
    deletions = pr_data.get("deletions")
    if paths is None or not all(
        type(value) is int and value >= 0 for value in (additions, deletions)
    ):
        return Check("size", False, "PR size metadata is missing or invalid.")
    if not paths:
        return Check("size", False, "The PR changes no files.")
    if len(paths) > max_files:
        return Check("size", False, f"{len(paths)} files changed; the limit is {max_files}.")
    changed = additions + deletions
    if changed > max_changed_lines:
        return Check(
            "size", False, f"{changed} lines changed; the limit is {max_changed_lines}."
        )
    return Check("size", True, f"{len(paths)} file(s), {changed} changed line(s).")


def check_snapshot(snapshot: object, paths: list[str] | None) -> Check:
    files = snapshot.get("files") if isinstance(snapshot, dict) else None
    if not isinstance(files, dict) or paths is None:
        return Check("context", False, "The review snapshot is missing or invalid.")
    unseen = sum(1 for path in paths if not isinstance(files.get(path), str))
    if unseen:
        return Check(
            "context", False, f"Cobra could not read {unseen} changed file(s) in full."
        )
    return Check("context", True, "Cobra read every changed file in full.")


def check_head_sha(analyzed: str | None, current: str) -> Check:
    if analyzed is None:
        return Check("head_sha", False, "The analyzed head SHA is invalid.")
    if not isinstance(current, str) or not SHA_RE.fullmatch(current):
        return Check("head_sha", False, "The current head SHA is invalid.")
    if analyzed != current:
        return Check("head_sha", False, "The PR changed after Cobra analyzed it.")
    return Check("head_sha", True, "The PR head matches the analyzed commit.")


def label_names(labels: object) -> set[str] | None:
    if not isinstance(labels, list):
        return None
    names: set[str] = set()
    for label in labels:
        name = label.get("name") if isinstance(label, dict) else None
        if not isinstance(name, str):
            return None
        names.add(name.casefold())
    return names


def changed_paths(pr_data: dict[str, Any]) -> list[str] | None:
    files = pr_data.get("files")
    if not isinstance(files, list):
        return None
    paths: list[str] = []
    for item in files:
        path = item.get("path") if isinstance(item, dict) else None
        if not isinstance(path, str) or not path or len(path) > 1000:
            return None
        paths.append(path)
    return paths


def scan_diff_headers(diff: str) -> tuple[set[str], list[str]]:
    """Return paths named in file headers and descriptions of structural changes."""
    paths: set[str] = set()
    reasons: list[str] = []
    in_header = False
    for raw_line in diff.splitlines():
        line = raw_line.rstrip("\r")
        if line.startswith("diff --git "):
            in_header = True
            continue
        if not in_header:
            continue
        if line.startswith("@@"):
            in_header = False
            continue
        if line.startswith(("--- ", "+++ ")):
            path = header_path(line[4:])
            if path is not None:
                paths.add(path)
            continue
        for prefix, reason in COMPLEX_DIFF_HEADERS:
            if line.startswith(prefix) and reason not in reasons:
                reasons.append(reason)
    return paths, reasons


def header_path(value: str) -> str | None:
    value = value.split("\t", 1)[0].strip('"')
    if value == "/dev/null":
        return None
    if value.startswith(("a/", "b/")):
        value = value[2:]
    return value or None


def is_sensitive_path(path: str) -> bool:
    folded = path.casefold()
    name = folded.rsplit("/", 1)[-1]
    if folded.startswith(tuple(prefix.casefold() for prefix in SENSITIVE_PREFIXES)):
        return True
    if name in {sensitive.casefold() for sensitive in SENSITIVE_NAMES}:
        return True
    return any(fnmatch.fnmatchcase(name, pattern.casefold()) for pattern in SENSITIVE_NAME_PATTERNS)


def github_output_lines(decision: dict[str, Any]) -> str:
    head_sha = decision.get("head_sha")
    lines = [f"eligible={'true' if decision.get('eligible') is True else 'false'}"]
    if isinstance(head_sha, str) and SHA_RE.fullmatch(head_sha):
        lines.append(f"head_sha={head_sha}")
    return "\n".join(lines) + "\n"


def summary_markdown(decision: dict[str, Any]) -> str:
    verdict = (
        "eligible: GitHub auto-merge can be enabled"
        if decision.get("eligible") is True
        else "not eligible: automatic merging will not be requested"
    )
    rows = [
        f"| {check['name']} | {'pass' if check['passed'] else 'fail'} | {check['detail']} |"
        for check in decision.get("checks", [])
    ]
    return "\n".join(
        [
            "## Auto-merge gate",
            f"Result: {verdict}.",
            "",
            "| Check | Result | Detail |",
            "| --- | --- | --- |",
            *rows,
            "",
        ]
    ) + "\n"


def load_json(path: Path, label: str) -> Any:
    try:
        with path.open("r", encoding="utf-8") as file:
            return json.load(file)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
        raise GateInputError(f"cannot read {label}") from exc


def write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def append_text(path: Path, text: str) -> None:
    with path.open("a", encoding="utf-8") as file:
        file.write(text)


class GateInputError(ValueError):
    """Raised when an input file is unreadable or has the wrong top-level shape."""


if __name__ == "__main__":
    raise SystemExit(main())
