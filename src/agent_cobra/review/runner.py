"""Run model calls and convert their replies into Cobra review results."""

import json
import logging
from collections.abc import Callable

from httpx import HTTPError
from ollama import Client, Message, ResponseError

from .agent import run_agent_review
from .audit import (
    NO_AUDIT,
    AuditLog,
    clip,
    response_stats,
    sha256,
    snapshot_fingerprint,
    tool_calls_of,
)
from .jobs import JobControl, JobStopped, ReviewFailure
from .request import PreparedReview
from .schema import REVIEW_SCHEMA
from .validation import parse_review

LOGGER = logging.getLogger(__name__)

FIND_CALLERS_TOOL = {
    "type": "function",
    "function": {
        "name": "find_callers",
        "description": (
            "Find call sites for a Python function in this PR's source snapshot. "
            "Use returned code as evidence and report missing caller context."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "symbol": {
                    "type": "string",
                    "description": "The unqualified name of the Python function.",
                    "maxLength": 128,
                },
            },
            "required": ["symbol"],
            "additionalProperties": False,
        },
    },
}


def run_prepared_review(
    client: Client,
    model: str,
    review: PreparedReview,
    control: JobControl | None = None,
    *,
    on_step: Callable[[str], None] | None = None,
    audit: AuditLog = NO_AUDIT,
) -> dict:
    """Run one review. With an enabled `audit`, every step is written to the audit trail."""
    start_audit(audit, model, review)
    try:
        response = _run_prepared_review(client, model, review, control, on_step, audit)
    except JobStopped:
        audit.record("review_cancelled", reason="kill switch or deadline")
        raise
    except ReviewFailure as error:
        audit.record("review_failed", error=str(error))
        raise
    except Exception as error:
        audit.record("review_failed", error=f"unexpected {type(error).__name__}")
        raise
    audit.record(
        "review_finished",
        result={key: value for key, value in response.items() if key != "agent_trace"},
    )
    return response


def start_audit(audit: AuditLog, model: str, review: PreparedReview) -> None:
    """Record what this review is about, and save the inputs needed to replay it."""
    if not audit.enabled:
        return
    tools = review.tools
    audit.record(
        "review_started",
        pr_number=review.pr_number,
        model=model,
        structured=review.structured,
        agent=tools is not None,
        changed_files=sorted(review.changed_files),
        prompt_sha256=sha256(json.dumps(review.messages, ensure_ascii=False, sort_keys=True)),
        diff_sha256=sha256(tools.diff) if tools is not None else None,
        snapshot_sha256=snapshot_fingerprint(tools.files) if tools is not None else None,
        snapshot_files=len(tools.files) if tools is not None else None,
        snapshot_omitted=tools.omitted if tools is not None else None,
    )
    audit.save_inputs({
        "model": model,
        "messages": review.messages,
        "structured": review.structured,
        "changed_files": sorted(review.changed_files),
        "diff": tools.diff if tools is not None else None,
        "snapshot": {"files": dict(tools.files), "omitted": tools.omitted} if tools is not None else None,
    })


def _run_prepared_review(
    client: Client,
    model: str,
    review: PreparedReview,
    control: JobControl | None,
    on_step: Callable[[str], None] | None,
    audit: AuditLog,
) -> dict:
    schema = REVIEW_SCHEMA if review.structured else None
    trace = None
    review_complete = review.tools is not None and review.dependencies_complete

    def mark_incomplete() -> None:
        nonlocal review_complete
        review_complete = False

    report = on_step if on_step is not None else LOGGER.info
    try:
        if review.tools is None:
            if control is not None:
                control.progress("model")
            report("No snapshot in request: single model call, no agent")
            answer = run_review(
                client, model, review.messages, output_schema=schema, control=control,
                audit=audit,
            )
        else:
            answer, trace = run_agent_review(
                client, model, review.messages, review.tools,
                output_schema=schema, control=control, on_step=report, audit=audit,
                on_incomplete=mark_incomplete if review.policy_review else None,
            )
    except (ConnectionError, HTTPError, ResponseError, ValueError) as error:
        audit.record("model_error", error=type(error).__name__)
        raise ReviewFailure("Ollama request failed") from None

    reply = reply_text(answer)
    if review.structured:
        response = parse_review(
            reply, review.changed_files, review.line_references,
            report_completeness=review.policy_review,
        )
        if response is None:
            raise ReviewFailure("Ollama returned invalid review JSON")
        if review.policy_review:
            response["policy_review_complete"] = (
                response["policy_review_complete"] and review_complete
                and trace is not None and all(event["status"] in {"ok", "repeated"} for event in trace)
            )
        if not review.report_change_risk:
            # The risk is already applied to merge_recommendation; older clients
            # reject unknown keys, so send the field only when asked for it.
            response.pop("change_risk")
    else:
        response = {"review": reply}

    if trace is not None:
        response["agent_trace"] = trace
    return response


def run_review(
    client: Client,
    model: str,
    messages: list[dict[str, str]],
    *,
    find_callers: Callable[[str], str | None] | None = None,
    output_schema: dict | None = None,
    control: JobControl | None = None,
    audit: AuditLog = NO_AUDIT,
) -> Message:
    options = {"num_ctx": 32_768}
    if output_schema is not None:
        options.update(temperature=0, num_predict=4096)

    def call_model(history, **kwargs) -> Message:
        if control is not None:
            control.check()
        audit.record(
            "model_request", round="single", messages=len(history),
            tools_offered="tools" in kwargs, format_enforced=output_schema is not None,
        )
        response = client.chat(
            model=model, messages=history, options=options, format=output_schema, **kwargs
        )
        reply = response.message
        audit.record(
            "model_response", round="single", content=clip(reply.content),
            thinking=clip(getattr(reply, "thinking", None)),
            tool_calls=tool_calls_of(reply), **response_stats(response),
        )
        if control is not None:
            control.check()
        return reply

    if find_callers is None:
        return call_model(messages)

    answer = call_model(messages, tools=[FIND_CALLERS_TOOL])
    if not answer.tool_calls:
        return answer
    if len(answer.tool_calls) > 3:
        raise ValueError("Review requested more than three tool calls")

    calls: list[Message.ToolCall] = []
    observations: list[Message] = []
    for call in answer.tool_calls:
        if control is not None:
            control.check()
        name = "find_callers" if call.function.name == "find_callers" else "unknown_tool"
        arguments = call.function.arguments
        symbol = arguments.get("symbol") if isinstance(arguments, dict) else None

        if (
            name != "find_callers"
            or not isinstance(arguments, dict)
            or arguments.keys() != {"symbol"}
            or not isinstance(symbol, str)
            or len(symbol) > 128
            or not symbol.isidentifier()
        ):
            code = "unknown_tool" if name != "find_callers" else "invalid_arguments"
            result = f'{{"error":"{code}","message":"Tool request rejected."}}'
            arguments = {}
        else:
            result = find_callers(symbol) or f"No caller context available for {symbol}."
            if len(result) > 4_000:
                marker = "\n[Caller context truncated]"
                result = result[:4_000 - len(marker)] + marker

        calls.append(Message.ToolCall(function=Message.ToolCall.Function(name=name, arguments=arguments)))
        observations.append(Message(role="tool", tool_name=name, content=result))

    final = call_model([*messages, answer.model_copy(update={"tool_calls": calls}), *observations])
    if final.tool_calls:
        raise ValueError("Review requested a tool after the tool round ended")

    return final


def reply_text(answer: Message) -> str:
    reply = (answer.content or "").strip()
    if not reply:
        raise ReviewFailure("Ollama returned an empty response")
    return reply
