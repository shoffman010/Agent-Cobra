"""Publish a real review run from the audit log into traces/, for the repository and the judges.

    make trace JOB=<id> NAME=<short-name>

writes

    traces/<name>.jsonl   the exact audit events of that run, start to finish
    traces/<name>.md      the same run, readable: every model answer and tool result
    traces/README.md      an index of all traces (rewritten on every export)

The audit log itself (audit/) stays private on the host. Exporting is a deliberate step:
the run is checked for secrets first, and nothing is written if any are found.
Traces include the reviewed code and the prompt, so export only runs on code that may
be published (for example this repository's own demo PRs).
"""

import argparse
import json
import os
import re
import sys
from pathlib import Path

from agent_cobra.review.audit import audit_directory
from scripts.audit_replay import describe, find_audit, read_events

TRACES_DIR = Path("traces")
NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,59}")

# Things that must never be published. Values of the host's own tokens are checked too.
SECRET_PATTERNS = {
    "a GitHub token": re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{30,}\b|\bgithub_pat_[A-Za-z0-9_]{40,}"),
    "an AWS access key": re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    "a private key": re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    "a bearer token": re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{20,}"),
}
TOKEN_SETTINGS = ("COBRA_TOKEN", "COBRA_CHAT_TOKEN")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--job", required=True, help="audit job ID or unique prefix")
    parser.add_argument("--name", default="", help="trace name, e.g. tool-demo (default: the job ID)")
    parser.add_argument("--audit-dir", type=Path, default=None)
    parser.add_argument("--out", type=Path, default=TRACES_DIR)
    args = parser.parse_args()

    events_path = find_audit(args.audit_dir or audit_directory(), args.job)
    name = args.name or events_path.stem.lower()
    if not NAME.fullmatch(name):
        raise SystemExit("NAME must be lowercase letters, digits and dashes, e.g. tool-demo.")

    raw = events_path.read_text(encoding="utf-8")
    events = read_events(events_path)
    problems = completeness_problems(events) + secret_problems(raw)
    if problems:
        print("Not exported:", file=sys.stderr)
        for problem in problems:
            print(f"  - {problem}", file=sys.stderr)
        raise SystemExit(1)

    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / f"{name}.jsonl").write_text(raw, encoding="utf-8")
    (args.out / f"{name}.md").write_text(render(name, events_path.stem, events), encoding="utf-8")
    write_index(args.out)
    print(f"Exported {events_path.stem} to {args.out}/{name}.jsonl and {args.out}/{name}.md")
    print("Read the .md before committing: it contains the reviewed code and the prompt.")


# --- checks ---------------------------------------------------------------------------------


def completeness_problems(events: list[dict]) -> list[str]:
    """A trace must cover the whole run: from review_started to how it ended."""
    kinds = [event.get("event") for event in events]
    problems = []
    if "unreadable_line" in kinds:
        problems.append("the audit file has unreadable lines")
    if not kinds or kinds[0] != "review_started":
        problems.append("the run's start (review_started) is missing")
    if not kinds or kinds[-1] not in ("review_finished", "review_failed", "review_cancelled"):
        problems.append("the run has no end yet (still running, or the host stopped mid-run)")
    return problems


def secret_problems(text: str) -> list[str]:
    """Names of secrets found, never the secret itself."""
    found = [label for label, pattern in SECRET_PATTERNS.items() if pattern.search(text)]
    for setting in TOKEN_SETTINGS:
        value = os.getenv(setting, "").strip()
        if len(value) >= 8 and value in text:
            found.append(f"the value of {setting}")
    return [f"contains {label}" for label in found]


# --- readable version -----------------------------------------------------------------------


def fence(text: str) -> str:
    """A code fence longer than any backtick run in the text, so it can't break out."""
    longest = max((len(run) for run in re.findall(r"`+", text)), default=0)
    return "`" * max(3, longest + 1)


def block(text: str, language: str = "") -> str:
    marks = fence(text)
    return f"{marks}{language}\n{text.rstrip()}\n{marks}"


def summary(events: list[dict]) -> dict:
    start = next((e for e in events if e.get("event") == "review_started"), {})
    end = events[-1] if events else {}
    totals = {key: sum(e.get(key) or 0 for e in events if isinstance(e.get(key), int))
              for key in ("prompt_tokens", "output_tokens", "duration_ms")}
    return {
        "pr": start.get("pr_number"),
        "model": start.get("model"),
        "agent": start.get("agent"),
        "started": str(start.get("time", ""))[:19].replace("T", " "),
        "outcome": str(end.get("event", "")).removeprefix("review_"),
        "model_calls": sum(e.get("event") == "model_request" for e in events),
        "tool_calls": sum(e.get("event") == "tool_call" for e in events),
        **totals,
    }


def render(name: str, job_id: str, events: list[dict]) -> str:
    info = summary(events)
    lines = [
        f"# Trace: {name}",
        "",
        f"Real Cobra review run, exported from the audit log (job `{job_id}`).",
        f"The exact events are in [`{name}.jsonl`]({name}.jsonl).",
        "",
        "| | |",
        "| --- | --- |",
        f"| PR | {'#' + str(info['pr']) if info['pr'] else 'local review'} |",
        f"| Model | `{info['model']}` |",
        f"| Mode | {'agent with read-only tools' if info['agent'] else 'single model call'} |",
        f"| Started (UTC) | {info['started']} |",
        f"| Outcome | **{info['outcome']}** |",
        f"| Model calls / tool calls | {info['model_calls']} / {info['tool_calls']} |",
        f"| Tokens in / out | {info['prompt_tokens']} / {info['output_tokens']} |",
        f"| Model time | {info['duration_ms'] / 1000:.1f} s |",
        "",
        "## Steps",
        "",
    ]
    for event in events:
        kind = event.get("event")
        lines.append(f"**{event.get('seq')}. `{kind}`** {str(event.get('time', ''))[11:23]}: "
                     f"{describe(event)}".rstrip(": "))
        lines.append("")
        if kind == "review_started":
            facts = {key: event.get(key) for key in (
                "changed_files", "prompt_sha256", "diff_sha256", "snapshot_sha256",
                "snapshot_files", "snapshot_omitted") if event.get(key) is not None}
            lines += [block(json.dumps(facts, indent=2), "json"), ""]
        elif kind == "model_response":
            if event.get("thinking"):
                lines += ["Model reasoning:", "", block(event["thinking"]), ""]
            if event.get("content"):
                lines += ["Model text:", "", block(event["content"]), ""]
        elif kind == "tool_call":
            lines += [block(str(event.get("result") or "")), ""]
        elif kind == "review_finished":
            result = event.get("result") or {}
            lines += ["Final review:", "", block(str(result.get("review", ""))), ""]
            for finding in result.get("inline_findings") or []:
                lines.append(f"- `{finding.get('path')}:{finding.get('line')}` "
                             f"[{finding.get('severity')}] {finding.get('title')}")
            if result.get("inline_findings"):
                lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def write_index(directory: Path) -> None:
    rows = []
    for path in sorted(directory.glob("*.jsonl")):
        info = summary(read_events(path))
        pr = f"#{info['pr']}" if info["pr"] else "local"
        rows.append(f"| [{path.stem}]({path.stem}.md) | {pr} | `{info['model']}` | {info['outcome']} "
                    f"| {info['tool_calls']} | {info['started']} |")
    text = "\n".join([
        "# Traces",
        "",
        "Real Cobra review runs, start to finish, exported from the host's audit log with",
        "`make trace JOB=<id> NAME=<name>`. Each trace has the exact events (`.jsonl`) and a",
        "readable version (`.md`). The audit format is described in",
        "[`src/agent_cobra/review/audit.py`](../src/agent_cobra/review/audit.py).",
        "",
        "| Trace | PR | Model | Outcome | Tool calls | Started (UTC) |",
        "| --- | --- | --- | --- | --- | --- |",
        *rows,
        "",
    ])
    (directory / "README.md").write_text(text, encoding="utf-8")


if __name__ == "__main__":
    main()
