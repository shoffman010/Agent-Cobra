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
_SOURCE = Path(__file__).resolve().parents[1] / "src" / "agent_cobra"
_integrity = run_path(str(_SOURCE / "review_integrity.py"))
strict_json_loads = _integrity["strict_json_loads"]
integrity = _integrity["integrity"]
valid_integrity = _integrity["valid_integrity"]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument("--cancel", metavar="JOB_ID")
    actions.add_argument("--kill", metavar="JOB_ID", nargs="?", const="",
                         help="Cancel a local job, or pause all reviews if no ID is supplied.")
    actions.add_argument("--resume", action="store_true", help="Resume local review submissions.")
    actions.add_argument("--hold-oversized-diff", action="store_true",
                         help="Return a human-review hold for diffs over the Cobra limit.")
    actions.add_argument("--github-review", action="store_true",
                         help="Return a human-review hold when automated review cannot complete.")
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
            payload = strict_json_loads(sys.stdin.read())
            result = oversized_diff_hold(payload) if args.hold_oversized_diff or args.github_review else None
            if result is None:
                try:
                    result = request_review(
                        base_url, token, payload,
                        on_submit=lambda job_id: print(f"Cobra job ID: {job_id}", file=sys.stderr, flush=True),
                    )
                    if args.github_review:
                        result = check_github_attestation(result)
                except ReviewClientError as error:
                    if not args.github_review:
                        raise
                    result = review_hold(str(error), error.integrity)
    except ValueError as error:
        raise SystemExit(str(error)) from None
    print(json.dumps(result, ensure_ascii=True, allow_nan=False))


def oversized_diff_hold(payload: object) -> dict | None:
    # Actions runs this script with -I and reads the limit from the trusted checkout.
    limit = run_path(str(_SOURCE / "review_limits.py"))["MAX_REVIEW_DIFF_CHARS"]
    diff = payload.get("diff") if isinstance(payload, dict) else None
    if not isinstance(diff, str) or len(diff) <= limit:
        return None
    return review_hold(
        f"Cobra skipped the automated review because the diff has {len(diff):,} characters "
        f"and the limit is {limit:,}. Split it into smaller pull requests for automated review.",
        integrity("degraded", "diff_exceeds_character_limit"),
    )


def check_github_attestation(result: dict) -> dict:
    """Treat old and inconsistent host responses as useful only for humans."""
    status = result.get("review_integrity")
    reasons = []
    if not valid_integrity(status):
        reasons.append("missing_or_invalid_integrity")
    elif status["state"] == "complete":
        trace = result.get("agent_trace")
        if not isinstance(trace, list) or any(
            not isinstance(event, dict) or event.get("status") not in ("ok", "repeated")
            for event in trace
        ):
            reasons.append("missing_or_incomplete_tool_trace")
        if result.get("policy_review_complete") is not True:
            reasons.append("inconsistent_review_attestation")
    elif status["state"] in ("invalid", "failed"):
        return review_hold("Cobra did not produce a usable review.", status)
    elif result.get("merge_recommendation") == "approve" or result.get("policy_review_complete") is not False:
        reasons.extend((*status["reasons"], "inconsistent_review_attestation"))

    if not reasons:
        return result
    return {
        **result,
        "merge_recommendation": "needs_human_review",
        "policy_review_complete": False,
        "review_integrity": integrity("degraded", *reasons),
    }


def review_hold(message: str, status: dict) -> dict:
    return {
        "review": f"Human review required. {message}",
        "inline_findings": [],
        "merge_recommendation": "needs_human_review",
        "policy_review_complete": False,
        "review_integrity": status,
    }


def request_review(base_url: str, token: str, payload: dict, *, on_submit=None) -> dict:
    # Retry polling only. Retrying a submission could run duplicate reviews.
    try:
        submitted = send_request(
            base_url, token, "POST", JOBS_PATH, (202,),
            json.dumps(payload, ensure_ascii=True, allow_nan=False).encode(),
        )
    except (OSError, http.client.HTTPException):
        raise ReviewClientError("Could not submit a review to Cobra.", "backend_unavailable") from None

    job_id = submitted.get("job_id")
    if not isinstance(job_id, str) or not re.fullmatch(r"[a-f0-9]{32}", job_id):
        raise ReviewClientError("Cobra returned an invalid review job ID.", "invalid_job_id", state="invalid")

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
                raise ReviewClientError(
                    "Lost contact with Cobra while checking the review job.", "backend_unavailable",
                ) from None
        else:
            misses = 0
            state = job.get("status")
            if state in ("cancelling", "cancelled"):
                raise ReviewClientError("Cobra review was cancelled.", "review_cancelled")
            if state == "timed_out":
                raise ReviewClientError(
                    "Cobra review exceeded its host-side deadline.", "review_deadline_exceeded",
                )
            if state == "failed":
                detail = job.get("error")
                if isinstance(detail, str) and detail in {
                    "Ollama request failed", "Ollama returned an empty response",
                    "Ollama returned invalid review JSON",
                }:
                    message = f"Cobra review failed. {detail}."
                else:
                    message = "Cobra review failed. Check the host."
                error = ReviewClientError(message, "backend_review_failed")
                reported = job.get("review_integrity")
                if valid_integrity(reported) and reported["state"] in ("invalid", "failed"):
                    error.integrity = reported
                raise error
            if state == "succeeded" and isinstance(job.get("result"), dict):
                return job["result"]
            if state not in ("queued", "running"):
                raise ReviewClientError(
                    "Cobra returned an invalid review job status.", "invalid_job_status", state="invalid",
                )
        sleep(3)
    raise ReviewClientError("Cobra review did not finish within 12 minutes.", "review_poll_timeout")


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
        raise ReviewClientError(
            "Cobra returned a response that was too large.", "backend_response_too_large", state="invalid",
        )
    try:
        result = strict_json_loads(data)
    except (ValueError, RecursionError):
        raise ReviewClientError(
            "Cobra returned invalid JSON.", "invalid_backend_json", state="invalid",
        ) from None
    if not isinstance(result, dict):
        raise ReviewClientError(
            "Cobra returned an unexpected response.", "invalid_backend_response", state="invalid",
        )
    return result


def job_path(job_id: str) -> str:
    if not re.fullmatch(r"[a-f0-9]{32}", job_id):
        raise ValueError("Invalid Cobra review job ID.")
    return f"{JOBS_PATH}/{job_id}"


class ReviewClientError(ValueError):
    def __init__(self, message: str, code: str, *, state: str = "failed") -> None:
        super().__init__(message)
        self.integrity = integrity(state, code)


class CobraHTTPError(ReviewClientError):
    def __init__(self, method: str, status: int, path: str = JOBS_PATH) -> None:
        endpoint = JOBS_PATH if path.startswith(JOBS_PATH) else path
        super().__init__(f"Cobra {method} {endpoint} returned HTTP {status}.", f"backend_http_{status}")
        self.status = status


if __name__ == "__main__":
    main()
