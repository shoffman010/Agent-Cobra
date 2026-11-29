"""Print the code context for a PR's changed Python files. Reads git data only; never runs PR code.

For each changed .py file it collects:
  1. Dependencies: the functions, classes and constants it imports from this repo,
     plus the helpers those use from the same file (up to HELPER_DEPTH levels).
  2. Callers: lines elsewhere in the repo that use the functions/classes the PR changed.
  3. Still used: lines that use functions/classes (or whole files) the PR deleted.

Usage: python3 -I scripts/extract_dependencies.py BASE HEAD
"""
import ast
import re
import subprocess
import sys
from functools import cache

MAX_CHARS = 40_000  # stop adding context after this many characters
MAX_CALLERS = 5  # call sites shown per changed function
HELPER_DEPTH = 2  # how many levels of same-file helpers to follow

DEFINITIONS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)


def git(*args: str) -> str:
    if args[0] == "diff":
        args = ("diff", "--no-ext-diff", "--no-textconv", *args[1:])
    return subprocess.run(
        ["git", "--no-pager", "-c", "core.fsmonitor=false", *args],
        capture_output=True, text=True, check=True,
    ).stdout


@cache
def read(commit: str, path: str) -> str | None:
    try:
        return git("show", f"{commit}:{path}")
    except subprocess.CalledProcessError:
        return None  # not a file in this repo


def first_existing(commit: str, paths: list[str]) -> str | None:
    return next((p for p in paths if read(commit, p) is not None), None)


# --- imports ---------------------------------------------------------------


def local_imports(path: str, source: str) -> list[tuple[list[str], list[str] | None]]:
    """For each import: possible repo paths, and the imported names (None = whole module)."""
    result = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.ImportFrom):  # from .chat import a, b
            module, level = node.module or "", node.level
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.Import):  # import agent_cobra.chat
            module, level, names = node.names[0].name, 0, None
        else:
            continue
        name = module.replace(".", "/")
        if level:  # relative import: from .chat import x
            folder = "/".join(path.split("/")[:-level])
            name = f"{folder}/{name}" if name else folder
            paths = [f"{name}.py", f"{name}/__init__.py"]
        else:  # absolute import: from agent_cobra.chat import x
            paths = [f"src/{name}.py", f"{name}.py", f"src/{name}/__init__.py"]
        result.append((paths, names))
    return result


def package_dirs(paths: list[str]) -> list[str]:
    """Folders that could hold submodules, e.g. src/agent_cobra for 'from agent_cobra import chat'."""
    return [p.removesuffix("/__init__.py") if p.endswith("/__init__.py") else p.removesuffix(".py")
            for p in paths]


# --- picking code out of a file ---------------------------------------------


def top_level_names(node: ast.stmt) -> list[str]:
    if isinstance(node, DEFINITIONS):
        return [node.name]
    if isinstance(node, ast.Assign):  # MAX = 19
        return [t.id for t in node.targets if isinstance(t, ast.Name)]
    if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):  # MAX: int = 19
        return [node.target.id]
    return []


def pick(source: str, names: set[str]) -> str:
    """The named top-level definitions, plus same-file helpers they use."""
    tree = ast.parse(source)
    defs = {name: node for node in tree.body for name in top_level_names(node)}

    wanted = {n for n in names if n in defs}
    frontier = set(wanted)
    for _ in range(HELPER_DEPTH):  # follow helpers: wanted -> what they use -> ...
        used = {n.id for name in frontier for n in ast.walk(defs[name]) if isinstance(n, ast.Name)}
        frontier = (used & defs.keys()) - wanted
        if not frontier:
            break
        wanted |= frontier

    lines = source.splitlines()
    parts = []
    for node in tree.body:  # keep file order
        if any(n in wanted for n in top_level_names(node)):
            decorators = getattr(node, "decorator_list", [])
            start = decorators[0].lineno if decorators else node.lineno  # include @decorators
            parts.append("\n".join(lines[start - 1 : node.end_lineno]))
    return "\n\n".join(parts)


def add_import(head: str, changed: set[str], paths: list[str], names: list[str] | None,
               found: dict[str, str]) -> None:
    dep = first_existing(head, paths)

    if names is None or "*" in names:  # "import x" / "from x import *": whole file
        if dep and dep not in changed:
            found[dep] = read(head, dep)
        return

    missing = set(names)
    if dep:
        try:
            tree = ast.parse(read(head, dep))
        except SyntaxError:
            return
        defined = {n for node in tree.body for n in top_level_names(node)}
        missing -= defined
        if dep not in changed:  # changed files are already in the diff
            wanted = set(names) & defined
            if wanted and (code := pick(read(head, dep), wanted)):
                found[f"{dep}: {', '.join(sorted(wanted))}"] = code

    # Names that aren't defined in the file may be submodules: from agent_cobra import chat
    for name in missing:
        for folder in package_dirs(paths):
            sub = first_existing(head, [f"{folder}/{name}.py", f"{folder}/{name}/__init__.py"])
            if sub:
                if sub not in changed:
                    found[sub] = read(head, sub)
                break


# --- callers of changed functions -------------------------------------------


def changed_ranges(base: str, head: str, path: str) -> list[tuple[int, int]]:
    """Line ranges in the new version of `path` that the PR touched."""
    diff = git("diff", "-U0", f"{base}...{head}", "--", path)
    ranges = []
    for match in re.finditer(r"^@@ -\S+ \+(\d+)(?:,(\d+))? @@", diff, re.MULTILINE):
        start, count = int(match[1]), int(match[2] or 1)
        # A pure deletion (count 0) sits between lines; treat it as touching the next line.
        ranges.append((start, start + max(count, 1) - 1))
    return ranges


def imports_name(head: str, caller: str, target: str, name: str) -> bool:
    """Does `caller` import `name` from the file `target`? Filters out same-named functions."""
    source = read(head, caller)
    try:
        imports = local_imports(caller, source) if source else []
    except SyntaxError:
        return False
    for paths, names in imports:
        if target in paths and (names is None or name in names or "*" in names):
            return True  # from .app import run / import pkg.app / from .app import *
        submodules = [f"{d}/{n}.py" for d in package_dirs(paths) for n in names or []]
        if target in submodules:
            return True  # from pkg import app  ->  app.run()
    return False


def users(head: str, path: str, name: str) -> list[str]:
    """Lines in other files (at `head`) that use `name` imported from the file `path`."""
    try:
        hits = git("grep", "-n", "-w", "-e", name, head, "--", "*.py").splitlines()
    except subprocess.CalledProcessError:
        return []  # git grep exits 1 when nothing matches
    hits = [h.removeprefix(f"{head}:") for h in hits]
    return [h for h in hits
            if not h.startswith(f"{path}:")
            and imports_name(head, h.split(":", 1)[0], path, name)][:MAX_CALLERS]


def add_callers(base: str, head: str, path: str, tree: ast.Module,
                callers: dict[str, str]) -> None:
    touched = changed_ranges(base, head, path)
    for node in tree.body:
        if not isinstance(node, DEFINITIONS):
            continue
        if not any(node.lineno <= end and node.end_lineno >= start for start, end in touched):
            continue
        if hits := users(head, path, node.name):
            callers[f"Callers of {node.name} (changed in {path})"] = "\n".join(hits)


def add_removed(old_commit: str, head: str, path: str, callers: dict[str, str]) -> None:
    """Functions/classes the PR deleted (or whose file it deleted) that other code still uses."""
    old, new = read(old_commit, path), read(head, path)
    if not old:
        return  # the file is new in this PR
    try:
        old_tree = ast.parse(old)
        new_names = {n for node in ast.parse(new).body for n in top_level_names(node)} if new else set()
    except SyntaxError:
        return
    where = "deleted file" if new is None else "removed from"
    for node in old_tree.body:
        if not isinstance(node, DEFINITIONS) or node.name in new_names:
            continue  # not a function/class, or it still exists
        if hits := users(head, path, node.name):
            callers[f"Still uses {node.name} ({where} {path})"] = "\n".join(hits)


# --- main -------------------------------------------------------------------


def main() -> None:
    base, head = sys.argv[1], sys.argv[2]
    # --no-renames: a moved file shows as deleted + added, so old-path users are still found.
    changed = set(git("diff", "--name-only", "--no-renames", f"{base}...{head}").split())
    merge_base = git("merge-base", base, head).strip()  # the "before" version the PR diff uses

    found: dict[str, str] = {}
    callers: dict[str, str] = {}
    for path in sorted(changed):
        if path.endswith(".py"):
            add_removed(merge_base, head, path, callers)  # deleted code that's still used
        source = read(head, path) if path.endswith(".py") else None
        if not source:
            continue
        try:
            tree = ast.parse(source)
            imports = local_imports(path, source)
        except SyntaxError:
            continue
        for paths, names in imports:
            add_import(head, changed, paths, names, found)
        add_callers(base, head, path, tree, callers)

    blocks = [f"### {title}\n```python\n{code}\n```\n" for title, code in found.items()]
    blocks += [f"### {title}\n```text\n{lines}\n```\n" for title, lines in callers.items()]

    total = 0
    for block in blocks:
        if total + len(block) > MAX_CHARS:
            print("(more context omitted: size limit)")
            break
        print(block)
        total += len(block)


if __name__ == "__main__":
    main()
