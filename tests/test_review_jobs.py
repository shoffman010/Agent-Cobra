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


def check_http(step, response, expected_code):
    code, body = response
    state = body.get("status") if isinstance(body, dict) else None
    detail = f" | {state}" if state is not None else ""
    print(f"  {step:<46} HTTP {code}{detail}")
    assert code == expected_code
    return body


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
    print("\nQueue capacity | one running, one waiting")
    with cobra_server() as port:
        try:
            check_http("Submit with an invalid token", send(port, "POST", "/review/jobs", "bad-token", PAYLOAD), 401)
            check_http("Submit outside the allowed repo", send(port, "POST", "/review/jobs", payload={"diff": "+pass"}), 403)

            accepted = check_http("Submit review A", send(port, "POST", "/review/jobs", payload=PAYLOAD), 202)
            assert started.wait(timeout=2)
            path = f"/review/jobs/{accepted['job_id']}"
            check_http("Poll A with the chat token", send(port, "GET", path, "chat-only-test-token"), 401)
            assert check_http("Poll A", send(port, "GET", path), 200) == {"status": "running"}

            queued = check_http("Submit review B", send(port, "POST", "/review/jobs", payload=PAYLOAD), 202)
            queued_path = f"/review/jobs/{queued['job_id']}"
            assert check_http("Poll B", send(port, "GET", queued_path), 200) == {"status": "queued"}
            check_http("Submit C while both slots are occupied", send(port, "POST", "/review/jobs", payload=PAYLOAD), 503)
        finally:
            finished.set()

        for _ in range(20):
            response = send(port, "GET", path)
            if response[1]["status"] == "succeeded":
                break
            Event().wait(0.01)
        assert check_http("Poll A after the worker is released", response, 200) == {
            "status": "succeeded", "result": {"review": "Review result"},
        }
        check_http("Poll an unknown job ID", send(port, "GET", "/review/jobs/" + "0" * 32), 404)
        assert request_review.request_review(
            f"http://127.0.0.1:{port}", TOKEN, PAYLOAD,
        ) == {"review": "Review result"}
        print("  Polling client received the completed review.")


def test_background_model_failure_has_safe_error(monkeypatch, cobra_server):
    class BrokenOllama:
        def close(self):
            pass

        def chat(self, **kwargs):
            raise ConnectionError("internal model details")

    configure(monkeypatch, BrokenOllama())
    monkeypatch.setattr(request_review, "sleep", lambda _: Event().wait(0.01))
    print("\nUpstream failure | simulated Ollama connection error")
    with cobra_server() as port:
        with pytest.raises(ValueError, match=r"Cobra review failed\. Ollama request failed") as failure:
            request_review.request_review(f"http://127.0.0.1:{port}", TOKEN, PAYLOAD)
        assert "internal model details" not in str(failure.value)
        print(f"  Client received: {failure.value}")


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
    print("\nCancellation | free the waiting slot and discard the running result")
    with cobra_server() as port:
        def submit(step):
            response = check_http(step, send(port, "POST", "/review/jobs", payload=PAYLOAD), 202)
            return response["job_id"]

        base_url = f"http://127.0.0.1:{port}"
        running = submit("Submit A and hold it in inference")
        running_path = f"/review/jobs/{running}"
        try:
            assert started.wait(timeout=2)
            queued = submit("Submit B while A is running")
            queued_path = f"/review/jobs/{queued}"
            assert check_http("Poll B", send(port, "GET", queued_path), 200) == {"status": "queued"}
            check_http("Cancel B with the chat token", send(port, "DELETE", queued_path, "chat-only-test-token"), 401)
            assert request_review.cancel_review(base_url, TOKEN, queued) == {"status": "cancelled"}
            assert check_http("Poll B after client cancellation", send(port, "GET", queued_path), 200) == {
                "status": "cancelled",
            }
            assert check_http("Cancel B again", send(port, "DELETE", queued_path), 200) == {"status": "cancelled"}
            replacement = submit("Submit C into the freed slot")
            assert check_http("Cancel A during inference", send(port, "DELETE", running_path), 202) == {
                "status": "cancelling",
            }
            assert check_http("Poll A before inference returns", send(port, "GET", running_path), 200) == {
                "status": "cancelling",
            }
        finally:
            release.set()

        replacement_path = f"/review/jobs/{replacement}"
        for _ in range(100):
            response = send(port, "GET", replacement_path)
            if response[1]["status"] == "succeeded":
                break
            Event().wait(0.01)
        assert check_http("Poll C after it finishes", response, 200)["status"] == "succeeded"
        assert check_http("Poll A after its late result is discarded", send(port, "GET", running_path), 200) == {
            "status": "cancelled",
        }
        assert check_http("Try cancelling completed C", send(port, "DELETE", replacement_path), 409) == {
            "status": "succeeded",
        }
        assert len(calls) == 2
        print(f"  Model calls: {len(calls)} (A and C only).")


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
    print("\nDeadline | expire a job while inference is blocked")
    with cobra_server() as port:
        try:
            submitted = check_http("Submit a review", send(port, "POST", "/review/jobs", payload=PAYLOAD), 202)
            assert started.wait(timeout=2)
            path = f"/review/jobs/{submitted['job_id']}"
            assert check_http("Poll before the deadline", send(port, "GET", path), 200) == {"status": "running"}
            now[0] += jobs.JOB_DEADLINE
            print(f"  Advance the test clock by {jobs.JOB_DEADLINE} seconds.")
            assert check_http("Poll at the deadline", send(port, "GET", path), 200) == {"status": "timed_out"}
        finally:
            release.set()
        assert check_http("Poll after releasing the model", send(port, "GET", path), 200) == {"status": "timed_out"}


def test_polling_stops_on_cancel_without_returning_a_review(monkeypatch):
    responses = iter([{"job_id": "0" * 32}, {"status": "cancelling"}])
    monkeypatch.setattr(request_review, "send_request", lambda *args: next(responses))
    print("\nPolling client | stop without returning a cancelled review")
    with pytest.raises(ValueError, match="Cobra review was cancelled") as failure:
        request_review.request_review("https://cobra.example.com", TOKEN, PAYLOAD)
    print(f"  Server reports cancelling. Client stops: {failure.value}")
