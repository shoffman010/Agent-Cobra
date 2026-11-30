# Agent-Cobra

An Agentware hackathon for exploring how an AI agent can assist
with GitHub development workflows with explicit controls on tool use.

## Where to start reading

| Entry point | Follow the flow |
| --- | --- |
| `Makefile` and `cobra.ps1` | Set up the checkout, run the host, and connect a repository. |
| `.github/workflows/cobra-review.yaml` | Fetch PR evidence, submit and poll for a review, then validate and publish the result. |
| `src/agent_cobra/api.py` | Authenticate and route the request. Follow a review into `review/request.py`, `review/jobs.py`, then `review/runner.py`. |
| `scripts/` | Local setup and standalone workflow commands. The publisher rechecks model findings before GitHub receives them. |
| `tests/` | Run `make test` for concise traces of the queue, context assembly, and publishing checks. |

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

### Review a different repository

Keep Cobra in its own checkout. On the host, set `COBRA_REPO=OWNER/REPO` in
Cobra's `.env` and restart `make serve`. When set, the server requires the
review token and rejects requests naming a different repository. Use a
dedicated review token for the enrolled repository.

From the Cobra checkout, install the workflow and its trusted AST and
publisher scripts into a clone of the target:

```bash
make install-ci TARGET=/path/to/target-checkout REPO=OWNER/REPO
make init-ci REPO=OWNER/REPO
```

The installer checks the checkout's GitHub origin and stops if a destination
file already exists with different contents.
Review and commit the installed files, then put them on the target's default branch
through a PR. The target repository can manage its test workflow separately.

### Preview a review from a local checkout

With Cobra running, review a recent commit in a target checkout from the
Cobra repository:

```bash
make review-local TARGET=/path/to/target-checkout REPO=OWNER/REPO
# To review a branch against main instead:
make review-local TARGET=/path/to/target-checkout REPO=OWNER/REPO BASE=main HEAD=feature/my-change
```

The default compares `HEAD~1` to `HEAD`. Use a Git checkout with both commits
available locally. A copied test folder works after you initialize Git and
commit a baseline and a change. The preview reads the committed diff and
extracts repository dependencies and unchanged callers. It sends that
evidence to `COBRA_URL` in Cobra's `.env`, or to the local Cobra API on port
8080 if the URL is blank. Preview results stay in the terminal. The target's
own test workflow remains the entry point for running its code.

### Create a disposable review demo

Run `make sandbox` to generate a local Git repository in a new temporary
directory. Use `make sandbox TARGET=/path/to/new-directory` to choose its
location. The `main` branch has a passing report test. The
`demo/caller-regression` branch changes `load_items()` to return `None`.
Its unchanged caller still iterates over the result, so the report test fails.

From the Cobra checkout, preview the regression with the path printed by
`make sandbox`:

```bash
make review-local TARGET=/path/printed/by/make-sandbox REPO=OWNER/REPO BASE=main HEAD=demo/caller-regression
```

Use the enrolled repository name for `REPO` if the host enforces
`COBRA_REPO`. The preview reads the committed diff and AST context.
For an unattended GitHub demo, connect the generated checkout to an empty
disposable GitHub repo. Follow the installation steps above with that repo
as the target, add the installed Cobra files to the sandbox's `main`
branch, then open a PR from `demo/caller-regression`. The generated
**Sandbox tests** workflow runs the report tests on a GitHub-hosted runner
with read-only permissions. Cobra can independently review the same PR.

### Watch the tool loop locally

Run `make agent-demo BASE=main HEAD=your-demo-branch` to show each tool step
for two local commits. This standalone demo calls Ollama directly. Use it
while the Cobra host is idle to keep inference to one request at a time.

### Live review monitor

Run `make monitor` on the host to open the dashboard in your browser. It
opens the existing monitor if one is running. If you started Cobra with
`make serve`, stop that process before switching. Use **Pop out** beside the
connection status for a compact window you can put beside your terminal.
For a manual launch, use `make serve-monitor` and open `http://127.0.0.1:8081/`.

Submit a PR through the existing workflow or use `make review-local` to
watch a job move from the queue to a review.
The dashboard shows job state, elapsed time, model rounds and tool
outcomes. It keeps the current process's recent history in memory.

Select a job in the monitor to copy its full ID or cancel that review.
**Stop all reviews** cancels active and queued reviews and pauses new
submissions until you choose **Resume reviews**. This pause is held in memory
and resets on server restart. Chat stays available.

Keep the tunnel pointed at port 8080. The monitor and its stop/resume controls
listen separately on loopback at port 8081.

### Background PR reviews

The workflow and `make review-local` submit to `POST /review/jobs`, then poll
`GET /review/jobs/<job_id>` with the same review token. A submission returns
HTTP 202 after validation. Cobra runs one review at a time and can queue one
additional review. A full queue returns HTTP 503. Terminal job records stay
queryable for 15 minutes in memory and are cleared on restart.

Each tunnel request has a 15-second network timeout. Reviews expire 10 minutes
after submission, including time in the queue. Ollama calls have an I/O timeout
of up to four minutes. The client polls for up to 12 minutes, and the GitHub
Actions job has a 15-minute deadline.

#### Cancel a review

Use **Copy job ID** in the monitor or copy the ID from the **Request Cobra
review** step in GitHub Actions. From the host, with the review token in
`.env`, run:

```sh
make kill JOB=JOB_ID  # Cancel one review
make kill                   # Stop all reviews and pause submissions
make resume                 # Accept reviews again
```

Replace `JOB_ID` with the copied 32-character value. Start Cobra with
`make monitor` for the stop-all and resume commands. To cancel an individual
job against the host URL in `.env`, run:

```bash
uv run --env-file .env python scripts/request_review.py --cancel JOB_ID
```

The same review token authenticates `DELETE /review/jobs/<job_id>`. A queued
job becomes `cancelled` immediately and frees its slot. A running job becomes
`cancelling` immediately. Cobra stops at its next checkpoint and discards any
late result. An Ollama request already in progress may continue until it
returns or times out. The polling client stops without a review for cancelled
or expired jobs. After a result has been committed, cancellation returns HTTP
409. Cancel while the job is queued or running to block the result from
reaching the publisher.

The Cobra server logs each job's ID and state transitions to stderr. These
lifecycle logs omit PR contents, model replies, and credentials.

Restart the host with the new server before enabling the updated workflow.
The current tunnel URL and credentials can be reused. If the workflow is
installed in another repo, update its workflow and copy
`scripts/request_review.py` and `scripts/build_snapshot.py` to the trusted base branch.

### Automated PR merging

Cobra can queue small, low-risk PRs such as renames or lint fixes for GitHub
auto-merge. The model only recommends. `scripts/auto_merge_gate.py` and GitHub
make the decision, and the review is still published as a comment. All of
these conditions must hold:

1. Cobra returned `merge_recommendation: "approve"`. If the server dropped any
   inline finding during validation (an invalid line reference, a duplicate),
   it changes `approve` to `needs_human_review`, because the dropped finding may
   have been critical.
2. Cobra rated the change itself as `change_risk: "low"`. Finding no problem
   is not the same as a safe change: a typo fix is low risk, a business logic
   change medium, and an authentication or merge-automation change high, even
   with no finding. A missing or unknown value counts as `high`, and the server
   also turns `approve` into `needs_human_review` for any risk above `low`.
   This rating can only make the decision stricter; the path and diff
   restrictions below apply whatever the model says.
3. No remaining inline finding is `critical` or `high`, and every finding has a known severity.
4. The change is simple: the PR is not a draft and has no `cobra:no-auto-merge`
   label; it changes at most 10 files and 200 lines; it touches no CI, scripts,
   dependency, lock, environment or agent prompt files; it deletes, renames,
   copies, or changes the mode of no file and has no binary, symlink or
   submodule changes; and every changed file is in the snapshot available to
   Cobra's tools.
5. All required checks pass. GitHub auto-merge waits for them.
6. The PR head is still the analyzed commit. The gate compares SHAs, and
   `gh pr merge --match-head-commit` pins the merge to that commit.
7. Branch protection allows the merge. Cobra never uses `--admin`, so required
   approvals and other rules still apply.

The snapshot condition does not mean the model read each file. The gate
summary has an informational coverage table with three levels per changed file:

| Level | Meaning |
| --- | --- |
| Snapshot | The file is available to the agent's tools. |
| Context | What the model received: the full diff is always in the prompt; file lines come from `read_file` calls in the agent trace. |
| Review | Whether the change was really analyzed. This cannot be verified, so it is always `not verifiable`. |

Coverage does not affect eligibility. Even full context does not prove that the
model analyzed every change or found every defect.

The gate runs in the read-only `review` job without a token. A separate
`merge-gate` job holds the write permission. It enables squash auto-merge when
the gate passes. Otherwise it disables any existing auto-merge, so approval
never carries over to a new commit.

To turn it on for a repository:

1. In **Settings > General**, enable **Allow auto-merge** and **Allow squash merging**.
2. Add a branch protection rule or ruleset for the default branch. Require the
   `review` and `merge-gate` checks from **Cobra PR review**, **Gitleaks**, and
   the project's own test checks.
3. Set the repository variable with
   `gh variable set COBRA_AUTO_MERGE --body true --repo OWNER/REPO`.
   Remove it or set another value to turn the feature off.

Add the `cobra:no-auto-merge` label to keep a PR out of auto-merge. A merge
made with the workflow's `GITHUB_TOKEN` does not start `push` workflows on the
default branch. Restart the host after updating so the model returns a
recommendation and change risk. Target repositories also need
`scripts/auto_merge_gate.py` and the updated workflow from `make install-ci`.
The updated workflow asks for `change_risk` with `report_change_risk: true`;
until the host is restarted it gets none, and the gate keeps the PR out of
auto-merge. Workflows installed earlier keep publishing reviews unchanged.

### Test a review through the host

Run `make test-review` with the host's HTTPS base URL in `COBRA_URL` and its
review token in `COBRA_TOKEN` in your local `.env`. The test sends a fixture to
the host's background review endpoint and prints a short review preview and
inline-finding count. Ollama runs on the host. If the host has a repo binding, set the same
`COBRA_REPO` in the test client's `.env`. Leave `COBRA_URL` blank to test
against local Ollama.

### Team chat through the host

The host generates a separate chat token with
`uv run --no-env-file python -c 'import secrets; print(secrets.token_hex(32))'`
and puts it in `COBRA_CHAT_TOKEN` in their local `.env`. Leave
`COBRA_CHAT_URL` blank on the host for local chat. Restart the review API
with `make serve` or `.\cobra.ps1 serve`. The same running tunnel serves
both routes.

Share the tunnel's HTTPS base URL and the chat token privately with your
teammates. They set `COBRA_CHAT_URL` and `COBRA_CHAT_TOKEN` in their own
`.env`, then run `make chat` or `.\cobra.ps1 chat`. They can use the
host's model without running Ollama or the tunnel themselves. When the
tunnel URL changes, update their `COBRA_CHAT_URL`.

The chat token is for the team. Keep the separate `COBRA_TOKEN` reserved
for the review workflow. Remove the chat token from the host's `.env`
and restart the API to turn off remote chat.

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
