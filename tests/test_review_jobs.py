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


def test_cancellation_frees_queued_slot_and_discards_running_result(monkeypatch, cobra_server):
    started, release = Event(), Event()
    calls = []

    class HeldOllama:
        def close(self):
            pass

        def chat(self, **kwargs):
            calls.append(kwargs)
            started.set()
            assert release.wait(timeout=5)
            return ChatResponse(message=Message(role="assistant", content="Review result"))

    configure(monkeypatch, HeldOllama())
    with cobra_server() as port:
        def submit():
            code, response = send(port, "POST", "/review/jobs", payload=PAYLOAD)
            assert code == 202
            return response["job_id"]

        base_url = f"http://127.0.0.1:{port}"
        running = submit()
        running_path = f"/review/jobs/{running}"
        try:
            assert started.wait(timeout=2)
            queued = submit()
            queued_path = f"/review/jobs/{queued}"
            assert send(port, "DELETE", queued_path, "chat-only-test-token")[0] == 401
            assert request_review.cancel_review(base_url, TOKEN, queued) == {"status": "cancelled"}
            assert send(port, "GET", queued_path) == (200, {"status": "cancelled"})
            assert send(port, "DELETE", queued_path) == (200, {"status": "cancelled"})
            replacement = submit()
            assert send(port, "DELETE", running_path) == (202, {"status": "cancelling"})
            assert send(port, "GET", running_path) == (200, {"status": "cancelling"})
        finally:
            release.set()

        replacement_path = f"/review/jobs/{replacement}"
        for _ in range(100):
            _, result = send(port, "GET", replacement_path)
            if result["status"] == "succeeded":
                break
            Event().wait(0.01)
        assert result["status"] == "succeeded"
        assert send(port, "GET", running_path) == (200, {"status": "cancelled"})
        assert send(port, "DELETE", replacement_path) == (409, {"status": "succeeded"})
        assert len(calls) == 2


def test_running_result_cannot_escape_host_deadline(monkeypatch, cobra_server):
    from agent_cobra.review import jobs

    now = [100.0]
    monkeypatch.setattr(jobs, "monotonic", lambda: now[0])
    started, release = Event(), Event()

    class HeldOllama:
        def close(self):
            pass

        def chat(self, **kwargs):
            started.set()
            assert release.wait(timeout=5)
            return ChatResponse(message=Message(role="assistant", content="Late content"))

    configure(monkeypatch, HeldOllama())
    with cobra_server() as port:
        try:
            status, submitted = send(port, "POST", "/review/jobs", payload=PAYLOAD)
            assert status == 202
            assert started.wait(timeout=2)
            now[0] += jobs.JOB_DEADLINE
            path = f"/review/jobs/{submitted['job_id']}"
            assert send(port, "GET", path) == (200, {"status": "timed_out"})
        finally:
            release.set()
        assert send(port, "GET", path) == (200, {"status": "timed_out"})


def test_polling_stops_on_cancel_without_returning_a_review(monkeypatch):
    responses = iter([{"job_id": "0" * 32}, {"status": "cancelling"}])
    monkeypatch.setattr(request_review, "send_request", lambda *args: next(responses))
    with pytest.raises(ValueError, match="Cobra review was cancelled"):
        request_review.request_review("https://cobra.example.com", TOKEN, PAYLOAD)
