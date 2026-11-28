# Agent-Cobra

An Agentware hackathon for exploring how an AI agent can assist
with GitHub development workflows with explicit controls on tool use.

## Repository layout

- `src/agent_cobra/` contains the Ollama chat and HTTP review service.
- `scripts/` contains local setup and GitHub secret configuration.
- `.github/workflows/` contains the review and secret-scanning workflows.

## Run a PR review

One host runs Ollama, Cobra, and the Cloudflare tunnel. **Cobra PR review**
runs automatically when a pull request from a branch in this repository
is opened, reopened, or updated with new commits. Teammates can also run
it manually from GitHub Actions with a PR number. The workflow file must
be on the default branch. Read each review in its Actions run summary.

### Host setup

Run the commands from the repository root. Use separate terminals for
long-running services. On Windows, run the commands in PowerShell.

| Step | macOS | Windows |
| --- | --- | --- |
| Sync dependencies and create `.env` | `make init` | `.\cobra.ps1 init` |
| Test a local chat and exit with `/quit` | `make chat` | `.\cobra.ps1 chat` |
| Start the review API in its own terminal | `make serve` | `.\cobra.ps1 serve` |
| Start the Cloudflare tunnel in another terminal | `make tunnel` | `.\cobra.ps1 tunnel` |
| Upload the GitHub Actions secrets | `make init-ci REPO=OWNER/REPO` | `.\cobra.ps1 init-ci -Repo OWNER/REPO` |

- Before testing chat, start Ollama and use `ollama list` to check for the
  model named by `OLLAMA_MODEL` in `.env`. The default is
  `qwen3-coder:30b`. Use `ollama pull qwen3-coder:30b` if needed.
- Before uploading secrets, copy the tunnel's HTTPS base URL into
  `COBRA_URL` in `.env`. Keep the generated `COBRA_TOKEN` private.
- The setup offers to install missing tools through Homebrew or WinGet
  when run interactively. The secrets step opens GitHub sign-in if needed.
  If a Windows installation asks for a new terminal, reopen PowerShell
  and rerun the same command.
- A restarted Quick Tunnel gets a new URL. Update `COBRA_URL` and rerun
  the secrets step.

### Secret checks for every contributor

After cloning or pulling this setup for the first time, run `make init`
on macOS or `.\cobra.ps1 init` on Windows. Setup installs the local Git
hooks. The first setup downloads pre-commit and Gitleaks. Later pulls
update the shared scanner rules. Contributors can run the same setup
without starting Ollama or signing in to the GitHub CLI.

Gitleaks checks staged changes before each commit and scans Git history
before pushes. The **Secret scan** workflow also scans on pushes and
pull requests, including intermediate commits. To gate merges, make its
**Gitleaks** job a required check on the default branch. GitHub Actions
checks begin after GitHub receives the commits. For server-side push
blocking, enable GitHub push protection if it is available for this repo.
