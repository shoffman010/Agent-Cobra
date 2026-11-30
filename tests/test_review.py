import json
import os
from time import monotonic
from pathlib import Path
from unittest.mock import Mock

import pytest
from ollama import ChatResponse, Message

from agent_cobra import api
from agent_cobra.review.jobs import JobControl, JobStopped
from agent_cobra.review.trust import evidence_message, tool_evidence, unwrap
from scripts import request_review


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
    envelope = unwrap(client.chat.call_args.kwargs["messages"][-1]["content"])
    assert envelope["source"] == "pull_request"
    assert envelope["content"] == {"dependencies": "(none)", "diff": pr_payload["diff"]}


# The single-round path checks the trust boundary too: a trusted system prompt first,
# and repository data only inside evidence envelopes.
LEGACY_MESSAGES = [
    {"role": "system", "content": "Review the diff."},
    {"role": "user", "content": evidence_message("pull_request", "diff --git a/app.py b/app.py")},
]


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
        {"role": "user", "content": evidence_message("pull_request", pr_payload["diff"])},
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
        Message(role="tool", tool_name="find_callers",
                content=tool_evidence("find_callers", "ok", caller)),
    ]
    assert "tools" not in second.kwargs
    assert first.kwargs["options"] == second.kwargs["options"] == {"num_ctx": 32_768}



def test_cancel_after_inference_prevents_requested_tool():
    control = JobControl(monotonic() + 60)

    def request_tool(**kwargs):
        control.cancelled.set()
        return ChatResponse(message=tool_request("find_callers", {"symbol": "load_items"}))

    client = Mock()
    client.chat.side_effect = request_tool
    find_callers = Mock()
    with pytest.raises(JobStopped):
        api.run_review(
            client, "test-model", [], find_callers=find_callers, control=control,
        )

    find_callers.assert_not_called()
    client.chat.assert_called_once()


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

    assert api.run_review(client, "test-model", LEGACY_MESSAGES, find_callers=find_callers) == final

    find_callers.assert_not_called()
    observation = client.chat.call_args.kwargs["messages"][-1]
    assert observation.role == "tool"
    assert observation.tool_name == name
    assert unwrap(observation.content)["status"] == "rejected"
    assert "rejected" in unwrap(observation.content)["content"]


def test_review_reports_missing_caller_context():
    client = Mock()
    request = tool_request("find_callers", {"symbol": "load_items"})
    final = Message(role="assistant", content="Caller context was unavailable.")
    client.chat.side_effect = [ChatResponse(message=request), ChatResponse(message=final)]
    find_callers = Mock(return_value=None)

    assert api.run_review(client, "test-model", LEGACY_MESSAGES, find_callers=find_callers) == final

    observation = client.chat.call_args.kwargs["messages"][-1]
    assert unwrap(observation.content)["content"] == "No caller context available for load_items."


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


def request_live_review(pr_payload, post_json):
    token = os.getenv("COBRA_TOKEN", "").strip()
    assert token, "Set COBRA_TOKEN in .env"

    remote_url = os.getenv("COBRA_URL", "").strip()
    if remote_url:
        # Prefer the remote Cobra server when a URL is configured.
        try:
            result = request_review.request_review(remote_url, token, pr_payload)
        except ValueError as error:
            pytest.fail(str(error), pytrace=False)
        return 200, json.dumps(result)

    assert os.getenv("OLLAMA_BASE_URL"), "Set OLLAMA_BASE_URL in .env for a local review"
    assert os.getenv("OLLAMA_MODEL"), "Set OLLAMA_MODEL in .env for a local review"
    return post_json("/review", token, pr_payload)


def test_live_review_uses_configured_server(monkeypatch, pr_payload):
    monkeypatch.setenv("COBRA_URL", "https://cobra.example.com/")
    monkeypatch.setenv("COBRA_TOKEN", "review-test-token")
    monkeypatch.delenv("OLLAMA_BASE_URL", raising=False)
    monkeypatch.delenv("OLLAMA_MODEL", raising=False)
    local_post = Mock()
    remote_post = Mock(return_value={"review": "Remote review"})
    monkeypatch.setattr(request_review, "request_review", remote_post)

    status, body = request_live_review(pr_payload, local_post)

    assert (status, json.loads(body)) == (200, {"review": "Remote review"})
    local_post.assert_not_called()
    remote_post.assert_called_once_with(
        "https://cobra.example.com/", "review-test-token", pr_payload,
    )


def test_live_review_uses_local_ollama_without_url(monkeypatch, pr_payload):
    monkeypatch.delenv("COBRA_URL", raising=False)
    monkeypatch.setenv("COBRA_TOKEN", "review-test-token")
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://127.0.0.1:11434")
    monkeypatch.setenv("OLLAMA_MODEL", "test-model")
    local_post = Mock(return_value=(200, '{"review":"Local review"}'))

    assert request_live_review(pr_payload, local_post) == local_post.return_value
    local_post.assert_called_once_with("/review", "review-test-token", pr_payload)


@pytest.mark.skipif(os.getenv("COBRA_LIVE_REVIEW") != "1", reason="run with make test-review")
def test_live_review(pr_payload, post_json):
    pr_payload = {**pr_payload, "review_format": "github_review"}
    repository = os.getenv("COBRA_REPO", "").strip()
    if repository:
        pr_payload["repository"] = repository
    status, body = request_live_review(pr_payload, post_json)

    assert status == 200, f"Cobra /review returned HTTP {status}: {body}"
    response = json.loads(body)
    assert isinstance(response, dict), "Expected a JSON review object"
    review = response.get("review")
    assert isinstance(review, str) and review.strip()
    assert isinstance(response.get("inline_findings"), list), "Expected inline_findings in the structured review"
    preview = " ".join(review.split())
    if len(preview) > 240:
        preview = preview[:239] + "…"
    print(f"\nLive review | {len(response['inline_findings'])} inline findings")
    print(f"  {preview}")
