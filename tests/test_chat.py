import json
from unittest.mock import Mock

import pytest
from ollama import ChatResponse, Message

from agent_cobra import api


@pytest.fixture
def chat_client(monkeypatch):
    monkeypatch.setenv("OLLAMA_MODEL", "test-model")
    monkeypatch.setenv("COBRA_TOKEN", "test-review-token")
    monkeypatch.setenv("COBRA_CHAT_TOKEN", "test-chat-token")
    client = Mock()
    client.chat.return_value = ChatResponse(
        message=Message(role="assistant", content="  It was Cedar.  ")
    )
    monkeypatch.setattr(api, "ollama_client", lambda: client)
    return client


def test_chat_returns_reply_from_conversation_history(post_json, chat_client):
    messages = [
        {"role": "user", "content": "My project is called Cedar."},
        {"role": "assistant", "content": "Got it."},
        {"role": "user", "content": "What was its name?"},
    ]

    status, body = post_json("/chat", "test-chat-token", {"messages": messages})

    assert status == 200, body
    assert json.loads(body) == {"reply": "It was Cedar."}
    chat_client.chat.assert_called_once_with(
        model="test-model", messages=messages, options={"num_predict": 512}
    )


@pytest.mark.parametrize(
    "messages",
    [
        [{"role": "system", "content": "Invalid role"}],
        [{"role": "user", "content": "Hi"}, {"role": "assistant", "content": "Hello"}],
        [{"role": "user", "content": "  "}],
    ],
    ids=["system-message", "ends-with-assistant", "blank-content"],
)
def test_chat_rejects_invalid_history(post_json, chat_client, messages):
    status, _ = post_json("/chat", "test-chat-token", {"messages": messages})

    assert status == 400
    chat_client.chat.assert_not_called()


def test_chat_rejects_review_token(post_json, chat_client):
    payload = {"messages": [{"role": "user", "content": "Hi"}]}

    status, _ = post_json("/chat", "test-review-token", payload)

    assert status == 401
    chat_client.chat.assert_not_called()


def test_chat_is_disabled_without_chat_token(monkeypatch, post_json, chat_client):
    monkeypatch.delenv("COBRA_CHAT_TOKEN")
    payload = {"messages": [{"role": "user", "content": "Hi"}]}

    status, _ = post_json("/chat", "test-chat-token", payload)

    assert status == 404
    chat_client.chat.assert_not_called()


def test_chat_rejects_empty_model_reply(post_json, chat_client):
    chat_client.chat.return_value.message.content = "  "
    payload = {"messages": [{"role": "user", "content": "Hi"}]}

    status, _ = post_json("/chat", "test-chat-token", payload)

    assert status == 502
