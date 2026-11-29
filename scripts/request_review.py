"""Submit a Cobra review and wait for it using short HTTP requests."""

import argparse
import http.client
import json
import os
import re
import sys
from time import monotonic, sleep
from urllib.parse import urlsplit

POLL_TIMEOUT = 12 * 60
REQUEST_TIMEOUT = 15
MAX_RESPONSE_BYTES = 400_000
JOBS_PATH = "/review/jobs"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cancel", metavar="JOB_ID")
    args = parser.parse_args()
    base_url = os.getenv("COBRA_URL", "").strip() or "http://127.0.0.1:8080"
    token = os.getenv("COBRA_TOKEN", "").strip()
    try:
        if args.cancel is not None:
            result = cancel_review(base_url, token, args.cancel)
        else:
            result = request_review(
                base_url, token, json.load(sys.stdin),
                on_submit=lambda job_id: print(f"Cobra job ID: {job_id}", file=sys.stderr, flush=True),
            )
    except ValueError as error:
        raise SystemExit(str(error)) from None
    print(json.dumps(result, ensure_ascii=False))


def request_review(base_url: str, token: str, payload: dict, *, on_submit=None) -> dict:
    # Retry polling only. Retrying a submission could run duplicate reviews.
    try:
        submitted = send_request(
            base_url, token, "POST", JOBS_PATH, (202,),
            json.dumps(payload, ensure_ascii=False).encode(),
        )
    except (OSError, http.client.HTTPException):
        raise ValueError("Could not submit a review to Cobra.") from None

    job_id = submitted.get("job_id")
    if not isinstance(job_id, str) or not re.fullmatch(r"[a-f0-9]{32}", job_id):
        raise ValueError("Cobra returned an invalid review job ID.")

    if on_submit is not None:
        on_submit(job_id)

    deadline = monotonic() + POLL_TIMEOUT
    misses = 0
    while monotonic() < deadline:
        try:
            job = send_request(base_url, token, "GET", job_path(job_id), (200,))
        except (OSError, http.client.HTTPException, CobraHTTPError) as error:
            if isinstance(error, CobraHTTPError) and error.status not in {502, 503, 504, 522, 524}:
                raise
            misses += 1
            if misses >= 3:
                raise ValueError("Lost contact with Cobra while checking the review job.") from None
        else:
            misses = 0
            state = job.get("status")
            if state in ("cancelling", "cancelled"):
                raise ValueError("Cobra review was cancelled.")
            if state == "timed_out":
                raise ValueError("Cobra review exceeded its host-side deadline.")
            if state == "failed":
                detail = job.get("error")
                if isinstance(detail, str) and detail in {
                    "Ollama request failed", "Ollama returned an empty response",
                    "Ollama returned invalid review JSON",
                }:
                    raise ValueError(f"Cobra review failed. {detail}.")
                raise ValueError("Cobra review failed. Check the host.")
            if state == "succeeded" and isinstance(job.get("result"), dict):
                return job["result"]
            if state not in ("queued", "running"):
                raise ValueError("Cobra returned an invalid review job status.")
        sleep(3)
    raise ValueError("Cobra review did not finish within 12 minutes.")


def cancel_review(base_url: str, token: str, job_id: str) -> dict:
    try:
        return send_request(base_url, token, "DELETE", job_path(job_id), (200, 202))
    except (OSError, http.client.HTTPException):
        raise ValueError("Could not send cancellation to Cobra.") from None


def send_request(
    base_url: str, token: str, method: str, path: str, expected: tuple[int, ...],
    body: bytes | None = None,
) -> dict:
    url = urlsplit(base_url)
    if (
        not url.hostname or url.username is not None or url.password is not None
        or url.path not in ("", "/") or url.query or url.fragment
        or (url.scheme != "https" and not (
            url.scheme == "http" and url.hostname == "127.0.0.1"
        ))
    ):
        raise ValueError("Set COBRA_URL to the HTTPS Cobra base URL, without /review.")
    if not token:
        raise ValueError("Set COBRA_TOKEN before requesting a review.")

    connect = http.client.HTTPSConnection if url.scheme == "https" else http.client.HTTPConnection
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}

    connection = connect(url.hostname, url.port, timeout=REQUEST_TIMEOUT)
    try:
        connection.request(method, path, body, headers)
        response = connection.getresponse()
        if response.status not in expected:
            raise CobraHTTPError(method, response.status)
        data = response.read(MAX_RESPONSE_BYTES + 1)
    finally:
        connection.close()
    if len(data) > MAX_RESPONSE_BYTES:
        raise ValueError("Cobra returned a response that was too large.")
    result = json.loads(data)
    if not isinstance(result, dict):
        raise ValueError("Cobra returned an unexpected response.")
    return result


def job_path(job_id: str) -> str:
    if not re.fullmatch(r"[a-f0-9]{32}", job_id):
        raise ValueError("Invalid Cobra review job ID.")
    return f"{JOBS_PATH}/{job_id}"


class CobraHTTPError(ValueError):
    def __init__(self, method: str, status: int) -> None:
        super().__init__(f"Cobra {method} {JOBS_PATH} returned HTTP {status}.")
        self.status = status


if __name__ == "__main__":
    main()
