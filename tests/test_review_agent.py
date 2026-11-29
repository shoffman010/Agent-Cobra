"""Tests for the review agent loop (src/agent_cobra/review/agent.py) and its use in the API.
The model is a Mock that returns scripted answers, so no Ollama is needed."""
import json
import subprocess
import sys
from itertools import chain, repeat
from pathlib import Path
from unittest.mock import Mock

import pytest
from ollama import ChatResponse, Message

from agent_cobra import api
from agent_cobra.review.agent import (
    AGENT_INSTRUCTIONS,
    FINAL_ANSWER_PROMPT,
    AgentLimits,
    run_agent_review,
)
from agent_cobra.review.tools import TOOL_SCHEMAS, ReviewTools

FILES = {
    "src/items.py": "def load_items():\n    return None\n",
    "src/report.py": "from .items import load_items\n\nfor item in load_items():\n    print(item)\n",
}
MESSAGES = [
    {"role": "system", "content": "Review the diff."},
    {"role": "user", "content": "diff here"},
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
    return [m for m in chat_call.kwargs["messages"] if isinstance(m, Message) and m.role == "tool"]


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


def test_several_tools_in_one_round():
    client = model(
        asks(call("list_files", {}), call("get_definition", {"symbol": "load_items"})),
        says("done"),
    )
    _, trace = run_agent_review(client, "m", MESSAGES, tools())
    assert [(t["round"], t["tool"]) for t in trace] == [(1, "list_files"), (1, "get_definition")]


def test_bad_tool_request_is_reported_to_the_model_not_raised():
    client = model(asks(call("read_file", {"path": "../../etc/passwd"})), says("done"))

    _, trace = run_agent_review(client, "m", MESSAGES, tools())

    assert trace[0]["ok"] is False
    result = tool_messages(client.chat.call_args_list[1])[0].content
    assert result.startswith("Tool request rejected:")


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


def test_structured_output_settings_are_passed_every_round():
    schema = {"type": "object"}
    client = model(asks(call("list_files", {})), says("{}"))
    run_agent_review(client, "m", MESSAGES, tools(), output_schema=schema)
    for chat_call in client.chat.call_args_list:
        assert chat_call.kwargs["format"] == schema
        assert chat_call.kwargs["options"] == {"num_ctx": 32_768, "temperature": 0, "num_predict": 4096}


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
    monkeypatch.setattr(api, "ollama_client", lambda: client)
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


def test_api_uses_the_agent_when_a_snapshot_is_sent(llm, post_json):
    review = {
        "review": "load_items now returns None; report.py iterates over it.",
        "inline_findings": [{
            "path": "src/items.py", "line": 2, "side": "RIGHT", "title": "Callers get None",
            "category": "bug", "severity": "high", "confidence": 0.9,
            "message": "report.py loops over the result.", "suggestion": "Return []",
        }],
    }
    llm.chat.side_effect = [
        asks(call("find_callers", {"symbol": "load_items"})),
        says(json.dumps(review)),
    ]

    status, body = post_json("/review", TOKEN, github_review_payload(snapshot={"files": FILES}))

    assert status == 200, body
    data = json.loads(body)
    assert data["review"] == review["review"]
    assert data["inline_findings"] == review["inline_findings"]
    assert data["agent_trace"] == [{
        "round": 1, "tool": "find_callers", "arguments": '{"symbol": "load_items"}',
        "ok": True, "status": "ok",
        "result_chars": len("src/report.py:3: for item in load_items():"),
    }]


def test_api_without_snapshot_works_as_before(llm, post_json):
    llm.chat.return_value = says(json.dumps({"review": "Fine.", "inline_findings": []}))

    status, body = post_json("/review", TOKEN, github_review_payload())

    assert status == 200, body
    assert json.loads(body) == {"review": "Fine.", "inline_findings": []}
    assert "tools" not in llm.chat.call_args.kwargs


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
        "files": {"README.md": "# Demo\n", "src/app.py": "print('hi')\n"}
    }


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
        'round 2: read_file {"path": "../x"} -> rejected, 82 chars',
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


def test_api_prints_agent_steps_in_the_host_terminal(llm, post_json, capsys):
    llm.chat.side_effect = [
        asks(call("find_callers", {"symbol": "load_items"})),
        says(json.dumps({"review": "Fine.", "inline_findings": []})),
    ]

    status, _ = post_json("/review", TOKEN, github_review_payload(snapshot={"files": FILES}))

    assert status == 200
    printed = capsys.readouterr().out
    assert "[PR #1] agent started with 2 files in the snapshot" in printed
    assert '[PR #1] round 1: find_callers {"symbol": "load_items"} -> ok' in printed
    assert "[PR #1] round 2: model answered after 1 tool calls" in printed


def test_api_says_when_a_review_runs_without_the_agent(llm, post_json, capsys):
    llm.chat.return_value = says(json.dumps({"review": "Fine.", "inline_findings": []}))

    status, _ = post_json("/review", TOKEN, github_review_payload())

    assert status == 200
    assert "[review] no snapshot in request: single model call, no agent" in capsys.readouterr().out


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
