"""Validation and normalization of structured LLM review responses."""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Mapping

from .schema import (
    BASE_FINDING_PROPERTIES,
    CHANGE_RISKS,
    DEFAULT_CHANGE_RISK,
    DEFAULT_MERGE_RECOMMENDATION,
    MERGE_RECOMMENDATIONS,
)

logger = logging.getLogger(__name__)

_LINE_REF_RE = re.compile(r"^[LR][1-9][0-9]*$")
_STRING_LIMITS = {
    "title": 120,
    "message": 2000,
    "suggestion": 1000,
}
_CATEGORIES = set(BASE_FINDING_PROPERTIES["category"]["enum"])
_SEVERITIES = set(BASE_FINDING_PROPERTIES["severity"]["enum"])
_REQUIRED_KEYS = {"review", "inline_findings"}
_OPTIONAL_KEYS = {"merge_recommendation", "change_risk"}


def parse_review(
    content: str,
    changed_files: set[str],
    line_references: Mapping[tuple[str, str], tuple[int, str]],
    *,
    report_completeness: bool = False,
) -> dict | None:
    """Parse LLM JSON, drop invalid inline findings, and normalize valid ones.

    An invalid top-level response is rejected. An invalid individual finding is
    skipped so that a useful overall review is not lost just because the model
    referenced a line that is not present in the diff.

    A skipped finding may have been critical, and the auto-merge gate only sees
    the findings that remain. So when any finding is skipped, an "approve"
    recommendation is downgraded to "needs_human_review".

    Finding no problem is not the same as a low-risk change. An "approve" for a
    change the model rated medium or high risk is also downgraded, so every client
    gets the stricter outcome, whether or not it reads "change_risk" itself.
    """
    envelope = parse_review_envelope(content)
    if envelope is None:
        return None
    review_text, findings, merge_recommendation, change_risk = envelope

    valid_findings: list[dict] = []
    seen_coordinates: set[tuple[str, int, str]] = set()
    rejected = 0

    for index, finding in enumerate(findings):
        normalized = _normalize_finding(finding, changed_files, line_references)
        if normalized is None:
            logger.warning("Skipping invalid inline finding at index %d", index)
            rejected += 1
            continue

        coordinate = (
            normalized["path"],
            normalized["line"],
            normalized["side"],
        )
        if coordinate in seen_coordinates:
            logger.warning(
                "Skipping duplicate inline finding for %s at %s %d",
                coordinate[0],
                coordinate[2],
                coordinate[1],
            )
            # A duplicate can carry a higher severity than the finding that was kept.
            rejected += 1
            continue

        seen_coordinates.add(coordinate)
        valid_findings.append(normalized)

    if rejected and merge_recommendation == "approve":
        logger.warning(
            "%d inline finding(s) were skipped; recommendation changed to needs_human_review",
            rejected,
        )
        merge_recommendation = "needs_human_review"

    if change_risk != "low" and merge_recommendation == "approve":
        logger.warning("Change risk is %s; recommendation changed to needs_human_review", change_risk)
        merge_recommendation = "needs_human_review"

    response = {
        "review": review_text,
        "inline_findings": valid_findings,
        "merge_recommendation": merge_recommendation,
        "change_risk": change_risk,
    }
    if report_completeness:
        response["policy_review_complete"] = rejected == 0
    return response


def parse_review_envelope(content: str) -> tuple[str, list, str, str] | None:
    """Decode the review object before validating individual findings and line references.

    The merge recommendation and change risk are advisory. A missing or unsupported
    value falls back to the strictest outcome (human review, high risk) instead of
    discarding an otherwise valid review.
    """
    try:
        review = json.loads(content)
    except (json.JSONDecodeError, RecursionError):
        return None

    if not isinstance(review, dict):
        return None

    keys = set(review)
    if not _REQUIRED_KEYS <= keys or not keys <= _REQUIRED_KEYS | _OPTIONAL_KEYS:
        return None

    review_text = review.get("review")
    findings = review.get("inline_findings")

    if (
        not isinstance(review_text, str)
        or not review_text.strip()
        or len(review_text) > 5000
    ):
        return None

    if not isinstance(findings, list) or len(findings) > 20:
        return None

    merge_recommendation = review.get("merge_recommendation")
    if (
        not isinstance(merge_recommendation, str)
        or merge_recommendation not in MERGE_RECOMMENDATIONS
    ):
        merge_recommendation = DEFAULT_MERGE_RECOMMENDATION

    change_risk = review.get("change_risk")
    if not isinstance(change_risk, str) or change_risk not in CHANGE_RISKS:
        change_risk = DEFAULT_CHANGE_RISK

    return review_text, findings, merge_recommendation, change_risk


def _normalize_finding(
    finding: object,
    changed_files: set[str],
    line_references: Mapping[tuple[str, str], tuple[int, str]],
) -> dict | None:
    """Validate one LLM finding and convert line_ref to GitHub coordinates."""
    if not isinstance(finding, dict):
        return None

    expected_keys = set(BASE_FINDING_PROPERTIES) | {"path", "line_ref"}
    if set(finding) != expected_keys:
        return None

    for key, maximum in _STRING_LIMITS.items():
        value = finding.get(key)
        if not isinstance(value, str) or len(value) > maximum:
            return None

    if not finding["title"].strip() or not finding["message"].strip():
        return None

    # Check the type first: unhashable values (lists, dicts) would raise
    # TypeError on set membership and abort the whole review.
    category = finding.get("category")
    if not isinstance(category, str) or category not in _CATEGORIES:
        return None

    severity = finding.get("severity")
    if not isinstance(severity, str) or severity not in _SEVERITIES:
        return None

    confidence = finding.get("confidence")
    if (
        isinstance(confidence, bool)
        or not isinstance(confidence, (int, float))
        or not 0 <= confidence <= 1
    ):
        return None

    path = finding.get("path")
    if (
        not isinstance(path, str)
        or not path
        or len(path) > 1000
        or path not in changed_files
    ):
        return None

    line_ref = finding.get("line_ref")
    if not isinstance(line_ref, str) or not _LINE_REF_RE.fullmatch(line_ref):
        return None

    coordinates = line_references.get((path, line_ref))
    if coordinates is None:
        return None

    line, side = coordinates
    if type(line) is not int or line < 1 or side not in {"LEFT", "RIGHT"}:
        return None

    normalized = dict(finding)
    normalized.pop("line_ref")
    normalized["line"] = line
    normalized["side"] = side
    return normalized
