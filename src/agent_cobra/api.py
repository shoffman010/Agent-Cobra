"""Serve Cobra's authenticated chat, review, and job endpoints."""

from __future__ import annotations

import json
import logging
import os
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from secrets import compare_digest
from threading import BoundedSemaphore, Lock
from uuid import uuid4

from httpx import HTTPError
from ollama import Client, Message, ResponseError

from .chat import MAX_REMOTE_MESSAGES, ollama_client
from .monitor import serve_monitor
from .review.audit import open_audit
from .review.jobs import (
    JobControl,
    JobStopped,
    ReviewFailure,
    ReviewJobs,
    ReviewsPaused,
)
from .review.request import (
    MAX_DEPENDENCIES_CHARS as MAX_DEPENDENCIES_CHARS,
)
from .review.request import (
    MAX_REVIEW_DIFF_CHARS as MAX_REVIEW_DIFF_CHARS,
)
from .review.request import (
    REVIEW_SYSTEM_PROMPT as REVIEW_SYSTEM_PROMPT,
)
from .review.request import (
    PreparedReview,
    RequestError,
    prepare_review,
)
from .review.request import (
    structured_review_prompt as structured_review_prompt,
)
from .review.runner import reply_text, run_prepared_review
from .review.runner import run_review as run_review
from .review.schema import REVIEW_SCHEMA as REVIEW_SCHEMA
from .review.schema import finding_schema as finding_schema
from .review_integrity import strict_json_loads

MAX_REQUEST_BYTES = 1_000_000  # diff + dependencies + the agent code snapshot
REVIEW_JOBS_PATH = "/review/jobs"
JOB_PATH = re.compile(r"/review/jobs/([a-f0-9]{32})")
JOB_MODEL_TIMEOUT = 240.0


def main() -> None:
    client = ollama_client()
    model = os.environ["OLLAMA_MODEL"]
    token = os.environ["COBRA_TOKEN"]
    if not token:
        raise ValueError("Set COBRA_TOKEN in .env")

    chat_token = os.getenv("COBRA_CHAT_TOKEN", "")
    if chat_token and compare_digest(chat_token.encode(), token.encode()):
        raise ValueError("Use different values for COBRA_CHAT_TOKEN and COBRA_TOKEN.")

    review_auth = f"Bearer {token}".encode()
    post_auth = {"/review": review_auth, REVIEW_JOBS_PATH: review_auth}
    if chat_token:
        post_auth["/chat"] = f"Bearer {chat_token}".encode()

    state = ServerState(
        client, model, review_auth, post_auth,
        allowed_repo=os.getenv("COBRA_REPO", "").strip().casefold(),
    )
    try:
        with HTTPServer(("127.0.0.1", 8080), partial(ReviewHandler, state)) as server:
            print("Cobra API listening on http://127.0.0.1:8080", flush=True)
            with serve_monitor(
                state.jobs,
                enabled=os.getenv("COBRA_MONITOR") == "1",
                review_auth=review_auth,
                open_browser=os.getenv("COBRA_MONITOR_OPEN") == "1",
            ):
                server.serve_forever()
    finally:
        state.jobs.close()


class ReviewHandler(BaseHTTPRequestHandler):
    def __init__(self, state: ServerState, request, client_address, server) -> None:
        self.state = state
        super().__init__(request, client_address, server)

    def setup(self) -> None:
        super().setup()
        self.connection.settimeout(10)

    def do_POST(self) -> None:
        token = self.state.post_auth.get(self.path)
        if token is None:
            self.send_error(404)
            return
        if not self.authorized(token):
            return

        try:
            payload = self.read_json()
            if self.path == "/chat":
                self.handle_chat(payload)
            else:
                review = prepare_review(payload, self.state.allowed_repo)
                self.handle_review(review)
        except RequestError as error:
            self.send_error(error.status, str(error))
        except ReviewsPaused:
            self.send_error(503, "Cobra reviews are paused")

    def do_GET(self) -> None:
        job_id = self.job_id()
        if job_id is None:
            return
        result = self.state.jobs.status(job_id)
        if result is None:
            self.send_error(404, "Unknown or expired review job")
            return
        self.send_json(200, result)

    def do_DELETE(self) -> None:
        job_id = self.job_id()
        if job_id is None:
            return
        state = self.state.jobs.cancel(job_id)
        if state is None:
            self.send_error(404, "Unknown or expired review job")
            return
        status = {"cancelled": 200, "cancelling": 202}.get(state, 409)
        self.send_json(status, {"status": state})

    def handle_review(self, review: PreparedReview) -> None:
        if self.path == REVIEW_JOBS_PATH:
            job_id = self.state.jobs.submit(
                partial(self.state.run_background_review, review), pr_number=review.pr_number,
            )
            if job_id is None:
                self.send_error(503, "Review queue is full")
                return
            self.send_json(202, {"job_id": job_id})
            return

        self.run_now(partial(self.run_inline_review, review))

    def run_inline_review(self, review: PreparedReview) -> dict:
        with self.state.jobs.inline_review() as control:
            audit = open_audit(f"inline-{uuid4().hex}")
            return run_prepared_review(
                self.state.client, self.state.model, review, control, audit=audit,
            )

    def handle_chat(self, payload: object) -> None:
        messages = chat_messages(payload)
        if messages is None:
            raise RequestError("Expected alternating chat messages ending with a user turn")
        self.run_now(partial(self.state.chat_reply, messages))

    def run_now(self, work: Callable[[], dict]) -> None:
        if not self.state.inference_lock.acquire(blocking=False):
            self.send_error(503, "Cobra is running another request")
            return
        try:
            response = work()
        except ReviewFailure as error:
            if self.path == "/review":
                self.send_json(502, {"error": str(error), "review_integrity": error.integrity})
            else:
                self.send_error(502, str(error))
            return
        except JobStopped:
            self.send_error(409, "Cobra review stopped")
            return
        finally:
            self.state.inference_lock.release()
        self.send_json(200, response)

    def job_id(self) -> str | None:
        match = JOB_PATH.fullmatch(self.path)
        if match is None:
            self.send_error(404)
            return None
        if not self.authorized(self.state.review_auth):
            return None
        return match[1]

    def authorized(self, token: bytes) -> bool:
        if compare_digest(self.headers.get("Authorization", "").encode(), token):
            return True
        self.send_error(401)
        return False

    def read_json(self) -> object:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            raise RequestError("Invalid Content-Length") from None
        if not 0 < length <= MAX_REQUEST_BYTES:
            raise RequestError(f"Expected a body of up to {MAX_REQUEST_BYTES} bytes", status=413)

        try:
            raw_body = self.rfile.read(length)
            if len(raw_body) == length:
                return strict_json_loads(raw_body)
        except (ValueError, TimeoutError, RecursionError):
            raise RequestError("Invalid JSON body") from None
        raise RequestError("Incomplete request body")

    def send_json(self, status: int, response: dict) -> None:
        body = json.dumps(response, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:
        pass


@dataclass
class ServerState:
    client: Client
    model: str
    review_auth: bytes
    post_auth: dict[str, bytes]
    allowed_repo: str
    jobs: ReviewJobs = field(default_factory=ReviewJobs)
    inference_lock: Lock = field(default_factory=Lock)

    def run_background_review(self, review: PreparedReview, control: JobControl) -> dict:
        while not self.inference_lock.acquire(timeout=min(0.25, control.remaining())):
            continue
        try:
            client = ollama_client(timeout=min(JOB_MODEL_TIMEOUT, control.remaining()))
            # The audit file is named after the job, so `make audit JOB=<id>` finds it.
            audit = open_audit(control.job_id or f"inline-{uuid4().hex}")
            try:
                return run_prepared_review(client, self.model, review, control, audit=audit)
            finally:
                client.close()
        finally:
            self.inference_lock.release()

    def chat_reply(self, messages: list[dict[str, str]]) -> dict:
        try:
            answer = run_chat(self.client, self.model, messages)
        except (ConnectionError, HTTPError, ResponseError, ValueError):
            raise ReviewFailure("Ollama request failed") from None
        return {"reply": reply_text(answer)}


class HTTPServer(ThreadingHTTPServer):
    """Keep status requests responsive while bounding live connections."""

    _connections = BoundedSemaphore(16)

    def process_request(self, request, client_address) -> None:
        if not self._connections.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._connections.release()
            raise

    def process_request_thread(self, request, client_address) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._connections.release()


def chat_messages(payload: object) -> list[dict[str, str]] | None:
    messages = payload.get("messages") if isinstance(payload, dict) else None
    if (
        not isinstance(messages, list)
        or not 1 <= len(messages) <= MAX_REMOTE_MESSAGES
        or len(messages) % 2 == 0
    ):
        return None

    validated = []
    for index, message in enumerate(messages):
        role = "user" if index % 2 == 0 else "assistant"
        if not isinstance(message, dict) or message.get("role") != role:
            return None

        content = message.get("content")
        if not isinstance(content, str) or not content.strip() or len(content) > 8_000:
            return None

        validated.append({"role": role, "content": content})

    return validated


def run_chat(
    client: Client,
    model: str,
    messages: list[dict[str, str]],
) -> Message:
    return client.chat(
        model=model,
        messages=messages,
        options={"num_predict": 512},
    ).message


if __name__ == "__main__":
    logging.basicConfig(format="%(asctime)s %(message)s")
    for name in ("jobs", "runner"):
        logging.getLogger(f"agent_cobra.review.{name}").setLevel(logging.INFO)
    main()
