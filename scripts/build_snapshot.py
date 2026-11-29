"""Print a JSON snapshot of a commit's text files for the review agent's tools.

Reads git objects only; never checks out or runs PR code.
Usage: python3 -I scripts/build_snapshot.py HEAD_SHA > snapshot.json
Output: {"files": {"path": "text", ...}}
"""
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


def main() -> None:
    commit = sys.argv[1]
    # Each entry: "<mode> blob <sha> <size>\t<path>", NUL-separated.
    entries = git("ls-tree", "-r", "-l", "-z", "--end-of-options", commit).split(b"\0")

    files: dict[str, str] = {}
    total = 0
    for entry in entries:
        if not entry:
            continue
        meta, _, raw_path = entry.partition(b"\t")
        mode, kind, sha, size = meta.split()
        path = raw_path.decode("utf-8", "replace")
        if kind != b"blob" or mode == b"120000" or not wanted(path):  # skip symlinks too
            continue
        if size == b"-" or int(size) > MAX_FILE_BYTES:
            continue
        data = git("cat-file", "blob", sha.decode())
        if b"\0" in data:
            continue  # binary
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            continue
        if total + len(text) > MAX_TOTAL_CHARS or len(files) >= MAX_FILES:
            break
        files[path] = text
        total += len(text)

    json.dump({"files": files}, sys.stdout, ensure_ascii=False)


if __name__ == "__main__":
    main()
