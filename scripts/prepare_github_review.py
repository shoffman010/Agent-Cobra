#!/usr/bin/env python3
"""Validate Cobra's review response and prepare a GitHub Pull Request Review.

This script intentionally uses only the Python standard library. It does not
make network requests and never receives or uses a GitHub token.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from runpy import run_path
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

_SOURCE = Path(__file__).resolve().parents[1] / "src" / "agent_cobra"
_integrity = run_path(str(_SOURCE / "review_integrity.py"))
strict_json_loads = _integrity["strict_json_loads"]
valid_text = _integrity["valid_text"]
valid_integrity = _integrity["valid_integrity"]
integrity_complete = _integrity["integrity_complete"]
_annotate_diff = run_path(str(_SOURCE / "review" / "diff_parser.py"))["annotate_diff"]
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

    attestation = cobra_data.get("review_integrity")
    contradictory = cobra_data.get("merge_recommendation") == "approve" and (
        cobra_data.get("change_risk") != "low"
        or any(finding.get("severity") in ("critical", "high")
               for finding in findings if isinstance(finding, dict))
    )
    missing_advice = "merge_recommendation" not in cobra_data or "change_risk" not in cobra_data
    if not integrity_complete(cobra_data) or warnings or contradictory or missing_advice:
        state = attestation["state"] if attestation is not None else "unverified"
        reasons = list(attestation["reasons"]) if attestation is not None else []
        if warnings:
            state = "degraded"
            reasons.append("publication_discarded_findings")
        if contradictory:
            state = "degraded"
            reasons.append("approval_conflicts_with_review")
        if missing_advice and state == "complete":
            reasons.append("missing_merge_recommendation_or_risk")
        if state == "complete":
            state = "unverified"
        detail = f" ({', '.join(reasons)})" if reasons else ""
        review_text = f"**Human review required. Review integrity: {state}{detail}.**\n\n{review_text}"
    elif cobra_data.get("merge_recommendation") != "approve":
        review_text = f"**Human review required by Cobra's recommendation.**\n\n{review_text}"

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
            return strict_json_loads(file.read())
    except OSError as exc:
        raise ReviewPreparationError(f"Cannot read {label}: {exc}") from exc
    except (ValueError, RecursionError) as exc:
        raise ReviewPreparationError(f"Invalid JSON in {label}") from exc


def _validate_overall_response(cobra_data: object) -> tuple[str, list[Any]]:
    if not isinstance(cobra_data, dict):
        raise ReviewPreparationError("Cobra response must be a JSON object")

    keys = set(cobra_data)
    optional = {"merge_recommendation", "change_risk", "review_integrity", "policy_review_complete"}
    if not REQUIRED_RESPONSE_KEYS <= keys <= REQUIRED_RESPONSE_KEYS | optional:
        raise ReviewPreparationError("Cobra response contains missing or unexpected fields")
    if "review_integrity" in cobra_data and not valid_integrity(cobra_data["review_integrity"]):
        raise ReviewPreparationError("Cobra response contains invalid integrity metadata")
    if "policy_review_complete" in cobra_data and type(cobra_data["policy_review_complete"]) is not bool:
        raise ReviewPreparationError("Cobra response contains an invalid completion flag")
    if "merge_recommendation" in cobra_data and cobra_data["merge_recommendation"] not in (
        "approve", "needs_human_review", "request_changes",
    ):
        raise ReviewPreparationError("Cobra response contains an invalid merge recommendation")
    if "change_risk" in cobra_data and cobra_data["change_risk"] not in ("low", "medium", "high"):
        raise ReviewPreparationError("Cobra response contains an invalid change risk")

    review = cobra_data.get("review")
    findings = cobra_data.get("inline_findings")

    if not valid_text(review, 5000):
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
        if path in paths:
            raise ReviewPreparationError("PR metadata contains a duplicate file path")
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
        if not valid_text(value, limit, allow_blank=key == "suggestion"):
            return f"{key} is not a valid string"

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
    """Use the same strict Git coordinate parser as the model prompt."""
    try:
        _, references = _annotate_diff(diff)
    except (ValueError, RecursionError) as exc:
        raise ReviewPreparationError("Invalid or incomplete PR diff") from exc
    changed = {}
    for (path, _), (line, side) in references.items():
        changed.setdefault(path, {"LEFT": set(), "RIGHT": set()})[side].add(line)
    return changed


def diff_matches_metadata(changed: dict[str, dict[str, set[int]]], metadata: dict) -> bool:
    """Check trusted PR counts so a diff missing whole hunks cannot pass."""
    return all(
        type(metadata.get(key)) is int
        and metadata[key] == sum(len(sides[side]) for sides in changed.values())
        for key, side in (("additions", "RIGHT"), ("deletions", "LEFT"))
    )


class ReviewPreparationError(ValueError):
    """Raised when input files or the overall Cobra response are invalid."""


if __name__ == "__main__":
    raise SystemExit(main())
