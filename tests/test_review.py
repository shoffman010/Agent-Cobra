import json
import os
from pathlib import Path
from unittest.mock import Mock

import pytest
from ollama import ChatResponse, Message

from agent_cobra import api


@pytest.fixture
def pr_payload() -> dict[str, object]:
    fixture = Path(__file__).parent / "fixtures" / "review-pr.json"
    return json.loads(fixture.read_text(encoding="utf-8"))


def test_review_sends_fixture_diff(monkeypatch, pr_payload, post_json):
    monkeypatch.setenv("OLLAMA_MODEL", "test-model")
    monkeypatch.setenv("COBRA_TOKEN", "test-review-token")
    monkeypatch.delenv("COBRA_CHAT_TOKEN", raising=False)
    client = Mock()
    client.chat.return_value = ChatResponse(
        message=Message(role="assistant", content="Stub review: load_items can return None.")
    )
    monkeypatch.setattr(api, "ollama_client", lambda: client)

    status, body = post_json("/review", "test-review-token", pr_payload)

    assert status == 200, body
    assert json.loads(body) == {"review": client.chat.return_value.message.content}
    client.chat.assert_called_once()
    assert client.chat.call_args.kwargs["messages"][-1]["content"] == pr_payload["diff"]
    print(json.loads(body)["review"])


@pytest.mark.skipif(os.getenv("COBRA_LIVE_REVIEW") != "1", reason="run with make test-review")
def test_live_review(pr_payload, post_json):
    assert os.getenv("OLLAMA_BASE_URL"), "Set OLLAMA_BASE_URL in .env"
    assert os.getenv("OLLAMA_MODEL"), "Set OLLAMA_MODEL in .env"
    token = os.getenv("COBRA_TOKEN")
    assert token, "Set COBRA_TOKEN in .env"

    status, body = post_json("/review", token, pr_payload)

    assert status == 200, body
    review = json.loads(body)["review"]
    assert isinstance(review, str) and review.strip()
    print(review)
