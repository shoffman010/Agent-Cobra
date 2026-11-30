"""Submit a Cobra review and wait for it using short HTTP requests."""

import argparse
import http.client
import json
import os
import re
import sys
from pathlib import Path
from runpy import run_path
from time import monotonic, sleep
from urllib.parse import urlsplit

POLL_TIMEOUT = 12 * 60
REQUEST_TIMEOUT = 15
MAX_RESPONSE_BYTES = 400_000
JOBS_PATH = "/review/jobs"
LOCAL_API = "http://127.0.0.1:8080"
LOCAL_MONITOR = "http://127.0.0.1:8081"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument("--cancel", metavar="JOB_ID")
    actions.add_argument("--kill", metavar="JOB_ID", nargs="?", const="",
                         help="Cancel a local job, or pause all reviews if no ID is supplied.")
    actions.add_argument("--resume", action="store_true", help="Resume local review submissions.")
    actions.add_argument("--hold-oversized-diff", action="store_true",
                         help="Return a human-review hold for diffs over the Cobra limit.")
    args = parser.parse_args()
    base_url = os.getenv("COBRA_URL", "").strip() or LOCAL_API
    token = os.getenv("COBRA_TOKEN", "").strip()
    try:
        if args.cancel is not None:
            result = cancel_review(base_url, token, args.cancel)
        elif args.kill:
            result = cancel_review(LOCAL_API, token, args.kill)
        elif args.kill == "" or args.resume:
            result = control_local_reviews(token, resume=args.resume)
        else:
            payload = json.load(sys.stdin)
            result = oversized_diff_hold(payload) if args.hold_oversized_diff else None
            if result is None:
                result = request_review(
                    base_url, token, payload,
                    on_submit=lambda job_id: print(f"Cobra job ID: {job_id}", file=sys.stderr, flush=True),
                )
    except ValueError as error:
        raise SystemExit(str(error)) from None
    print(json.dumps(result, ensure_ascii=False))


def oversized_diff_hold(payload: object) -> dict | None:
    # Actions runs this script with -I and reads the limit from the trusted checkout.
    policy = Path(__file__).resolve().parents[1] / "src/agent_cobra/review_limits.py"
    limit = run_path(str(policy))["MAX_REVIEW_DIFF_CHARS"]
    diff = payload.get("diff") if isinstance(payload, dict) else None
    if not isinstance(diff, str) or len(diff) <= limit:
        return None
    return {
        "review": (
            f"Human review required. Cobra skipped the automated review because the diff has "
            f"{len(diff):,} characters and the limit is {limit:,}. "
            "Review the full change manually or split it into smaller pull requests."
        ),
        "inline_findings": [],
        "policy_review_complete": False,
    }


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


def control_local_reviews(token: str, *, resume: bool) -> dict:
    action = "resume" if resume else "stop"
    try:
        return send_request(LOCAL_MONITOR, token, "POST", f"/control/{action}", (200,))
    except (OSError, http.client.HTTPException):
        raise ValueError("Could not reach the local monitor. Start Cobra with make monitor.") from None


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
            raise CobraHTTPError(method, response.status, path)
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
    def __init__(self, method: str, status: int, path: str = JOBS_PATH) -> None:
        endpoint = JOBS_PATH if path.startswith(JOBS_PATH) else path
        super().__init__(f"Cobra {method} {endpoint} returned HTTP {status}.")
        self.status = status


if __name__ == "__main__":
    main()
