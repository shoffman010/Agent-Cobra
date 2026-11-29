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

BASE_FINDING_PROPERTIES = {
    "title": {
        "type": "string",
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
        "maxLength": 2000,
    },
    "suggestion": {
        "type": "string",
        "maxLength": 1000,
    },
}
