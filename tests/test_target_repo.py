import json
import subprocess
from pathlib import Path
from unittest.mock import Mock
from urllib.parse import urlsplit

import httpx
import pytest
from ollama import ChatResponse, Message

from agent_cobra import api
from scripts import target_repo


def git(target: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=target, capture_output=True, check=True)


@pytest.fixture
def checkout(tmp_path):
    target = tmp_path / "copied test folder"
    target.mkdir()
    git(target, "init", "-q")
    git(target, "config", "user.name", "Cobra test")
    git(target, "config", "user.email", "test@example.com")
    git(target, "config", "commit.gpgsign", "false")
    git(target, "config", "core.hooksPath", str(target / "disabled-hooks"))
    (target / "items.py").write_text("def load_items():\n    return []\n")
    (target / "report.py").write_text(
        "from items import load_items\n\nfor item in load_items():\n    print(item)\n"
    )
    git(target, "add", ".")
    git(target, "commit", "-qm", "baseline")
    (target / "items.py").write_text("def load_items():\n    return None\n")
    git(target, "commit", "-qam", "change")
    return target


def test_install_validates_origin_and_is_repeatable(checkout):
    git(checkout, "remote", "add", "origin", "git@github.com:example/project.git")

    with pytest.raises(ValueError, match="does not match"):
        target_repo.install_ci(checkout, "example/other")

    assert target_repo.install_ci(checkout, "example/project") == list(target_repo.CI_FILES)
    for name in target_repo.CI_FILES:
        assert (checkout / name).read_bytes() == (target_repo.COBRA_ROOT / name).read_bytes()
    assert target_repo.install_ci(checkout, "example/project") == []


def test_install_conflict_leaves_other_files_unwritten(checkout):
    git(checkout, "remote", "add", "origin", "https://github.com/example/project.git")
    script = checkout / target_repo.CI_FILES[-1]
    script.parent.mkdir(parents=True)
    script.write_text("# existing custom script\n")

    with pytest.raises(ValueError, match="Refusing to overwrite"):
        target_repo.install_ci(checkout, "example/project")

    assert script.read_text() == "# existing custom script\n"
    assert not (checkout / target_repo.CI_FILES[0]).exists()


def test_preview_sends_committed_caller_context_to_cobra(checkout, monkeypatch, post_json):
    monkeypatch.setenv("COBRA_REPO", "example/project")
    monkeypatch.setenv("COBRA_TOKEN", "test-review-token")
    monkeypatch.setenv("COBRA_URL", "https://cobra.example.com")
    monkeypatch.setenv("OLLAMA_MODEL", "test-model")
    monkeypatch.delenv("COBRA_CHAT_TOKEN", raising=False)
    model = Mock()
    model.chat.return_value = ChatResponse(
        message=Message(role="assistant", content="The unchanged caller iterates over None.")
    )
    monkeypatch.setattr(api, "ollama_client", lambda: model)

    def route_to_test_server(url, *, headers, json, timeout, follow_redirects):
        # Use the actual HTTP handler on an ephemeral port in place of the tunnel.
        status, body = post_json(
            urlsplit(url).path,
            headers["Authorization"].removeprefix("Bearer "),
            json,
        )
        return httpx.Response(status, text=body, request=httpx.Request("POST", url))

    post = Mock(side_effect=route_to_test_server)
    monkeypatch.setattr(httpx, "post", post)
    (checkout / "items.py").write_text("def load_items():\n    return ['uncommitted']\n")

    payload = target_repo.preview_payload(checkout, "example/project", "HEAD~1", "HEAD")
    review = target_repo.request_review(payload)

    assert review == "The unchanged caller iterates over None."
    post.assert_called_once_with(
        "https://cobra.example.com/review",
        headers={"Authorization": "Bearer test-review-token"},
        json=payload,
        timeout=100.0,
        follow_redirects=False,
    )
    assert payload["repository"] == "example/project"
    assert len(payload["head_sha"]) in (40, 64)
    assert "report.py" not in payload["diff"]
    assert "COBRA_TOKEN" not in json.dumps(payload)
    model.chat.assert_called_once()
    content = model.chat.call_args.kwargs["messages"][-1]["content"]
    assert "+    return None" in content
    assert "report.py:3:for item in load_items():" in content
    assert "uncommitted" not in content
