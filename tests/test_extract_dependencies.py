"""Tests for scripts/extract_dependencies.py: which dependency code is collected for a PR.

Each test builds a small throwaway git repo, commits a "base" version, commits a "PR"
change on top, and runs the script on BASE..HEAD exactly as the workflow does.
"""
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "extract_dependencies.py"

BASE_FILES = {
    "src/pkg/__init__.py": "",
    "src/pkg/util.py": (
        "import os\n"
        "\n"
        "RATE = 0.1\n"
        "\n"
        "def _base(x):\n"
        "    return x * 2\n"
        "\n"
        "def _scale(x):\n"
        "    return _base(x) + RATE\n"
        "\n"
        "def compute(x):\n"
        "    x = x + 0\n"
        "    return _scale(x)\n"
        "\n"
        "def unrelated():\n"
        "    return 42\n"
    ),
    "src/pkg/helpers.py": "def helper():\n    return 'h'\n",
    "src/pkg/app.py": (
        "import json\n"
        "from .util import compute\n"
        "from pkg import helpers\n"
        "\n"
        "def run():\n"
        "    return compute(1)\n"
        "\n"
        "def greet():\n"
        "    return helpers.helper()\n"
    ),
    "src/pkg/cli.py": "from .app import run\n\ndef main():\n    print(run())\n",
    "src/pkg/web.py": "from pkg import app\n\nx = app.run()\n",
    "src/pkg/other.py": "def run():\n    return 'a different run'\n\nrun()\n",
    "src/pkg/report.py": "from .util import unrelated\n\nvalue = unrelated()\n",
    "README.md": "hello\n",
}


def git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True
    ).stdout


def write(repo: Path, files: dict[str, str | None]) -> None:
    """Write files; a value of None deletes that file."""
    for path, content in files.items():
        target = repo / path
        if content is None:
            target.unlink()
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    git(tmp_path, "init", "-q")
    git(tmp_path, "config", "user.email", "test@example.com")
    git(tmp_path, "config", "user.name", "Test")
    git(tmp_path, "config", "commit.gpgsign", "false")
    git(tmp_path, "config", "core.hooksPath", "/dev/null")  # don't run repo hooks
    write(tmp_path, BASE_FILES)
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-q", "-m", "base")
    return tmp_path


def make_pr(repo: Path, files: dict[str, str | None]) -> str:
    """Commit `files` as the PR and return the script's output for base..PR."""
    write(repo, files)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "pr")
    result = subprocess.run(
        [sys.executable, "-I", str(SCRIPT), "HEAD~1", "HEAD"],
        cwd=repo, capture_output=True, text=True, check=True,
    )
    print(result.stdout)  # visible with `pytest -s`: the exact dependency content
    return result.stdout


def change_run(repo: Path) -> str:
    app = BASE_FILES["src/pkg/app.py"].replace("compute(1)", "compute(2) + helpers.helper()")
    return make_pr(repo, {"src/pkg/app.py": app})


def test_imported_function_is_included(repo):
    out = change_run(repo)
    assert "### src/pkg/util.py: compute" in out
    assert "def compute(x):" in out


def test_unused_function_is_left_out(repo):
    out = change_run(repo)
    assert "def unrelated" not in out


def test_same_file_helpers_and_constants_are_followed(repo):
    out = change_run(repo)
    # compute -> _scale -> _base and RATE
    assert "def _scale(x):" in out
    assert "def _base(x):" in out
    assert "RATE = 0.1" in out


def test_library_imports_are_ignored(repo):
    out = change_run(repo)
    assert "import os" not in out  # util.py's own imports aren't copied
    assert "json" not in out  # app.py's stdlib import has no repo file


def test_module_import_sends_the_module(repo):
    out = change_run(repo)  # app.py has: from pkg import helpers
    assert "### src/pkg/helpers.py" in out
    assert "def helper():" in out


def test_callers_of_changed_function_are_listed(repo):
    out = change_run(repo)
    assert "### Callers of run (changed in src/pkg/app.py)" in out
    assert "src/pkg/cli.py:4:    print(run())" in out
    assert "src/pkg/web.py:3:x = app.run()" in out


def test_same_named_function_elsewhere_is_not_a_caller(repo):
    out = change_run(repo)
    assert "src/pkg/other.py" not in out


def test_dependency_changed_in_the_pr_is_not_repeated(repo):
    # Both app.py and util.py change: util.py is already in the diff.
    app = BASE_FILES["src/pkg/app.py"].replace("compute(1)", "compute(3)")
    util = BASE_FILES["src/pkg/util.py"].replace("RATE = 0.1", "RATE = 0.2")
    out = make_pr(repo, {"src/pkg/app.py": app, "src/pkg/util.py": util})
    assert "### src/pkg/util.py" not in out


def test_non_python_change_gives_no_output(repo):
    out = make_pr(repo, {"README.md": "hello again\n"})
    assert out.strip() == ""


def test_size_limit_is_respected(repo, monkeypatch):
    big = "def compute(x):\n" + "    x += 1\n" * 6_000 + "    return x\n"
    write(repo, {"src/pkg/util.py": big})
    git(repo, "commit", "-qam", "big base")
    out = change_run(repo)
    assert "(more context omitted: size limit)" in out
    assert len(out) < 45_000


# --- PRs that delete code or files ---------------------------------------------


def without_unrelated() -> str:
    return BASE_FILES["src/pkg/util.py"].replace("def unrelated():\n    return 42\n", "")


def test_deleted_function_still_used_is_reported(repo):
    out = make_pr(repo, {"src/pkg/util.py": without_unrelated()})
    assert "### Still uses unrelated (removed from src/pkg/util.py)" in out
    assert "src/pkg/report.py:3:value = unrelated()" in out


def test_deleted_function_removed_with_its_users_is_fine(repo):
    out = make_pr(repo, {"src/pkg/util.py": without_unrelated(), "src/pkg/report.py": None})
    assert "Still uses" not in out


def test_deleted_file_still_imported_is_reported(repo):
    out = make_pr(repo, {"src/pkg/helpers.py": None})
    assert "### Still uses helper (deleted file src/pkg/helpers.py)" in out
    assert "src/pkg/app.py:9:    return helpers.helper()" in out
    assert "def helper():" not in out  # the deleted code itself is in the diff, not repeated


def test_deleted_file_nobody_imports_gives_no_output(repo):
    # other.py has its own run(); callers of pkg.app.run must not be blamed on it.
    out = make_pr(repo, {"src/pkg/other.py": None})
    assert out.strip() == ""


def test_moved_file_old_users_are_reported(repo):
    out = make_pr(repo, {
        "src/pkg/tools.py": BASE_FILES["src/pkg/helpers.py"],
        "src/pkg/helpers.py": None,
    })
    assert "### Still uses helper (deleted file src/pkg/helpers.py)" in out


def test_deleted_lines_inside_function_list_its_callers(repo):
    util = BASE_FILES["src/pkg/util.py"].replace("    x = x + 0\n", "")
    out = make_pr(repo, {"src/pkg/util.py": util})
    assert "### Callers of compute (changed in src/pkg/util.py)" in out
    assert "src/pkg/app.py:6:    return compute(1)" in out
    assert "Still uses" not in out  # compute still exists


def test_diff_shows_the_deleted_content(repo):
    make_pr(repo, {"src/pkg/helpers.py": None})
    diff = git(repo, "diff", "HEAD~1...HEAD")  # what gh pr diff sends as "Diff to review"
    print(diff)
    assert "deleted file mode" in diff
    assert "-def helper():" in diff
