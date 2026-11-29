"""Print the repo files that a PR's changed Python files import. Reads git data only."""
import ast
import subprocess
import sys

MAX_CHARS = 40_000  # stop adding files after this many characters


def git(*args: str) -> str:
    return subprocess.run(["git", *args], capture_output=True, text=True, check=True).stdout


def read(commit: str, path: str) -> str | None:
    try:
        return git("show", f"{commit}:{path}")
    except subprocess.CalledProcessError:
        return None  # not a file in this repo


def local_imports(path: str, source: str) -> list[str]:
    """Repo paths that might hold the modules this file imports."""
    paths = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.ImportFrom):
            module, level = node.module or "", node.level
        elif isinstance(node, ast.Import):
            module, level = node.names[0].name, 0
        else:
            continue
        name = module.replace(".", "/")
        if level:  # relative import: from .chat import x
            folder = "/".join(path.split("/")[:-level])
            name = f"{folder}/{name}" if name else folder
            paths += [f"{name}.py", f"{name}/__init__.py"]
        else:      # absolute import: from agent_cobra.chat import x
            paths += [f"src/{name}.py", f"{name}.py", f"src/{name}/__init__.py"]
    return paths


def main() -> None:
    base, head = sys.argv[1], sys.argv[2]
    changed = git("diff", "--name-only", f"{base}...{head}").split()

    found: dict[str, str] = {}
    for path in changed:
        source = read(head, path) if path.endswith(".py") else None
        if not source:
            continue
        try:
            candidates = local_imports(path, source)
        except SyntaxError:
            continue
        for dep in candidates:
            if dep not in changed and dep not in found and (code := read(head, dep)):
                found[dep] = code

    total = 0
    for dep, code in found.items():
        block = f"### {dep}\n```python\n{code}\n```\n"
        if total + len(block) > MAX_CHARS:
            print("(more dependency files omitted: size limit)")
            break
        print(block)
        total += len(block)


if __name__ == "__main__":
    main()