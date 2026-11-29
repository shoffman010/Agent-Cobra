import unittest

from agent_cobra.review.diff_parser import DiffParseError, annotate_diff


class AnnotateDiffTests(unittest.TestCase):
    def test_added_and_deleted_lines_get_references(self):
        diff = (
            "diff --git a/hello.py b/hello.py\n"
            "index 1111111..2222222 100644\n"
            "--- a/hello.py\n"
            "+++ b/hello.py\n"
            "@@ -1,2 +1,2 @@\n"
            " def sum(a, b):\n"
            "-    return a + b\n"
            "+    return a - b\n"
        )

        annotated, refs = annotate_diff(diff)

        self.assertIn("C L1 R1 | def sum(a, b):\n", annotated)
        self.assertIn("L2 | -    return a + b\n", annotated)
        self.assertIn("R2 | +    return a - b\n", annotated)
        self.assertEqual(refs[("hello.py", "L2")], (2, "LEFT"))
        self.assertEqual(refs[("hello.py", "R2")], (2, "RIGHT"))
        self.assertNotIn(("hello.py", "R1"), refs)

    def test_multiple_hunks_keep_absolute_line_numbers(self):
        diff = (
            "diff --git a/sample.py b/sample.py\n"
            "--- a/sample.py\n"
            "+++ b/sample.py\n"
            "@@ -2,1 +2,1 @@\n"
            "-old_one\n"
            "+new_one\n"
            "@@ -20,1 +20,1 @@\n"
            "-old_two\n"
            "+new_two\n"
        )

        _, refs = annotate_diff(diff)

        self.assertEqual(refs[("sample.py", "L2")], (2, "LEFT"))
        self.assertEqual(refs[("sample.py", "R2")], (2, "RIGHT"))
        self.assertEqual(refs[("sample.py", "L20")], (20, "LEFT"))
        self.assertEqual(refs[("sample.py", "R20")], (20, "RIGHT"))

    def test_multiple_files_get_separate_reference_maps(self):
        diff = (
            "diff --git a/first.py b/first.py\n"
            "--- a/first.py\n"
            "+++ b/first.py\n"
            "@@ -1 +1 @@\n"
            "-first_old\n"
            "+first_new\n"
            "diff --git a/second.py b/second.py\n"
            "--- a/second.py\n"
            "+++ b/second.py\n"
            "@@ -10 +10 @@\n"
            "-second_old\n"
            "+second_new\n"
        )

        _, refs = annotate_diff(diff)

        self.assertEqual(refs[("first.py", "R1")], (1, "RIGHT"))
        self.assertEqual(refs[("second.py", "R10")], (10, "RIGHT"))

    def test_new_file_starts_at_line_one(self):
        diff = (
            "diff --git a/new.py b/new.py\n"
            "new file mode 100644\n"
            "--- /dev/null\n"
            "+++ b/new.py\n"
            "@@ -0,0 +1,2 @@\n"
            "+def hello():\n"
            "+    return 'hi'\n"
        )

        annotated, refs = annotate_diff(diff)

        self.assertIn("R1 | +def hello():\n", annotated)
        self.assertEqual(refs[("new.py", "R1")], (1, "RIGHT"))
        self.assertEqual(refs[("new.py", "R2")], (2, "RIGHT"))

    def test_deleted_file_uses_old_path_and_left_side(self):
        diff = (
            "diff --git a/old.py b/old.py\n"
            "deleted file mode 100644\n"
            "--- a/old.py\n"
            "+++ /dev/null\n"
            "@@ -1 +0,0 @@\n"
            "-print('gone')\n"
        )

        _, refs = annotate_diff(diff)

        self.assertEqual(refs[("old.py", "L1")], (1, "LEFT"))

    def test_no_newline_marker_does_not_consume_line(self):
        diff = (
            "diff --git a/a.py b/a.py\n"
            "--- a/a.py\n"
            "+++ b/a.py\n"
            "@@ -1 +1 @@\n"
            "-old\n"
            "\\ No newline at end of file\n"
            "+new\n"
            "\\ No newline at end of file\n"
        )

        annotated, refs = annotate_diff(diff)

        self.assertIn("L1 | -old\n", annotated)
        self.assertIn("R1 | +new\n", annotated)
        self.assertEqual(refs[("a.py", "R1")], (1, "RIGHT"))

    def test_malformed_hunk_is_rejected(self):
        diff = (
            "diff --git a/a.py b/a.py\n"
            "--- a/a.py\n"
            "+++ b/a.py\n"
            "@@ -1,2 +1,2 @@\n"
            "+only one added line\n"
        )

        with self.assertRaises(DiffParseError):
            annotate_diff(diff)

    def test_blank_context_line_is_treated_as_context(self):
        diff = (
            "--- a/x.py\n"
            "+++ b/x.py\n"
            "@@ -1,3 +1,3 @@\n"
            " a\n"
            "\n"
            "-b\n"
            "+c\n"
        )

        annotated, refs = annotate_diff(diff)

        self.assertIn("C L2 R2 | \n", annotated)
        self.assertEqual(refs[("x.py", "L3")], (3, "LEFT"))
        self.assertEqual(refs[("x.py", "R3")], (3, "RIGHT"))

    def test_header_like_content_inside_hunk_is_a_changed_line(self):
        diff = (
            "diff --git a/notes.md b/notes.md\n"
            "--- a/notes.md\n"
            "+++ b/notes.md\n"
            "@@ -1,2 +1,2 @@\n"
            "--- old rule\n"
            "+++ new rule\n"
            "-diff --git is text here\n"
            "+diff --git is text here too\n"
        )

        annotated, refs = annotate_diff(diff)

        self.assertIn("L1 | --- old rule\n", annotated)
        self.assertIn("R1 | +++ new rule\n", annotated)
        self.assertEqual(refs[("notes.md", "R2")], (2, "RIGHT"))
        self.assertEqual({path for path, _ in refs}, {"notes.md"})

    def test_sections_without_hunks_are_passed_through(self):
        diff = (
            "diff --git a/img.png b/img.png\n"
            "Binary files a/img.png and b/img.png differ\n"
            "diff --git a/old.py b/new.py\n"
            "similarity index 100%\n"
            "rename from old.py\n"
            "rename to new.py\n"
            "diff --git a/c.py b/c.py\n"
            "--- a/c.py\n"
            "+++ b/c.py\n"
            "@@ -1 +1 @@\n"
            "-x\n"
            "+y\n"
        )

        annotated, refs = annotate_diff(diff)

        self.assertIn("Binary files a/img.png and b/img.png differ\n", annotated)
        self.assertEqual(set(refs), {("c.py", "L1"), ("c.py", "R1")})

    def test_quoted_path_is_decoded(self):
        diff = (
            'diff --git "a/my file.py" "b/my file.py"\n'
            '--- "a/my file.py"\n'
            '+++ "b/my file.py"\n'
            "@@ -1 +1 @@\n"
            "-x\n"
            "+y\n"
        )

        _, refs = annotate_diff(diff)

        self.assertEqual(refs[("my file.py", "R1")], (1, "RIGHT"))

    def test_hunk_without_file_header_is_rejected(self):
        with self.assertRaises(DiffParseError):
            annotate_diff("@@ -1 +1 @@\n-x\n+y\n")


if __name__ == "__main__":
    unittest.main()
