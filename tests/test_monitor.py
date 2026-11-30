import json
from contextlib import closing
from http.client import HTTPConnection
from queue import Queue
from threading import Event

from ollama import ChatResponse, Message

from agent_cobra import api, monitor
from scripts import request_review


def request(port, method, path, *, payload=None, headers=None):
    with closing(HTTPConnection("127.0.0.1", port, timeout=3)) as connection:
        data = None if payload is None else json.dumps(payload)
        connection.request(method, path, body=data, headers=headers or {})
        response = connection.getresponse()
        return response.status, response.read().decode()


def test_monitor_follows_a_review_on_a_separate_listener(monkeypatch, cobra_server):
    monitor_ports = Queue()
    server_type = monitor.HTTPServer

    def bind(address, handler):
        server = server_type((address[0], 0), handler)
        monitor_ports.put(server.server_port)
        return server

    monkeypatch.setattr(monitor, "HTTPServer", bind)
    monkeypatch.setenv("COBRA_MONITOR", "1")
    monkeypatch.setenv("COBRA_TOKEN", "local-test-review-token")
    monkeypatch.setenv("OLLAMA_MODEL", "test-model")
    monkeypatch.delenv("COBRA_REPO", raising=False)
    monkeypatch.delenv("COBRA_CHAT_TOKEN", raising=False)

    model_waiting, release = Event(), Event()

    class FakeModel:
        def chat(self, *, messages, **kwargs):
            if any(getattr(message, "role", None) == "tool" for message in messages):
                model_waiting.set()
                assert release.wait(3)
                return ChatResponse(message=Message(
                    role="assistant",
                    content='{"review":"private final review","inline_findings":[]}',
                ))
            return ChatResponse(message=Message(role="assistant", tool_calls=[
                Message.ToolCall(function=Message.ToolCall.Function(
                    name="grep", arguments={"text": "private tool argument"},
                )),
            ]))

        def close(self):
            pass

    monkeypatch.setattr(api, "ollama_client", lambda **kwargs: FakeModel())
    with cobra_server() as api_port:
        monitor_port = monitor_ports.get(timeout=3)
        try:
            assert request(api_port, "GET", "/state")[0] == 404
            assert request(monitor_port, "GET", "/", headers={"Host": "example.com"})[0] == 403
            assert request(monitor_port, "GET", "/")[0] == 200
            assert request(monitor_port, "GET", "/monitor.js")[0] == 200

            code, _ = request(api_port, "POST", "/review/jobs", payload={
                "repository": "example/project", "pr_number": 21,
                "review_format": "github_review",
                "diff": "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -0,0 +1 @@\n+x = 1\n",
                "snapshot": {"files": {"a.py": "# private file content\n"}},
                "files": ["a.py"],
            }, headers={"Authorization": "Bearer local-test-review-token"})
            assert code == 202
            assert model_waiting.wait(3)
            code, body = request(monitor_port, "GET", "/state")
            assert code == 200
            snapshot = json.loads(body)
            assert snapshot["worker_busy"]
            job, = snapshot["jobs"]
            assert (job["pr"], job["status"]) == (21, "running")
            assert [event["kind"] for event in job["events"]] == [
                "queued", "running", "round", "tool", "round",
            ]
            assert job["events"][3]["tool"] == "grep"
            assert "private" not in body and "local-test-review-token" not in body
        finally:
            release.set()

        for _ in range(100):
            _, body = request(monitor_port, "GET", "/state")
            job, = json.loads(body)["jobs"]
            if job["status"] == "succeeded":
                break
            Event().wait(0.01)
        assert job["events"][-1]["kind"] == "succeeded"
        assert "private final review" not in body


def test_monitor_stops_reviews_and_resumes_with_local_controls(monkeypatch, cobra_server):
    monitor_ports = Queue()
    server_type = monitor.HTTPServer

    def bind(address, handler):
        server = server_type((address[0], 0), handler)
        monitor_ports.put(server.server_port)
        return server

    monkeypatch.setattr(monitor, "HTTPServer", bind)
    monkeypatch.setenv("COBRA_MONITOR", "1")
    monkeypatch.setenv("COBRA_TOKEN", "local-test-review-token")
    monkeypatch.setenv("OLLAMA_MODEL", "test-model")
    monkeypatch.delenv("COBRA_REPO", raising=False)
    monkeypatch.delenv("COBRA_CHAT_TOKEN", raising=False)

    model_waiting, release = Event(), Event()

    class FakeModel:
        def chat(self, **kwargs):
            model_waiting.set()
            assert release.wait(3)
            return ChatResponse(message=Message(role="assistant", content="Late review"))

        def close(self):
            pass

    monkeypatch.setattr(api, "ollama_client", lambda **kwargs: FakeModel())
    auth = {"Authorization": "Bearer local-test-review-token"}

    with cobra_server() as api_port:
        monitor_port = monitor_ports.get(timeout=3)
        monkeypatch.setattr(request_review, "LOCAL_MONITOR", f"http://127.0.0.1:{monitor_port}")

        def submit(path="/review/jobs"):
            return request(api_port, "POST", path, headers=auth, payload={"diff": "+pass"})

        def status(job_id):
            _, body = request(api_port, "GET", f"/review/jobs/{job_id}", headers=auth)
            return json.loads(body)

        def accepted():
            code, body = submit()
            assert code == 202
            return json.loads(body)["job_id"]

        try:
            running = accepted()
            assert model_waiting.wait(3)
            queued = accepted()
            _, state = request(monitor_port, "GET", "/state")
            browser_headers = {
                "Origin": f"http://127.0.0.1:{monitor_port}",
                "X-Cobra-Control": json.loads(state)["control_token"],
            }

            assert request(monitor_port, "POST", "/control/stop")[0] == 403
            assert request(monitor_port, "POST", "/control/stop", headers={
                **browser_headers, "Origin": "https://example.com",
            })[0] == 403
            assert request(monitor_port, "POST", "/control/stop", headers={
                **browser_headers, "Host": "example.com",
            })[0] == 403
            assert request(api_port, "POST", "/control/stop", headers=auth)[0] == 404
            assert status(running)["status"] == "running"

            assert request(monitor_port, "POST", f"/control/jobs/{queued}/cancel",
                           headers=browser_headers)[0] == 200
            assert status(queued) == {"status": "cancelled"}
            queued = accepted()

            assert request(monitor_port, "POST", "/control/stop", headers=browser_headers)[0] == 200
            assert status(running) == {"status": "cancelling"}
            assert status(queued) == {"status": "cancelled"}
            assert submit()[0] == 503
            assert submit("/review")[0] == 503
        finally:
            release.set()

        for _ in range(100):
            if status(running)["status"] == "cancelled":
                break
            Event().wait(0.01)
        assert status(running) == {"status": "cancelled"}

        assert request_review.control_local_reviews("local-test-review-token", resume=True) == {"paused": False}
        assert accepted()
        print("\nKill switch | running and queued reviews cancelled; new reviews blocked until resume.")
