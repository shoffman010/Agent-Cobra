"""Validation and normalization of structured LLM review responses."""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Mapping

from ..review_integrity import integrity, strict_json_loads, valid_text
from .schema import (
    BASE_FINDING_PROPERTIES,
    CHANGE_RISKS,
    DEFAULT_CHANGE_RISK,
    DEFAULT_MERGE_RECOMMENDATION,
    MERGE_RECOMMENDATIONS,
    REVIEW_SCHEMA,
    SEVERITIES,
)

LOGGER = logging.getLogger(__name__)

_LINE_REF_RE = re.compile(r"^[LR][1-9][0-9]*$")
_STRING_LIMITS = {
    "title": 120,
    "message": 2000,
    "suggestion": 1000,
}
_CATEGORIES = set(BASE_FINDING_PROPERTIES["category"]["enum"])
_SEVERITIES = set(BASE_FINDING_PROPERTIES["severity"]["enum"])
_CORE_KEYS = {"review", "inline_findings"}
_ALLOWED_KEYS = set(REVIEW_SCHEMA["required"])


class InvalidReview(ValueError):
    """Invalid model output with a bounded diagnostic code."""


def parse_review(
    content: str,
    changed_files: set[str],
    line_references: Mapping[tuple[str, str], tuple[int, str]],
    *,
    report_completeness: bool = False,
) -> dict | None:
    """Compatibility entry point for consumers that only need the review or None."""
    try:
        response = validate_review(content, changed_files, line_references)
    except InvalidReview:
        return None
    if report_completeness:
        response["policy_review_complete"] = response["review_integrity"]["state"] == "complete"
    else:
        response.pop("review_integrity")
    return response


def validate_review(
    content: str,
    changed_files: set[str],
    line_references: Mapping[tuple[str, str], tuple[int, str]],
) -> dict:
    """Retain valid findings and withhold approval whenever any part is unreliable."""
    review = _decode_envelope(content)
    reasons = []
    recommendation = review.get("merge_recommendation")
    if not isinstance(recommendation, str) or recommendation not in MERGE_RECOMMENDATIONS:
        reasons.append("invalid_merge_recommendation")
        recommendation = DEFAULT_MERGE_RECOMMENDATION
    risk = review.get("change_risk")
    if not isinstance(risk, str) or risk not in CHANGE_RISKS:
        reasons.append("invalid_change_risk")
        risk = DEFAULT_CHANGE_RISK

    findings = {}
    for index, finding in enumerate(review["inline_findings"]):
        normalized = _normalize_finding(finding, changed_files, line_references)
        if normalized is None:
            reason = _finding_rejection_reason(finding, changed_files, line_references)
            LOGGER.warning("Skipping invalid inline finding at index %d (%s)", index, reason)
            reasons.append(reason)
            continue
        coordinate = (normalized["path"], normalized["line"], normalized["side"])
        previous = findings.get(coordinate)
        if previous is not None:
            LOGGER.warning("Resolving duplicate inline finding at index %d", index)
            reasons.append("duplicate_finding_coordinate")
            if SEVERITIES.index(previous["severity"]) <= SEVERITIES.index(normalized["severity"]):
                continue
        findings[coordinate] = normalized

    if recommendation == "approve":
        if any(finding["severity"] in {"critical", "high"} for finding in findings.values()):
            reasons.append("approval_conflicts_with_findings")
        if risk != "low":
            reasons.append("approval_conflicts_with_risk")
        if reasons:
            recommendation = "needs_human_review"

    return {
        "review": review["review"],
        "inline_findings": list(findings.values()),
        "merge_recommendation": recommendation,
        "change_risk": risk,
        "review_integrity": integrity("degraded" if reasons else "complete", *reasons),
    }


def has_review_envelope(content: str) -> bool:
    try:
        _decode_envelope(content)
    except InvalidReview:
        return False
    return True


def _decode_envelope(content: str) -> dict:
    if not isinstance(content, str) or not content.strip():
        raise InvalidReview("empty_model_output")
    try:
        review = strict_json_loads(content)
    except (json.JSONDecodeError, RecursionError):
        raise InvalidReview("invalid_model_json") from None
    except ValueError as error:
        code = str(error)
        if code not in {"duplicate_json_key", "non_finite_json_number"}:
            code = "invalid_model_json"
        raise InvalidReview(code) from None

    if not isinstance(review, dict) or not _CORE_KEYS <= review.keys() <= _ALLOWED_KEYS:
        raise InvalidReview("invalid_model_schema")
    if not valid_text(review["review"], 5000):
        raise InvalidReview("invalid_model_schema")
    findings = review["inline_findings"]
    if not isinstance(findings, list) or len(findings) > 20:
        raise InvalidReview("invalid_model_schema")
    return review


def _finding_rejection_reason(finding: object, changed_files: set[str], line_references: Mapping) -> str:
    if not isinstance(finding, dict):
        return "invalid_finding_schema"
    path, line_ref = finding.get("path"), finding.get("line_ref")
    if not isinstance(path, str) or path not in changed_files:
        return "invalid_finding_path"
    if not isinstance(line_ref, str) or (path, line_ref) not in line_references:
        return "invalid_finding_coordinate"
    return "invalid_finding_schema"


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
        if not valid_text(value, maximum, allow_blank=key == "suggestion"):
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
    if not valid_text(path, 1000) or path not in changed_files:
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
    if line_ref != f"{side[0]}{line}":
        return None

    normalized = dict(finding)
    normalized.pop("line_ref")
    normalized["line"] = line
    normalized["side"] = side
    return normalized

def calculate_discount(price: float, discount_percent: float) -> float:
    """Return the price after applying a percentage discount."""
    discount = price * (discount_percent / 100)
    return price - discount