"""Annotate unified diffs with stable line references for LLM review."""

from __future__ import annotations

import ast
import io
import re

_HUNK_RE = re.compile(
    r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@"
)

LineReferenceMap = dict[tuple[str, str], tuple[int, str]]


class DiffParseError(ValueError):
    """Raised when a unified diff cannot be annotated safely."""


def annotate_diff(diff: str) -> tuple[str, LineReferenceMap]:
    """Add explicit L/R line references to each unified-diff hunk.

    Context lines are marked ``C L<old> R<new>``. Removed lines are marked
    ``L<old>`` and added lines ``R<new>``. Only changed lines are included in
    the returned map, because GitHub inline review comments cannot target
    unchanged context lines.

    The returned map translates (file path, line_ref) to (line, side), where
    side is ``LEFT`` for removed lines and ``RIGHT`` for added lines.

    Raises:
        DiffParseError: if a hunk is malformed or has no identifiable file.
    """
    if not isinstance(diff, str):
        raise TypeError("diff must be a string")

    output: list[str] = []
    line_references: LineReferenceMap = {}

    old_path: str | None = None
    current_path: str | None = None
    old_line = new_line = 0
    old_remaining = new_remaining = 0

    for raw_line in io.StringIO(diff):
        line = raw_line.rstrip("\r\n")
        newline = raw_line[len(line):]

        # Hunk content is handled before headers: changed source code can
        # legitimately start with "--- ", "+++ " or "diff --git ".
        if old_remaining > 0 or new_remaining > 0:
            if line == r"\ No newline at end of file":
                # For example: \ No newline at end of file
                output.append(raw_line)
                continue

            marker = line[:1]
            content = line[1:]

            # An empty line is a context line whose single leading space was
            # stripped by an editor or transport (trailing whitespace removal).
            if marker in {" ", ""}:
                if old_remaining <= 0 or new_remaining <= 0:
                    raise DiffParseError("Context line exceeds the declared hunk range")
                output.append(f"C L{old_line} R{new_line} | {content}{newline}")
                old_line += 1
                new_line += 1
                old_remaining -= 1
                new_remaining -= 1
            elif marker == "-":
                if old_remaining <= 0:
                    raise DiffParseError("Removed line exceeds the declared old hunk range")
                line_ref = f"L{old_line}"
                output.append(f"{line_ref} | -{content}{newline}")
                key = (current_path, line_ref)
                if key in line_references:
                    raise DiffParseError("Duplicate old-side diff coordinate")
                line_references[key] = (old_line, "LEFT")
                old_line += 1
                old_remaining -= 1
            elif marker == "+":
                if new_remaining <= 0:
                    raise DiffParseError("Added line exceeds the declared new hunk range")
                line_ref = f"R{new_line}"
                output.append(f"{line_ref} | +{content}{newline}")
                key = (current_path, line_ref)
                if key in line_references:
                    raise DiffParseError("Duplicate new-side diff coordinate")
                line_references[key] = (new_line, "RIGHT")
                new_line += 1
                new_remaining -= 1
            else:
                raise DiffParseError(f"Unexpected line inside diff hunk: {line!r}")
            continue

        output.append(raw_line)

        if line.startswith("diff --git "):
            # A new file section resets any state from the previous file.
            old_path = current_path = None
        elif line.startswith("--- "):
            old_path = _decode_diff_path(line[4:])
        elif line.startswith("+++ "):
            new_path = _decode_diff_path(line[4:])
            # Deleted files have no new path; their comments use the old path.
            current_path = new_path if new_path is not None else old_path
        elif hunk_match := _HUNK_RE.match(line):
            if current_path is None:
                raise DiffParseError("Found a hunk before a valid file path header")
            old_line = int(hunk_match.group(1))
            old_remaining = int(hunk_match.group(2) or "1")
            new_line = int(hunk_match.group(3))
            new_remaining = int(hunk_match.group(4) or "1")
            if (old_remaining and old_line < 1) or (new_remaining and new_line < 1):
                raise DiffParseError("A nonempty hunk must begin at a positive line")
        elif line.startswith(("@@", "+", "-")):
            raise DiffParseError("Malformed diff hunk header or uncounted change")

    if old_remaining != 0 or new_remaining != 0:
        raise DiffParseError("Diff ended before the declared hunk ranges were consumed")

    return "".join(output), line_references


def _decode_diff_path(raw_path: str) -> str | None:
    """Decode a path from a ---/+++ file header.

    Git may quote paths containing spaces or special characters. Its quoted
    path syntax is close enough to Python string-literal syntax for
    ``ast.literal_eval`` to decode the common C-style escapes Git emits.
    """
    raw_path = raw_path.split("\t", 1)[0].strip()
    if raw_path == "/dev/null":
        return None

    if raw_path.startswith('"'):
        try:
            decoded = ast.literal_eval(raw_path)
        except (SyntaxError, ValueError):
            raise DiffParseError(f"Cannot decode quoted diff path: {raw_path!r}")
        if not isinstance(decoded, str):
            raise DiffParseError(f"Invalid quoted diff path: {raw_path!r}")
        raw_path = decoded

    if raw_path.startswith("a/") or raw_path.startswith("b/"):
        raw_path = raw_path[2:]

    if not raw_path or raw_path.startswith("/") or "\x00" in raw_path:
        raise DiffParseError(f"Invalid diff path: {raw_path!r}")

    return raw_path
