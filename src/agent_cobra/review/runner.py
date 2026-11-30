"""Run model calls and convert their replies into Cobra review results."""

import logging
from collections.abc import Callable

from httpx import HTTPError
from ollama import Client, Message, ResponseError

from .agent import run_agent_review
from .jobs import JobControl, ReviewFailure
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
            )
        else:
            answer, trace = run_agent_review(
                client, model, review.messages, review.tools,
                output_schema=schema, control=control, on_step=report,
                on_incomplete=mark_incomplete if review.policy_review else None,
            )
    except (ConnectionError, HTTPError, ResponseError, ValueError):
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
) -> Message:
    options = {"num_ctx": 32_768}
    if output_schema is not None:
        options.update(temperature=0, num_predict=4096)

    def call_model(history, **kwargs) -> Message:
        if control is not None:
            control.check()
        reply = client.chat(
            model=model, messages=history, options=options, format=output_schema, **kwargs
        ).message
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
