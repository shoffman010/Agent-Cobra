import pytest
from pydantic import ValidationError

from hackathon.schemas import Category, Finding, ReviewResult, Severity


def make_finding(**overrides) -> dict:
    data = {
        "file_path": "src/app.py",
        "line_number": 10,
        "severity": "high",
        "category": "bug",
        "description": "Off-by-one error",
        "suggestion": "Use < instead of <=",
    }
    return data | overrides


def test_valid_finding():
    finding = Finding(**make_finding())
    assert finding.severity is Severity.HIGH
    assert finding.category is Category.BUG


def test_line_number_must_be_positive():
    with pytest.raises(ValidationError):
        Finding(**make_finding(line_number=0))


def test_invalid_severity_rejected():
    with pytest.raises(ValidationError):
        Finding(**make_finding(severity="urgent"))


def test_review_result_from_json():
    result = ReviewResult.model_validate_json(
        '{"findings": [' + Finding(**make_finding()).model_dump_json() + "]}"
    )
    assert len(result.findings) == 1
