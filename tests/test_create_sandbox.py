import subprocess
import sys

import pytest

from scripts.create_sandbox import DEMO_BRANCH, create_sandbox
from scripts.target_repo import git_environment, preview_payload, target_git


def test_sandbox_produces_a_reviewable_regression(tmp_path):
    sandbox = create_sandbox(tmp_path / "new sandbox")

    assert target_git(sandbox, "branch", "--show-current").stdout.strip() == DEMO_BRANCH
    assert not target_git(sandbox, "remote").stdout.strip()
    assert not (sandbox / ".env").exists()

    payload = preview_payload(sandbox, "example/cobra-sandbox", "main", DEMO_BRANCH)
    assert "+    return None" in payload["diff"]
    assert "report.py" not in payload["diff"]
    assert "report.py" in payload["dependencies"]

    for branch, status in ((DEMO_BRANCH, 1), ("main", 0)):
        target_git(sandbox, "switch", "--quiet", branch)
        result = subprocess.run(
            [sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests"],
            cwd=sandbox, env=git_environment(), capture_output=True, text=True, timeout=10,
        )
        assert result.returncode == status, result.stderr
        if status:
            assert "TypeError" in result.stderr


def test_sandbox_refuses_an_existing_directory(tmp_path):
    original = tmp_path / "keep.txt"
    original.write_text("keep me", encoding="utf-8")

    with pytest.raises(FileExistsError):
        create_sandbox(tmp_path)

    assert original.read_text(encoding="utf-8") == "keep me"
