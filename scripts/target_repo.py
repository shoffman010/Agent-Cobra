"""Install Cobra's GitHub workflow or review a local Git snapshot."""
import argparse
import os
import re
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit

import httpx


COBRA_ROOT = Path(__file__).resolve().parents[1]
CI_FILES = (
    ".github/workflows/cobra-review.yaml",
    "scripts/extract_dependencies.py",
    "scripts/build_snapshot.py",
    "scripts/prepare_github_review.py",
)
REPO_NAME = re.compile(r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+")


def git_environment() -> dict[str, str]:
    # Git and the extractor do not need the host's credentials or .env values.
    environment = {
        key: os.environ[key]
        for key in ("PATH", "SYSTEMROOT")
        if key in os.environ
    }
    environment.update(
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_NO_LAZY_FETCH="1",
        GIT_NO_REPLACE_OBJECTS="1",
    )
    return environment


def target_git(target: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "--no-pager", "-c", "core.fsmonitor=false", *args],
        cwd=target,
        env=git_environment(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=check,
        timeout=30,
    )


def github_origin(target: Path) -> str | None:
    result = target_git(target, "config", "--get", "remote.origin.url", check=False)
    if result.returncode == 1:
        return None
    result.check_returncode()
    origin = result.stdout.strip()
    if origin.startswith("git@github.com:"):
        return origin.removeprefix("git@github.com:").removesuffix(".git").casefold()
    url = urlsplit(origin)
    if url.scheme in ("https", "ssh") and url.hostname == "github.com":
        return url.path.strip("/").removesuffix(".git").casefold()
    return ""


def validate_target(target: Path, repository: str, *, require_origin: bool) -> None:
    if not REPO_NAME.fullmatch(repository):
        raise ValueError("Set REPO to a GitHub repository in OWNER/REPO form.")
    if not target.is_dir():
        raise ValueError("TARGET must be an existing Git checkout.")
    root = Path(target_git(target, "rev-parse", "--show-toplevel").stdout.strip()).resolve()
    if target != root:
        raise ValueError("Set TARGET to the root of the Git checkout.")
    origin = github_origin(target)
    if (require_origin or origin is not None) and origin != repository.casefold():
        raise ValueError("TARGET's GitHub origin does not match REPO.")


def install_ci(target: Path, repository: str) -> list[str]:
    validate_target(target, repository, require_origin=True)
    pending = []
    for name in CI_FILES:
        destination = target / name
        content = (COBRA_ROOT / name).read_bytes()
        if destination.is_symlink() or not destination.resolve().is_relative_to(target):
            raise ValueError(f"Refusing to install through a symlink: {name}")
        if destination.exists():
            if not destination.is_file() or destination.read_bytes() != content:
                raise ValueError(f"Refusing to overwrite {name}; compare it with Cobra's copy.")
        else:
            pending.append((name, destination, content))

    for _, destination, content in pending:
        destination.parent.mkdir(parents=True, exist_ok=True)
        with destination.open("xb") as output:
            output.write(content)
    return [name for name, _, _ in pending]


def preview_payload(target: Path, repository: str, base: str, head: str) -> dict[str, str]:
    validate_target(target, repository, require_origin=False)
    base_sha = target_git(target, "rev-parse", "--verify", "--end-of-options", f"{base}^{{commit}}").stdout.strip()
    head_sha = target_git(target, "rev-parse", "--verify", "--end-of-options", f"{head}^{{commit}}").stdout.strip()
    diff = target_git(target, "diff", f"{base_sha}...{head_sha}", "--no-ext-diff", "--no-textconv", "--").stdout
    if not diff.strip():
        raise ValueError("No changes between the selected Git snapshots.")
    dependencies = subprocess.run(
        [sys.executable, "-I", str(COBRA_ROOT / "scripts/extract_dependencies.py"), base_sha, head_sha],
        cwd=target,
        env=git_environment(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
        timeout=30,
    ).stdout
    return {
        "repository": repository,
        "base_sha": base_sha,
        "head_sha": head_sha,
        "diff": diff,
        "dependencies": dependencies,
    }


def request_review(payload: dict[str, str]) -> str:
    token = os.getenv("COBRA_TOKEN", "").strip()
    if not token:
        raise ValueError("Set COBRA_TOKEN in Cobra's .env.")
    base_url = os.getenv("COBRA_URL", "").strip()
    if base_url:
        url = urlsplit(base_url)
        if (
            url.scheme != "https" or not url.hostname or url.username is not None
            or url.path not in ("", "/") or url.query or url.fragment
        ):
            raise ValueError("Set COBRA_URL to the HTTPS Cobra base URL, without /review.")
    else:
        base_url = "http://127.0.0.1:8080"
    response = httpx.post(
        f"{base_url.rstrip('/')}/review",
        headers={"Authorization": f"Bearer {token}"},
        json=payload,
        timeout=100.0,
        follow_redirects=False,
    )
    response.raise_for_status()
    result = response.json()
    review = result.get("review") if isinstance(result, dict) else None
    if not isinstance(review, str) or not review.strip():
        raise ValueError("Cobra returned no review.")
    return review


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("install", "review"))
    parser.add_argument("--target", required=True, type=Path)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--base", default="HEAD~1")
    parser.add_argument("--head", default="HEAD")
    args = parser.parse_args()

    try:
        target = args.target.resolve()
        if args.action == "install":
            installed = install_ci(target, args.repo)
            if installed:
                print("Installed:\n" + "\n".join(installed))
            else:
                print("Cobra's workflow and scripts are already installed.")
        else:
            payload = preview_payload(target, args.repo, args.base, args.head)
            print(request_review(payload))
    except httpx.HTTPStatusError as error:
        raise SystemExit(
            f"Cobra /review returned HTTP {error.response.status_code}. Check the token, repo, and server logs."
        ) from None
    except httpx.RequestError:
        raise SystemExit("Could not reach Cobra's /review endpoint.") from None
    except subprocess.CalledProcessError:
        raise SystemExit("Could not read the selected Git checkout or commits.") from None
    except (ValueError, OSError, subprocess.TimeoutExpired) as error:
        raise SystemExit(str(error)) from None


if __name__ == "__main__":
    main()
