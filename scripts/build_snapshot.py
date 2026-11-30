"""Print a JSON snapshot of a commit's text files for the review agent's tools.

Reads git objects only; never checks out or runs PR code.

Usage: python3 -I scripts/build_snapshot.py HEAD_SHA [--base BASE_SHA] > snapshot.json
Output: {"files": {"path": "text", ...}, "omitted": <number of text files left out>}

With --base, eligible changed files are considered before other files.
All files are subject to the snapshot limits.
"""
import argparse
import json
import os
import subprocess
import sys
from pathlib import Path
from runpy import run_path

# Load only the installed policy file from the trusted checkout. The workflow
# runs this script in isolated mode and never imports from the PR checkout.
_POLICY_PATH = Path(__file__).resolve().parents[1] / "src/agent_cobra/snapshot_paths.py"
snapshot_path_allowed = run_path(str(_POLICY_PATH))["snapshot_path_allowed"]

TEXT_SUFFIXES = (
    ".py", ".pyi", ".md", ".txt", ".toml", ".cfg", ".ini", ".yaml", ".yml", ".json",
    ".sh", ".ps1", ".js", ".ts", ".html", ".css", ".sql",
)
TEXT_NAMES = ("Makefile", "Dockerfile", ".gitignore", ".env.example")
SKIP_NAMES = ("uv.lock", "package-lock.json", "poetry.lock", "yarn.lock")
MAX_FILE_BYTES = 100_000
MAX_TOTAL_CHARS = 500_000  # below the API's snapshot limit (600 000)
MAX_FILES = 2_000


def main() -> None:
    parser = argparse.ArgumentParser(description="Snapshot a commit's text files as JSON.")
    parser.add_argument("commit", help="the PR's head commit")
    parser.add_argument("--base", help="the PR's base commit; its changed files go first")
    parser.add_argument("--max-total-chars", type=int, default=MAX_TOTAL_CHARS, help=argparse.SUPPRESS)
    parser.add_argument("--max-file-bytes", type=int, default=MAX_FILE_BYTES, help=argparse.SUPPRESS)
    args = parser.parse_args()

    snapshot = build(args.commit, args.base, args.max_total_chars, args.max_file_bytes)
    json.dump(snapshot, sys.stdout, ensure_ascii=False)


def build(commit: str, base: str | None, max_total: int, max_file: int) -> dict:
    commit = resolve_commit(commit)
    blobs = text_blobs(commit)
    first = changed_paths(resolve_commit(base), commit) if base else set()
    # Changed files first (in path order), then the rest (in path order).
    blobs.sort(key=lambda blob: (blob[0] not in first, blob[0]))

    files: dict[str, str] = {}
    omitted = 0
    total = 0
    for path, sha, size in blobs:
        if size is None or size > max_file or len(files) >= MAX_FILES:
            omitted += 1
            continue
        data = git("cat-file", "blob", sha)
        if b"\0" in data:
            continue  # binary, not useful to the tools
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            continue
        if total + len(text) > max_total:
            omitted += 1
            continue
        files[path] = text
        total += len(text)
    return {"files": files, "omitted": omitted}


def resolve_commit(ref: str) -> str:
    return git("rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}").decode("ascii").strip()


def changed_paths(base: str, head: str) -> set[str]:
    out = git("diff", "--no-ext-diff", "--no-textconv", "--name-only", "--no-renames", "-z", f"{base}...{head}", "--")
    return {p.decode("utf-8", "replace") for p in out.split(b"\0") if p}


def text_blobs(commit: str) -> list[tuple[str, str, int | None]]:
    """(path, blob sha, size) for every regular text-like file in the commit."""
    # Each entry: "<mode> blob <sha> <size>\t<path>", NUL-separated.
    entries = git("ls-tree", "-r", "-l", "-z", "--end-of-options", commit).split(b"\0")
    blobs = []
    for entry in entries:
        if not entry:
            continue
        meta, _, raw_path = entry.partition(b"\t")
        mode, kind, sha, size = meta.split()
        if kind != b"blob" or mode not in {b"100644", b"100755"}:
            continue
        try:
            path = raw_path.decode("utf-8")
        except UnicodeDecodeError:
            continue
        if not snapshot_path_allowed(path) or not wanted(path):
            continue
        blobs.append((path, sha.decode(), None if size == b"-" else int(size)))
    return blobs


def wanted(path: str) -> bool:
    name = path.rsplit("/", 1)[-1]
    return name not in SKIP_NAMES and (name in TEXT_NAMES or name.endswith(TEXT_SUFFIXES))


def git(*args: str) -> bytes:
    env = {key: os.environ[key] for key in ("PATH", "SYSTEMROOT") if key in os.environ}
    env.update(
        GIT_NO_LAZY_FETCH="1", GIT_NO_REPLACE_OBJECTS="1", GIT_OPTIONAL_LOCKS="0",
        GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
    )
    return subprocess.run(["git", *args], capture_output=True, check=True, env=env).stdout


if __name__ == "__main__":
    main()
