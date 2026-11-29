from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agent_cobra.review.validation import parse_review, valid_finding  # noqa: E402

CHANGED_FILES = {"hello.py"}


def finding(**overrides):
    data = {
        "path": "hello.py",
        "line": 5,
        "side": "RIGHT",
        "title": "Incorrect sum implementation",
        "category": "bug",
        "severity": "high",
        "confidence": 0.9,
        "message": "The function subtracts instead of adding.",
        "suggestion": "Use a + b.",
    }
    data.update(overrides)
    return data


def review_json(findings=None, **extra):
    data = {"review": "Overall review", "inline_findings": findings or []}
    data.update(extra)
    return json.dumps(data)


class ParseReviewTests(unittest.TestCase):
    def test_accepts_valid_review(self):
        review = parse_review(review_json([finding()]), CHANGED_FILES)
        self.assertIsNotNone(review)
        self.assertEqual(review["review"], "Overall review")
        self.assertEqual(len(review["inline_findings"]), 1)

    def test_accepts_review_without_findings(self):
        review = parse_review(review_json(), set())
        self.assertEqual(review, {"review": "Overall review", "inline_findings": []})

    def test_rejects_invalid_json(self):
        self.assertIsNone(parse_review("not json", CHANGED_FILES))

    def test_rejects_non_object(self):
        self.assertIsNone(parse_review("[]", CHANGED_FILES))

    def test_rejects_extra_top_level_keys(self):
        self.assertIsNone(parse_review(review_json(extra="x"), CHANGED_FILES))

    def test_rejects_empty_review_text(self):
        data = json.dumps({"review": "   ", "inline_findings": []})
        self.assertIsNone(parse_review(data, CHANGED_FILES))

    def test_rejects_too_many_findings(self):
        self.assertIsNone(parse_review(review_json([finding()] * 21), CHANGED_FILES))

    def test_drops_finding_with_unknown_path_but_keeps_review(self):
        review = parse_review(
            review_json([finding(path="other.py"), finding()]),
            CHANGED_FILES,
        )
        self.assertIsNotNone(review)
        self.assertEqual([f["path"] for f in review["inline_findings"]], ["hello.py"])


class ValidFindingTests(unittest.TestCase):
    def test_valid_inline_finding(self):
        self.assertTrue(valid_finding(finding(), inline=True, changed_files=CHANGED_FILES))

    def test_rejects_bool_confidence(self):
        self.assertFalse(
            valid_finding(finding(confidence=True), inline=True, changed_files=CHANGED_FILES)
        )

    def test_rejects_bool_line(self):
        self.assertFalse(
            valid_finding(finding(line=True), inline=True, changed_files=CHANGED_FILES)
        )

    def test_rejects_unknown_side(self):
        self.assertFalse(
            valid_finding(finding(side="BOTH"), inline=True, changed_files=CHANGED_FILES)
        )

    def test_rejects_unhashable_category(self):
        self.assertFalse(
            valid_finding(finding(category=["bug"]), inline=True, changed_files=CHANGED_FILES)
        )

    def test_rejects_missing_field(self):
        data = finding()
        del data["suggestion"]
        self.assertFalse(valid_finding(data, inline=True, changed_files=CHANGED_FILES))


if __name__ == "__main__":
    unittest.main()
