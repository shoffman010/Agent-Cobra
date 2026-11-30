CATEGORIES = [
    "bug",
    "security",
    "performance",
    "maintainability",
    "testing",
    "other",
]

SEVERITIES = [
    "critical",
    "high",
    "medium",
    "low",
]

SIDES = ["LEFT", "RIGHT"]

# Advisory only. Python and GitHub decide whether a PR is merged.
MERGE_RECOMMENDATIONS = [
    "approve",
    "needs_human_review",
    "request_changes",
]
DEFAULT_MERGE_RECOMMENDATION = "needs_human_review"

# How risky the change itself is, independent of any finding. Advisory too: it can
# only make the outcome stricter, never replace the gate's path restrictions.
CHANGE_RISKS = [
    "low",
    "medium",
    "high",
]
DEFAULT_CHANGE_RISK = "high"

BASE_FINDING_PROPERTIES = {
    "title": {
        "type": "string",
        "minLength": 1,
        "maxLength": 120,
    },
    "category": {
        "type": "string",
        "enum": CATEGORIES,
    },
    "severity": {
        "type": "string",
        "enum": SEVERITIES,
    },
    "confidence": {
        "type": "number",
        "minimum": 0,
        "maximum": 1,
    },
    "message": {
        "type": "string",
        "minLength": 1,
        "maxLength": 2000,
    },
    "suggestion": {
        "type": "string",
        "maxLength": 1000,
    },
}


def finding_schema() -> dict:
    """Build the JSON Schema for an inline finding."""
    properties = dict(BASE_FINDING_PROPERTIES)
    properties["path"] = {"type": "string", "minLength": 1, "maxLength": 1000}
    properties["line_ref"] = {
        "type": "string",
        "pattern": r"^[LR][1-9][0-9]*$",
    }

    return {
        "type": "object",
        "properties": properties,
        "required": list(properties),
        "additionalProperties": False,
    }


REVIEW_SCHEMA = {
    "type": "object",
    "properties": {
        "review": {
            "type": "string",
            "minLength": 1,
            "maxLength": 5000,
        },
        "inline_findings": {
            "type": "array",
            "maxItems": 20,
            "items": finding_schema(),
        },
        "merge_recommendation": {
            "type": "string",
            "enum": MERGE_RECOMMENDATIONS,
        },
        "change_risk": {
            "type": "string",
            "enum": CHANGE_RISKS,
        },
    },
    "required": [
        "review",
        "inline_findings",
        "merge_recommendation",
        "change_risk",
    ],
    "additionalProperties": False,
}
