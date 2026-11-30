# Safety

## Current status

Agent-Cobra is an early prototype. Security controls are still being
implemented and verified.

## Planned controls

- Validate tool arguments in application code before execution.
- Limit repository and tool access to what each task requires.
- Require explicit approval before destructive actions or publishing changes.
- Keep credentials out of prompts, logs, and committed files.

## Local configuration

Store local configuration and credentials in `.env`, which is excluded
from Git. Keep only safe defaults and placeholders in `.env.example`.

## Verification

Document implemented controls and their checks here as they are added.

### Automated PR merging

- The model's `merge_recommendation` is advisory. A missing or unknown value
  becomes `needs_human_review`.
- If validation drops any inline finding (invalid or duplicate), `approve`
  becomes `needs_human_review`, so a dropped critical finding cannot lead to
  auto-merge.
- `scripts/auto_merge_gate.py` decides eligibility from the findings, PR
  metadata, diff headers, snapshot availability and head SHA. It makes no network
  requests and receives no token. Any invalid input makes the PR ineligible.
- The snapshot check proves only that each changed file was available to the
  agent's tools. The lines the model actually received (from `read_file` in the
  agent trace) are reported for information only. Whether the model analyzed a
  change cannot be verified.
- Write permission is limited to the `merge-gate` job, which never checks out
  code. It enables auto-merge only with `--match-head-commit` for the analyzed
  SHA, never uses `--admin`, and otherwise disables existing auto-merge.
- The feature is off unless the repository variable `COBRA_AUTO_MERGE` is `true`.
- Checks: `tests/test_auto_merge_gate.py`, `tests/test_review_validation.py`,
  `tests/test_review_tools.py`, `tests/test_review_agent.py` and
  `tests/test_prepare_github_review.py`.