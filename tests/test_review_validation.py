import json
import unittest

from agent_cobra.review.validation import parse_review


class ParseReviewTests(unittest.TestCase):
    def setUp(self):
        self.changed_files = {"hello.py"}
        self.line_references = {
            ("hello.py", "R2"): (2, "RIGHT"),
            ("hello.py", "L2"): (2, "LEFT"),
        }

    @staticmethod
    def finding(**overrides):
        finding = {
            "path": "hello.py",
            "line_ref": "R2",
            "title": "Incorrect implementation of sum",
            "category": "bug",
            "severity": "high",
            "confidence": 0.99,
            "message": "The function subtracts instead of adding.",
            "suggestion": "Replace a - b with a + b.",
        }
        finding.update(overrides)
        return finding

    def parse(self, findings):
        content = json.dumps(
            {
                "review": "The PR contains a logic regression.",
                "inline_findings": findings,
            }
        )
        return parse_review(content, self.changed_files, self.line_references)

    def test_right_reference_is_converted_to_github_coordinates(self):
        result = self.parse([self.finding()])

        self.assertIsNotNone(result)
        finding = result["inline_findings"][0]
        self.assertEqual(finding["line"], 2)
        self.assertEqual(finding["side"], "RIGHT")
        self.assertNotIn("line_ref", finding)

    def test_left_reference_is_converted_to_left_side(self):
        result = self.parse([self.finding(line_ref="L2")])

        self.assertEqual(result["inline_findings"][0]["line"], 2)
        self.assertEqual(result["inline_findings"][0]["side"], "LEFT")

    def test_unknown_line_reference_is_skipped_but_review_is_preserved(self):
        result = self.parse([self.finding(line_ref="R99")])

        self.assertEqual(result["review"], "The PR contains a logic regression.")
        self.assertEqual(result["inline_findings"], [])

    def test_file_not_in_changed_files_is_skipped(self):
        result = self.parse([self.finding(path="secret.py")])

        self.assertEqual(result["inline_findings"], [])

    def test_duplicate_coordinates_are_deduplicated(self):
        result = self.parse(
            [self.finding(), self.finding(title="Duplicate finding")]
        )

        self.assertEqual(len(result["inline_findings"]), 1)

    def test_invalid_top_level_response_is_rejected(self):
        content = json.dumps(
            {
                "review": "Review text.",
                "inline_findings": [],
                "unexpected": True,
            }
        )

        result = parse_review(content, self.changed_files, self.line_references)

        self.assertIsNone(result)

    def test_review_without_findings_is_accepted(self):
        self.assertEqual(
            self.parse([]),
            {
                "review": "The PR contains a logic regression.",
                "inline_findings": [],
                "merge_recommendation": "needs_human_review",
                "change_risk": "high",
            },
        )

    def test_valid_merge_recommendation_is_preserved(self):
        content = json.dumps(
            {
                "review": "Rename only.",
                "inline_findings": [],
                "merge_recommendation": "approve",
                "change_risk": "low",
            }
        )

        result = parse_review(content, self.changed_files, self.line_references)

        self.assertEqual(result["merge_recommendation"], "approve")

    def recommend(self, findings, recommendation):
        content = json.dumps(
            {
                "review": "Review.",
                "inline_findings": findings,
                "merge_recommendation": recommendation,
                "change_risk": "low",
            }
        )
        return parse_review(content, self.changed_files, self.line_references)

    def test_skipped_finding_turns_approve_into_human_review(self):
        # A critical finding with a line reference that is not in the diff.
        lost = self.finding(severity="critical", line_ref="R99")

        result = self.recommend([lost], "approve")

        self.assertEqual(result["inline_findings"], [])
        self.assertEqual(result["merge_recommendation"], "needs_human_review")

    def test_duplicate_finding_turns_approve_into_human_review(self):
        findings = [self.finding(severity="low"), self.finding(severity="critical")]

        result = self.recommend(findings, "approve")

        self.assertEqual(len(result["inline_findings"]), 1)
        self.assertEqual(result["merge_recommendation"], "needs_human_review")

    def test_skipped_finding_keeps_request_changes(self):
        result = self.recommend([self.finding(line_ref="R99")], "request_changes")

        self.assertEqual(result["merge_recommendation"], "request_changes")

    def test_valid_findings_keep_approve(self):
        result = self.recommend([self.finding(severity="low")], "approve")

        self.assertEqual(result["merge_recommendation"], "approve")

    def test_change_risk_other_than_low_turns_approve_into_human_review(self):
        for risk in ("medium", "high"):
            with self.subTest(risk=risk):
                content = json.dumps({
                    "review": "No problems found.",
                    "inline_findings": [],
                    "merge_recommendation": "approve",
                    "change_risk": risk,
                })
                result = parse_review(content, self.changed_files, self.line_references)

                self.assertEqual(result["merge_recommendation"], "needs_human_review")
                self.assertEqual(result["change_risk"], risk)

    def test_missing_or_invalid_change_risk_is_high(self):
        for value in (None, "LOW", "none", 1, ["low"]):
            with self.subTest(value=value):
                review = {"review": "Review.", "inline_findings": [], "merge_recommendation": "approve"}
                if value is not None:
                    review["change_risk"] = value
                result = parse_review(json.dumps(review), self.changed_files, self.line_references)

                self.assertEqual(result["change_risk"], "high")
                self.assertEqual(result["merge_recommendation"], "needs_human_review")

    def test_low_risk_keeps_approve(self):
        content = json.dumps({
            "review": "Rename only.",
            "inline_findings": [],
            "merge_recommendation": "approve",
            "change_risk": "low",
        })
        result = parse_review(content, self.changed_files, self.line_references)

        self.assertEqual(result["merge_recommendation"], "approve")
        self.assertEqual(result["change_risk"], "low")

    def test_low_risk_never_upgrades_a_stricter_recommendation(self):
        content = json.dumps({
            "review": "Bug.",
            "inline_findings": [],
            "merge_recommendation": "request_changes",
            "change_risk": "low",
        })
        result = parse_review(content, self.changed_files, self.line_references)

        self.assertEqual(result["merge_recommendation"], "request_changes")

    def test_invalid_merge_recommendation_falls_back_to_human_review(self):
        for value in ("APPROVE", "merge", ["approve"], None, True):
            with self.subTest(value=value):
                content = json.dumps(
                    {"review": "Review.", "inline_findings": [], "merge_recommendation": value}
                )

                result = parse_review(content, self.changed_files, self.line_references)

                self.assertEqual(result["merge_recommendation"], "needs_human_review")

    def test_invalid_json_is_rejected(self):
        self.assertIsNone(parse_review("not json", self.changed_files, self.line_references))

    def test_non_object_is_rejected(self):
        self.assertIsNone(parse_review("[]", self.changed_files, self.line_references))

    def test_empty_review_text_is_rejected(self):
        content = json.dumps({"review": "   ", "inline_findings": []})
        self.assertIsNone(parse_review(content, self.changed_files, self.line_references))

    def test_too_many_findings_are_rejected(self):
        self.assertIsNone(self.parse([self.finding()] * 21))

    def test_invalid_findings_are_skipped(self):
        missing_field = self.finding()
        del missing_field["suggestion"]
        invalid = [
            self.finding(confidence=True),
            self.finding(category=["bug"]),
            self.finding(severity={"high": 1}),
            self.finding(line_ref=["R2"]),
            self.finding(line_ref="C2"),
            self.finding(path=["hello.py"]),
            missing_field,
            "not a finding",
        ]

        for finding in invalid:
            with self.subTest(finding=finding):
                result = self.parse([finding])
                self.assertIsNotNone(result)
                self.assertEqual(result["inline_findings"], [])


if __name__ == "__main__":
    unittest.main()
