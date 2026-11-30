#!/usr/bin/env python3
"""Validate Cobra's review response and prepare a GitHub Pull Request Review.

This script intentionally uses only the Python standard library. It does not
make network requests and never receives or uses a GitHub token.
"""

from __future__ import annotations

import argparse
import ast
import json
import re
import sys
from pathlib import Path
from typing import Any

CATEGORIES = {
    "bug",
    "security",
    "performance",
    "maintainability",
    "testing",
    "other",
}
SEVERITIES = {"critical", "high", "medium", "low"}
SIDES = {"LEFT", "RIGHT"}
REQUIRED_RESPONSE_KEYS = {"review", "inline_findings"}

EXPECTED_FINDING_KEYS = {
    "title",
    "category",
    "severity",
    "confidence",
    "message",
    "suggestion",
    "path",
    "line",
    "side",
}

HUNK_HEADER_RE = re.compile(
    r"^@@ -(?P<old_start>\d+)(?:,(?P<old_count>\d+))? "
    r"\+(?P<new_start>\d+)(?:,(?P<new_count>\d+))? @@"
)
SHA_RE = re.compile(r"^(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})$")


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        warnings = prepare_from_files(
            cobra_response_path=args.cobra_response,
            pr_metadata_path=args.pr_metadata,
            diff_path=args.diff,
            output_path=args.output,
        )
    except ReviewPreparationError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    for warning in warnings:
        # Warnings contain only controlled reason text and an item index.
        print(f"::warning::{warning}", file=sys.stderr)
    print(f"Prepared GitHub review payload: {args.output}")
    return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Validate Cobra findings and prepare a GitHub PR review JSON payload."
    )
    parser.add_argument("--cobra-response", type=Path, required=True)
    parser.add_argument("--pr-metadata", type=Path, required=True)
    parser.add_argument("--diff", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    return parser.parse_args(argv)


def prepare_from_files(
    cobra_response_path: Path,
    pr_metadata_path: Path,
    diff_path: Path,
    output_path: Path,
) -> list[str]:
    cobra_data = _load_json(cobra_response_path, "Cobra response")
    pr_data = _load_json(pr_metadata_path, "PR metadata")

    try:
        diff = diff_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ReviewPreparationError(f"Cannot read PR diff: {exc}") from exc

    payload, warnings = build_github_review_payload(cobra_data, pr_data, diff)

    try:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    except OSError as exc:
        raise ReviewPreparationError(f"Cannot write GitHub review payload: {exc}") from exc

    return warnings


def build_github_review_payload(
    cobra_data: object,
    pr_data: object,
    diff: str,
) -> tuple[dict[str, Any], list[str]]:
    """Build the GitHub REST API review payload and return skipped-item warnings.

    Structurally invalid top-level responses fail closed. Individual inline
    findings with invalid paths/coordinates are skipped so a hallucinated
    comment cannot prevent publication of an otherwise valid overall review.
    """
    review_text, findings = _validate_overall_response(cobra_data)
    changed_files = _get_changed_file_paths(pr_data)

    if not isinstance(diff, str) or not diff.strip():
        raise ReviewPreparationError("PR diff is empty or invalid")

    head_sha = pr_data.get("headRefOid") if isinstance(pr_data, dict) else None
    if not isinstance(head_sha, str) or not SHA_RE.fullmatch(head_sha):
        raise ReviewPreparationError("PR metadata contains an invalid headRefOid")

    changed_lines = parse_changed_diff_lines(diff)
    comments: list[dict[str, Any]] = []
    warnings: list[str] = []
    seen_locations: set[tuple[str, int, str]] = set()

    for index, finding in enumerate(findings, start=1):
        problem = _finding_problem(finding, changed_files, changed_lines)
        if problem:
            warnings.append(f"Skipped inline finding #{index}: {problem}.")
            continue

        # The validation above guarantees the shape and types.
        typed_finding = finding  # type: ignore[assignment]
        location = (
            typed_finding["path"],
            typed_finding["line"],
            typed_finding["side"],
        )
        if location in seen_locations:
            warnings.append(f"Skipped inline finding #{index}: duplicate location.")
            continue
        seen_locations.add(location)

        comments.append(
            {
                "path": typed_finding["path"],
                "line": typed_finding["line"],
                "side": typed_finding["side"],
                "body": _format_inline_comment(typed_finding),
            }
        )

    payload = {
        "commit_id": head_sha,
        "event": "COMMENT",
        "body": review_text,
        "comments": comments,
    }
    return payload, warnings


def _load_json(path: Path, label: str) -> Any:
    try:
        with path.open("r", encoding="utf-8") as file:
            return json.load(file)
    except OSError as exc:
        raise ReviewPreparationError(f"Cannot read {label}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise ReviewPreparationError(f"Invalid JSON in {label}: {exc}") from exc


def _validate_overall_response(cobra_data: object) -> tuple[str, list[Any]]:
    if not isinstance(cobra_data, dict):
        raise ReviewPreparationError("Cobra response must be a JSON object")

    # merge_recommendation and change_risk are optional and only read by
    # scripts/auto_merge_gate.py.
    keys = set(cobra_data)
    if not REQUIRED_RESPONSE_KEYS <= keys or not keys <= REQUIRED_RESPONSE_KEYS | {
        "merge_recommendation", "change_risk"
    }:
        raise ReviewPreparationError(
            "Cobra response must contain 'review' and 'inline_findings', "
            "and optionally 'merge_recommendation' and 'change_risk'"
        )

    review = cobra_data.get("review")
    findings = cobra_data.get("inline_findings")

    if not isinstance(review, str) or not review.strip() or len(review) > 5000:
        raise ReviewPreparationError("Cobra response contains an invalid review body")
    if not isinstance(findings, list) or len(findings) > 20:
        raise ReviewPreparationError("Cobra response contains an invalid inline_findings array")

    return review, findings


def _get_changed_file_paths(pr_data: object) -> set[str]:
    if not isinstance(pr_data, dict):
        raise ReviewPreparationError("PR metadata must be a JSON object")

    files = pr_data.get("files")
    if not isinstance(files, list):
        raise ReviewPreparationError("PR metadata does not contain a files array")

    paths: set[str] = set()
    for item in files:
        # `gh pr view --json files` returns objects containing `path`.
        path = item.get("path") if isinstance(item, dict) else item
        if not isinstance(path, str) or not path or len(path) > 1000:
            raise ReviewPreparationError("PR metadata contains an invalid file path")
        paths.add(path)
    return paths


def _finding_problem(
    finding: object,
    changed_files: set[str],
    changed_lines: dict[str, dict[str, set[int]]],
) -> str | None:
    if not isinstance(finding, dict):
        return "finding is not an object"
    if set(finding) != EXPECTED_FINDING_KEYS:
        return "finding has missing or unexpected fields"

    for key, limit in (("title", 120), ("message", 2000), ("suggestion", 1000)):
        value = finding.get(key)
        if not isinstance(value, str) or len(value) > limit:
            return f"{key} is not a valid string"

    if not finding["title"].strip() or not finding["message"].strip():
        return "title or message is empty"
    category = finding.get("category")
    if not isinstance(category, str) or category not in CATEGORIES:
        return "category is not supported"

    severity = finding.get("severity")
    if not isinstance(severity, str) or severity not in SEVERITIES:
        return "severity is not supported"

    confidence = finding.get("confidence")
    if (
        isinstance(confidence, bool)
        or not isinstance(confidence, (int, float))
        or not 0 <= confidence <= 1
    ):
        return "confidence must be a number between 0 and 1"

    path = finding.get("path")
    if not isinstance(path, str) or not path or len(path) > 1000:
        return "path is invalid"
    if path not in changed_files:
        return "path is not listed among the PR's changed files"

    line = finding.get("line")
    if isinstance(line, bool) or not isinstance(line, int) or line < 1:
        return "line must be a positive integer"

    side = finding.get("side")
    if not isinstance(side, str) or side not in SIDES:
        return "side must be LEFT or RIGHT"

    side_lines = changed_lines.get(path, {}).get(side, set())
    if line not in side_lines:
        return "line is not an added/deleted line on the specified diff side"

    return None


def _format_inline_comment(finding: dict[str, Any]) -> str:
    body = (
        f"**[{finding['severity'].upper()}] {finding['title']}**\n\n"
        f"{finding['message']}"
    )
    suggestion = finding["suggestion"].strip()
    if suggestion:
        body += f"\n\nSuggestion: {suggestion}"
    return body


def parse_changed_diff_lines(diff: str) -> dict[str, dict[str, set[int]]]:
    """Return changed absolute line numbers grouped by path and diff side.

    RIGHT contains added lines in the new file. LEFT contains deleted lines
    in the old file. Context lines are intentionally excluded: Cobra inline
    findings must point to an actual changed line.
    """
    changed: dict[str, dict[str, set[int]]] = {}

    old_path: str | None = None
    current_path: str | None = None
    old_line = new_line = 0
    old_remaining = new_remaining = 0

    for raw_line in diff.splitlines():
        line = raw_line.rstrip("\r")

        # A new file section always resets any state from the previous file.
        if line.startswith("diff --git "):
            old_path = None
            current_path = None
            old_remaining = new_remaining = 0
            continue

        # Process hunk content before looking at file headers: added source
        # code itself can legitimately start with strings such as "+++ ".
        if old_remaining > 0 or new_remaining > 0:
            if line.startswith("\\"):
                # For example: \ No newline at end of file
                continue

            if line.startswith("+"):
                if current_path is not None:
                    changed.setdefault(current_path, {"LEFT": set(), "RIGHT": set()})[
                        "RIGHT"
                    ].add(new_line)
                new_line += 1
                new_remaining -= 1
            elif line.startswith("-"):
                if current_path is not None:
                    changed.setdefault(current_path, {"LEFT": set(), "RIGHT": set()})[
                        "LEFT"
                    ].add(old_line)
                old_line += 1
                old_remaining -= 1
            elif line.startswith(" "):
                old_line += 1
                new_line += 1
                old_remaining -= 1
                new_remaining -= 1
            else:
                # Malformed or unsupported hunk content. Do not infer a line
                # number from it; a subsequent file header resets the parser.
                continue

            old_remaining = max(old_remaining, 0)
            new_remaining = max(new_remaining, 0)
            continue

        if line.startswith("--- "):
            old_path = _decode_git_header_path(line[4:])
            continue

        if line.startswith("+++ "):
            new_path = _decode_git_header_path(line[4:])
            # Deleted files have no new path; their comments use the old path.
            current_path = new_path if new_path is not None else old_path
            continue

        match = HUNK_HEADER_RE.match(line)
        if match:
            old_line = int(match.group("old_start"))
            new_line = int(match.group("new_start"))
            old_remaining = int(match.group("old_count") or 1)
            new_remaining = int(match.group("new_count") or 1)

    return changed


def _decode_git_header_path(value: str) -> str | None:
    """Decode a path from a unified diff ---/+++ header."""
    value = value.rstrip("\r\n")
    if value == "/dev/null":
        return None

    if value.startswith('"'):
        try:
            decoded = ast.literal_eval(value)
        except (SyntaxError, ValueError):
            return None
        if not isinstance(decoded, str):
            return None
        value = decoded
    else:
        # Git normally quotes paths containing tabs/control characters. The
        # unquoted form can still have a tab-separated timestamp suffix.
        value = value.split("\t", 1)[0]

    if value == "/dev/null":
        return None
    if value.startswith("a/") or value.startswith("b/"):
        value = value[2:]
    return value or None


class ReviewPreparationError(ValueError):
    """Raised when input files or the overall Cobra response are invalid."""


if __name__ == "__main__":
    raise SystemExit(main())
