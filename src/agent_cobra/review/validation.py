import json

from .schema import BASE_FINDING_PROPERTIES, CATEGORIES, SEVERITIES, SIDES


def valid_finding(
    finding: object,
    inline: bool,
    changed_files: set[str],
) -> bool:
    if not isinstance(finding, dict):
        return False

    expected_keys = set(BASE_FINDING_PROPERTIES)
    if inline:
        expected_keys.update({"path", "line", "side"})

    if set(finding) != expected_keys:
        return False

    string_limits = {
        "title": 120,
        "message": 2000,
        "suggestion": 1000,
    }
    for key, max_length in string_limits.items():
        value = finding.get(key)
        if not isinstance(value, str) or len(value) > max_length:
            return False

    if not finding["title"].strip() or not finding["message"].strip():
        return False

    if finding.get("category") not in CATEGORIES:
        return False

    if finding.get("severity") not in SEVERITIES:
        return False

    confidence = finding.get("confidence")
    if (
        isinstance(confidence, bool)
        or not isinstance(confidence, (int, float))
        or not 0 <= confidence <= 1
    ):
        return False

    if inline:
        path = finding.get("path")
        if (
            not isinstance(path, str)
            or not path
            or len(path) > 1000
            or path not in changed_files
        ):
            return False

        line = finding.get("line")
        if isinstance(line, bool) or not isinstance(line, int) or line < 1:
            return False

        if finding.get("side") not in SIDES:
            return False

    return True


def parse_review(content: str, changed_files: set[str]) -> dict | None:
    """Parse and validate the structured review returned by Ollama."""
    try:
        review = json.loads(content)
    except (json.JSONDecodeError, RecursionError):
        return None

    if not isinstance(review, dict):
        return None

    expected_keys = {"review", "inline_findings"}

    if set(review) != expected_keys:
        return None

    review_text = review.get("review")
    inline_findings = review.get("inline_findings")

    if (
        not isinstance(review_text, str)
        or not review_text.strip()
        or len(review_text) > 5000
    ):
        return None

    if not isinstance(inline_findings, list) or len(inline_findings) > 20:
        return None

    # Drop individual invalid findings (e.g. hallucinated paths) instead of
    # rejecting the whole review, so a valid overall review is still returned.
    review["inline_findings"] = [
        finding
        for finding in inline_findings
        if valid_finding(finding, inline=True, changed_files=changed_files)
    ]

    return review

