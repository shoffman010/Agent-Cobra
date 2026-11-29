import json
from http.client import HTTPConnection
from threading import Event

import pytest
from ollama import ChatResponse, Message

from agent_cobra import api
from scripts import request_review

TOKEN = "review-job-test-token"
PAYLOAD = {"repository": "example/project", "diff": "+pass"}


def send(port, method, path, token=TOKEN, payload=None):
    connection = HTTPConnection("127.0.0.1", port, timeout=2)
    try:
        connection.request(
            method, path, None if payload is None else json.dumps(payload),
            {"Authorization": f"Bearer {token}"},
        )
        response = connection.getresponse()
        data = response.read()
        if response.getheader("Content-Type") == "application/json":
            assert response.getheader("Cache-Control") == "no-store"
            data = json.loads(data)
        return response.status, data
    finally:
        connection.close()


def configure(monkeypatch, client):
    monkeypatch.setenv("COBRA_TOKEN", TOKEN)
    monkeypatch.setenv("COBRA_CHAT_TOKEN", "chat-only-test-token")
    monkeypatch.setenv("COBRA_REPO", "example/project")
    monkeypatch.setenv("OLLAMA_MODEL", "test-model")
    monkeypatch.setattr(api, "ollama_client", lambda **kwargs: client)


def test_job_acknowledgment_polling_and_queue(monkeypatch, cobra_server):
    started = Event()
    finished = Event()

    class SlowOllama:
        def close(self):
            pass

        def chat(self, **kwargs):
            started.set()
            assert finished.wait(timeout=5)
            return ChatResponse(message=Message(role="assistant", content="Review result"))

    configure(monkeypatch, SlowOllama())
    monkeypatch.setattr(request_review, "sleep", lambda _: Event().wait(0.01))
    with cobra_server() as port:
        try:
            assert send(port, "POST", "/review/jobs", "bad-token", PAYLOAD)[0] == 401
            assert send(port, "POST", "/review/jobs", payload={"diff": "+pass"})[0] == 403

            code, accepted = send(port, "POST", "/review/jobs", payload=PAYLOAD)
            assert code == 202
            assert started.wait(timeout=2)
            path = f"/review/jobs/{accepted['job_id']}"
            assert send(port, "GET", path, "chat-only-test-token")[0] == 401
            assert send(port, "GET", path) == (200, {"status": "running"})

            code, queued = send(port, "POST", "/review/jobs", payload=PAYLOAD)
            assert code == 202
            queued_path = f"/review/jobs/{queued['job_id']}"
            assert send(port, "GET", queued_path) == (200, {"status": "queued"})
            assert send(port, "POST", "/review/jobs", payload=PAYLOAD)[0] == 503
        finally:
            finished.set()

        for _ in range(20):
            _, status = send(port, "GET", path)
            if status["status"] == "succeeded":
                break
            Event().wait(0.01)
        assert status == {"status": "succeeded", "result": {"review": "Review result"}}
        assert send(port, "GET", "/review/jobs/" + "0" * 32)[0] == 404
        assert request_review.request_review(
            f"http://127.0.0.1:{port}", TOKEN, PAYLOAD,
        ) == {"review": "Review result"}


def test_background_model_failure_has_safe_error(monkeypatch, cobra_server):
    class BrokenOllama:
        def close(self):
            pass

        def chat(self, **kwargs):
            raise ConnectionError("internal model details")

    configure(monkeypatch, BrokenOllama())
    monkeypatch.setattr(request_review, "sleep", lambda _: Event().wait(0.01))
    with cobra_server() as port:
        with pytest.raises(ValueError, match=r"Cobra review failed\. Ollama request failed"):
            request_review.request_review(f"http://127.0.0.1:{port}", TOKEN, PAYLOAD)
