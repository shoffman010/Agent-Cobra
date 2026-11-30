"""Tests for the review agent loop (src/agent_cobra/review/agent.py) and its use in the API.
The model is a Mock that returns scripted answers, so no Ollama is needed."""
import json
import logging
import subprocess
import sys
from itertools import chain, repeat
from pathlib import Path
from threading import Event
from time import monotonic
from unittest.mock import Mock

import pytest
from ollama import ChatResponse, Message

from agent_cobra import api
from agent_cobra.review.agent import (
    AGENT_INSTRUCTIONS,
    FINAL_ANSWER_PROMPT,
    FORMAT_ANSWER_PROMPT,
    AgentLimits,
    run_agent_review,
)
from agent_cobra.review.jobs import JobControl, JobStopped
from agent_cobra.review.tools import TOOL_SCHEMAS, ReviewTools
from agent_cobra.review.trust import evidence_message, unwrap
from scripts import request_review

FILES = {
    "src/items.py": "def load_items():\n    return None\n",
    "src/report.py": "from .items import load_items\n\nfor item in load_items():\n    print(item)\n",
}
# Repository data always reaches the model inside an evidence envelope (trust.py).
MESSAGES = [
    {"role": "system", "content": "Review the diff."},
    {"role": "user", "content": evidence_message("pull_request", "diff here")},
]


def call(name, arguments):
    return Message.ToolCall(function=Message.ToolCall.Function(name=name, arguments=arguments))


def asks(*calls):
    """A model reply that requests tool calls."""
    return ChatResponse(message=Message(role="assistant", tool_calls=list(calls)))


def says(text):
    """A model reply with a final answer."""
    return ChatResponse(message=Message(role="assistant", content=text))


def model(*replies):
    client = Mock()
    client.chat.side_effect = list(replies)
    return client


def tools():
    return ReviewTools(dict(FILES), "")


def tool_messages(chat_call):
    """Tool messages sent to the model, with their evidence envelope unwrapped, so tests
    compare the exact tool output that reached the model."""
    return [
        m.model_copy(update={"content": unwrap(m.content)["content"]})
        for m in chat_call.kwargs["messages"] if isinstance(m, Message) and m.role == "tool"
    ]


# --- the loop ---------------------------------------------------------------------


def test_answer_without_tools_ends_immediately():
    client = model(says("No issues."))

    answer, trace = run_agent_review(client, "m", MESSAGES, tools())

    assert answer.content == "No issues."
    assert trace == []
    client.chat.assert_called_once()
    assert client.chat.call_args.kwargs["tools"] == TOOL_SCHEMAS


def test_tool_instructions_are_added_to_the_system_prompt():
    client = model(says("ok"))
    run_agent_review(client, "m", MESSAGES, tools())
    system = client.chat.call_args.kwargs["messages"][0]
    assert system["content"] == f"Review the diff.\n\n{AGENT_INSTRUCTIONS}"
    assert MESSAGES[0]["content"] == "Review the diff."  # caller's list is not modified


def test_model_chooses_tools_over_several_rounds():
    client = model(
        asks(call("find_callers", {"symbol": "load_items"})),
        asks(call("read_file", {"path": "src/report.py", "start_line": 3, "end_line": 4})),
        says("report.py iterates over None."),
    )

    answer, trace = run_agent_review(client, "m", MESSAGES, tools())

    assert answer.content == "report.py iterates over None."
    assert [(t["round"], t["tool"], t["ok"]) for t in trace] == [
        (1, "find_callers", True),
        (2, "read_file", True),
    ]
    # Round 2 sees the result of round 1, round 3 sees both results.
    assert tool_messages(client.chat.call_args_list[1])[0].content == (
        "src/report.py:3: for item in load_items():"
    )
    assert len(tool_messages(client.chat.call_args_list[2])) == 2
    # The read_file entry records the lines the model received; others do not.
    assert "path" not in trace[0] and "lines" not in trace[0]
    assert trace[1]["path"] == "src/report.py"
    assert trace[1]["lines"] == [3, 4]


def test_several_tools_in_one_round():
    client = model(
        asks(call("list_files", {}), call("get_definition", {"symbol": "load_items"})),
        says("done"),
    )
    _, trace = run_agent_review(client, "m", MESSAGES, tools())
    assert [(t["round"], t["tool"]) for t in trace] == [(1, "list_files"), (1, "get_definition")]


def test_each_read_in_one_round_records_its_own_range():
    client = model(
        asks(
            call("read_file", {"path": "src/items.py", "start_line": 1, "end_line": 1}),
            call("list_files", {}),
            call("read_file", {"path": "src/report.py", "start_line": 3, "end_line": 4}),
            call("read_file", {"path": "src/items.py", "start_line": 99}),
        ),
        says("done"),
    )

    _, trace = run_agent_review(client, "m", MESSAGES, tools())

    assert [(t["tool"], t.get("path"), t.get("lines", "absent")) for t in trace] == [
        ("read_file", "src/items.py", [1, 1]),
        ("list_files", None, "absent"),
        ("read_file", "src/report.py", [3, 4]),
        ("read_file", "src/items.py", None),  # past the end: nothing read in full
    ]


def test_bad_tool_request_is_reported_to_the_model_not_raised():
    client = model(asks(call("read_file", {"path": "../../etc/passwd"})), says("done"))

    _, trace = run_agent_review(client, "m", MESSAGES, tools())

    assert trace[0]["ok"] is False
    assert "lines" not in trace[0]
    result = tool_messages(client.chat.call_args_list[1])[0].content
    assert json.loads(result)["error"] == "path_denied"
    assert trace[0]["security_code"] == "path_denied"
    assert trace[0]["arguments"] == "{}"


def test_round_limit_forces_a_final_answer_without_tools():
    client = model(
        asks(call("list_files", {})),
        asks(call("list_files", {})),
        says("final"),
    )

    answer, trace = run_agent_review(client, "m", MESSAGES, tools(), limits=AgentLimits(max_rounds=2))

    assert answer.content == "final"
    assert len(trace) == 2
    last = client.chat.call_args_list[-1].kwargs
    assert "tools" not in last
    assert last["messages"][-1] == {"role": "user", "content": FINAL_ANSWER_PROMPT}


def test_tool_call_budget_is_enforced():
    client = model(
        asks(
            call("list_files", {}),
            call("list_files", {"directory": "src"}),
            call("get_definition", {"symbol": "load_items"}),
        ),
        says("final"),
    )

    _, trace = run_agent_review(client, "m", MESSAGES, tools(), limits=AgentLimits(max_tool_calls=2))

    assert [t["status"] for t in trace] == ["ok", "ok", "skipped"]
    assert [t["ok"] for t in trace] == [True, True, False]
    assert tool_messages(client.chat.call_args_list[-1])[-1].content == "Tool budget used up. No result."
    assert "tools" not in client.chat.call_args_list[-1].kwargs  # budget spent: final answer only


def test_time_budget_stops_the_loop():
    times = chain([0.0, 0.0], repeat(100.0))  # start, round 1 check, then time is up
    client = model(asks(call("list_files", {})), says("final"))

    _, trace = run_agent_review(
        client, "m", MESSAGES, tools(), limits=AgentLimits(time_budget=60), clock=lambda: next(times)
    )

    assert len(trace) == 1
    assert client.chat.call_count == 2
    assert "tools" not in client.chat.call_args_list[-1].kwargs


def test_tool_request_after_the_end_is_an_error():
    client = model(asks(call("list_files", {})), asks(call("list_files", {})))
    with pytest.raises(ValueError, match="after tool use ended"):
        run_agent_review(client, "m", MESSAGES, tools(), limits=AgentLimits(max_rounds=1))


SCHEMA = {"type": "object", "required": ["review", "inline_findings"]}
VALID_JSON = json.dumps({"review": "Fine.", "inline_findings": []})
STRUCTURED_OPTIONS = {"num_ctx": 32_768, "temperature": 0, "num_predict": 4096}


def test_tool_rounds_do_not_force_the_json_format():
    client = model(asks(call("list_files", {})), says(VALID_JSON))

    run_agent_review(client, "m", MESSAGES, tools(), output_schema=SCHEMA)

    for chat_call in client.chat.call_args_list:  # both calls are tool rounds
        assert "format" not in chat_call.kwargs
        assert chat_call.kwargs["tools"] == TOOL_SCHEMAS
        assert chat_call.kwargs["options"] == STRUCTURED_OPTIONS


def test_answer_already_in_the_format_needs_no_extra_call():
    client = model(asks(call("list_files", {})), says(VALID_JSON))

    answer, _ = run_agent_review(client, "m", MESSAGES, tools(), output_schema=SCHEMA)

    assert answer.content == VALID_JSON
    assert client.chat.call_count == 2


def test_plain_text_answer_gets_one_formatted_call():
    client = model(
        asks(call("find_callers", {"symbol": "load_items"})),
        says("report.py loops over None, so it crashes."),  # done with tools, but not JSON
        says(VALID_JSON),
    )

    answer, trace = run_agent_review(client, "m", MESSAGES, tools(), output_schema=SCHEMA)

    assert answer.content == VALID_JSON
    assert len(trace) == 1
    last = client.chat.call_args_list[-1].kwargs
    assert last["format"] == SCHEMA
    assert "tools" not in last
    # The model's own reasoning is kept, then it is asked for the formatted review.
    assert last["messages"][-2].content == "report.py loops over None, so it crashes."
    assert last["messages"][-1] == {"role": "user", "content": FORMAT_ANSWER_PROMPT}


@pytest.mark.parametrize(
    "content",
    [
        "", "not json", "[]", '{"review": "only half"}',
        '{"review": "x", "inline_findings": [', None,
        '{"review": [], "inline_findings": []}',
        '{"review": "Fine.", "inline_findings": "invalid"}',
    ],
)
def test_answers_that_do_not_fit_the_schema_are_reformatted(content):
    client = model(says(content), says(VALID_JSON))
    answer, _ = run_agent_review(client, "m", MESSAGES, tools(), output_schema=SCHEMA)
    assert answer.content == VALID_JSON
    assert client.chat.call_args_list[-1].kwargs["format"] == SCHEMA


def test_limit_reached_final_call_uses_the_format():
    client = model(asks(call("list_files", {})), says(VALID_JSON))
    run_agent_review(
        client, "m", MESSAGES, tools(), output_schema=SCHEMA, limits=AgentLimits(max_rounds=1)
    )
    last = client.chat.call_args_list[-1].kwargs
    assert last["format"] == SCHEMA
    assert last["messages"][-1] == {"role": "user", "content": FINAL_ANSWER_PROMPT}


def test_without_a_schema_a_plain_answer_is_final():
    client = model(says("Looks good."))
    answer, _ = run_agent_review(client, "m", MESSAGES, tools())
    assert answer.content == "Looks good."
    assert client.chat.call_count == 1


def test_formatted_call_is_shown_in_the_step_log():
    steps = []
    client = model(says("plain text"), says(VALID_JSON))
    run_agent_review(
        client, "m", MESSAGES, tools(), output_schema=SCHEMA, on_step=steps.append, clock=lambda: 0.0
    )
    assert steps[-3:] == [
        "round 1: model finished using tools",
        "asking the model for the final answer (no more tools)",
        "model answered after 0 tool calls, 0.0 s",
    ]


# --- through the HTTP API ---------------------------------------------------------------

TOKEN = "test-review-token"
DIFF = (
    "diff --git a/src/items.py b/src/items.py\n"
    "--- a/src/items.py\n"
    "+++ b/src/items.py\n"
    "@@ -2 +2 @@\n"
    "-    return []\n"
    "+    return None\n"
)


@pytest.fixture
def llm(monkeypatch) -> Mock:
    monkeypatch.setenv("OLLAMA_MODEL", "test-model")
    monkeypatch.setenv("COBRA_TOKEN", TOKEN)
    monkeypatch.delenv("COBRA_CHAT_TOKEN", raising=False)
    monkeypatch.delenv("COBRA_REPO", raising=False)
    client = Mock()
    monkeypatch.setattr(api, "ollama_client", lambda **kwargs: client)
    return client


def github_review_payload(**extra):
    return {
        "review_format": "github_review",
        "repository": "example/project",
        "pr_number": 1,
        "pr_title": "Return None",
        "files": ["src/items.py"],
        "diff": DIFF,
        **extra,
    }


@pytest.mark.parametrize("background", [False, True], ids=["sync", "queued"])
def test_snapshot_review_preserves_findings_and_tool_trace(
    llm, post_json, cobra_server, monkeypatch, background,
):
    review = {
        "review": "load_items now returns None; report.py iterates over it.",
        "inline_findings": [{
            "path": "src/items.py", "line_ref": "R2", "title": "Callers get None",
            "category": "bug", "severity": "high", "confidence": 0.9,
            "message": "report.py loops over the result.", "suggestion": "Return []",
        }],
    }
    llm.chat.side_effect = [
        asks(call("find_callers", {"symbol": "load_items"})),
        says(json.dumps(review)),
    ]

    payload = github_review_payload(snapshot={"files": FILES})
    if background:
        monkeypatch.setattr(request_review, "sleep", lambda _: Event().wait(0.01))
        with cobra_server() as port:
            data = request_review.request_review(f"http://127.0.0.1:{port}", TOKEN, payload)
    else:
        status, body = post_json("/review", TOKEN, payload)
        assert status == 200, body
        data = json.loads(body)

    assert data["review"] == review["review"]
    finding = dict(review["inline_findings"][0])
    del finding["line_ref"]
    assert data["inline_findings"] == [{**finding, "line": 2, "side": "RIGHT"}]
    assert data["agent_trace"] == [{
        "round": 1, "tool": "find_callers", "arguments": '{"symbol": "load_items"}',
        "ok": True, "status": "ok",
        "result_chars": len("src/report.py:3: for item in load_items():"),
    }]


def test_api_without_snapshot_works_as_before(llm, post_json):
    llm.chat.return_value = says(json.dumps({"review": "Fine.", "inline_findings": []}))

    status, body = post_json("/review", TOKEN, github_review_payload())

    assert status == 200, body
    assert json.loads(body) == {
        "review": "Fine.",
        "inline_findings": [],
        "merge_recommendation": "needs_human_review",
    }
    assert "tools" not in llm.chat.call_args.kwargs


def test_api_returns_change_risk_only_when_requested(llm, post_json):
    answer = {
        "review": "Fine.", "inline_findings": [],
        "merge_recommendation": "approve", "change_risk": "high",
    }
    llm.chat.return_value = says(json.dumps(answer))

    _, old_client = post_json("/review", TOKEN, github_review_payload())
    _, new_client = post_json("/review", TOKEN, github_review_payload(report_change_risk=True))

    # Older publishers reject unknown keys, but still get the stricter recommendation.
    assert json.loads(old_client) == {
        "review": "Fine.", "inline_findings": [], "merge_recommendation": "needs_human_review",
    }
    assert json.loads(new_client) == {
        "review": "Fine.", "inline_findings": [],
        "merge_recommendation": "needs_human_review", "change_risk": "high",
    }


@pytest.mark.parametrize("flag", ["true", 1, None, []])
def test_api_rejects_an_invalid_change_risk_flag(llm, post_json, flag):
    status, _ = post_json("/review", TOKEN, github_review_payload(report_change_risk=flag))
    assert status == 400
    llm.chat.assert_not_called()


def test_api_rejects_an_invalid_snapshot(llm, post_json):
    status, _ = post_json("/review", TOKEN, github_review_payload(snapshot={"files": {"../x": "y"}}))
    assert status == 400
    llm.chat.assert_not_called()


# --- the snapshot builder used by the workflow --------------------------------------------

SNAPSHOT_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "build_snapshot.py"


def test_build_snapshot_reads_text_files_from_a_commit(tmp_path):
    def git(*args):
        subprocess.run(["git", "-C", str(tmp_path), *args], check=True, capture_output=True)

    git("init", "-q")
    git("config", "user.email", "t@example.com")
    git("config", "user.name", "T")
    git("config", "commit.gpgsign", "false")
    git("config", "core.hooksPath", "/dev/null")
    (tmp_path / "src").mkdir()
    (tmp_path / "src/app.py").write_text("print('hi')\n")
    (tmp_path / "README.md").write_text("# Demo\n")
    (tmp_path / "uv.lock").write_text("lock\n")
    (tmp_path / "logo.png").write_bytes(b"\x89PNG\0\0")
    (tmp_path / "data.json").write_bytes(b'{"a": "\0"}')
    git("add", "-A")
    git("commit", "-qm", "c")
    (tmp_path / "src/app.py").write_text("changed later, not committed\n")

    result = subprocess.run(
        [sys.executable, "-I", str(SNAPSHOT_SCRIPT), "HEAD"],
        cwd=tmp_path, capture_output=True, text=True, check=True,
    )

    assert json.loads(result.stdout) == {
        "files": {"README.md": "# Demo\n", "src/app.py": "print('hi')\n"},
        "omitted": 0,
    }


def _repo(tmp_path, files: dict[str, str]):
    def git(*args):
        return subprocess.run(
            ["git", "-C", str(tmp_path), *args], check=True, capture_output=True, text=True
        ).stdout

    git("init", "-q")
    git("config", "user.email", "t@example.com")
    git("config", "user.name", "T")
    git("config", "commit.gpgsign", "false")
    git("config", "core.hooksPath", "/dev/null")
    for path, text in files.items():
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text(text)
    git("add", "-A")
    git("commit", "-qm", "base")
    return git


def _snapshot(tmp_path, *args):
    result = subprocess.run(
        [sys.executable, "-I", str(SNAPSHOT_SCRIPT), *args],
        cwd=tmp_path, capture_output=True, text=True, check=True,
    )
    return json.loads(result.stdout)


def test_build_snapshot_puts_changed_files_first_when_the_repo_is_too_big(tmp_path):
    # Three 40-character files; the limit fits only two. "a.py" and "b.py" come first
    # alphabetically, but the PR changes "z.py", so it must be kept.
    git = _repo(tmp_path, {"a.py": "a" * 39 + "\n", "b.py": "b" * 39 + "\n", "z.py": "z" * 39 + "\n"})
    (tmp_path / "z.py").write_text("Z" * 39 + "\n")
    git("commit", "-qam", "pr")

    snapshot = _snapshot(tmp_path, "HEAD", "--base", "HEAD~1", "--max-total-chars", "80")

    assert list(snapshot["files"]) == ["z.py", "a.py"]
    assert snapshot["omitted"] == 1


def test_snapshot_counts_utf8_characters_after_decoding(tmp_path):
    _repo(tmp_path, {"a.py": "éé"})
    snapshot = _snapshot(tmp_path, "HEAD", "--max-total-chars", "2")
    assert snapshot == {"files": {"a.py": "éé"}, "omitted": 0}


def test_build_snapshot_without_base_keeps_path_order(tmp_path):
    _repo(tmp_path, {"a.py": "a" * 39 + "\n", "b.py": "b" * 39 + "\n", "z.py": "z" * 39 + "\n"})
    snapshot = _snapshot(tmp_path, "HEAD", "--max-total-chars", "80")
    assert list(snapshot["files"]) == ["a.py", "b.py"]
    assert snapshot["omitted"] == 1


def test_build_snapshot_counts_files_that_are_too_big(tmp_path):
    _repo(tmp_path, {"small.py": "x = 1\n", "huge.py": "#" * 200 + "\n"})
    snapshot = _snapshot(tmp_path, "HEAD", "--max-file-bytes", "100")
    assert list(snapshot["files"]) == ["small.py"]
    assert snapshot["omitted"] == 1


def test_build_snapshot_skips_a_big_file_but_keeps_smaller_ones_after_it(tmp_path):
    _repo(tmp_path, {"a.py": "a" * 70 + "\n", "b.py": "b" * 70 + "\n", "c.py": "c\n"})
    snapshot = _snapshot(tmp_path, "HEAD", "--max-total-chars", "80")
    assert list(snapshot["files"]) == ["a.py", "c.py"]  # b.py didn't fit, c.py still did
    assert snapshot["omitted"] == 1


def test_api_passes_the_omitted_count_to_the_tools(llm, post_json, caplog):
    caplog.set_level(logging.INFO, logger="agent_cobra.review.runner")
    llm.chat.side_effect = [
        asks(call("read_file", {"path": "src/elsewhere.py"})),
        says(json.dumps({"review": "Fine.", "inline_findings": []})),
    ]

    status, _ = post_json(
        "/review", TOKEN, github_review_payload(snapshot={"files": FILES, "omitted": 7})
    )

    assert status == 200
    assert "(7 left out: snapshot incomplete)" in caplog.text
    note = tool_messages(llm.chat.call_args_list[1])[-1].content
    assert "do not assume it is missing" in note


def test_api_rejects_an_invalid_omitted_count(llm, post_json):
    status, _ = post_json(
        "/review", TOKEN, github_review_payload(snapshot={"files": FILES, "omitted": -1})
    )
    assert status == 400
    llm.chat.assert_not_called()


# --- live progress log --------------------------------------------------------------


def test_steps_are_reported_one_after_another():
    steps = []
    client = model(
        asks(call("find_callers", {"symbol": "load_items"})),
        asks(call("read_file", {"path": "../x"})),
        says("done"),
    )

    run_agent_review(client, "m", MESSAGES, tools(), on_step=steps.append, clock=lambda: 0.0)

    assert steps == [
        "agent started with 2 files in the snapshot",
        "round 1: asking the model",
        "round 1: model requested 1 tool call(s)",
        'round 1: find_callers {"symbol": "load_items"} -> ok, 42 chars',
        "round 2: asking the model",
        "round 2: model requested 1 tool call(s)",
        "round 2: read_file {} -> rejected (path_denied), 83 chars",
        "round 3: asking the model",
        "round 3: model answered after 2 tool calls, 0.0 s",
    ]


def test_steps_report_why_the_loop_stopped():
    steps = []
    client = model(asks(call("list_files", {})), says("final"))

    run_agent_review(
        client, "m", MESSAGES, tools(), limits=AgentLimits(max_tool_calls=1),
        on_step=steps.append, clock=lambda: 0.0,
    )

    assert steps[-3:] == [
        "tool call budget used up",
        "asking the model for the final answer (no more tools)",
        "model answered after 1 tool calls, 0.0 s",
    ]


def test_steps_never_contain_file_contents():
    steps = []
    client = model(asks(call("read_file", {"path": "src/report.py"})), says("done"))
    run_agent_review(client, "m", MESSAGES, tools(), on_step=steps.append)
    assert not any("print(item)" in step for step in steps)


def test_api_prints_agent_steps_in_the_host_terminal(llm, post_json, caplog):
    caplog.set_level(logging.INFO, logger="agent_cobra.review.runner")
    llm.chat.side_effect = [
        asks(call("find_callers", {"symbol": "load_items"})),
        says(json.dumps({"review": "Fine.", "inline_findings": []})),
    ]

    status, _ = post_json("/review", TOKEN, github_review_payload(snapshot={"files": FILES}))

    assert status == 200
    printed = caplog.text
    assert "agent started with 2 files in the snapshot" in printed
    assert 'round 1: find_callers {"symbol": "load_items"} -> ok' in printed
    assert "round 2: model answered after 1 tool calls" in printed


def test_api_says_when_a_review_runs_without_the_agent(llm, post_json, caplog):
    caplog.set_level(logging.INFO, logger="agent_cobra.review.runner")
    llm.chat.return_value = says(json.dumps({"review": "Fine.", "inline_findings": []}))

    status, _ = post_json("/review", TOKEN, github_review_payload())

    assert status == 200
    assert "No snapshot in request: single model call, no agent" in caplog.text


# --- repeated tool calls ------------------------------------------------------------


def test_repeated_call_is_not_run_again():
    client = model(
        asks(call("find_callers", {"symbol": "load_items"})),
        asks(call("find_callers", {"symbol": "load_items"})),
        says("done"),
    )
    spy = tools()
    spy.run = Mock(wraps=spy.run)

    _, trace = run_agent_review(client, "m", MESSAGES, spy)

    spy.run.assert_called_once()  # the second, identical request never reached the tool
    assert [t["status"] for t in trace] == ["ok", "repeated"]
    assert trace[1]["ok"] is False
    note = tool_messages(client.chat.call_args_list[2])[-1].content
    assert note == (
        "Repeated request: you already called find_callers with these arguments "
        "in round 1. Use that result or try a different request."
    )


def test_repeat_in_the_same_round_is_caught():
    client = model(
        asks(call("list_files", {}), call("list_files", {})),
        says("done"),
    )
    _, trace = run_agent_review(client, "m", MESSAGES, tools())
    assert [t["status"] for t in trace] == ["ok", "repeated"]


def test_argument_order_does_not_hide_a_repeat():
    client = model(
        asks(call("read_file", {"path": "src/report.py", "start_line": 1})),
        asks(call("read_file", {"start_line": 1, "path": "src/report.py"})),
        says("done"),
    )
    _, trace = run_agent_review(client, "m", MESSAGES, tools())
    assert [t["status"] for t in trace] == ["ok", "repeated"]


def test_different_arguments_are_not_a_repeat():
    client = model(
        asks(call("read_file", {"path": "src/report.py", "start_line": 1})),
        asks(call("read_file", {"path": "src/report.py", "start_line": 3})),
        says("done"),
    )
    _, trace = run_agent_review(client, "m", MESSAGES, tools())
    assert [t["status"] for t in trace] == ["ok", "ok"]


def test_repeats_still_use_budget_so_a_stuck_model_stops():
    stuck = asks(call("list_files", {}))
    client = model(stuck, stuck, stuck, says("final"))  # 3 rounds use the budget, then final

    answer, trace = run_agent_review(
        client, "m", MESSAGES, tools(), limits=AgentLimits(max_tool_calls=3)
    )

    assert answer.content == "final"
    assert [t["status"] for t in trace] == ["ok", "repeated", "repeated"]
    assert "tools" not in client.chat.call_args_list[-1].kwargs  # forced final answer


def test_repeat_is_shown_in_the_step_log():
    steps = []
    client = model(
        asks(call("list_files", {})),
        asks(call("list_files", {})),
        says("done"),
    )
    run_agent_review(client, "m", MESSAGES, tools(), on_step=steps.append, clock=lambda: 0.0)
    assert any(step.startswith("round 2: list_files {} -> repeated") for step in steps)


def test_agent_cancellation_blocks_tool_returned_by_inflight_model(monkeypatch):
    print("\nTool loop | cancel before executing a requested lookup")
    control = JobControl(monotonic() + 60)
    snapshot_tools = ReviewTools({})
    lookup = Mock()
    monkeypatch.setattr(snapshot_tools, "run", lookup)

    def cancel_then_return_tool(**kwargs):
        control.cancelled.set()
        print("  Cancellation arrives during inference; the model returns a lookup request.")
        return asks(call("find_callers", {"symbol": "load_items"}))

    client = Mock()
    client.chat.side_effect = cancel_then_return_tool
    with pytest.raises(JobStopped):
        run_agent_review(client, "test-model", MESSAGES, snapshot_tools, control=control)

    lookup.assert_not_called()
    client.chat.assert_called_once()
    print("  Model calls: 1 | Tool calls executed: 0")


def test_repeated_denials_do_not_dispatch_or_echo_model_arguments(monkeypatch):
    snapshot = tools()
    dispatch = Mock(wraps=snapshot.run)
    monkeypatch.setattr(snapshot, "run", dispatch)
    attempted = "private-untrusted-marker"
    client = model(
        asks(call("run_shell", {"command": attempted})),
        asks(call("run_shell", {"command": attempted}), call("list_files", {})),
        says("Done."),
    )
    control = JobControl(monotonic() + 60)
    progress = []
    control.on_progress = progress.append

    _, trace = run_agent_review(client, "m", MESSAGES, snapshot, control=control)

    dispatch.assert_called_once_with("list_files", {})
    assert [event["status"] for event in trace] == ["rejected", "rejected", "ok"]
    assert [event.get("security_code") for event in trace] == ["unknown_tool", "unknown_tool", None]
    assert attempted not in repr(trace) and attempted not in repr(progress)
    assert attempted not in repr(client.chat.call_args.kwargs["messages"])
    assert any(event.get("outcome") == "rejected (unknown_tool)" for event in progress)


def test_budget_discards_excess_context_and_enters_final_turn():
    snapshot = ReviewTools({"large.py": "def f():\n" + "    value = 1\n" * 400})
    client = model(
        asks(call("get_definition", {"symbol": "f"}), call("list_files", {})),
        says("The tool budget ran out."),
    )
    incomplete = Mock()

    answer, trace = run_agent_review(
        client, "m", MESSAGES, snapshot, limits=AgentLimits(max_tool_context_chars=50),
        on_incomplete=incomplete,
    )

    assert answer.content == "The tool budget ran out."
    assert sum(entry["result_chars"] for entry in trace) <= 50
    assert trace[0]["security_code"] == "context_budget"
    assert trace[0]["status"] == "skipped"
    assert "tools" not in client.chat.call_args.kwargs
    incomplete.assert_called()


def test_snapshot_builder_excludes_sensitive_blobs_and_never_follows_symlinks(tmp_path):
    git = _repo(tmp_path, {
        "safe.py": "print('safe')\n",
        ".env": "PRIVATE=placeholder\n",
        ".env.example": "PUBLIC=placeholder\n",
        ".ssh/config": "placeholder\n",
        "credentials.json": '{"private":"placeholder"}\n',
        "signing.pem": "placeholder\n",
        "encoded%2Fname.py": "placeholder\n",
    })
    (tmp_path / "linked.py").symlink_to(".env")
    git("add", "linked.py")
    git("commit", "-qm", "Add a symlink")
    (tmp_path / "safe.py").write_text("print('replacement')\n")
    git("commit", "-qam", "Make a different commit")
    sha = subprocess.check_output(
        ["git", "-C", str(tmp_path), "rev-parse", "HEAD~1"], text=True,
    ).strip()
    git("update-ref", f"refs/replace/{sha}", "HEAD")

    assert _snapshot(tmp_path, sha) == {
        "files": {".env.example": "PUBLIC=placeholder\n", "safe.py": "print('safe')\n"},
        "omitted": 0,
    }


def test_valid_search_works_without_putting_search_text_in_trace():
    search = "load_items"
    client = model(asks(call("grep", {"text": search})), says("Done."))
    reported = []

    _, trace = run_agent_review(client, "m", MESSAGES, tools(), on_step=reported.append)

    assert trace[0]["status"] == "ok"
    assert json.loads(trace[0]["arguments"]) == {"text": "[redacted]"}
    assert search not in " ".join(reported)
    assert search in tool_messages(client.chat.call_args)[0].content
