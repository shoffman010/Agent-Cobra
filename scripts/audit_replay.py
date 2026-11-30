"""Read a review's audit trail, and replay its tool calls to check they give the same results.

    make audit                 list recent reviews in the audit directory
    make audit JOB=<id>        show what happened in one review, step by step
    make audit JOB=<id> FULL=1 ... including full model answers and tool results
    make replay JOB=<id>       re-run every logged tool call on the saved inputs and
                               compare each result with the one the agent saw

A job ID prefix is enough when it is unique. Replay never calls the model: it checks
the deterministic part of the run (the tools) against the saved snapshot.
"""

import argparse
import json
import sys
from pathlib import Path

from agent_cobra.review.audit import audit_directory, sha256
from agent_cobra.review.tools import (
    ReviewTools,
    ToolError,
    parse_snapshot,
    snapshot_omitted,
)

PREVIEW_CHARS = 200


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--job", default="", help="job ID or unique prefix; empty lists reviews")
    parser.add_argument("--full", action="store_true", help="print full model text and tool results")
    parser.add_argument("--replay", action="store_true", help="re-run the logged tool calls")
    parser.add_argument("--dir", type=Path, default=None, help="audit directory (default: COBRA_AUDIT_DIR or ./audit)")
    args = parser.parse_args()

    directory = args.dir if args.dir is not None else audit_directory()
    if not args.job:
        list_audits(directory)
        return
    events_path = find_audit(directory, args.job)
    events = read_events(events_path)
    if args.replay:
        sys.exit(0 if replay(events_path, events) else 1)
    show(events_path, events, full=args.full)


# --- finding and reading ------------------------------------------------------------


def find_audit(directory: Path, job: str) -> Path:
    matches = sorted(directory.glob(f"{job}*.jsonl")) if job.replace("-", "").isalnum() else []
    if not matches:
        raise SystemExit(f"No audit file for '{job}' in {directory}/. Run `make audit` to list them.")
    if len(matches) > 1:
        names = ", ".join(path.stem for path in matches[:5])
        raise SystemExit(f"'{job}' matches several reviews ({names}). Use more characters.")
    return matches[0]


def read_events(path: Path) -> list[dict]:
    events = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            events.append(json.loads(line))
        except ValueError:
            events.append({"seq": "?", "event": "unreadable_line", "line_number": number})
    return events


def list_audits(directory: Path) -> None:
    paths = sorted(directory.glob("*.jsonl"), key=lambda path: path.stat().st_mtime, reverse=True)
    if not paths:
        print(f"No reviews recorded in {directory}/ yet.")
        return
    print(f"Reviews in {directory}/ (newest first):")
    for path in paths[:20]:
        events = read_events(path)
        start = next((e for e in events if e.get("event") == "review_started"), {})
        end = next((e for e in reversed(events) if str(e.get("event", "")).startswith("review_")
                    and e.get("event") != "review_started"), {})
        outcome = str(end.get("event", "running/incomplete")).removeprefix("review_")
        tools = sum(e.get("event") == "tool_call" for e in events)
        pr = f"PR #{start['pr_number']}" if start.get("pr_number") else "local"
        print(f"  {path.stem}  {start.get('time', '?')[:19]}  {pr:<8} {outcome:<10} {tools} tool calls")


# --- showing a timeline ----------------------------------------------------------------


def show(path: Path, events: list[dict], *, full: bool) -> None:
    print(f"Audit {path.stem}  ({path}, {len(events)} events)\n")
    totals = {"prompt_tokens": 0, "output_tokens": 0, "duration_ms": 0}
    for event in events:
        for key in totals:
            if isinstance(event.get(key), int):
                totals[key] += event[key]
        head = f"#{event.get('seq')} {str(event.get('time', ''))[11:23]} {event.get('event')}"
        print(f"{head:<42} {describe(event)}")
        for line in details(event, full):
            print(f"{'':<8}{line}")
    print(
        f"\nModel use: {totals['prompt_tokens']} tokens in, {totals['output_tokens']} tokens out, "
        f"{totals['duration_ms'] / 1000:.1f} s of model time"
    )


def describe(event: dict) -> str:
    kind = event.get("event")
    if kind == "review_started":
        agent = "agent" if event.get("agent") else "single call"
        snapshot = (f", snapshot {event.get('snapshot_files')} files "
                    f"({event.get('snapshot_omitted')} left out)") if event.get("agent") else ""
        pr = f"PR #{event['pr_number']}" if event.get("pr_number") else "local review"
        return f"{pr}, model {event.get('model')}, {agent}{snapshot}"
    if kind == "agent_started":
        limits = event.get("limits", {})
        return (f"limits: {limits.get('max_rounds')} rounds, {limits.get('max_tool_calls')} "
                f"tool calls, {limits.get('time_budget')} s")
    if kind == "model_request":
        extras = [x for x, on in (("tools offered", event.get("tools_offered")),
                                  ("JSON format enforced", event.get("format_enforced"))) if on]
        return f"round {event.get('round')}: {event.get('messages')} messages" + (
            f" ({', '.join(extras)})" if extras else "")
    if kind == "model_response":
        calls = event.get("tool_calls") or []
        asked = (f"requested {len(calls)} tool call(s): "
                 + ", ".join(f"{c.get('name')} {json.dumps(c.get('arguments'), sort_keys=True)}"
                             for c in calls)) if calls else "answered without tools"
        tokens = (f"  [{event.get('prompt_tokens')} in / {event.get('output_tokens')} out, "
                  f"{(event.get('duration_ms') or 0) / 1000:.1f} s]"
                  if event.get("prompt_tokens") is not None else "")
        return f"round {event.get('round')}: {asked}{tokens}"
    if kind == "tool_call":
        return (f"round {event.get('round')}: {event.get('tool')} "
                f"{json.dumps(event.get('arguments'), sort_keys=True)} -> {event.get('status')}, "
                f"{len(event.get('result') or '')} chars")
    if kind in ("loop_stopped", "agent_finished"):
        return f"{event.get('reason')} ({event.get('tool_calls')} tool calls)"
    if kind == "review_finished":
        result = event.get("result") or {}
        findings = result.get("inline_findings") or []
        return f"{len(findings)} inline finding(s)"
    if kind in ("review_failed", "model_error"):
        return str(event.get("error"))
    if kind == "review_cancelled":
        return str(event.get("reason"))
    return ""


def details(event: dict, full: bool) -> list[str]:
    kind = event.get("event")
    texts = []
    if kind == "model_response":
        texts = [("text", event.get("content")), ("thinking", event.get("thinking"))]
    elif kind == "tool_call":
        texts = [("result", event.get("result"))]
    elif kind == "review_finished":
        result = event.get("result") or {}
        texts = [("review", result.get("review"))]
        for finding in result.get("inline_findings") or []:
            summary = (f"{finding.get('path')}:{finding.get('line')} "
                       f"[{finding.get('severity')}] {finding.get('title')}")
            texts.append(("finding", summary))
    lines = []
    for label, text in texts:
        if not text:
            continue
        text = str(text)
        if not full and len(text) > PREVIEW_CHARS:
            text = text[:PREVIEW_CHARS].replace("\n", " ") + " …"
        lines.append(f"{label}: {text}" if full else f"{label}: {text.replace(chr(10), ' ')}")
    return lines


# --- replay ------------------------------------------------------------------------------


def replay(events_path: Path, events: list[dict]) -> bool:
    inputs_path = events_path.with_name(events_path.stem + ".inputs.json")
    try:
        inputs = json.loads(inputs_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise SystemExit(f"Cannot replay: saved inputs {inputs_path} are missing or unreadable.") from None
    if not inputs.get("snapshot"):
        print("This review ran without the agent (no snapshot), so there are no tool calls to replay.")
        return True

    snapshot = inputs["snapshot"]
    tools = ReviewTools(parse_snapshot(snapshot), inputs.get("diff") or "",
                        omitted=snapshot_omitted(snapshot))
    calls = [event for event in events if event.get("event") == "tool_call"]
    print(f"Replaying {len(calls)} tool call(s) from {events_path.stem} against the saved snapshot\n")

    mismatches = 0
    for event in calls:
        label = (f"round {event.get('round')}: {event.get('tool')} "
                 f"{json.dumps(event.get('arguments'), sort_keys=True)}")
        status = event.get("status")
        if status in ("repeated", "skipped") or (status == "rejected" and event.get("security_code")):
            # The loop logs these outcomes without a replayable tool invocation.
            print(f"  -     {label} ({status}: not a tool run)")
            continue
        try:
            result = tools.run(event.get("tool"), event.get("arguments"))
        except ToolError as error:
            result = f"Tool request rejected: {error}"
        same = sha256(result) == event.get("result_sha256")
        mismatches += not same
        print(f"  {'same ' if same else 'DIFF '} {label}")
    print(f"\n{len(calls) - mismatches} of {len(calls)} match the recorded results"
          + ("" if not mismatches else f"; {mismatches} differ"))
    return mismatches == 0


if __name__ == "__main__":
    main()
