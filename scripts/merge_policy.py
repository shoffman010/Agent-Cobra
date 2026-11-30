"""Evaluate mandatory merge policy and map its verdict to a GitHub commit status."""

import argparse
import os
import warnings
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

if __package__:
    from .auto_merge_gate import SHA_RE, changed_paths, check_snapshot
    from .prepare_github_review import (
        ReviewPreparationError,
        build_github_review_payload,
        diff_matches_metadata,
        integrity_complete,
        parse_changed_diff_lines,
        strict_json_loads,
    )
else:
    from auto_merge_gate import SHA_RE, changed_paths, check_snapshot
    from prepare_github_review import (
        ReviewPreparationError,
        build_github_review_payload,
        diff_matches_metadata,
        integrity_complete,
        parse_changed_diff_lines,
        strict_json_loads,
    )


class Verdict(str, Enum):
    PASS = "PASS"
    BLOCK = "BLOCK"
    NEEDS_HUMAN_REVIEW = "NEEDS_HUMAN_REVIEW"


@dataclass(frozen=True)
class Decision:
    verdict: Verdict
    reasons: tuple[str, ...]


STATUS = {
    Verdict.PASS: "success",
    Verdict.BLOCK: "failure",
    Verdict.NEEDS_HUMAN_REVIEW: "error",
}
ENV_EXAMPLES = {".env.example", ".env.sample", ".env.template"}


def evaluate(
    *, review: object, metadata: dict, snapshot: object, diff: str, manifest: bytes,
) -> Decision:
    """Evaluate only trusted workflow inputs. Model findings can hold, never prove a block."""
    try:
        paths, live_files, special = git_changes(manifest)
        diff_lines = parse_changed_diff_lines(diff)
    except (TypeError, ValueError):
        return human("The Git manifest or diff is invalid or incomplete.")
    files = snapshot.get("files") if isinstance(snapshot, dict) else None
    blockers = verified_defects(live_files, files if isinstance(files, dict) else {})
    if blockers:
        return Decision(Verdict.BLOCK, blockers)

    if not paths or set(changed_paths(metadata) or ()) != paths:
        return human("Changed files do not match the reviewed Git commits.")
    if special or not check_snapshot(snapshot, sorted(live_files)).passed:
        return human("Changed-file review coverage is incomplete.")
    if set(diff_lines) != paths or not diff_matches_metadata(diff_lines, metadata):
        return human("The diff does not match the PR paths and line counts.")
    if not isinstance(review, dict) or not integrity_complete(review):
        return human("The review did not attest to completed input and output validation.")

    try:
        _, skipped = build_github_review_payload(review, metadata, diff)
    except ReviewPreparationError:
        return human("The review output is malformed.")
    if skipped:
        return human("The review contains findings that could not be validated.")

    if any(item["severity"] in {"critical", "high"} for item in review["inline_findings"]):
        return human("A serious model finding needs independent verification.")
    if review.get("merge_recommendation") != "approve" or review.get("change_risk") != "low":
        return human("Cobra did not issue a consistent approval for a low-risk change.")
    return Decision(Verdict.PASS, ("Configured checks passed for the analyzed change.",))


def git_changes(manifest: bytes) -> tuple[set[str], set[str], set[str]]:
    """Read paths and modes from Git's NUL-delimited raw diff with rename detection off."""
    paths: set[str] = set()
    live_files: set[str] = set()
    special: set[str] = set()
    entries = manifest.split(b"\0")
    if entries.pop() or len(entries) % 2:
        raise ValueError("Truncated Git file manifest.")
    for header, name in zip(entries[::2], entries[1::2], strict=True):
        old_mode, new_mode, old_sha, new_sha, status = header.split()
        if (
            not old_mode.startswith(b":") or not SHA_RE.fullmatch(old_sha.decode("ascii"))
            or not SHA_RE.fullmatch(new_sha.decode("ascii"))
        ):
            raise ValueError("Invalid Git file manifest header.")
        path = name.decode("utf-8")
        if not path or path in paths or status not in {b"A", b"D", b"M", b"T"}:
            raise ValueError("Invalid Git file manifest.")
        paths.add(path)
        if status != b"D":
            live_files.add(path)
        if old_mode.removeprefix(b":") not in {b"000000", b"100644", b"100755"} or new_mode not in {
            b"000000", b"100644", b"100755",
        }:
            special.add(path)
    return paths, live_files, special


def verified_defects(paths: set[str], files: dict) -> tuple[str, ...]:
    reasons = []
    for path in sorted(paths):
        name = path.rsplit("/", 1)[-1].casefold()
        # The policy prohibits adding or modifying these tracked paths. It does not infer a secret.
        if (name == ".env" or name.startswith(".env.")) and name not in ENV_EXAMPLES:
            reasons.append("The diff touches a prohibited environment configuration path.")
        source = files.get(path)
        if path.endswith((".py", ".pyi")) and isinstance(source, str):
            try:
                # Parse and compile only. Never import, execute or echo PR content.
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore", SyntaxWarning)
                    compile(source, "<changed Python file>", "exec", dont_inherit=True)
            except SyntaxError:
                reasons.append("A changed Python file fails compilation (high severity).")
    return tuple(dict.fromkeys(reasons))


def publication(
    *, review_result: str, verdict: str, head: str, base: str, analyzed_head: str,
    analyzed_base: str, current_head: str, current_base: str, publication_eligible: bool,
) -> Verdict:
    if (
        not publication_eligible or review_result != "success"
        or not SHA_RE.fullmatch(head) or not SHA_RE.fullmatch(base)
        or head != analyzed_head or head != current_head
        or base != analyzed_base or base != current_base
    ):
        return Verdict.NEEDS_HUMAN_REVIEW
    try:
        return Verdict(verdict)
    except ValueError:
        return Verdict.NEEDS_HUMAN_REVIEW


def human(reason: str) -> Decision:
    return Decision(Verdict.NEEDS_HUMAN_REVIEW, (reason,))


def evaluate_files(args: argparse.Namespace) -> None:
    def load(path: Path) -> object:
        return strict_json_loads(path.read_text(encoding="utf-8"))

    try:
        metadata = load(args.metadata)
        if not isinstance(metadata, dict) or any(
            not isinstance(metadata.get(key), str) or not SHA_RE.fullmatch(metadata[key])
            for key in ("headRefOid", "baseRefOid")
        ):
            raise ValueError("Invalid PR metadata")
        decision = evaluate(
            review=load(args.review), metadata=metadata, snapshot=load(args.snapshot),
            diff=args.diff.read_text(encoding="utf-8"), manifest=args.manifest.read_bytes(),
        )
    except (OSError, ValueError, RecursionError):
        decision = human("Required policy inputs were missing or invalid.")
        metadata = {}

    with args.github_output.open("a", encoding="utf-8") as output:
        output.write(f"verdict={decision.verdict.value}\n")
        for field, key in (("analyzed_head", "headRefOid"), ("analyzed_base", "baseRefOid")):
            if key in metadata:
                output.write(f"{field}={metadata[key]}\n")
    with args.summary.open("a", encoding="utf-8") as summary:
        summary.write("\n## Mandatory merge policy\n\n")
        summary.write(f"**{decision.verdict.value}**\n\n")
        summary.writelines(f"- {reason}\n" for reason in decision.reasons)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    evaluator = commands.add_parser("evaluate")
    for name in ("review", "metadata", "snapshot", "diff", "manifest", "github-output", "summary"):
        evaluator.add_argument(f"--{name}", type=Path, required=True)
    commands.add_parser("status")
    args = parser.parse_args()
    if args.command == "evaluate":
        evaluate_files(args)
        return

    def env(name: str) -> str:
        return os.getenv(name, "")

    verdict = publication(
        review_result=env("REVIEW_RESULT"), verdict=env("VERDICT"), head=env("HEAD_SHA"),
        base=env("BASE_SHA"), analyzed_head=env("ANALYZED_HEAD"), analyzed_base=env("ANALYZED_BASE"),
        current_head=env("CURRENT_HEAD"), current_base=env("CURRENT_BASE"),
        publication_eligible=env("PUBLICATION_ELIGIBLE") == "true",
    )
    print(f"{STATUS[verdict]} {verdict.value}")


if __name__ == "__main__":
    main()
