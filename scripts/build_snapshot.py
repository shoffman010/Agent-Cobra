"""Print a JSON snapshot of a commit's text files for the review agent's tools.

Reads git objects only; never checks out or runs PR code.

Usage: python3 -I scripts/build_snapshot.py HEAD_SHA [--base BASE_SHA] > snapshot.json
Output: {"files": {"path": "text", ...}, "omitted": <number of text files left out>}

With --base, the files the PR changes are added first, so they are always in the
snapshot even when a large repository does not fit.
"""
import argparse
import json
import subprocess
import sys

TEXT_SUFFIXES = (
    ".py", ".pyi", ".md", ".txt", ".toml", ".cfg", ".ini", ".yaml", ".yml", ".json",
    ".sh", ".ps1", ".js", ".ts", ".html", ".css", ".sql",
)
TEXT_NAMES = ("Makefile", "Dockerfile", ".gitignore", ".env.example")
SKIP_NAMES = ("uv.lock", "package-lock.json", "poetry.lock", "yarn.lock")
MAX_FILE_BYTES = 100_000
MAX_TOTAL_CHARS = 500_000  # below the API's snapshot limit (600 000)
MAX_FILES = 2_000


def git(*args: str) -> bytes:
    return subprocess.run(["git", *args], capture_output=True, check=True).stdout


def wanted(path: str) -> bool:
    name = path.rsplit("/", 1)[-1]
    return name not in SKIP_NAMES and (name in TEXT_NAMES or name.endswith(TEXT_SUFFIXES))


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
        path = raw_path.decode("utf-8", "replace")
        if kind != b"blob" or mode == b"120000" or not wanted(path):  # skip symlinks too
            continue
        blobs.append((path, sha.decode(), None if size == b"-" else int(size)))
    return blobs


def changed_paths(base: str, head: str) -> set[str]:
    out = git("diff", "--name-only", "--no-renames", "-z", f"{base}...{head}", "--")
    return {p.decode("utf-8", "replace") for p in out.split(b"\0") if p}


def build(commit: str, base: str | None, max_total: int, max_file: int) -> dict:
    blobs = text_blobs(commit)
    first = changed_paths(base, commit) if base else set()
    # Changed files first (in path order), then the rest (in path order).
    blobs.sort(key=lambda blob: (blob[0] not in first, blob[0]))

    files: dict[str, str] = {}
    omitted = 0
    total = 0
    for path, sha, size in blobs:
        if size is None or size > max_file or len(files) >= MAX_FILES:
            omitted += 1
            continue
        if total + size > max_total:
            # UTF-8 text never has more characters than bytes, so it would not fit either.
            # Keep going: smaller files later may still fit.
            omitted += 1
            continue
        data = git("cat-file", "blob", sha)
        if b"\0" in data:
            continue  # binary, not useful to the tools
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            continue
        files[path] = text
        total += len(text)
    return {"files": files, "omitted": omitted}


def main() -> None:
    parser = argparse.ArgumentParser(description="Snapshot a commit's text files as JSON.")
    parser.add_argument("commit", help="the PR's head commit")
    parser.add_argument("--base", help="the PR's base commit; its changed files go first")
    parser.add_argument("--max-total-chars", type=int, default=MAX_TOTAL_CHARS, help=argparse.SUPPRESS)
    parser.add_argument("--max-file-bytes", type=int, default=MAX_FILE_BYTES, help=argparse.SUPPRESS)
    args = parser.parse_args()

    snapshot = build(args.commit, args.base, args.max_total_chars, args.max_file_bytes)
    json.dump(snapshot, sys.stdout, ensure_ascii=False)


if __name__ == "__main__":
    main()
