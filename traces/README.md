# Traces

Real Cobra review runs, start to finish, exported from the host's audit log with
`make trace JOB=<id> NAME=<name>`. Each trace has the exact events (`.jsonl`) and a
readable version (`.md`). The audit format is described in
[`src/agent_cobra/review/audit.py`](../src/agent_cobra/review/audit.py).

| Trace | PR | Model | Outcome | Tool calls | Started (UTC) |
| --- | --- | --- | --- | --- | --- |
| [demo-pr42-cancelled](demo-pr42-cancelled.md) | #42 | `qwen3-coder:30b` | cancelled | 2 | 2026-11-30 17:21:03 |
| [demo-pr42-tool-review](demo-pr42-tool-review.md) | #42 | `qwen3-coder:30b` | finished | 3 | 2026-11-30 16:45:10 |
| [pr39-review-findings](pr39-review-findings.md) | #39 | `qwen3-coder:30b` | finished | 0 | 2026-11-30 16:02:18 |
