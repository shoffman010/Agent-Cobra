"""Run the review agent locally on two commits and watch each step. No GitHub or PR needed.

It builds the same input the workflow sends (diff, dependencies, snapshot), runs the
agent against OLLAMA_BASE_URL / OLLAMA_MODEL from .env, and prints every round and tool
call as it happens, then the final review.

Usage (from the repo root):
    make agent-demo BASE=<commit or branch> HEAD=<commit or branch>
"""
import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agent_cobra.api import REVIEW_SCHEMA, structured_review_prompt
from agent_cobra.chat import ollama_client
from agent_cobra.review import (
    ReviewTools,
    parse_review,
    parse_snapshot,
    run_agent_review,
    snapshot_omitted,
)


def run(*args: str) -> str:
    return subprocess.run(args, cwd=ROOT, capture_output=True, text=True, check=True).stdout


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--base", default="HEAD~1", help="commit the PR starts from")
    parser.add_argument("--head", default="HEAD", help="commit with the PR's changes")
    args = parser.parse_args()

    base = run("git", "rev-parse", "--verify", f"{args.base}^{{commit}}").strip()
    head = run("git", "rev-parse", "--verify", f"{args.head}^{{commit}}").strip()
    diff = run("git", "diff", f"{base}...{head}")
    if not diff.strip():
        raise SystemExit(f"No changes between {args.base} and {args.head}.")
    files = run("git", "diff", "--name-only", f"{base}...{head}").split()
    dependencies = run(sys.executable, "-I", "scripts/extract_dependencies.py", base, head)
    raw_snapshot = json.loads(
        run(sys.executable, "-I", "scripts/build_snapshot.py", head, "--base", base)
    )
    tools = ReviewTools(parse_snapshot(raw_snapshot), diff, omitted=snapshot_omitted(raw_snapshot))

    print(f"Reviewing {args.base}..{args.head}: {len(files)} changed file(s), "
          f"{len(diff)} chars of diff, {len(dependencies)} chars of dependencies")
    print(f"Model: {os.environ['OLLAMA_MODEL']} at {os.environ['OLLAMA_BASE_URL']}\n")

    payload = {
        "repository": "local/demo",
        "pr_number": 1,
        "pr_title": run("git", "log", "-1", "--format=%s", head).strip(),
        "files": files,
    }
    messages, changed_files = structured_review_prompt(payload, diff, dependencies)

    started = time.monotonic()

    def show(text: str) -> None:
        print(f"[{time.monotonic() - started:6.1f}s] {text}", flush=True)

    answer, _ = run_agent_review(
        ollama_client(), os.environ["OLLAMA_MODEL"], messages, tools,
        output_schema=REVIEW_SCHEMA, on_step=show,
    )

    review = parse_review((answer.content or "").strip(), changed_files)
    print("\n===== Review =====")
    if review is None:
        print("The model did not return valid review JSON. Raw answer:\n")
        print(answer.content)
        raise SystemExit(1)
    print(review["review"])
    for finding in review["inline_findings"]:
        print(f"\n- {finding['path']}:{finding['line']} [{finding['severity']}] {finding['title']}")
        print(f"  {finding['message']}")


if __name__ == "__main__":
    main()
