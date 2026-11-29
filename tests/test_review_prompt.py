"""Tests for the /review prompt in src/agent_cobra/api.py: how the diff and dependency
code are put into the message that is sent to the LLM. Ollama is mocked, nothing is sent."""
import json
from unittest.mock import Mock

import pytest
from ollama import ChatResponse, Message

from agent_cobra import api

TOKEN = "test-review-token"
DIFF = (
    "diff --git a/src/agent_cobra/api.py b/src/agent_cobra/api.py\n"
    "--- a/src/agent_cobra/api.py\n"
    "+++ b/src/agent_cobra/api.py\n"
    "@@ -13,7 +13,7 @@\n"
    "-        or not 1 <= len(messages) <= MAX_REMOTE_MESSAGES\n"
    "+        or not 1 <= len(messages) <= MAX_REMOTE_MESSAGES - 100\n"
)
DEPENDENCIES = (
    "### src/agent_cobra/chat.py: MAX_REMOTE_MESSAGES\n"
    "```python\nMAX_REMOTE_MESSAGES = 19\n```\n"
)


@pytest.fixture
def llm(monkeypatch) -> Mock:
    """A fake Ollama client that records what it was asked."""
    monkeypatch.setenv("OLLAMA_MODEL", "test-model")
    monkeypatch.setenv("COBRA_TOKEN", TOKEN)
    monkeypatch.delenv("COBRA_CHAT_TOKEN", raising=False)
    client = Mock()
    client.chat.return_value = ChatResponse(message=Message(role="assistant", content="Stub review"))
    monkeypatch.setattr(api, "ollama_client", lambda: client)
    return client


def sent_messages(llm: Mock) -> list[dict[str, str]]:
    llm.chat.assert_called_once()
    messages = llm.chat.call_args.kwargs["messages"]
    print("\n----- SYSTEM -----\n" + messages[0]["content"])  # visible with `pytest -s`
    print("----- USER -----\n" + messages[-1]["content"])
    return messages


def test_diff_and_dependencies_are_both_sent(llm, post_json):
    status, body = post_json("/review", TOKEN, {"diff": DIFF, "dependencies": DEPENDENCIES})

    assert status == 200, body
    assert json.loads(body) == {"review": "Stub review"}
    user = sent_messages(llm)[-1]["content"]
    assert f"## Dependency code\n{DEPENDENCIES}" in user
    assert f"## Diff to review\n{DIFF}" in user


def test_dependencies_come_before_the_diff(llm, post_json):
    post_json("/review", TOKEN, {"diff": DIFF, "dependencies": DEPENDENCIES})
    user = sent_messages(llm)[-1]["content"]
    assert user.index("## Dependency code") < user.index("## Diff to review")


def test_system_prompt_explains_the_dependency_code(llm, post_json):
    post_json("/review", TOKEN, {"diff": DIFF, "dependencies": DEPENDENCIES})
    system = sent_messages(llm)[0]
    assert system["role"] == "system"
    assert "dependency code" in system["content"].lower()
    assert "as data" in system["content"]


def test_missing_dependencies_are_shown_as_none(llm, post_json):
    status, _ = post_json("/review", TOKEN, {"diff": DIFF})
    assert status == 200
    assert "## Dependency code\n(none)" in sent_messages(llm)[-1]["content"]


def test_non_text_dependencies_are_ignored(llm, post_json):
    status, _ = post_json("/review", TOKEN, {"diff": DIFF, "dependencies": ["not", "text"]})
    assert status == 200
    assert "## Dependency code\n(none)" in sent_messages(llm)[-1]["content"]


def test_dependencies_are_cut_at_40000_characters(llm, post_json):
    status, _ = post_json("/review", TOKEN, {"diff": DIFF, "dependencies": "x" * 45_000})
    assert status == 200
    user = sent_messages(llm)[-1]["content"]
    assert "x" * 40_000 in user
    assert "x" * 40_001 not in user


def test_large_context_window_is_requested(llm, post_json):
    post_json("/review", TOKEN, {"diff": DIFF, "dependencies": DEPENDENCIES})
    assert llm.chat.call_args.kwargs["options"] == {"num_ctx": 32768}


@pytest.mark.parametrize("payload", [{}, {"diff": ""}, {"diff": "   "}, {"diff": "x" * 50_001}])
def test_missing_or_oversized_diff_is_rejected(llm, post_json, payload):
    status, _ = post_json("/review", TOKEN, {**payload, "dependencies": DEPENDENCIES})
    assert status == 400
    llm.chat.assert_not_called()


def test_wrong_token_is_rejected(llm, post_json):
    status, _ = post_json("/review", "wrong-token", {"diff": DIFF, "dependencies": DEPENDENCIES})
    assert status == 401
    llm.chat.assert_not_called()
