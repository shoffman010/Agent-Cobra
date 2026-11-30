"""Test the polling client with scripted responses and no network or sleeps."""

import io
import json
from unittest.mock import Mock

import pytest

from agent_cobra.review_limits import MAX_REVIEW_DIFF_CHARS
from scripts import request_review

BASE_URL = "https://cobra.example.com"
TOKEN = "test-review-token"
PAYLOAD = {"diff": "+pass"}
JOB_ID = "a" * 32
JOBS_PATH = "/review/jobs"
POLL_PATH = f"{JOBS_PATH}/{JOB_ID}"


@pytest.fixture
def transport(monkeypatch):
    send = Mock()
    monkeypatch.setattr(request_review, "send_request", send)
    monkeypatch.setattr(request_review, "sleep", lambda _: None)
    return send


def test_transient_poll_errors_recover_without_submitting_again(transport):
    result = {"review": "Completed review", "inline_findings": []}
    transport.side_effect = [
        {"job_id": JOB_ID},
        request_review.CobraHTTPError("GET", 524),
        TimeoutError(),
        {"status": "running"},
        request_review.CobraHTTPError("GET", 503),
        TimeoutError(),
        {"status": "succeeded", "result": result},
    ]
    on_submit = Mock()

    assert request_review.request_review(BASE_URL, TOKEN, PAYLOAD, on_submit=on_submit) == result

    on_submit.assert_called_once_with(JOB_ID)
    requests = [call.args[2:4] for call in transport.call_args_list]
    assert requests == [("POST", JOBS_PATH), *[("GET", POLL_PATH)] * 6]
    print("\nPolling recovery | POST once, then retry GET after transient failures.")
    print("  A successful poll resets the retry count; the review completes.")


def test_submission_timeout_does_not_replay_post(transport):
    transport.side_effect = TimeoutError()

    with pytest.raises(ValueError, match="Could not submit a review"):
        request_review.request_review(BASE_URL, TOKEN, PAYLOAD)

    assert [call.args[2:4] for call in transport.call_args_list] == [("POST", JOBS_PATH)]
    print("\nSubmission timeout | one POST attempt; no duplicate job submitted.")


@pytest.mark.parametrize(
    ("status", "message"),
    [
        ("cancelling", "Cobra review was cancelled"),
        ("cancelled", "Cobra review was cancelled"),
        ("timed_out", "Cobra review exceeded its host-side deadline"),
    ],
    ids=["cancelling", "cancelled", "deadline"],
)
def test_unsuccessful_job_never_returns_a_review(transport, status, message):
    transport.side_effect = [
        {"job_id": JOB_ID},
        {"status": status, "result": {"review": "Unexpected late result"}},
    ]

    with pytest.raises(ValueError, match=message):
        request_review.request_review(BASE_URL, TOKEN, PAYLOAD)

    assert [call.args[2:4] for call in transport.call_args_list] == [
        ("POST", JOBS_PATH), ("GET", POLL_PATH),
    ]
    print(f"\nPolling stopped | {status}; no result returned.")


@pytest.mark.parametrize(
    ("args", "method", "base_url", "path", "response"),
    [
        (["--kill", JOB_ID], "DELETE", "http://127.0.0.1:8080", POLL_PATH, {"status": "cancelling"}),
        (["--kill"], "POST", "http://127.0.0.1:8081", "/control/stop", {"paused": True}),
        (["--resume"], "POST", "http://127.0.0.1:8081", "/control/resume", {"paused": False}),
    ],
)
def test_kill_switch_commands_only_contact_localhost(monkeypatch, transport, args, method, base_url, path, response):
    monkeypatch.setenv("COBRA_URL", BASE_URL)
    monkeypatch.setenv("COBRA_TOKEN", TOKEN)
    monkeypatch.setattr(request_review.sys, "argv", ["request_review.py", *args])
    transport.return_value = response

    request_review.main()

    assert transport.call_args.args[:4] == (base_url, TOKEN, method, path)


@pytest.mark.parametrize("extra", [0, 1])
def test_workflow_holds_only_diffs_over_the_api_limit(monkeypatch, capsys, extra):
    diff = "é" * (MAX_REVIEW_DIFF_CHARS + extra)
    monkeypatch.setattr(request_review.sys, "argv", ["request_review.py", "--hold-oversized-diff"])
    monkeypatch.setattr(request_review.sys, "stdin", io.StringIO(json.dumps({"diff": diff})))
    submit = Mock(return_value={"review": "Reviewed", "policy_review_complete": True})
    monkeypatch.setattr(request_review, "request_review", submit)

    request_review.main()

    result = json.loads(capsys.readouterr().out)
    if extra:
        submit.assert_not_called()
        assert result["policy_review_complete"] is False
        assert result["inline_findings"] == []
        assert "Human review required" in result["review"]
        assert f"{len(diff):,} characters" in result["review"]
        assert f"limit is {MAX_REVIEW_DIFF_CHARS:,}" in result["review"]
    else:
        submit.assert_called_once()
        assert result == submit.return_value


@pytest.mark.parametrize("body", [
    b'{"job_id":"first","job_id":"second"}',
    b'{"job_id": NaN}',
    b'{"job_id": Infinity}',
    b'{"job_id": 1e999}',
    b'{"job_id":',
])
def test_http_transport_rejects_ambiguous_or_incomplete_backend_json(monkeypatch, body):
    connection = Mock()
    connection.getresponse.return_value.status = 202
    connection.getresponse.return_value.read.return_value = body
    monkeypatch.setattr(request_review.http.client, "HTTPSConnection", lambda *args, **kwargs: connection)
    with pytest.raises(request_review.ReviewClientError) as error:
        request_review.send_request(BASE_URL, TOKEN, "POST", JOBS_PATH, (202,), b'{}')
    assert error.value.integrity == {"state": "invalid", "reasons": ["invalid_backend_json"]}
    connection.close.assert_called_once()
