"""Create a disposable repository for demonstrating a Cobra review."""
import argparse
import os
import subprocess
import tempfile
from pathlib import Path

from scripts.target_repo import target_git


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target", default="", help="New directory; defaults to a temporary directory")
    args = parser.parse_args()
    try:
        target = create_sandbox(Path(args.target) if args.target else None)
    except FileExistsError:
        raise SystemExit("Choose a TARGET directory that does not already exist.") from None
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
        raise SystemExit("Could not create the sandbox. Check Git and the target directory.") from None

    print(f"Created sandbox: {target}")
    print("Baseline: main")
    print(f"Demo branch: {DEMO_BRANCH} (one intentionally failing test)")


def create_sandbox(target: Path | None = None) -> Path:
    if target is None:
        target = Path(tempfile.mkdtemp(prefix="cobra-sandbox-"))
    else:
        target = target.expanduser().absolute()
        target.mkdir(exist_ok=False)

    def git(*args: str) -> None:
        target_git(
            target,
            "-c", f"core.hooksPath={os.devnull}",
            "-c", "commit.gpgsign=false",
            "-c", "user.name=Cobra Sandbox",
            "-c", "user.email=cobra-sandbox@example.invalid",
            *args,
        )

    git("init", "--quiet", "--initial-branch=main", "--template=")
    for name, contents in DEMO_FILES.items():
        file = target / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(contents, encoding="utf-8")
    git("add", "--", *DEMO_FILES)
    git("commit", "--quiet", "-m", "Add passing report test and CI workflow")

    git("switch", "--quiet", "-c", DEMO_BRANCH)
    (target / "items.py").write_text(REGRESSION_SOURCE, encoding="utf-8")
    git("commit", "--quiet", "-m", "Return None when there are no items", "--", "items.py")
    return target.resolve()


DEMO_BRANCH = "demo/caller-regression"
PASSING_SOURCE = """def load_items() -> list[str]:
    return []
"""
REGRESSION_SOURCE = """def load_items() -> list[str] | None:
    return None
"""
DEMO_FILES = {
    "items.py": PASSING_SOURCE,
    "report.py": """from items import load_items


def render() -> list[str]:
    return [item.upper() for item in load_items()]
""",
    "tests/test_report.py": """import unittest

from report import render


class ReportTests(unittest.TestCase):
    def test_empty_report_has_no_rows(self):
        self.assertEqual(render(), [])
""",
    ".github/workflows/sandbox-tests.yaml": """name: Sandbox tests

on:
  pull_request:

permissions:
  contents: read

jobs:
  test:
    runs-on: ubuntu-latest
    timeout-minutes: 3
    steps:
      - uses: actions/checkout@11bd71901bbe5b1630ceea73d27597364c9af683 # v4.2.2
        with:
          ref: ${{ github.event.pull_request.head.sha }}
          persist-credentials: false
      - name: Run report tests
        run: python3 -m unittest discover -s tests -v
""",
}


if __name__ == "__main__":
    main()
