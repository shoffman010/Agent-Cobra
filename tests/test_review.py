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
    assert client.chat.call_args.kwargs["messages"][-1]["content"] == (
        f"## Dependency code\n(none)\n\n## Diff to review\n{pr_payload['diff']}"
    )
    print(json.loads(body)["review"])


def tool_request(name, arguments):
    return Message(
        role="assistant",
        tool_calls=[
            Message.ToolCall(
                function=Message.ToolCall.Function(name=name, arguments=arguments)
            )
        ],
    )


def test_review_uses_caller_evidence(pr_payload):
    messages = [
        {"role": "system", "content": "Review the diff."},
        {"role": "user", "content": pr_payload["diff"]},
    ]
    client = Mock()
    request = tool_request("find_callers", {"symbol": "load_items"})
    final = Message(role="assistant", content="The unchanged caller iterates over None.")
    client.chat.side_effect = [ChatResponse(message=request), ChatResponse(message=final)]
    caller = "app.py:12: for item in load_items():"
    find_callers = Mock(return_value=caller)

    answer = api.run_review(client, "test-model", messages, find_callers=find_callers)

    assert answer == final
    find_callers.assert_called_once_with("load_items")
    first, second = client.chat.call_args_list
    assert first.kwargs["tools"][0]["function"]["name"] == "find_callers"
    assert first.kwargs["messages"] == messages
    assert len(messages) == 2
    assert second.kwargs["messages"] == [
        *messages,
        request,
        Message(role="tool", tool_name="find_callers", content=caller),
    ]
    assert "tools" not in second.kwargs
    assert first.kwargs["options"] == second.kwargs["options"] == {"num_ctx": 32_768}


def test_review_returns_direct_answer_without_running_tool():
    client = Mock()
    final = Message(role="assistant", content="The diff is self-contained.")
    client.chat.return_value = ChatResponse(message=final)
    find_callers = Mock()

    assert api.run_review(client, "test-model", [], find_callers=find_callers) == final

    client.chat.assert_called_once()
    find_callers.assert_not_called()


@pytest.mark.parametrize(
    ("name", "arguments"),
    [
        ("unknown_tool", {"symbol": "load_items"}),
        ("find_callers", {"symbol": 5}),
        ("find_callers", {"symbol": "load_items", "extra": True}),
        ("find_callers", {"symbol": "load_items()"}),
    ],
    ids=["unknown-name", "wrong-type", "extra-argument", "invalid-symbol"],
)
def test_review_rejects_invalid_tool_request(name, arguments):
    client = Mock()
    request = tool_request(name, arguments)
    final = Message(role="assistant", content="Caller evidence was unavailable.")
    client.chat.side_effect = [ChatResponse(message=request), ChatResponse(message=final)]
    find_callers = Mock()

    assert api.run_review(client, "test-model", [], find_callers=find_callers) == final

    find_callers.assert_not_called()
    observation = client.chat.call_args.kwargs["messages"][-1]
    assert observation.role == "tool"
    assert observation.tool_name == name
    assert "rejected" in observation.content


def test_review_reports_missing_caller_context():
    client = Mock()
    request = tool_request("find_callers", {"symbol": "load_items"})
    final = Message(role="assistant", content="Caller context was unavailable.")
    client.chat.side_effect = [ChatResponse(message=request), ChatResponse(message=final)]
    find_callers = Mock(return_value=None)

    assert api.run_review(client, "test-model", [], find_callers=find_callers) == final

    observation = client.chat.call_args.kwargs["messages"][-1]
    assert observation.content == "No caller context available for load_items."


def test_review_rejects_oversized_tool_batch_before_lookup():
    client = Mock()
    request = tool_request("find_callers", {"symbol": "load_items"})
    request.tool_calls = list(request.tool_calls) * 4
    client.chat.return_value = ChatResponse(message=request)
    find_callers = Mock()

    with pytest.raises(ValueError, match="more than three"):
        api.run_review(client, "test-model", [], find_callers=find_callers)

    client.chat.assert_called_once()
    find_callers.assert_not_called()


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
