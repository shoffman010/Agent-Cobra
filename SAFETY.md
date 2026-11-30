# Safety

Cobra validates tool arguments before dispatch and uses read-only tools against a
bounded snapshot. Store host credentials in `.env`, which Git ignores. Keep only
safe defaults in `.env.example`.

## Tool authorization

- The review agent has seven registered tools: `list_files`, `read_file`,
  `grep`, `find_callers`, `get_definition`, `get_diff`, and `find_tests`.
  Application code validates the name and the full argument object before
  dispatch. Types, lengths, line bounds, allowed fields and required fields are
  enforced. Numeric strings and booleans are rejected as line numbers.
- Each review gets a read-only copy of its authorized snapshot. Exact paths
  must match a key in that snapshot. Directory and glob filters operate on the
  same keys. Requests cannot select a repository, commit, host path or URL.
  Set `COBRA_REPO=owner/repository` to enforce the repository identity at HTTP
  ingress. The authenticated publisher is trusted to supply the matching diff,
  commit and snapshot. The host does not independently fetch or attest Git
  objects for arbitrary API requests.
- Path lookups use literal Git-relative strings. They reject absolute and
  traversal components, drive prefixes, backslashes, percent escapes,
  control characters and ambiguous Unicode spellings. The snapshot builder
  resolves the supplied revisions to commits and reads regular blobs by
  object ID. It skips symlinks and submodules. Git replacement objects and
  lazy fetching are disabled. Tools do not resolve symlinks on disk, run
  shell commands, fetch network data, or mutate repositories.
- Both the builder and the host deny known sensitive paths, including private
  environment files, credential directories and private-key filenames. Named
  environment templates are allowed for placeholders. This path policy is
  not a content scanner. An allowed file, the supplied PR diff, or dependency
  context may contain sensitive text. Keep real credentials out of submitted
  content and retain secret scanning.
- Tool output is capped at 4,000 characters per result and 12,000 characters
  across the default review loop. The snapshot has separate file and character
  limits. Rejected and repeated calls consume the call budget. Truncation or
  budget exhaustion is captured as incomplete review evidence where applicable.
- Denials return structured codes such as `unknown_tool`,
  `invalid_arguments` and `path_denied`. Existing trace and monitor events
  use fixed tool labels and reason codes. Rejected arguments and arbitrary
  tool names are omitted, and search text is redacted from the trace.
  Application code owns these restrictions even if reviewed content tells the
  model to act differently.

## Mandatory merge policy

`cobra-policy` is a commit status on the exact pull request head SHA and runs
independently of `COBRA_AUTO_MERGE`. GitHub enforces it on normal merges once
an administrator makes it required.

| Verdict | GitHub status | Meaning |
| --- | --- | --- |
| PASS | success | The captured head and base passed the configured checks with a complete review and a consistent low-risk approval recommendation. |
| BLOCK | failure | A deterministic check verified a blocking defect or policy violation. |
| NEEDS_HUMAN_REVIEW | error | Evidence was incomplete, invalid or stale, or a serious model finding needs verification. |

The workflow publishes pending first. Final publication requires a completed
review, a valid verdict and matching captured, analyzed and current head and
base SHAs. A missing output, stale head or timeout cannot generate a new
success. If final publication fails, a successfully written pending status
remains pending.

### Review integrity and publication

The host adds `review_integrity` to structured policy reviews. It contains a
`state` and a list of stable reason codes. A queued execution can succeed and
still return a review that requires human inspection.

| State | Meaning |
| --- | --- |
| `complete` | The host validated the review and had the required inputs and a confirmed model stop. This state alone grants no merge authorization. |
| `degraded` | Usable review text or findings remain, but coverage, execution, schema fields, or recommendations were incomplete or inconsistent. |
| `invalid` | The structured model output or backend response was unusable, such as empty or malformed JSON, a duplicate key, or a non-finite number. |
| `failed` | The backend or model did not complete the review, for example during transport failure, cancellation, or timeout. |

Model fields cannot supply this attestation. Duplicate keys, non-finite numbers
and unexpected top-level fields invalidate the response. Individual findings
with unsupported fields, severities, confidence, file paths or line references
are discarded. Other valid findings are retained. If multiple findings target
the same coordinate, the host keeps the most severe and degrades the review.
A recovered or truncated model turn, omitted dependency or snapshot context,
and rejected, skipped or truncated tool work all withhold authorization.

GitHub review publication uses a `COMMENT` tied to the captured head.
Degraded or unverifiable results are labeled for human review. The publisher
validates coordinates again against the captured diff. Any finding it would
discard also prevents a mandatory PASS and auto-merge. Both decisions require
explicit complete integrity with no reasons and a true completion flag.
Missing integrity on an older host cannot authorize merging. Invalid or
failed jobs are represented as human-review holds by the Actions client.
An oversized diff is held before contacting the host.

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
  recognized review and context limits prevent a pass. Diff paths and added
  and removed line counts must match the PR metadata. PASS covers the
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
same head. Cobra rechecks the head, base and PR eligibility before requesting
auto-merge. `--match-head-commit` pins the head. Strict up-to-date branch
protection is required to cover base changes after the request is queued.

When validation drops an invalid or duplicate finding, it makes the mandatory
review incomplete and downgrades an optional `approve` recommendation to
`needs_human_review`. The optional gate summary reports snapshot availability
and file lines returned in the tool trace. Those counts describe context
coverage. They cannot verify the model's analysis.

Missing or unsupported recommendations and risk ratings prevent authorization.
A recommendation of `approve` conflicts with any high or critical finding
or a risk above low. Such conflicts cannot produce a PASS or auto-merge
request. The legacy review response shape is retained for clients that omit
`policy_review: true`. Request `report_change_risk: true` as well when
evaluating merge authorization.
