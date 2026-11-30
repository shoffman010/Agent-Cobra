"""Tests for the review agent's read-only tools (src/agent_cobra/review/tools.py)."""
import pytest

from agent_cobra.review.tools import (
    MAX_READ_LINES,
    MAX_RESULT_CHARS,
    MAX_SNAPSHOT_CHARS,
    TOOL_NAMES,
    TOOL_SCHEMAS,
    ReviewTools,
    ToolError,
    parse_snapshot,
    snapshot_omitted,
)

FILES = {
    "src/pkg/items.py": (
        "def load_items(source):\n"
        "    if not source:\n"
        "        return None\n"
        "    return list(source)\n"
    ),
    "src/pkg/report.py": (
        "from .items import load_items\n"
        "\n"
        "def total(source):\n"
        "    return sum(item.price for item in load_items(source))\n"
    ),
    "src/pkg/models.py": (
        "class Item:\n"
        "    @property\n"
        "    def price(self):\n"
        "        return 1\n"
    ),
    "README.md": "Run load_items to fetch items.\n",
}
DIFF = (
    "diff --git a/src/pkg/items.py b/src/pkg/items.py\n"
    "--- a/src/pkg/items.py\n"
    "+++ b/src/pkg/items.py\n"
    "@@ -3 +3 @@\n"
    "-        return []\n"
    "+        return None\n"
    "diff --git a/README.md b/README.md\n"
    "--- a/README.md\n"
    "+++ b/README.md\n"
    "@@ -1 +1 @@\n"
    "-Run it.\n"
    "+Run load_items to fetch items.\n"
)


@pytest.fixture
def tools() -> ReviewTools:
    return ReviewTools(dict(FILES), DIFF)


# --- each tool ------------------------------------------------------------------


def test_list_files_all_and_by_directory(tools):
    assert tools.run("list_files", {}).splitlines() == sorted(FILES)
    assert tools.run("list_files", {"directory": "src/pkg/"}).splitlines() == [
        "src/pkg/items.py", "src/pkg/models.py", "src/pkg/report.py",
    ]
    assert "No files" in tools.run("list_files", {"directory": "docs"})


def test_read_file_returns_numbered_lines(tools):
    out = tools.run("read_file", {"path": "src/pkg/items.py", "start_line": 2, "end_line": 3})
    assert out == (
        "src/pkg/items.py lines 2-3 of 4:\n"
        "2:     if not source:\n"
        "3:         return None"
    )


def test_read_file_caps_default_range():
    tools = ReviewTools({"big.py": "\n".join(f"x{i} = {i}" for i in range(1, 501))})
    out = tools.run("read_file", {"path": "big.py", "start_line": 1})
    assert f"lines 1-{MAX_READ_LINES} of 500" in out
    assert f"{MAX_READ_LINES + 1}:" not in out


def test_read_file_past_the_end(tools):
    assert "has only 4 lines" in tools.run("read_file", {"path": "src/pkg/items.py", "start_line": 99})


def test_grep_with_and_without_glob(tools):
    assert tools.run("grep", {"text": "load_items"}).splitlines() == [
        "README.md:1: Run load_items to fetch items.",
        "src/pkg/items.py:1: def load_items(source):",
        "src/pkg/report.py:1: from .items import load_items",
        "src/pkg/report.py:4: return sum(item.price for item in load_items(source))",
    ]
    assert "README.md" not in tools.run("grep", {"text": "load_items", "path_glob": "*.py"})
    assert "No lines contain" in tools.run("grep", {"text": "does_not_exist"})


def test_find_callers_finds_calls_not_definitions_or_imports(tools):
    assert tools.run("find_callers", {"symbol": "load_items"}) == (
        "src/pkg/report.py:4: return sum(item.price for item in load_items(source))"
    )
    assert "No calls to unused" in tools.run("find_callers", {"symbol": "unused"})


def test_get_definition_includes_decorators_and_classes(tools):
    out = tools.run("get_definition", {"symbol": "price"})
    assert out.startswith("src/pkg/models.py lines 2-4:\n    @property")
    assert "class Item:" in tools.run("get_definition", {"symbol": "Item"})
    assert "No definition of missing" in tools.run("get_definition", {"symbol": "missing"})


def test_get_diff_for_one_file(tools):
    out = tools.run("get_diff", {"path": "src/pkg/items.py"})
    assert out.startswith("diff --git a/src/pkg/items.py b/src/pkg/items.py")
    assert "+        return None" in out
    assert "README" not in out
    assert "not changed in this PR" in tools.run("get_diff", {"path": "src/pkg/report.py"})


def test_files_with_syntax_errors_are_skipped():
    tools = ReviewTools({"bad.py": "def (:\n", "ok.py": "def f():\n    g()\n"})
    assert tools.run("find_callers", {"symbol": "g"}) == "ok.py:2: g()"


def test_results_are_capped():
    tools = ReviewTools({"big.md": "match " * 2_000 + "\n"})
    out = tools.run("read_file", {"path": "big.md"})
    assert len(out) <= MAX_RESULT_CHARS
    assert out.endswith("[line truncated]")
    # The header must not claim the cut line, and it does not count as read.
    assert out.startswith("big.md line 1 of 1 is too long; only its beginning is shown:\n")
    assert "lines 1-1" not in out
    assert tools.last_read == ("big.md", None)


def test_long_line_after_short_ones_is_left_for_the_next_call():
    tools = ReviewTools({"mixed.py": "short\n" + "y" * 5_000 + "\n"})
    out = tools.run("read_file", {"path": "mixed.py"})

    assert out == "mixed.py lines 1-1 of 2:\n1: short"
    assert tools.last_read == ("mixed.py", (1, 1))


def test_read_file_returns_whole_lines_and_a_true_range():
    tools = ReviewTools({"wide.py": "\n".join("x" * 100 for _ in range(150))})
    out = tools.run("read_file", {"path": "wide.py"})

    assert len(out) <= MAX_RESULT_CHARS
    assert "[Result truncated]" not in out
    path, (start, end) = tools.last_read
    assert (path, start) == ("wide.py", 1)
    assert 1 < end < 150
    assert out.startswith(f"wide.py lines 1-{end} of 150:\n")
    assert out.rstrip().endswith(f"{end}: " + "x" * 100)


def test_read_file_records_the_range_read(tools):
    tools.run("read_file", {"path": "src/pkg/items.py", "start_line": 2, "end_line": 3})
    assert tools.last_read == ("src/pkg/items.py", (2, 3))
    tools.run("list_files", {})
    assert tools.last_read is None
    tools.run("read_file", {"path": "src/pkg/items.py", "start_line": 99})
    assert tools.last_read == ("src/pkg/items.py", None)


# --- rejected requests ------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "arguments", "message"),
    [
        ("delete_file", {"path": "x"}, "Unknown tool"),
        ("read_file", ["src/pkg/items.py"], "JSON object"),
        ("read_file", {"path": "src/pkg/items.py", "mode": "w"}, "Unexpected argument"),
        ("read_file", {}, "'path'"),
        ("read_file", {"path": "../../etc/passwd"}, "not in the snapshot"),
        ("read_file", {"path": "src/pkg/items.py", "start_line": 0}, "positive integer"),
        ("read_file", {"path": "src/pkg/items.py", "start_line": True}, "positive integer"),
        ("read_file", {"path": "src/pkg/items.py", "start_line": 5, "end_line": 2}, "before"),
        ("grep", {"text": ""}, "'text'"),
        ("find_callers", {"symbol": "load_items()"}, "plain Python name"),
        ("get_definition", {"symbol": 5}, "'symbol'"),
    ],
)
def test_invalid_requests_raise_tool_error(tools, name, arguments, message):
    with pytest.raises(ToolError, match=message):
        tools.run(name, arguments)


def test_every_schema_has_a_handler(tools):
    assert {schema["function"]["name"] for schema in TOOL_SCHEMAS} == TOOL_NAMES
    for name in TOOL_NAMES:
        assert callable(getattr(tools, f"_{name}"))


# --- snapshot validation ------------------------------------------------------------


def test_parse_snapshot_accepts_valid_files():
    assert parse_snapshot({"files": {"a.py": "x = 1\n"}}) == {"a.py": "x = 1\n"}


@pytest.mark.parametrize(
    "snapshot",
    [
        None,
        {},
        {"files": []},
        {"files": {"../secret": "x"}},
        {"files": {"/etc/passwd": "x"}},
        {"files": {"a//b.py": "x"}},
        {"files": {"a\\b.py": "x"}},
        {"files": {"a.py": 5}},
        {"files": {"a.py": "x" * (MAX_SNAPSHOT_CHARS + 1)}},
    ],
)
def test_parse_snapshot_rejects_bad_input(snapshot):
    with pytest.raises(ValueError):
        parse_snapshot(snapshot)


# --- find_tests ------------------------------------------------------------------------

TEST_FILES = {
    "src/pkg/__init__.py": "",
    "src/pkg/items.py": "def load_items():\n    return []\n\ndef unused():\n    return 1\n",
    "src/pkg/report.py": "from .items import load_items\n",
    "tests/conftest.py": "from pkg.items import load_items\n\ndef fixture():\n    load_items()\n",
    "tests/test_items.py": (
        "from pkg.items import load_items\n"
        "\n"
        "def test_empty():\n"
        "    assert load_items() == []\n"
        "\n"
        "def test_other():\n"
        "    assert True\n"
    ),
    "tests/test_report_module.py": (
        "import unittest\n"
        "from pkg import items\n"
        "\n"
        "class ReportTests(unittest.TestCase):\n"
        "    def test_uses_attribute(self):\n"
        "        self.assertEqual(items.load_items(), [])\n"
    ),
    "tests/test_unrelated.py": "def test_nothing():\n    assert 1\n",
}


@pytest.fixture
def test_tools() -> ReviewTools:
    return ReviewTools(dict(TEST_FILES))


def test_find_tests_by_symbol_finds_name_and_attribute_uses(test_tools):
    assert test_tools.run("find_tests", {"symbol": "load_items"}).splitlines() == [
        "tests/test_items.py:3: test_empty",
        "tests/test_report_module.py:5: test_uses_attribute",
    ]


def test_find_tests_by_symbol_ignores_conftest_and_non_tests(test_tools):
    out = test_tools.run("find_tests", {"symbol": "load_items"})
    assert "conftest" not in out
    assert "test_other" not in out
    assert "src/pkg/report.py" not in out


def test_find_tests_by_symbol_reports_untested_code(test_tools):
    assert test_tools.run("find_tests", {"symbol": "unused"}) == "No tests use unused."


def test_find_tests_by_path_finds_importing_and_named_test_files(test_tools):
    assert test_tools.run("find_tests", {"path": "src/pkg/items.py"}).splitlines() == [
        "tests/test_items.py: 2 tests: test_empty (line 3), test_other (line 6)",
        "tests/test_report_module.py: 1 tests: test_uses_attribute (line 5)",
    ]


def test_find_tests_by_path_for_a_package_init(test_tools):
    out = test_tools.run("find_tests", {"path": "src/pkg/__init__.py"})
    assert "tests/test_report_module.py" in out  # from pkg import items


def test_find_tests_by_path_reports_missing_tests(test_tools):
    assert test_tools.run("find_tests", {"path": "src/pkg/report.py"}) == (
        "No test file imports or is named after report."
    )


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        ({}, "exactly one"),
        ({"symbol": "load_items", "path": "src/pkg/items.py"}, "exactly one"),
        ({"symbol": "load_items()"}, "plain Python name"),
        ({"path": "README.md"}, "Python file"),
        ({"path": ""}, "'path'"),
    ],
)
def test_find_tests_rejects_bad_requests(test_tools, arguments, message):
    with pytest.raises(ToolError, match=message):
        test_tools.run("find_tests", arguments)


# --- incomplete snapshot --------------------------------------------------------------


@pytest.fixture
def partial_tools() -> ReviewTools:
    return ReviewTools(dict(FILES), DIFF, omitted=3)


@pytest.mark.parametrize(
    ("name", "arguments"),
    [
        ("list_files", {}),
        ("grep", {"text": "load_items"}),
        ("grep", {"text": "nothing matches this"}),
        ("find_callers", {"symbol": "load_items"}),
        ("get_definition", {"symbol": "missing"}),
        ("find_tests", {"symbol": "load_items"}),
    ],
)
def test_search_tools_warn_when_the_snapshot_is_incomplete(partial_tools, name, arguments):
    out = partial_tools.run(name, arguments)
    assert out.endswith(
        "[The snapshot is incomplete: 3 repository file(s) were left out because of size "
        "limits. Results may be missing.]"
    )


@pytest.mark.parametrize(
    ("name", "arguments"),
    [
        ("read_file", {"path": "src/pkg/items.py"}),
        ("get_diff", {"path": "src/pkg/items.py"}),
    ],
)
def test_exact_tools_do_not_warn(partial_tools, name, arguments):
    assert "incomplete" not in partial_tools.run(name, arguments)


def test_complete_snapshot_has_no_warning(tools):
    assert "incomplete" not in tools.run("grep", {"text": "load_items"})


def test_missing_file_in_incomplete_snapshot_may_still_exist(partial_tools):
    with pytest.raises(ToolError, match="may exist but be too large to include"):
        partial_tools.run("read_file", {"path": "src/pkg/huge.py"})


def test_warning_survives_the_size_cap():
    huge_function = "def f():\n" + "    x = 1\n" * 1_000  # source far above the result cap
    tools = ReviewTools({"big.py": huge_function}, omitted=1)
    out = tools.run("get_definition", {"symbol": "f"})
    assert len(out) <= MAX_RESULT_CHARS
    assert "[Result truncated]" in out
    assert out.endswith("Results may be missing.]")


def test_snapshot_omitted_count():
    assert snapshot_omitted({"files": {}}) == 0
    assert snapshot_omitted({"files": {}, "omitted": 12}) == 12
    for bad in (-1, True, "3", 1.5):
        with pytest.raises(ValueError):
            snapshot_omitted({"files": {}, "omitted": bad})


@pytest.mark.parametrize(("tool", "arguments", "code"), [
    ("run_shell", {"command": "example"}, "unknown_tool"),
    ("write_file", {"path": "src/pkg/items.py", "content": "new"}, "unknown_tool"),
    ("_python_trees", {}, "unknown_tool"),
    ("x" * 1_000, {}, "unknown_tool"),
    ("list_files", {"repository": "other/project"}, "invalid_arguments"),
    ("read_file", {"path": "src/pkg/items.py", "repo": "other/project"}, "invalid_arguments"),
    ("grep", {"text": ["items"]}, "invalid_arguments"),
    ("grep", {"text": "x" * 201}, "invalid_arguments"),
    ("grep", {"text": "items", "path_glob": None}, "invalid_arguments"),
    ("find_callers", {"symbol": "s" * 129}, "invalid_arguments"),
    ("read_file", {"path": "x" * 501}, "invalid_arguments"),
    ("read_file", {"path": "src/pkg/items.py", "start_line": "2"}, "invalid_arguments"),
    ("read_file", {"path": "src/pkg/items.py", "end_line": 2.0}, "invalid_arguments"),
    ("read_file", {"path": "src/pkg/items.py", "start_line": -2}, "invalid_arguments"),
    ("read_file", {"path": "src/pkg/items.py", "end_line": 10**50}, "invalid_arguments"),
    ("read_file", {"path": "src/pkg/items.py", "start_line": 1, "end_line": 201}, "invalid_arguments"),
    ("list_files", {"directory": "../src"}, "path_denied"),
    ("grep", {"text": "items", "path_glob": "/private/*"}, "path_denied"),
    ("find_tests", {"path": "other/project/app.py"}, "path_denied"),
    ("get_diff", {"path": ".env"}, "path_denied"),
])
def test_tool_boundary_rejects_unauthorized_requests(tools, tool, arguments, code):
    with pytest.raises(ToolError) as rejected:
        tools.run(tool, arguments)
    assert rejected.value.code == code


@pytest.mark.parametrize("path", [
    "../secret.txt", "/secret.txt", "C:/private.txt", r"..\private.txt",
    r"\\host\share\private.txt", "src/%2e%2e/private.txt", "src/%252e%252e/private.txt",
    "src/．．/private.txt", "src∕private.txt", "src/\u202efile.py", "src/\ud800.py",
    ".env", "config/.ENV.production", "config/credentials.json", ".ssh/config",
    "src/secret.pem", ".git/config",
])
def test_path_policy_matches_at_snapshot_load_and_tool_dispatch(tools, path):
    with pytest.raises(ValueError, match="Invalid snapshot file"):
        parse_snapshot({"files": {path: "private"}})
    with pytest.raises(ToolError) as rejected:
        tools.run("read_file", {"path": path})
    assert rejected.value.code == "path_denied"


def test_snapshot_is_a_read_only_copy_and_paths_are_literal():
    files = {"src/café.py": "x = 1", ".env.example": "TOKEN=placeholder"}
    authorized = ReviewTools(files)
    files["src/café.py"] = "changed"
    files["later.py"] = "added after authorization"

    assert "x = 1" in authorized.run("read_file", {"path": "src/café.py"})
    assert ".env.example" in authorized.run("list_files", {})
    with pytest.raises(TypeError):
        authorized.files["later.py"] = "injected"
    for denied in ("later.py", "src/cafe\u0301.py", "src/CAFÉ.py"):
        with pytest.raises(ToolError, match="not in the snapshot"):
            authorized.run("read_file", {"path": denied})


def test_diff_lookup_cannot_return_a_different_path_with_matching_header_suffix():
    diff = (
        "diff --git a/.env b/src/items.py\n"
        "--- a/.env\n+++ b/src/items.py\n@@ -1 +1 @@\n-private\n+public\n"
        "diff --git a/src/items.py b/src/items.py\n"
        "--- a/src/items.py\n+++ b/src/items.py\n@@ -1 +1 @@\n-old\n+safe\n"
    )
    tool = ReviewTools({"src/items.py": "safe"}, diff)
    assert "+safe" in tool.run("get_diff", {"path": "src/items.py"})
    assert "private" not in tool.run("get_diff", {"path": "src/items.py"})


def test_repository_binding_rejects_foreign_snapshot_before_tool_construction():
    from agent_cobra.review.request import RequestError, prepare_review

    with pytest.raises(RequestError) as rejected:
        prepare_review({"repository": "other/project", "snapshot": {"files": {"x.py": "x"}}}, "owner/project")
    assert rejected.value.status == 403
