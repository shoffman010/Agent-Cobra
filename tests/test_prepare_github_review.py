from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts.prepare_github_review import (  # noqa: E402
    ReviewPreparationError,
    build_github_review_payload,
    parse_changed_diff_lines,
    prepare_from_files,
)

NEW_FILE_DIFF = """diff --git a/hello.py b/hello.py
new file mode 100644
index 0000000..1234567
--- /dev/null
+++ b/hello.py
@@ -0,0 +1,8 @@
+def hello():
+    return "Hello"
+
+def sum(a, b):
+    return a - b
+
+def divide(a, b):
+    return a / b
"""

MODIFIED_FILE_DIFF = """diff --git a/math.py b/math.py
index 1234567..abcdef0 100644
--- a/math.py
+++ b/math.py
@@ -1,3 +1,3 @@
 def calculate(value):
-    return value - 1
+    return value + 1
 
@@ -10,3 +10,3 @@
 def other(value):
-    return value * 2
+    return value / 2
 
"""

DELETED_FILE_DIFF = """diff --git a/old.py b/old.py
deleted file mode 100644
index 1234567..0000000
--- a/old.py
+++ /dev/null
@@ -1,2 +0,0 @@
-def old_function():
-    return False
"""


def valid_finding(**overrides):
    finding = {
        "path": "hello.py",
        "line": 5,
        "side": "RIGHT",
        "title": "Incorrect sum implementation",
        "category": "bug",
        "severity": "high",
        "confidence": 0.99,
        "message": "The function subtracts instead of adding.",
        "suggestion": "Use a + b.",
    }
    finding.update(overrides)
    return finding


def valid_pr_data(files=None):
    return {
        "number": 10,
        "headRefOid": "d359ea15323cff42bb75aac97f82b48e01dcee55",
        "files": files if files is not None else [{"path": "hello.py"}],
    }


class ParseChangedDiffLinesTests(unittest.TestCase):
    def test_records_added_lines_in_right_side(self):
        changed = parse_changed_diff_lines(NEW_FILE_DIFF)
        self.assertEqual(changed["hello.py"]["RIGHT"], set(range(1, 9)))
        self.assertEqual(changed["hello.py"]["LEFT"], set())

    def test_records_added_and_deleted_lines_in_modified_file(self):
        changed = parse_changed_diff_lines(MODIFIED_FILE_DIFF)
        self.assertEqual(changed["math.py"]["LEFT"], {2, 11})
        self.assertEqual(changed["math.py"]["RIGHT"], {2, 11})

    def test_deleted_file_uses_old_path_and_left_side(self):
        changed = parse_changed_diff_lines(DELETED_FILE_DIFF)
        self.assertEqual(changed["old.py"]["LEFT"], {1, 2})
        self.assertEqual(changed["old.py"]["RIGHT"], set())

    def test_decodes_quoted_paths_with_spaces(self):
        diff = '''diff --git "a/my\\040file.py" "b/my\\040file.py"
--- "a/my\\040file.py"
+++ "b/my\\040file.py"
@@ -1 +1 @@
-old = 1
+new = 2
'''
        changed = parse_changed_diff_lines(diff)
        self.assertIn("my file.py", changed)
        self.assertEqual(changed["my file.py"]["RIGHT"], {1})


class BuildGitHubReviewPayloadTests(unittest.TestCase):
    def test_builds_github_payload_from_valid_finding(self):
        cobra = {
            "review": "## Overall review\\nA small bug was found.",
            "inline_findings": [valid_finding()],
        }
        payload, warnings = build_github_review_payload(cobra, valid_pr_data(), NEW_FILE_DIFF)

        self.assertEqual(warnings, [])
        self.assertEqual(payload["commit_id"], valid_pr_data()["headRefOid"])
        self.assertEqual(payload["event"], "COMMENT")
        self.assertTrue(payload["body"].endswith(cobra["review"]))
        self.assertIn("Review integrity: unverified", payload["body"])
        self.assertEqual(len(payload["comments"]), 1)
        self.assertEqual(payload["comments"][0]["path"], "hello.py")
        self.assertEqual(payload["comments"][0]["line"], 5)
        self.assertEqual(payload["comments"][0]["side"], "RIGHT")
        self.assertIn("[HIGH] Incorrect sum implementation", payload["comments"][0]["body"])
        self.assertIn("Use a + b.", payload["comments"][0]["body"])

    def test_deleted_line_can_use_left_side(self):
        finding = valid_finding(
            path="old.py",
            line=2,
            side="LEFT",
        )
        cobra = {"review": "Review text", "inline_findings": [finding]}
        pr = valid_pr_data(files=[{"path": "old.py"}])

        payload, warnings = build_github_review_payload(cobra, pr, DELETED_FILE_DIFF)

        self.assertEqual(warnings, [])
        self.assertEqual(payload["comments"][0]["side"], "LEFT")
        self.assertEqual(payload["comments"][0]["line"], 2)

    def test_skips_finding_on_unchanged_context_line(self):
        finding = valid_finding(path="math.py", line=1)
        cobra = {"review": "Review text", "inline_findings": [finding]}
        pr = valid_pr_data(files=[{"path": "math.py"}])

        payload, warnings = build_github_review_payload(cobra, pr, MODIFIED_FILE_DIFF)

        self.assertEqual(payload["comments"], [])
        self.assertEqual(len(warnings), 1)
        self.assertIn("not an added/deleted line", warnings[0])

    def test_skips_finding_for_file_not_in_pr(self):
        finding = valid_finding(path="other.py")
        cobra = {"review": "Review text", "inline_findings": [finding]}

        payload, warnings = build_github_review_payload(cobra, valid_pr_data(), NEW_FILE_DIFF)

        self.assertEqual(payload["comments"], [])
        self.assertIn("not listed among", warnings[0])

    def test_skips_duplicate_comment_locations(self):
        cobra = {
            "review": "Review text",
            "inline_findings": [valid_finding(), valid_finding(title="Duplicate finding")],
        }

        payload, warnings = build_github_review_payload(cobra, valid_pr_data(), NEW_FILE_DIFF)

        self.assertEqual(len(payload["comments"]), 1)
        self.assertIn("duplicate location", warnings[0])

    def test_skips_invalid_finding_fields_but_keeps_overall_review(self):
        cobra = {
            "review": "Review text",
            "inline_findings": [valid_finding(confidence=True)],
        }

        payload, warnings = build_github_review_payload(cobra, valid_pr_data(), NEW_FILE_DIFF)

        self.assertTrue(payload["body"].endswith("Review text"))
        self.assertIn("publication_discarded_findings", payload["body"])
        self.assertEqual(payload["comments"], [])
        self.assertIn("confidence", warnings[0])

    def test_skips_unhashable_category_without_crashing(self):
        cobra = {
            "review": "Review text",
            "inline_findings": [valid_finding(category={"unexpected": "object"})],
        }

        payload, warnings = build_github_review_payload(cobra, valid_pr_data(), NEW_FILE_DIFF)

        self.assertEqual(payload["comments"], [])
        self.assertIn("category is not supported", warnings[0])

    def test_allows_review_without_inline_findings(self):
        cobra = {"review": "No actionable problems found.", "inline_findings": []}

        payload, warnings = build_github_review_payload(cobra, valid_pr_data(), NEW_FILE_DIFF)

        self.assertEqual(payload["comments"], [])
        self.assertEqual(warnings, [])

    def test_accepts_merge_recommendation_and_still_posts_comment(self):
        cobra = {
            "review": "Rename only.",
            "inline_findings": [],
            "merge_recommendation": "approve",
        }

        payload, _ = build_github_review_payload(cobra, valid_pr_data(), NEW_FILE_DIFF)

        self.assertEqual(payload["event"], "COMMENT")
        self.assertNotIn("merge_recommendation", payload)

    def test_accepts_change_risk_and_does_not_publish_it(self):
        cobra = {
            "review": "Rename only.",
            "inline_findings": [],
            "merge_recommendation": "approve",
            "change_risk": "low",
        }

        payload, _ = build_github_review_payload(cobra, valid_pr_data(), NEW_FILE_DIFF)

        self.assertNotIn("change_risk", payload)

    def test_rejects_unknown_top_level_key(self):
        with self.assertRaises(ReviewPreparationError):
            build_github_review_payload(
                {"review": "Review text", "inline_findings": [], "event": "APPROVE"},
                valid_pr_data(),
                NEW_FILE_DIFF,
            )

    def test_rejects_malformed_top_level_response(self):
        with self.assertRaises(ReviewPreparationError):
            build_github_review_payload(
                {"summary": "Wrong format", "inline_findings": []},
                valid_pr_data(),
                NEW_FILE_DIFF,
            )

    def test_rejects_invalid_head_sha(self):
        pr = valid_pr_data()
        pr["headRefOid"] = "not-a-sha"
        with self.assertRaises(ReviewPreparationError):
            build_github_review_payload(
                {"review": "Review text", "inline_findings": []},
                pr,
                NEW_FILE_DIFF,
            )

    def test_writes_payload_to_output_file(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            cobra_path = root / "cobra.json"
            pr_path = root / "pr.json"
            diff_path = root / "pr.diff"
            output_path = root / "out" / "github-review.json"

            cobra_path.write_text(
                json.dumps({"review": "Review text", "inline_findings": [valid_finding()]}),
                encoding="utf-8",
            )
            pr_path.write_text(json.dumps(valid_pr_data()), encoding="utf-8")
            diff_path.write_text(NEW_FILE_DIFF, encoding="utf-8")

            warnings = prepare_from_files(cobra_path, pr_path, diff_path, output_path)
            output = json.loads(output_path.read_text(encoding="utf-8"))

            self.assertEqual(warnings, [])
            self.assertTrue(output["body"].endswith("Review text"))
            self.assertEqual(len(output["comments"]), 1)


if __name__ == "__main__":
    unittest.main()
