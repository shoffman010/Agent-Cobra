# Safety

Cobra validates tool arguments before dispatch and uses read-only tools against a
bounded snapshot. Store host credentials in `.env`, which Git ignores. Keep only
safe defaults in `.env.example`.

## Mandatory merge policy

`cobra-policy` is a commit status on the exact pull request head SHA and runs
independently of `COBRA_AUTO_MERGE`. GitHub enforces it on normal merges once
an administrator makes it required.

| Verdict | GitHub status | Meaning |
| --- | --- | --- |
| PASS | success | The configured checks completed on the captured head and base. |
| BLOCK | failure | A deterministic check verified a blocking defect or policy violation. |
| NEEDS_HUMAN_REVIEW | error | Evidence was incomplete, invalid or stale, or a serious model finding needs verification. |

The workflow publishes pending first. Final publication requires a completed
review, a valid verdict and matching captured, analyzed and current head and
base SHAs. A missing output, stale head or timeout cannot generate a new
success. If final publication fails, a successfully written pending status
remains pending.

### Evidence and limits

- The privileged workflow reads Git objects for the captured head and base.
  It never checks out the PR or executes its code. Unprivileged CI is separate.
- The independent rules compile changed Python files with Python 3.13
  without executing them and reject additions or modifications of tracked
  `.env` or `.env.*` files except named examples, samples and templates.
  Deleting a prohibited file is allowed.
- Model confidence and severity cannot prove a violation. Unverified high
  or critical findings require human review. Low-severity suggestions alone
  do not block. Missing coverage, malformed or discarded findings and
  recognized review and context limits prevent a pass. PASS covers the
  implemented checks. Keep Gitleaks, tests and human approvals.
- This workflow supports same-repository PRs targeting the default branch.
  Forks and merge queues have no supported publishing path. Binary, mode-only
  and other uncovered changes can require human review. Cobra has no override.
- GitHub stores the status per repository, SHA and context. A previous success
  can remain visible if a same-SHA rerun never reaches the pending step.
  Rerun affected PRs after policy changes or outages. The Cobra host,
  protected workflow, environment and App are part of the trust boundary.

### Configure GitHub enforcement

1. Deploy the workflow to the trusted default branch and update the host.
   Install a dedicated GitHub App with **Commit statuses: write** and no
   merge or repository administration permissions.
2. Set the repository variable `COBRA_POLICY_APP_CLIENT_ID`. Create the
   `cobra-policy` Actions environment, restrict it to the trusted default
   branch, and store `COBRA_POLICY_APP_PRIVATE_KEY` only in that environment.
3. Verify that the App publishes `cobra-policy` on the PR head. Require that
   context **from that App** in active branch protection or a ruleset. Enable
   strict up-to-date checks, require pull requests, keep existing protections
   and leave the bypass list empty. The implicit `pull_request_target` job
   checks are associated with the base.
4. Verify with a blocked PR and a passing PR in a test repository. Repeat
   after changing the head and with auto-merge disabled.

`make init` and `make init-ci` leave rules alone. The classic protection API
can add context names, but that alone cannot pin the App, require strict mode
or remove bypasses. A separate, explicitly authorized administrator command
could preview effective rules and add a dedicated ruleset after confirming
the branch, App integration ID and plan support.

References: [commit statuses](https://docs.github.com/en/rest/commits/statuses),
[protected branches](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-protected-branches/about-protected-branches)
and [branch protection REST API](https://docs.github.com/en/rest/branches/branch-protection).

## Optional auto-merge

`COBRA_AUTO_MERGE=true` enables a squash auto-merge request only after the
existing eligibility gate passes and a mandatory PASS was published for the
same head. Cobra uses `--match-head-commit` and the ordinary merge path.

When validation drops an invalid or duplicate finding, it makes the mandatory
review incomplete and downgrades an optional `approve` recommendation to
`needs_human_review`. The optional gate summary reports snapshot availability
and file lines returned in the tool trace. Those counts describe context
coverage. They cannot verify the model's analysis.

The model's `change_risk` rating applies to optional auto-merge. Missing or
unknown risk is treated as high. An approval recommendation with any risk
above low is downgraded to `needs_human_review`. The field is returned only
when the caller sets `report_change_risk: true`, so existing publishers can
continue to use the original response shape.
