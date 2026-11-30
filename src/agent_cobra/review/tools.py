"""Read-only tools the review agent can call while it reviews a pull request.

All tools work on a *snapshot*: the repository's text files at the PR's head commit,
sent by the workflow together with the review request. Nothing here touches the
host's disk, runs PR code, or makes network calls.
"""
import ast
import fnmatch
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType

from ..snapshot_paths import MAX_PATH_CHARS, snapshot_path_allowed
from .diff_parser import DiffParseError, _decode_diff_path

MAX_SNAPSHOT_FILES = 2_000
MAX_SNAPSHOT_CHARS = 600_000
MAX_RESULT_CHARS = 4_000  # every tool result is cut to this size
MAX_READ_LINES = 200
MAX_LINE_NUMBER = MAX_SNAPSHOT_CHARS
TRUNCATION_MARKER = "\n[Result truncated]"
MAX_GREP_HITS = 50
MAX_LIST_FILES = 300
MAX_DEFINITIONS = 3
MAX_CALLERS = 20
MAX_TESTS = 20


class ToolError(ValueError):
    """A controlled rejection with a stable code and a safe display message."""

    def __init__(self, message: str, *, code: str = "invalid_arguments") -> None:
        super().__init__(message)
        self.code = code


@dataclass
class ReviewTools:
    files: Mapping[str, str]
    diff: str = ""
    omitted: int = 0  # repository files left out of the snapshot because of size limits
    _trees: dict[str, ast.Module | None] = field(default_factory=dict, init=False, repr=False)
    # A successful read reports only the complete lines the model actually received.
    last_read: tuple[str, tuple[int, int] | None] | None = field(default=None, init=False)
    read_truncated: bool = field(default=False, init=False)

    def __post_init__(self) -> None:
        self.files = MappingProxyType(parse_snapshot({"files": self.files}))
        if not isinstance(self.diff, str) or len(self.diff) > MAX_SNAPSHOT_CHARS:
            raise ValueError("Invalid snapshot diff")
        snapshot_omitted({"omitted": self.omitted})

    def authorize(self, name: object, arguments: object) -> dict:
        """Validate the complete request before it reaches a handler or trace."""
        if not isinstance(name, str) or len(name) > 32 or name not in _HANDLERS:
            raise ToolError("Unknown tool.", code="unknown_tool")
        if not isinstance(arguments, dict):
            raise ToolError("Tool arguments must be a JSON object.")
        properties, required = _ARGUMENT_RULES[name]
        if len(arguments) > len(properties) or any(key not in properties for key in arguments):
            raise ToolError("Unexpected argument.")
        for key in required:
            if key not in arguments:
                raise ToolError(f"Missing required argument '{key}'.")
        if name == "find_tests" and len(arguments) != 1:
            raise ToolError("Give exactly one of 'symbol' or 'path'.")

        for key, value in arguments.items():
            rule = properties[key]
            if rule["type"] == "string":
                if not isinstance(value, str) or not 0 < len(value) <= rule["maxLength"]:
                    raise ToolError(f"'{key}' must be a non-empty string of at most {rule['maxLength']} characters.")
                if key == "symbol" and not value.isidentifier():
                    raise ToolError("'symbol' must be a plain Python name.")
            elif type(value) is not int or not 1 <= value <= MAX_LINE_NUMBER:
                raise ToolError(f"'{key}' must be a positive integer up to {MAX_LINE_NUMBER}.")

        for key in ("path", "directory", "path_glob"):
            if key in arguments and not snapshot_path_allowed(
                arguments[key].removesuffix("/") if key == "directory" else arguments[key]
            ):
                raise ToolError("Requested path is not in the snapshot scope.", code="path_denied")

        if name == "find_tests" and "path" in arguments and not arguments["path"].endswith(".py"):
            raise ToolError("'path' must be a Python file.")
        if "path" in arguments and arguments["path"] not in self.files:
            message = "Requested path is not in the snapshot."
            if self.omitted:
                message += f" {self.incomplete_note()} The file may exist but be too large to include, so do not assume it is missing."
            raise ToolError(message, code="path_denied")

        if name == "read_file":
            start = arguments.get("start_line", 1)
            end = arguments.get("end_line", start + MAX_READ_LINES - 1)
            if end < start:
                raise ToolError("'end_line' must not be before 'start_line'.")
            if end - start >= MAX_READ_LINES:
                raise ToolError(f"A read can request at most {MAX_READ_LINES} lines.")
        return dict(arguments)

    def run(self, name: str, arguments: object) -> str:
        """Authorize a request, then execute one of the static in-memory handlers."""
        self.last_read = None
        self.read_truncated = False
        validated = self.authorize(name, arguments)
        result = _HANDLERS[name](self, validated)
        if self.omitted and name in SEARCH_TOOLS:
            note = f"\n[{self.incomplete_note()} Results may be missing.]"
            return _cap(result, MAX_RESULT_CHARS - len(note)) + note
        return _cap(result)

    def incomplete_note(self) -> str:
        return (
            f"The snapshot is incomplete: {self.omitted} repository file(s) were left out "
            "because of size limits."
        )

    def _list_files(self, arguments: Mapping) -> str:
        directory = arguments.get("directory", "")
        prefix = directory.removesuffix("/") + "/" if directory else ""
        paths = sorted(p for p in self.files if p.startswith(prefix))
        if not paths:
            return f"No files under '{directory}'."
        shown = paths[:MAX_LIST_FILES]
        more = f"\n[{len(paths) - len(shown)} more files not shown]" if len(paths) > len(shown) else ""
        return "\n".join(shown) + more

    def _read_file(self, arguments: Mapping) -> str:
        path = arguments["path"]
        start = arguments.get("start_line", 1)
        end = arguments.get("end_line", start + MAX_READ_LINES - 1)
        lines = self.files[path].splitlines()
        requested_end = min(end, len(lines))
        end = min(requested_end, start + MAX_READ_LINES - 1)
        if start > len(lines):
            self.last_read = (path, None)
            return f"{path} has only {len(lines)} lines."
        # Keep whole lines only, so the header names exactly the lines returned and
        # the result never needs to be cut by _cap.
        budget = MAX_RESULT_CHARS - len(f"{path} lines {start}-{end} of {len(lines)}:\n")
        numbered: list[str] = []
        used = 0
        for number, text in enumerate(lines[start - 1 : end], start):
            entry = f"{number}: {text}"
            used += len(entry) + (1 if numbered else 0)
            if used > budget:
                break
            numbered.append(entry)
        self.read_truncated = start + len(numbered) - 1 < requested_end
        if not numbered:
            # The first line alone is longer than the limit. Return its beginning and
            # say so: the header must not claim the line, and it does not count as read.
            header = (
                f"{path} line {start} of {len(lines)} is too long; "
                "only its beginning is shown:\n"
            )
            marker = " [line truncated]"
            cut = f"{start}: {lines[start - 1]}"[: MAX_RESULT_CHARS - len(header) - len(marker)]
            self.last_read = (path, None)
            return header + cut + marker
        last = start + len(numbered) - 1
        self.last_read = (path, (start, last))
        body = "\n".join(numbered)
        return f"{path} lines {start}-{last} of {len(lines)}:\n{body}"

    def _grep(self, arguments: Mapping) -> str:
        text = arguments["text"]
        glob = arguments.get("path_glob")
        hits = []
        for path in sorted(self.files):
            if glob and not fnmatch.fnmatchcase(path, glob):
                continue
            for number, line in enumerate(self.files[path].splitlines(), 1):
                if text in line:
                    hits.append(f"{path}:{number}: {line.strip()[:200]}")
                    if len(hits) == MAX_GREP_HITS:
                        return "\n".join(hits) + f"\n[Stopped after {MAX_GREP_HITS} hits]"
        return "\n".join(hits) or f"No lines contain '{text}'."

    def _find_callers(self, arguments: Mapping) -> str:
        symbol = arguments["symbol"]
        hits = []
        for path, tree in self._python_trees():
            lines = self.files[path].splitlines()
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                func = node.func
                name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", None)
                if name == symbol:
                    hits.append(f"{path}:{node.lineno}: {lines[node.lineno - 1].strip()[:200]}")
        hits.sort()
        if not hits:
            return f"No calls to {symbol} found."
        more = f"\n[{len(hits) - MAX_CALLERS} more calls not shown]" if len(hits) > MAX_CALLERS else ""
        return "\n".join(hits[:MAX_CALLERS]) + more

    def _get_definition(self, arguments: Mapping) -> str:
        symbol = arguments["symbol"]
        kinds = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
        found = []
        for path, tree in self._python_trees():
            lines = self.files[path].splitlines()
            for node in ast.walk(tree):
                if isinstance(node, kinds) and node.name == symbol:
                    start = node.decorator_list[0].lineno if node.decorator_list else node.lineno
                    source = "\n".join(lines[start - 1 : node.end_lineno])
                    found.append(f"{path} lines {start}-{node.end_lineno}:\n{source}")
                    if len(found) == MAX_DEFINITIONS:
                        return "\n\n".join(found)
        return "\n\n".join(found) or f"No definition of {symbol} found."

    def _get_diff(self, arguments: Mapping) -> str:
        path = arguments["path"]
        for section in re.split(r"(?m)^diff --git ", self.diff)[1:]:
            headers = section.split("\n@@", 1)[0].split("\n")
            old = [line[4:] for line in headers if line.startswith("--- ")]
            new = [line[4:] for line in headers if line.startswith("+++ ")]
            if len(old) != 1 or len(new) != 1 or any(
                line.startswith(("old mode ", "new mode ", "new file mode ", "index "))
                and line.rsplit(" ", 1)[-1] in {"120000", "160000"}
                for line in headers
            ):
                continue
            try:
                if _decode_diff_path(new[0]) == path and (
                    old[0] == "/dev/null" or _decode_diff_path(old[0]) == path
                ):
                    return "diff --git " + section
            except DiffParseError:
                continue
        return f"{path} is not changed in this PR or has no authorized text diff."

    def _find_tests(self, arguments: Mapping) -> str:
        if "symbol" in arguments:
            return self._tests_using_symbol(arguments["symbol"])
        return self._tests_for_file(arguments["path"])

    def _tests_using_symbol(self, symbol: str) -> str:
        """Test functions whose body refers to `symbol` (as a name or an attribute)."""
        hits = []
        for path, tree in self._test_trees():
            for test in _test_functions(tree):
                if any(
                    (isinstance(node, ast.Name) and node.id == symbol)
                    or (isinstance(node, ast.Attribute) and node.attr == symbol)
                    for node in ast.walk(test)
                ):
                    hits.append(f"{path}:{test.lineno}: {test.name}")
        if not hits:
            return f"No tests use {symbol}."
        more = f"\n[{len(hits) - MAX_TESTS} more tests not shown]" if len(hits) > MAX_TESTS else ""
        return "\n".join(hits[:MAX_TESTS]) + more

    def _tests_for_file(self, path: str) -> str:
        """Test files that import the module in `path`, or are named after it."""
        module = path.rsplit("/", 1)[-1].removesuffix(".py")
        if module == "__init__":  # a package: tests import the package name
            module = path.rsplit("/", 2)[-2] if path.count("/") else module
        found = []
        for test_path, tree in self._test_trees():
            name = test_path.rsplit("/", 1)[-1]
            named_after = name in (f"test_{module}.py", f"{module}_test.py")
            if named_after or _imports_module(tree, module):
                tests = [f"{t.name} (line {t.lineno})" for t in _test_functions(tree)]
                listed = ", ".join(tests[:10]) + (f", … {len(tests) - 10} more" if len(tests) > 10 else "")
                found.append(f"{test_path}: {len(tests)} tests: {listed or 'none'}")
        return "\n".join(found) or f"No test file imports or is named after {module}."

    # --- helpers ------------------------------------------------------------

    def _test_trees(self):
        for path, tree in self._python_trees():
            name = path.rsplit("/", 1)[-1]
            in_test_dir = any(part in ("tests", "test") for part in path.split("/")[:-1])
            if name.startswith("test_") or name.endswith("_test.py") or (in_test_dir and name != "conftest.py"):
                yield path, tree

    def _python_trees(self):
        for path in sorted(self.files):
            if not path.endswith(".py"):
                continue
            if path not in self._trees:
                try:
                    self._trees[path] = ast.parse(self.files[path])
                except (SyntaxError, ValueError, RecursionError):
                    self._trees[path] = None
            if self._trees[path] is not None:
                yield path, self._trees[path]


def parse_snapshot(value: object) -> dict[str, str]:
    """Validate the `snapshot` field of a review request: {"files": {path: text}}."""
    files = value.get("files") if isinstance(value, dict) else None
    if not isinstance(files, dict) or len(files) > MAX_SNAPSHOT_FILES:
        raise ValueError("Invalid snapshot")
    total = 0
    for path, text in files.items():
        if not (isinstance(path, str) and isinstance(text, str) and snapshot_path_allowed(path)):
            raise ValueError("Invalid snapshot file")
        total += len(text)
        if total > MAX_SNAPSHOT_CHARS:
            raise ValueError(f"Snapshot exceeds {MAX_SNAPSHOT_CHARS} characters")
        if "\x00" in text:
            raise ValueError("Invalid snapshot file")
    return dict(files)


def snapshot_omitted(value: object) -> int:
    """How many repository files the snapshot left out (0 when not reported)."""
    omitted = value.get("omitted", 0) if isinstance(value, dict) else 0
    if isinstance(omitted, bool) or not isinstance(omitted, int) or not 0 <= omitted <= 1_000_000:
        raise ValueError("Invalid snapshot omitted count")
    return omitted


def _cap(text: str, limit: int = MAX_RESULT_CHARS) -> str:
    if len(text) <= limit:
        return text
    return text[:limit - len(TRUNCATION_MARKER)] + TRUNCATION_MARKER


def _test_functions(tree: ast.Module) -> list[ast.FunctionDef | ast.AsyncFunctionDef]:
    """pytest/unittest-style tests: functions or methods whose name starts with test."""
    kinds = (ast.FunctionDef, ast.AsyncFunctionDef)
    tests = [n for n in ast.walk(tree) if isinstance(n, kinds) and n.name.startswith("test")]
    return sorted(tests, key=lambda node: node.lineno)


def _imports_module(tree: ast.Module, module: str) -> bool:
    """Does the file import `module` (e.g. 'items' from 'pkg.items' or 'from pkg import items')?"""
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            if any(alias.name.split(".")[-1] == module for alias in node.names):
                return True
        elif isinstance(node, ast.ImportFrom):
            if (node.module or "").split(".")[-1] == module:
                return True  # from pkg.items import x
            if any(alias.name == module for alias in node.names):
                return True  # from pkg import items
    return False


def _schema(name: str, description: str, properties: dict, required: list[str]) -> dict:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": properties,
                "required": required,
                "additionalProperties": False,
            },
        },
    }


_PATH = {"type": "string", "maxLength": MAX_PATH_CHARS, "description": "Repository-relative file path."}
_SYMBOL = {"type": "string", "maxLength": 128, "description": "Unqualified Python name."}

TOOL_SCHEMAS = [
    _schema(
        "list_files",
        "List file paths in the PR's snapshot, optionally only under one directory.",
        {"directory": {"type": "string", "maxLength": MAX_PATH_CHARS,
                       "description": "Directory prefix such as 'src/agent_cobra'."}},
        [],
    ),
    _schema(
        "read_file",
        f"Read numbered lines of a file as it is after the PR (at most {MAX_READ_LINES} lines).",
        {
            "path": _PATH,
            "start_line": {"type": "integer", "minimum": 1, "maximum": MAX_LINE_NUMBER},
            "end_line": {"type": "integer", "minimum": 1, "maximum": MAX_LINE_NUMBER},
        },
        ["path"],
    ),
    _schema(
        "grep",
        f"Find lines containing a plain-text string (case-sensitive, at most {MAX_GREP_HITS} hits).",
        {
            "text": {"type": "string", "maxLength": 200},
            "path_glob": {"type": "string", "maxLength": 200,
                          "description": "Optional filter such as 'src/*.py' or '*.md'."},
        },
        ["text"],
    ),
    _schema(
        "find_callers",
        "Find calls to a Python function or method across the snapshot.",
        {"symbol": _SYMBOL},
        ["symbol"],
    ),
    _schema(
        "get_definition",
        "Show the source of a Python function, method or class by name.",
        {"symbol": _SYMBOL},
        ["symbol"],
    ),
    _schema(
        "get_diff",
        "Show the PR diff for one changed file.",
        {"path": _PATH},
        ["path"],
    ),
    _schema(
        "find_tests",
        "Find candidate Python tests that reference a symbol or source file. "
        "Give exactly one of symbol or path. Use it to check whether a change is tested.",
        {"symbol": _SYMBOL, "path": _PATH},
        [],
    ),
]
_HANDLERS: Mapping[str, Callable[[ReviewTools, Mapping], str]] = MappingProxyType({
    "list_files": ReviewTools._list_files,
    "read_file": ReviewTools._read_file,
    "grep": ReviewTools._grep,
    "find_callers": ReviewTools._find_callers,
    "get_definition": ReviewTools._get_definition,
    "get_diff": ReviewTools._get_diff,
    "find_tests": ReviewTools._find_tests,
})
TOOL_NAMES = frozenset(_HANDLERS)
_ARGUMENT_RULES = {
    schema["function"]["name"]: (
        {key: rule.copy() for key, rule in schema["function"]["parameters"]["properties"].items()},
        tuple(schema["function"]["parameters"]["required"]),
    )
    for schema in TOOL_SCHEMAS
}
# Tools whose answer depends on seeing every file; they warn when the snapshot is incomplete.
SEARCH_TOOLS = {"list_files", "grep", "find_callers", "get_definition", "find_tests"}
