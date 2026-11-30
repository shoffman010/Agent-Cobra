"""Read-only tools the review agent can call while it reviews a pull request.

All tools work on a *snapshot*: the repository's text files at the PR's head commit,
sent by the workflow together with the review request. Nothing here touches the
host's disk, runs PR code, or makes network calls.
"""
import ast
import fnmatch
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field

MAX_SNAPSHOT_FILES = 2_000
MAX_SNAPSHOT_CHARS = 600_000
MAX_RESULT_CHARS = 4_000  # every tool result is cut to this size
MAX_READ_LINES = 200
MAX_GREP_HITS = 50
MAX_LIST_FILES = 300
MAX_DEFINITIONS = 3
MAX_CALLERS = 20
MAX_TESTS = 20


class ToolError(ValueError):
    """A tool request the agent made was invalid; the message is shown to the model."""


@dataclass
class ReviewTools:
    files: dict[str, str]
    diff: str = ""
    omitted: int = 0  # repository files left out of the snapshot because of size limits
    _trees: dict[str, ast.Module | None] = field(default_factory=dict, repr=False)
    # Set by a successful read_file: (path, (first, last)) for the lines returned in
    # full, or (path, None) when no line was returned in full. Cleared on every run().
    last_read: tuple[str, tuple[int, int] | None] | None = field(default=None, init=False)
    read_truncated: bool = field(default=False, init=False)

    def run(self, name: str, arguments: object) -> str:
        """Run one tool call. Raises ToolError for requests the model got wrong."""
        self.last_read = None
        self.read_truncated = False
        result = self._run(name, arguments)
        if self.omitted and name in SEARCH_TOOLS:
            # Searches can miss matches in left-out files: say so, and keep room for
            # the note so the size cap never cuts it off.
            note = f"\n[{self.incomplete_note()} Results may be missing.]"
            return _cap(result, MAX_RESULT_CHARS - len(note)) + note
        return result

    def incomplete_note(self) -> str:
        return (
            f"The snapshot is incomplete: {self.omitted} repository file(s) were left out "
            "because of size limits."
        )

    def _run(self, name: str, arguments: object) -> str:
        if name not in TOOL_NAMES:
            raise ToolError(f"Unknown tool '{name}'. Available: {', '.join(sorted(TOOL_NAMES))}.")
        if not isinstance(arguments, Mapping):
            raise ToolError("Tool arguments must be a JSON object.")
        if extra := set(arguments) - TOOL_ARGUMENTS[name]:
            raise ToolError(f"Unexpected argument(s): {', '.join(sorted(map(str, extra)))}.")
        handler: Callable[[Mapping], str] = getattr(self, f"_{name}")
        return _cap(handler(arguments))

    def _list_files(self, arguments: Mapping) -> str:
        directory = _string(arguments, "directory", required=False, limit=500)
        prefix = directory.strip("/") + "/" if directory else ""
        paths = sorted(p for p in self.files if p.startswith(prefix))
        if not paths:
            return f"No files under '{directory}'."
        shown = paths[:MAX_LIST_FILES]
        more = f"\n[{len(paths) - len(shown)} more files not shown]" if len(paths) > len(shown) else ""
        return "\n".join(shown) + more

    def _read_file(self, arguments: Mapping) -> str:
        path = self._existing_path(arguments)
        start = _line(arguments, "start_line") or 1
        end = _line(arguments, "end_line") or start + MAX_READ_LINES - 1
        if end < start:
            raise ToolError("'end_line' must not be before 'start_line'.")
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
        text = _string(arguments, "text", required=True, limit=200)
        glob = _string(arguments, "path_glob", required=False, limit=200)
        hits = []
        for path in sorted(self.files):
            if glob and not fnmatch.fnmatch(path, glob):
                continue
            for number, line in enumerate(self.files[path].splitlines(), 1):
                if text in line:
                    hits.append(f"{path}:{number}: {line.strip()[:200]}")
                    if len(hits) == MAX_GREP_HITS:
                        return "\n".join(hits) + f"\n[Stopped after {MAX_GREP_HITS} hits]"
        return "\n".join(hits) or f"No lines contain '{text}'."

    def _find_callers(self, arguments: Mapping) -> str:
        symbol = _symbol(arguments)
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
        symbol = _symbol(arguments)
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
        path = _string(arguments, "path", required=True, limit=500)
        for section in self.diff.split("diff --git ")[1:]:
            header = section.split("\n", 1)[0]
            if header.endswith(f" b/{path}") or header.startswith(f"a/{path} "):
                return "diff --git " + section
        return f"{path} is not changed in this PR."

    def _find_tests(self, arguments: Mapping) -> str:
        has_symbol, has_path = "symbol" in arguments, "path" in arguments
        if has_symbol == has_path:
            raise ToolError("Give exactly one of 'symbol' or 'path'.")
        if has_symbol:
            return self._tests_using_symbol(_symbol(arguments))
        return self._tests_for_file(_string(arguments, "path", required=True, limit=500))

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
        if not path.endswith(".py"):
            raise ToolError("'path' must be a Python file such as src/pkg/items.py.")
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

    def _existing_path(self, arguments: Mapping) -> str:
        path = _string(arguments, "path", required=True, limit=500)
        if path not in self.files:
            if self.omitted:
                raise ToolError(
                    f"'{path}' is not in the snapshot. {self.incomplete_note()} "
                    "The file may exist but be too large to include; do not assume it is missing."
                )
            raise ToolError(f"'{path}' is not in the snapshot. Use list_files to see paths.")
        return path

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
        if not (isinstance(path, str) and isinstance(text, str) and _safe_path(path)):
            raise ValueError("Invalid snapshot file")
        total += len(text)
    if total > MAX_SNAPSHOT_CHARS:
        raise ValueError(f"Snapshot exceeds {MAX_SNAPSHOT_CHARS} characters")
    return dict(files)


def snapshot_omitted(value: object) -> int:
    """How many repository files the snapshot left out (0 when not reported)."""
    omitted = value.get("omitted", 0) if isinstance(value, dict) else 0
    if isinstance(omitted, bool) or not isinstance(omitted, int) or not 0 <= omitted <= 1_000_000:
        raise ValueError("Invalid snapshot omitted count")
    return omitted


def _safe_path(path: str) -> bool:
    parts = path.split("/")
    return (
        0 < len(path) <= 500
        and not path.startswith("/")
        and "\\" not in path
        and "\x00" not in path
        and all(part not in ("", ".", "..") for part in parts)
    )


def _cap(text: str, limit: int = MAX_RESULT_CHARS) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + "\n[Result truncated]"


def _string(arguments: Mapping, key: str, *, required: bool, limit: int) -> str | None:
    value = arguments.get(key)
    if value is None and not required:
        return None
    if not isinstance(value, str) or not value or len(value) > limit:
        raise ToolError(f"'{key}' must be a non-empty string of at most {limit} characters.")
    return value


def _line(arguments: Mapping, key: str) -> int | None:
    value = arguments.get(key)
    if value is None:
        return None
    if isinstance(value, str) and value.isdigit():  # some models send numbers as strings
        value = int(value)
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ToolError(f"'{key}' must be a positive integer.")
    return value


def _symbol(arguments: Mapping) -> str:
    symbol = _string(arguments, "symbol", required=True, limit=128)
    if not symbol.isidentifier():
        raise ToolError("'symbol' must be a plain Python name such as load_items.")
    return symbol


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


_PATH = {"type": "string", "maxLength": 500, "description": "Repository-relative file path."}
_SYMBOL = {"type": "string", "maxLength": 128, "description": "Unqualified Python name."}

TOOL_SCHEMAS = [
    _schema(
        "list_files",
        "List file paths in the PR's snapshot, optionally only under one directory.",
        {"directory": {"type": "string", "maxLength": 500,
                       "description": "Directory prefix such as 'src/agent_cobra'."}},
        [],
    ),
    _schema(
        "read_file",
        f"Read numbered lines of a file as it is after the PR (at most {MAX_READ_LINES} lines).",
        {
            "path": _PATH,
            "start_line": {"type": "integer", "minimum": 1},
            "end_line": {"type": "integer", "minimum": 1},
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
TOOL_ARGUMENTS = {
    schema["function"]["name"]: set(schema["function"]["parameters"]["properties"])
    for schema in TOOL_SCHEMAS
}
TOOL_NAMES = set(TOOL_ARGUMENTS)
# Tools whose answer depends on seeing every file; they warn when the snapshot is incomplete.
SEARCH_TOOLS = {"list_files", "grep", "find_callers", "get_definition", "find_tests"}
