import argparse
import os
import subprocess
import sys
from urllib.parse import urlsplit


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo", required=True, metavar="OWNER/REPO")
    repo = parser.parse_args().repo
    owner, _, name = repo.partition("/")
    if not owner or not name or "/" in name:
        parser.error("expected --repo OWNER/REPO")

    allowed_repo = os.getenv("COBRA_REPO", "").strip()
    if allowed_repo and repo.casefold() != allowed_repo.casefold():
        raise SystemExit("REPO must match COBRA_REPO in the host's .env.")

    url = os.environ.get("COBRA_URL", "")
    token = os.environ.get("COBRA_TOKEN", "")
    if not url or not token:
        raise SystemExit("Set COBRA_URL and COBRA_TOKEN in .env.")
    try:
        endpoint = urlsplit(url)
        if endpoint.scheme != "https" or not endpoint.hostname:
            raise ValueError
    except ValueError:
        raise SystemExit("COBRA_URL must be an HTTPS URL.") from None

    try:
        ensure_github_login()
        set_actions_secret(repo, "COBRA_URL", url)
        set_actions_secret(repo, "COBRA_TOKEN", token)
    except FileNotFoundError:
        raise SystemExit("Install the GitHub CLI (gh) and try again.") from None
    except subprocess.CalledProcessError as error:
        raise SystemExit(f"GitHub CLI exited with status {error.returncode}.") from None


def ensure_github_login() -> None:
    auth_status = ["gh", "auth", "status", "--active", "--hostname", "github.com"]
    login = ["gh", "auth", "login", "--hostname", "github.com", "--web", "--skip-ssh-key"]
    if subprocess.run(auth_status, check=False).returncode:
        if not sys.stdin.isatty():
            raise SystemExit("Run gh auth login --hostname github.com from a terminal.")
        print("Sign in to GitHub CLI to continue.", flush=True)
        subprocess.run(login, check=True)
        subprocess.run(auth_status, check=True)


def set_actions_secret(repo: str, name: str, value: str) -> None:
    subprocess.run(
        ["gh", "secret", "set", name, "--app", "actions", "--repo", f"github.com/{repo}"],
        input=value.encode("utf-8"),
        check=True,
    )


if __name__ == "__main__":
    main()
