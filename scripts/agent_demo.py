"""Run a standalone review of two local Git commits and show the tool steps."""

import argparse
import json
import os
import subprocess
import sys
from time import monotonic, strftime

from agent_cobra.chat import ollama_client
from agent_cobra.review.audit import open_audit
from agent_cobra.review.jobs import ReviewFailure
from agent_cobra.review.request import prepare_review
from agent_cobra.review.runner import run_prepared_review
from scripts.target_repo import COBRA_ROOT, git_environment, target_git


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", default="HEAD~1")
    parser.add_argument("--head", default="HEAD")
    args = parser.parse_args()

    started = monotonic()

    def show(step: str) -> None:
        print(f"[{monotonic() - started:6.1f}s] {step}", flush=True)

    try:
        review = prepare_review(demo_payload(args.base, args.head), allowed_repo="")
        model = os.environ["OLLAMA_MODEL"]
        client = ollama_client()
        audit = open_audit(f"demo-{strftime('%Y%m%d-%H%M%S')}")
        try:
            print(f"Reviewing {args.base}..{args.head} with {model}", flush=True)
            result = run_prepared_review(client, model, review, on_step=show, audit=audit)
        finally:
            client.close()
            if audit.enabled:
                print(f"Audit trail: {audit.path}  (make audit JOB={audit.audit_id})", flush=True)
    except ReviewFailure as error:
        raise SystemExit(str(error)) from None
    except (ValueError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
        raise SystemExit("Could not prepare the demo review. Check the Git refs and diff size.") from None

    print("\n===== Review =====")
    print(result["review"])
    for finding in result["inline_findings"]:
        print(f"\n- {finding['path']}:{finding['line']} [{finding['severity']}] {finding['title']}")
        print(f"  {finding['message']}")


def demo_payload(base_ref: str, head_ref: str) -> dict:
    base = target_git(COBRA_ROOT, "rev-parse", "--verify", "--end-of-options", f"{base_ref}^{{commit}}").stdout.strip()
    head = target_git(COBRA_ROOT, "rev-parse", "--verify", "--end-of-options", f"{head_ref}^{{commit}}").stdout.strip()
    compare = f"{base}...{head}"
    diff = target_git(COBRA_ROOT, "diff", "--no-ext-diff", "--no-textconv", compare, "--").stdout
    files = target_git(COBRA_ROOT, "diff", "--name-only", "-z", compare, "--").stdout

    def run_script(name: str, *args: str) -> str:
        return subprocess.run(
            [sys.executable, "-I", f"scripts/{name}", *args], cwd=COBRA_ROOT,
            env=git_environment(), capture_output=True, text=True, check=True, timeout=30,
        ).stdout

    return {
        "repository": "local/demo",
        "pr_number": 1,
        "pr_title": target_git(COBRA_ROOT, "log", "-1", "--format=%s", head, "--").stdout.strip(),
        "review_format": "github_review",
        "files": files.rstrip("\0").split("\0") if files else [],
        "diff": diff,
        "dependencies": run_script("extract_dependencies.py", base, head),
        "snapshot": json.loads(run_script("build_snapshot.py", head, "--base", base)),
    }


if __name__ == "__main__":
    main()
