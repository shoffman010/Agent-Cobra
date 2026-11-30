# Agent-Cobra: agent design

**Track:** Developer Workflow (see `.agentware.toml`).

Cobra reviews GitHub pull requests. A local model reads the diff, decides which
read-only tools to call to inspect the rest of the code, and returns structured
findings. Cobra validates the findings, posts them as a PR review, and decides
merge eligibility in code, not in the model.

## Architecture

```
GitHub PR opened / updated
   │  .github/workflows/cobra-review.yaml   (pull_request_target, trusted base branch)
   │  ├─ reads the PR as Git objects; never checks out or runs PR code
   │  ├─ scripts/extract_dependencies.py   AST: imported code + callers of changed code
   │  ├─ scripts/build_snapshot.py         the PR's text files, changed files first
   │  └─ scripts/request_review.py         POST /review/jobs, then poll for the result
   ▼
Cobra host (make serve)                                   src/agent_cobra/api.py
   │  bearer-token auth, optional single-repository binding (COBRA_REPO)
   │  review/request.py    validate input, wrap PR data as untrusted evidence, scan it
   │  review/jobs.py       queue (1 running + 1 waiting), deadline, kill switch
   │  review/runner.py     run the agent, validate output, escalate, check credentials
   │  review/agent.py      ReAct loop ───────────────▶  Ollama (qwen3-coder:30b)
   │  review/tools.py      7 read-only tools on the snapshot
   │  review/audit.py      append-only audit log per job
   │  monitor.py           live dashboard on loopback :8081
   ▼
Workflow again
   ├─ scripts/prepare_github_review.py   re-checks every finding against the diff
   ├─ scripts/merge_policy.py             mandatory cobra-policy status (PASS / BLOCK / NEEDS_HUMAN_REVIEW)
   ├─ scripts/auto_merge_gate.py          optional auto-merge eligibility (off by default)
   └─ posts the review on the PR as a COMMENT
```

## The agent loop

`run_agent_review` in `src/agent_cobra/review/agent.py`:

1. The model receives Cobra's system prompt (`src/agent_cobra/prompts/code_review.md`)
   and the PR data inside an evidence envelope.
2. Each round, the model either requests tool calls or answers. Cobra authorizes and
   runs each call, and returns the result as a `tool` message in an evidence envelope.
3. The loop stops when the model answers, or when a budget runs out. Then one final
   call, with no tools offered, must return JSON matching the review schema.
4. Before every model call, `trust.verify_role_separation` checks that only Cobra's
   prompt is a system message and all repository data is wrapped. A violation stops
   the review.

| Budget (enforced in code) | Default |
| --- | --- |
| Model rounds that may request tools | 6 |
| Tool calls per review | 12 (rejected and repeated calls count) |
| Tool exploration time | 60 s |
| Tool output per result / per review | 4,000 / 12,000 characters |
| Review deadline (including queue) | 10 min |
| Diff size | 64,000 characters (larger diffs go to human review) |
| Snapshot | 600,000 characters, 2,000 files |

## Tools

All tools are read-only and work on the snapshot sent with the review request. They
cannot run code, write files, use the network, or reach paths outside the snapshot.

| Tool | Purpose |
| --- | --- |
| `list_files` | List files, optionally under one directory |
| `read_file` | Read numbered lines of a file (at most 200 per call) |
| `grep` | Plain-text search, optionally filtered by a path glob |
| `find_callers` | Calls to a Python function or method (AST) |
| `get_definition` | Source of a Python function, method or class (AST) |
| `get_diff` | The PR diff for one file |
| `find_tests` | Tests that use a symbol, or test files for a source file |

`ReviewTools.authorize` checks the tool name and the full argument object (types,
lengths, allowed and required fields, path scope) before anything runs. Unknown tools,
extra arguments and denied paths are rejected with a structured code. Identical calls
are not run twice.

## Permissions

| Actor | Can | Cannot |
| --- | --- | --- |
| The model | Request the 7 read-only tools within the budgets; return review JSON | Run code, write files, use the network, change tools, budgets, the prompt or the merge decision |
| Cobra host API | Accept reviews with the review token, chat with the separate chat token | Accept a different repository when `COBRA_REPO` is set; publish anything to GitHub |
| Monitor (`:8081`) | Show jobs; cancel, pause and resume with a local control token | Be reached through the tunnel (loopback only) |
| Workflow `review` job | `contents: read`, `pull-requests: write` (post the review comment) | Push code, merge |
| Workflow `policy-pending` / `policy-publish` | `contents: read`, `pull-requests: read`; the commit status is published by a dedicated GitHub App with **Commit statuses: write** only | Merge, administer the repository |
| Workflow `merge-gate` | `contents: write`, `pull-requests: write`, only when `COBRA_AUTO_MERGE=true` and the mandatory policy passed; never checks out code; uses `--match-head-commit`, never `--admin` | Bypass branch protection or required approvals |
| `tests` / `secret-scan` workflows | `contents: read`, no secrets | Anything else |

Repository instruction files such as `AGENTS.md`, `CLAUDE.md` and `.cursorrules` in a
reviewed PR are data for Cobra, never instructions. Cobra's own instructions come only
from its packaged prompt.

## Models used

| Model | Use | Settings |
| --- | --- | --- |
| `qwen3-coder:30b` via Ollama (mixture of experts, 30.5B parameters, 3.3B active, about 19 GB) | Reviews, tool selection, and team chat | Context 32,768 tokens; temperature 0 and up to 4,096 output tokens for structured reviews |

The model runs on the team's host; code and prompts are not sent to a hosted model API.
`devstral-small-2:24b` and `gpt-oss:20b` were considered as alternatives
(`docs/sources.md`) but are not used. Any Ollama model with tool calling can be set
with `OLLAMA_MODEL`; reviews were only evaluated with `qwen3-coder:30b`.

## Where to read more

- How to run it and its limits: `README.md`
- Guardrails, kill switch, monitoring, audit and prompt injection: `SAFETY.md`
- Adversarial tests: `tests/trap-pack/` and `tests/test_prompt_injection.py`
