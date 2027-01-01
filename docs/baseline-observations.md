# Observing a project branch

M21A gives the local operator a read-only view of a branch on an explicitly
selected bare Git repository. Use it when that repository is the authority
for the branch. A mirror describes only what reached the mirror. MGB cannot
prove that a mirror is current with a hosted service.

## Compare two revisions

Choose an existing project, a complete bare repository on the controller
and an exact commit to compare against. The repository must contain the
comparison commit. Supply its full lowercase object ID. For example, use
the source revision pinned to a plan.

```sh
magic-glass-box --db "$db" project observe "$project" \
  --source "$absolute_bare_repository" --baseline "$source_revision"
magic-glass-box --db "$db" project observations "$project" --limit 10
```

The project context selects the branch through `default_branch`. Both
`main` and `refs/heads/main` select `refs/heads/main`. The observer never
substitutes HEAD, a remote-tracking ref or a worker checkout. It reads the tip
once and pins all later object reads to exact IDs. It does not fetch, run
hooks, read changed files into a workspace or invoke a package manager.

The only write is to local control-plane state. An observation cannot
admit a baseline, approve work, stale a plan or change a run. Supply the
comparison pin on every call. [Admission](#decide-on-a-baseline) is a
separate operator decision. No worker capability is added here.

## Read the result

Each completed call appends one observation, including repeat reads and
unavailable results. Use `sequence` for ordering. History returns the newest
20 by default and accepts a limit from 1 through 500. Each row identifies
the project, context version, branch, source and observation time.
`source_id` is `local-git:` followed by the SHA-256 digest of the absolute
path as UTF-8. Use the same path for successive observations. Moving a
repository starts a separate history. Replacing one at the same path
continues that history.

- `baseline` carries the requested head and its tree when resolved.
- `remote` carries the observed head and tree, or null if unavailable.
- `previous_remote` is the last verified comparison point for this project,
  source and branch. A partial read leaves that point intact.

| Classification | Meaning |
| --- | --- |
| `in_sync` | The observed commit equals the comparison commit. |
| `remote_ahead` | The comparison commit is an ancestor of the observed tip. |
| `local_ahead` | The observed tip is an ancestor of the comparison commit. |
| `diverged` | Neither commit is an ancestor of the other. |
| `rewritten` | The tip changed and the last verified comparison point is no longer its ancestor. This takes precedence over the comparison result. |
| `unknown` | The observer could not establish the required facts. |

A rewrite describes a transition. A later read of the same tip compares it
with the supplied pin again. The earlier rewrite stays in history. Equal
trees alone cannot establish equal commits. A change between two polls
that returns to the same tip is invisible to this observer.

A successful command can report `unknown`. Inspect `unavailable` for the
stage (`source`, `remote`, `baseline`, `history` or `object_format`). It is null for a conclusive
result. For example, a shallow source cannot establish complete ancestry.
After pruning, MGB requires both confirmation that the prior tip is absent
and a successful walk of the new tip's entire history to establish a rewrite.
Git returns counts, so the output size stays small even on long branches.
An incomplete walk or expired deadline leaves the result `unknown`. Restore
missing history before retrying. If the comparison commit itself is gone,
supply an available comparison commit.

If the repository at this path switches between SHA-1 and SHA-256, supply
a comparison commit in the new format. The first read that verifies both
current revisions records `unknown` with `object_format` and retains both
the old and new tips. Their ancestry cannot be compared. Subsequent reads
compare against the verified new tip, even across a restart. This event
never admits the new repository or baseline.

Raw Git errors stay out of observations. Invalid operator input fails
before the observation is appended.

If the context or stream advances during Git I/O, the late result is refused.
Repeat the command against the current project context. No database write
lock is held while Git runs.

## Decide on a baseline

M21B records which observed head and tree the project accepts. It does
not change the repository, pull into a workspace, revise the project
context or start work. [Admission affects planning and dispatch](#after-admission).
It also affects [review and landing](#review-and-landing).

Run `magic-glass-box --db "$db" init` to migrate an existing database.
No existing project starts with an admitted baseline. Only the trusted
local operator CLI configures grants. As with planning authority, handles
attribute operator actions to local users. They provide no independent
proof of human presence. Never give workers access to the operator CLI.

Inspect the user's current authority. Grant using the returned version
(`0` for a first grant). A plan disposition grant alone does not qualify.

```sh
magic-glass-box --db "$db" project baseline-authority "$project" --user "$owner"
magic-glass-box --db "$db" project baseline-authority "$project" --user "$owner" \
  --grant --expected-version "$version" --changed-by "$operator"
```

Use `--revoke` with the current version to withdraw the permission. The
controller checks the active user and project, and the exact grant version,
again when recording a decision. Revocation leaves past decisions intact.

A grant or revocation names a project generation as well as a version.
The original generation is 1. Omitting `--generation` always means 1,
including on retry. For a successor, inspect the generation with
`project recovery-authority "$project" --user "$owner"` and pass that
reviewed number explicitly to `project baseline-authority` or
`capability bind`. A stale request cannot grant permissions to a new
generation just because its version has restarted. Confirming a recovery
plan alone keeps the original generation in place.

Take `sequence` from the newest observation of this source and branch.
If it is incomplete or belongs to an earlier context, repair the source
and observe again. An older complete observation cannot replace it.
Read the preview before deciding.

```sh
magic-glass-box --db "$db" project baseline-preview "$project" \
  --source "$absolute_bare_repository" --observation "$sequence" --recorded-by "$owner"
```

Check the project and context, source ID, ref, observation time, `prior`,
`proposed`, `delta` and `effects`. The proposed pair comes from
`observation.remote`. The classification compares the operator's supplied
pin with that tip. Even `in_sync` can have a nonempty delta against the
**admitted** pair. On first admission, `prior`, `delta.before` and
`delta.paths` are null. An empty paths array means two trees compared equal.

Use the reviewed `preview_sha256` to choose `admit` or `decline`. Declining
records the choice and keeps the previous baseline. Leaving a preview
without submitting records no decision.

```sh
magic-glass-box --db "$db" project baseline-decide "$project" \
  --source "$absolute_bare_repository" --observation "$sequence" --recorded-by "$owner" \
  --decision admit --preview-sha256 "$preview_sha256"
magic-glass-box --db "$db" project baseline "$project"
```

The last command returns the admitted record and the newest 20 decisions.
After a lost reply, check that history before trying again. Either decision
consumes the preview. For a new decision, read a fresh preview.

For an ordinary preview the digest covers the canonical JSON preview
excluding the digest itself. For paged review it covers the full comparison
described below.
Confirmation rebuilds the comparison outside the database write lock and
checks the selected local ref again. A changed tip, unavailable comparison,
newer observation in this stream, different context, competing decision
or changed grant requires fresh review. A failed check records no decision.
There is no lock on the Git branch. Movement after the final read needs a
new observation. A different source must contain the prior admitted pair
to make a comparison. There is no automatic reset after a rewrite or
object format change.

### After admission

Suppose a plan was approved at A and the observer finds B. Observing B,
declining it or losing access to the source leaves A in force. Admission
requires a fresh comparison. Dispatch checks the durable decision locally.
It never assumes the remote branch still points at the admitted commit.

Once B is admitted, inspect `planning show` for `selected_baseline`,
`admitted_baseline`, `source_revision`, `stale_reasons` and
`approval_effective`. The selection retains its original context and source.
A plan can still say `approved` while `project_baseline` makes its approval
ineffective. Replaying the original request returns the original record.
Use a new selection key, the current context and B's full commit ID to
[plan again](work-planning.md#select-work). Check any outstanding landing
before [retiring a blocked workflow](workflow-templates.md#implementation-admission).

Returning from A to B to A requires a fresh selection. Repeating the
same admission without an intervening change preserves the existing one.
The first admission can confirm an existing source if the commit matches.
A recovered project's first pin comes from its activation receipt. Before
any baseline exists the original source-selection rules apply.

The controller checks queued work at attempt claim and again before
launch. An ordinary run created without a revision defaults to the admitted
commit. An explicit conflicting revision is refused. A correction or review
still uses its candidate commit and the original workflow plan.

If admission wins before claim, `run execute` reports `BaselineMismatchError`.
A change to the pinned project context yields `ProjectContextChangedError`.
The queued run keeps its source and context. The
[supervisor](supervision.md#durable-dispatcher-ledger) records the error code
and exhausts this execution action on the first refusal.
If admission wins during preparation, the controller cleans up and records
the failed attempt before reporting the mismatch. Check the current admission
and cancel stale queued work. Recreate ordinary work at the admitted commit
or select and approve a new plan for implementation.

If launch wins the race, the worker keeps its original checkout, context
and environment. An independent review or correction already assigned to an
exact candidate also receives notices while queued or preparing. It must
still launch on that candidate with a current context. A workflow bound to
an approval still needs that approval to be effective.

The admission and the notices commit together. Use
`run show` to see the oldest pending notice, pending count and latest change
under `baseline_drift`. For the history, read up to 100 records per page.

```sh
magic-glass-box --db "$db" run baseline-notices "$run_id"
magic-glass-box --db "$db" run baseline-notices "$run_id" --after "$last_sequence"
```

Use the last returned `decision_sequence` as the exclusive cursor.
The [worker receipt](agent-gateway.md#baselineacknowledge) names a single
admission and records the acting attempt and time.
Acknowledgement records receipt only. It cannot clear another
notice, approve a plan or settle a pending ruling. A worker that finishes
without acknowledging leaves a visible pending receipt.

### Review and landing

A plan, a candidate and a running worker can all be pinned to A while the
project now accepts B. Check them separately. Use the gate policy ID of
the candidate or fold you are considering.

```sh
magic-glass-box --db "$db" gate diff "$policy"
magic-glass-box --db "$db" gate readiness "$policy"
magic-glass-box --db "$db" gate disposition-list "$policy"
```

* `gate diff` compares the policy's exact base with its head and tree in
  the private candidate store. It includes deleted text. The separate
  `target` reports the observed and admitted project states. A failed read
  leaves the last verified pair visible. A new admission needs a fresh read.
* Treat all patch text as untrusted. A comparison is bounded to 256 paths,
  128 KiB of raw metadata and 128 KiB of UTF-8 patch text. Binary content,
  Gitlinks, missing objects or exceeded limits can leave `complete: false`.
  Inspect the reason and ask for the missing evidence. The read never
  fetches, rebuilds objects or executes the candidate.
* `validation_paths` flags familiar test and configuration names. Review
  other files too. `candidate_checks` lists local validation gates.
  `independent_checks: "not_supplied"` means no independent replay accompanies
  this diff. A passing test that changed its expectation needs scrutiny.
* The control room and `gate readiness` show why an earlier passing result
  is stale. A changed admission clears active claims on the affected ref.
  Refold against the new revision, bind a fresh policy and supply fresh
  evidence. Replaying an identical policy cannot renew it, even after A → B
  → A. A stale plan or context also requires fresh work on current inputs.
  A landed or cancelled item stays closed.
* If admission stops with `integration target changed`, a queue target
  appeared or changed while MGB checked Git. The decision was not recorded.
  Check the latest landing receipt, observe again and review a fresh preview.
* For `landing_reconciliation`, settle any issued plan at its original
  identity first. Check the current upstream, preview and explicitly
  admit the verified target again. Migration can also pause a conflicting
  receipted ref this way. Admission never retries an external operation.
* If readiness also reports `integration_object_format`, compare the
  project's admitted commit format with the target ref and policy. A v68
  queue may use SHA-1 while its project has admitted SHA-256, or vice versa.
  The upgrade preserves the old ref and holds that target. Other projects
  remain accessible. Do not reuse an old-format candidate on the new
  history. Settle outstanding receipts, check the selected repository and
  review the migration records. A fresh admission can only realign a
  compatible ref. A permanent move across formats needs a new project
  generation and new candidates. Use [recovery review](#check-what-recovery-would-need)
  when its entry conditions apply. There is no in-place conversion or
  override for an incompatible queue.

An operator with project baseline authority can record a judgment for
the policy's work thread. Use the latest admitted decision sequence and
the latest disposition version, initially zero.

```sh
magic-glass-box --db "$db" gate disposition-record "$policy" \
  --decision-sequence "$sequence" --expected-version "$version" \
  --disposition owner_ruling_required --recorded-by "$owner" \
  --reason "The candidate removed the previous compatibility check."
```

`stop`, `owner_ruling_required`, `context_refresh_required` and
`candidate_refresh_required` hold landing. Record a new decision when
the concern has been addressed. `unaffected` lifts only this hold.
All other plan, review, owner and landing requirements still apply.
The worker's acknowledgement cannot clear any hold.

### Amend the project context

An upstream change can justify editing the project charter. Supply a JSON
object containing a replacement `purpose`, `instructions` array or both.
Repository, tooling and command settings cannot be changed through this path.

```sh
magic-glass-box --db "$db" project baseline-propose "$project" \
  --decision-sequence "$sequence" --context-version-id "$context" \
  --amendment amendment.json --recorded-by "$owner" \
  --reason "Document the new compatibility contract."
magic-glass-box --db "$db" project baseline-amendments "$project" \
  --proposal-sha256 "$digest"
magic-glass-box --db "$db" project baseline-resolve "$project" \
  --proposal-sha256 "$digest" --decision accept --recorded-by "$owner" \
  --reason "Checked this wording against the admitted code."
```

Inspect the proposed context, source context ID and admitted pair before
choosing `accept` or `decline`. Omit the digest on the list command to read
the latest 20 proposals. An intervening admission or edit requires a new
proposal. Acceptance creates a new context revision and stales dependent
work. Declining preserves the original context. Neither edits a checkout.

### Reproduce the exit proof

Run from the repository root with the development environment installed.
The first command uses local Git and SQLite. The second requires a locally
available Python image pinned by its full `sha256:` image ID.

```sh
PYTHONPATH=src:. .venv/bin/python -m unittest tests.test_baseline \
  tests.test_baseline_delta tests.test_baseline_admission \
  tests.test_baseline_dispatch tests.test_baseline_exit \
  tests.test_baseline_amendment tests.test_baseline_landing \
  tests.test_candidate_comparison tests.test_live_baseline_review
PYTHONPATH=src:. .venv/bin/python scripts/check_live_baseline_review.py \
  --image-id "$image_id"
```

The replay forks a single approved state. Both copies see a new requirement
for library v2 alongside a lock still naming v1.4. Only one admits the
advance. Both restart with the branch unavailable. Compare the selection,
worker, review and queue with the project record. The lock describes a
resolution. It cannot prove what an existing container has installed.

The Docker fixture checks a known two-file example in three separate
networkless, read-only workspaces. The base passes its test. The candidate
passes its edited expectation. The original test must then fail against
the candidate specifically on v2 versus v1. Missing or incompatible checks
cannot prove that difference. The fixture produces a report for human
review and never records a gate verdict.


### Plan for a large comparison

Estimate the net change since the last admission before assigning work.
Supply both counts. The byte count includes Git's raw headers, object IDs,
paths and NUL delimiters. File contents and lines changed do not count.

```sh
magic-glass-box --db "$db" project baseline "$project" \
  --estimated-paths 240 --estimated-raw-bytes 36000
```

This read-only estimate returns `basis: estimate` and the current admitted
pair, or null before first admission. MGB accepts your figures as supplied.
After admission, candidate creation and retrieval, integration refolds and
manual or provider landing issuance return a separate `comparison_capacity`
advisory. With `basis: measured`, check the admitted and proposed pins.
The comparison uses their exact trees. For two 140-path changes, a refold
with 40 shared paths could yield 240 paths, while disjoint edits could yield
280. Reverted edits drop out. Check again after a change of base.

| Status | What to do |
| --- | --- |
| `fits` | Both figures are below 80% of one page. |
| `near_limit` | At least 205 paths or 104,858 bytes. Check remaining room before adding work. |
| `paged` | More than 256 paths or 128 KiB. Plan a paged review or split the work. |
| `exceeds_budget` | More than 4,096 paths or 2 MiB. Reduce the net change before admission. |
| `unavailable` | Verify the admitted and proposed objects and restore missing evidence. |

`remaining_paths` and `remaining_bytes` describe room on one page.
Initial creation, refold and successful landing issuance can restore a
missing admitted commit from the project's local repository into its private
Git cache. Showing or retrying a candidate measures from the cache alone.
If measurement fails or stops at the total limit,
`basis: incomplete` reports no remaining room figures. The controller logs
a warning for every status except `fits`. These point-in-time signals grant
no authority. They do not split work, block a landing or update the baseline.

### Review a comparison in pages

After first admission, start with `first`. Read the page, then repeat this
command with `cursor` set to the returned `page.next` until that value is null.

```sh
cursor=first
magic-glass-box --db "$db" project baseline-preview "$project" \
  --source "$absolute_bare_repository" --observation "$sequence" \
  --recorded-by "$owner" --page "$cursor"
```

Check `page.number`, `page.count`, `delta.paths` and the whole comparison's
`delta.capacity`. Each call validates all pages against the same inputs.
Only the final page returns `preview_sha256`. Keep the **input cursor** used
to get that page, even if it was `first`. Use it and the final digest to
admit or decline.

```sh
magic-glass-box --db "$db" project baseline-decide "$project" \
  --source "$absolute_bare_repository" --observation "$sequence" \
  --recorded-by "$owner" --page "$cursor" \
  --decision admit --preview-sha256 "$preview_sha256"
```

The digest binds all ordered pages, both revisions, metadata and the usual
decision inputs. A continuation identifies a page in that exact preview.
It cannot establish that a human read it. If the comparison changes, restart
the review from page one with current evidence. MGB saves the complete
comparison on decision. History shows the last page by default. To retrieve
any saved page without contacting Git, use the **decision** sequence and
a one-based page number.

```sh
magic-glass-box --db "$db" project baseline "$project" \
  --decision-sequence "$decision_sequence" --page 1
```

### When the comparison cannot be made

The last admission stays in force. If the comparison timed out, retry
the preview. For a missing or changed branch, confirm the intended ref,
observe it again and review a fresh preview. Check the selected bare
source if the proposed revision or its metadata cannot be verified.

For a prior admission error, inspect `project baseline` to find the last
admitted head and tree.
Check that the selected repository contains that pair as well as the new
one. If a rewrite or pruning removed the old objects, restore them from
a trusted archive into a complete bare copy and verify both pairs. Observe
the intended branch there and review the source change and delta afresh.
Supplying a different comparison pin to `observe` cannot repair missing
admission evidence.

A path limit error means the change list is too long. A Git output limit
error means a bounded read exceeded its byte budget. Check the size of
the raw diff and any Git diagnostics locally. If the diff exceeds one page,
retry with `--page first`. If the aggregate limit is exceeded, a later tip
may fit if the net change shrinks. Otherwise admission stays blocked. If the old
objects are irretrievable or use another object format, the comparison can
remain impossible indefinitely. Preserve the record and escalate to the
project owner. There is no reset or override.

### Check what recovery would need

**A preview leaves the project as it is.** A recovery preview lets a maintainer
inspect the gap in the evidence. It leaves the last admission, work, budget
and permissions alone. It cannot archive a project, start a successor,
approve a replacement or start work. It does not freeze other activity.

First try to restore the old commit and tree. If that fails, record a
fresh observation in the selected complete bare repository. When the old
commit is unavailable, use the full proposed tip ID for the observation's
`--baseline`. This checks the new tip against itself. Even an `in_sync`
result here says nothing about the difference from the last admission.

Recovery has a separate permission for each project generation. The same
person may hold both baseline and recovery permissions. The trusted local
operator administers grants. Handles provide attribution only. Inspect
the current generation and version before changing a grant. For example,
for a first grant in generation 1, use the following commands.

```sh
magic-glass-box --db "$db" project recovery-authority "$project" --user "$reviewer"
magic-glass-box --db "$db" project recovery-authority "$project" --user "$reviewer" \
  --grant --generation 1 --expected-version 0 --changed-by "$operator"
magic-glass-box --db "$db" project recovery-preview "$project" \
  --generation 1 --recorded-by "$reviewer" --source "$absolute_bare_repository" \
  --observation "$sequence" --reason "Rebuilt mirror after disk loss" \
  --restoration-attempts "Checked both archive copies for the admitted head"
```

Use `--revoke` with the current version and generation to remove access.
Grant changes are durable. The preview and both notes are returned to the
caller only. Each note must have non-whitespace text and fit in 2,048 UTF-8
bytes. Use your actual findings and leave secrets out of command arguments.

Check the prior and proposed commit and tree, branch, source, observation,
authority and proposed static metadata. The report distinguishes two cases.

| Evidence gap | What the maintainer still needs to check |
| --- | --- |
| `admitted_commit_unavailable` | Git could not find the old commit in this source. A separate object lookup confirmed its absence. Check other trusted copies before concluding it was lost. |
| `object_format_changed` | The old and new repositories use different object ID formats. Check the migration records for the relationship between the two histories. |

The report cannot establish that the new code preserves previous work.
The notes are operator statements. The `recovery_preview_sha256` identifies
the exact report and has no decision authority. A timeout, an oversized
change, damaged object or missing tree with the previous commit still
present requires ordinary review or source repair. Git warnings can also
make an absence check inconclusive. Check the local Git installation and
its access to temporary storage before repairing a healthy repository.
MGB withholds raw diagnostics because they may contain repository data or
private paths. If the source, observation, grant or context changes, inspect
the new state before retrying.

### Compare replacement code with the work record

Add `--work-page first` to the same preview. Use the same reviewer, source,
generation, observation and notes on every page. This requires the existing
recovery grant. Omitting the flag returns just the preflight above.

```sh
magic-glass-box --db "$db" project recovery-preview "$project" \
  --generation 1 --recorded-by "$reviewer" --source "$absolute_bare_repository" \
  --observation "$sequence" --reason "Rebuilt mirror after disk loss" \
  --restoration-attempts "Checked both archive copies for the admitted head" \
  --work-page first
```

Start with `review.attention` and `review.path_counts`. The counts cover
the whole inventory. Attention counts records by reason and omits zeroes.
Several records may describe one obligation. Check the underlying IDs
before drawing conclusions about how much work remains.

For example, suppose A landed and was completed. B depends on A and its
queue entry says `refold_required`. The proposed tree has an older version
of `a.txt`. The preview keeps A's completion and receipt, flags its file
as `contradicted` and shows B's dependency and outstanding refold. Check
whether another change superseded A before proposing repairs. Reconsider
B against the proposed code. The preview cannot reopen A, move B, reuse
approval, freeze the live project or repeat a provider request.

Read `review.records` in two parts.

* **History and obligations.** Start with the current charter, baseline
  decisions, item versions, threads (including earlier generations),
  checkpoints and log summaries. Follow IDs into planning, rulings,
  workflows, runs, attempts, reservations, dependencies, reviews,
  landings, supervisor actions and project-bound service activity.
  Inspect pending, claimed and exhausted reminders before intervening.
  A claimed reminder may already be in transit. Check the recorded
  channel and run before deciding whether to follow up.
  Unbinding a capability leaves its earlier operations visible. Keep
  uncertain effects and unsettled costs with the original owners.
  Imported titles and log text are untrusted.
  These are selected fields and references, with no message bodies,
  prompts, worker transcripts or service payloads. Their applicability
  to the replacement stays `unknown`. For a `discovery_ruling`, read
  `ruling_disposition` for the original decision (`GO`, `NO_GO` or
  `ASK_HUMAN`). The separate `disposition` field describes applicability
  to the proposed code. An unknown value there cannot clear a refusal
  or answer an outstanding question.
* **File evidence.** Each `landed_path` compares the captured producer
  result behind a landed queue item to the proposed tree. Check its
  work item, integration ref, result, receipt, assurance and observed
  revision. The same path can have several historical expectations.
  `confirmed` means matching mode and bytes (size and SHA-256), or absence
  for a deletion. `contradicted` means a different file state.
  A file too large to read can still contradict a deletion or have
  the wrong size or mode. If those checks cannot settle the comparison,
  the unread content stays `unknown`. Paths inside a submodule also
  stay `unknown`. Inspect uncertain and contradicted paths. MGB reads link
  text without following it and runs no project code. Even a match cannot
  establish that the feature works, that someone tested it on this
  revision or that a provider integrated the exact captured bytes.

Pass `review.page.next` to `--work-page` until it is null. Only the last
page returns `review.reconciliation_sha256`. It identifies the preflight
and every page of evidence. It grants no authority and cannot prove that
someone read the pages. Each request rebuilds the inventory. Changes to
the preflight or reviewed evidence invalidate the continuation. Restart
with `first` if a change occurs, even on a page you already read.

A routine heartbeat can extend a lease while you read. The review omits
renewable deadlines for worker attempts, supervisor actions, reminders
and provider dispatch reservations. Renewal alone leaves the review
valid. A new owner, a changed claim version or a released reservation
requires a fresh review. Use the live ownership records for expiry
decisions. A review cannot tell you that a worker has stopped.

Each records array fits 64 records and 128 KiB. All arrays together
fit 4,096 records and 4 MiB. These limits count UTF-8 bytes of compact
canonical JSON including commas and brackets. CLI indentation, the
summary and the enclosing report add to the printed size.

MGB checks a tree listing of at
most 100,000 entries and 32 MiB, then reads up to 128 distinct blobs
and 8 MiB total in path order, reusing identical blobs. A failed read,
malformed listing or oversized inventory stops the work review. Check
the mirror or escalate the limit to the owner. A successful preflight
alone cannot substitute for the missing evidence.

### Freeze starts and publication

A recovery freeze gives a maintainer time to settle work on the current
project. Use it only when prepared to pause automatic work. A preview alone
changes nothing. The freeze uses the same recovery permission, generation,
reviewer, observation, source and notes as the completed review. Pass the
**input** to its last page (`first` for one page) and that page's
`review.reconciliation_sha256`.

```sh
magic-glass-box --db "$db" project recovery-freeze "$project" \
  --generation 1 --recorded-by "$reviewer" --source "$absolute_bare_repository" \
  --observation "$observation" --reason "$reason" \
  --restoration-attempts "$attempts" --work-page "$last_page_input" \
  --reconciliation-sha256 "$reviewed_digest"

magic-glass-box --db "$db" project recovery-status "$project" \
  --generation 1 --recorded-by "$reviewer"
```

MGB rebuilds the comparison, rechecks the Git tip and evidence gap, then
serializes its final permission and work check with starts and dispatches.
If anything reviewed has changed, restart the review at `first`. Git can
change independently of SQLite. The freeze records the verified proposal
and grants no permission to adopt it. The event's nested `preview` preserves
what the operator inspected **before** the freeze. The top-level `frozen`
and `version` describe the decision. If the command was interrupted, check
status before retrying.

| While frozen | What to do |
| --- | --- |
| New runs, retries, prepared launches, planning, workflow, discovery and advisory starts, new assignments and claims wait. | Let running workers finish on their original pins, or cancel them explicitly. Expired ownership can still be reconciled. |
| Automatic launches, advancement, quota wake-ups and new reminder claims wait. | Keep the supervisor available for cleanup. Inspect open questions and pending actions. Other projects can run. |
| New integration queue entries, claims, manual landing plans, nonce replacements, provider landings, project-bound service requests and invocations are blocked. | Record receipts from earlier operations. For uncertain effects use reconciliation only. Never send a replacement to discover whether the first request succeeded. |
| The admitted baseline cannot change. | Keep observing and reviewing. An ordinary baseline decision requires reopening the project first. |

An already authorized worker or network request can still start physically
after the recorded decision. Treat it as in flight. A freeze cannot retract
a command already given to a human, stop independent Git activity, or
control a service operation with no project binding. Existing workers
retain their inference grants and budget limits. Recording results,
answering questions, updating the work log and reconciling earlier requests
can change the work inventory. Repeat the work review before any later
decision.

While frozen, `recovery-status` reads `settlement` from the current database
without contacting Git, a worker or a provider. It counts outstanding work
in the review's database categories, plus active attempts, claimed
assignments and claimed supervisor actions. One operation can have several
records. For these counts, a missing category means zero.

**File comparisons are unavailable offline.** Status always omits
`inspect_paths`, even when landed files contradict the proposed tree.
Repeat the paged work review to inspect those files. A null `settlement`
means the inventory exceeded a review limit and all counts are unavailable.
The freeze version remains available. Even an empty summary cannot
authorize a successor.

### Reconcile the shared Krab project

A freeze stops new managed Krab writes and preserves earlier requests.
It cannot stop other participants on the same Krab project. For a fresh
observation, use an operator with recovery authority and an authenticated
Krab coordinator or admin on the registered instance.

```console
magic-glass-box --db "$db" project recovery-krab "$project" \
  --generation 1 --recorded-by "$reviewer" --krab-handle "$coordinator"
```

This reads issue and pull request claims before and after reading activity
to an empty page. It records a local observation only. The limits are
4,096 claims across both lists and 64 activity pages of up to 100 events,
including the final empty page. Incomplete reads or conflicting assignments
fail without replacing the last observation. Krab can change assignments
without advancing the message cursor.

Check the sequence, digest, actor, claim and event counts and cursor.
A null `krab_inventory` means no observation, including for an older
offline freeze. Only a successful observation can establish an empty
inventory. Restart the work review at `first` after recording one. Work
pages recheck the observation with the same account. A change requires
a fresh observation and review, including a new plan digest.

Inspect the work review before proceeding. In particular, check the
operation state and the proposed treatment together.

| Evidence | Action |
| --- | --- |
| Krab explicitly refused a request | Retain the refusal. Once the cause is fixed, use a new key for the corrected request on the unfrozen project. |
| A verified notification is missing from the observed activity | Recheck the account, route and event. Record a new observation and repeat the review. Only a match on the exact delivery clears this discrepancy. |
| A delivery arrived after the local transition became impossible | Keep the `unlinked` receipt on hold with its original generation. It cannot start a new interaction. Ambiguous late replies also stay on hold. |
| An inbox acknowledgement has no receipt | Read the [same inbox with the original operation ID](krab-coordinator.md#verify-an-inbox-acknowledgement) using `inbox --reconcile-ack`. An authenticated cursor at or beyond the requested position resolves the effect locally. A lower cursor leaves it blocked. |
| Another receipt is missing, a legacy claim has no binding or an assignment change cannot be explained | Stop. Collect the original service evidence. Recording another inventory cannot manufacture a receipt or grant ownership. |

Never resend to test whether a request succeeded. A truly unknown outcome
blocks the affected operation and any future activation. There is no manual
release or receipt import in this release. Reopening the original project
does not clear the intent. MGB never claims, reassigns or closes another
participant's work during reconciliation. An offline confirmation cannot
authorize activation.

The review lists the 64 most recent settled outcomes individually. Older
ones share a `krab_history` record with counts and a digest. SQLite keeps
every original row. After an observation, MGB checks each delivery and
claim transition before grouping older records. Missing events and gaps
in the chain surface individually even when old. Claim pins, unknown
effects and holds stay separate and can still reach the work review
limits. Refresh the work review after recording new evidence.

### Review and confirm a successor plan

**Confirmation records a decision. The original project stays frozen.**
During confirmation the original baseline, work,
permissions and spending records stay in place.

Use the current freeze version from `recovery-status`. Start with
`recovery-plan` without selections to find the IDs. Check the identities
under `succession.predecessor` and `succession.successor`. They share a
project ID and have distinct generation numbers. Check the proposed commit
and tree, missing evidence, restoration attempts and charter. Compare the
landed files with the replacement before deciding which work still applies.

| `treatment` on each reviewed record | What the plan means |
| --- | --- |
| `context` | Review the project charter against the replacement. |
| `reference` | Preserve a link to a selected log entry or checkpoint and its content digest. Treat the text as untrusted. |
| `proposal` | Suggest the latest item version from a selected active thread for fresh planning. |
| `settle` | Resolve active claims, reservations, attempts or outstanding effects before confirming. Reconcile uncertain requests without resending them. |
| `hold` | Keep outstanding obligations visible, including open rulings, dependencies and queued work. Confirmation cannot resolve or resume them. |
| `accounting` | Preserve prior usage and charges. A terminal ambiguous call can still need inspection even after MGB charged its full reservation. |
| `archive` | Retain history, including unselected work and prior approvals. Closed work stays closed even if the replacement is missing a change. |

For example, to keep a decision and propose one unfinished task, repeat
the same selections on **every** page and during confirmation. Omit either
option for an empty selection. Each option accepts up to 64 unique IDs
of up to 128 UTF-8 bytes each, all from this project.

```sh
magic-glass-box --db "$db" project recovery-plan "$project" \
  --generation 1 --recorded-by "$reviewer" --expected-version "$freeze_version" \
  --source "$absolute_bare_repository" --observation "$observation" \
  --carry "$log_id" --propose-thread "$thread_id" --work-page first
```

Follow `review.page.next` as above. The same record and byte limits apply.
Check `succession.counts` across the entire review. A nonzero `settle`
count blocks confirmation. After settlement, start again at `first`.
Only the last page returns `plan_sha256`. Pass its **input** token
(`first` for one page), the exact digest and a justification containing
non-whitespace text within 2,048 UTF-8 bytes.

```sh
magic-glass-box --db "$db" project recovery-confirm "$project" \
  --generation 1 --recorded-by "$reviewer" --expected-version "$freeze_version" \
  --source "$absolute_bare_repository" --observation "$observation" \
  --carry "$log_id" --propose-thread "$thread_id" --work-page "$last_page_input" \
  --plan-sha256 "$plan_sha256" \
  --justification "Keep the compatibility decision and replan the unfinished import"
```

MGB checks the replacement again and records the decision only if the
operator's recovery grant, freeze, observation, inventory, selections and
previous confirmation still match. A newer observation requires a fresh
review of the same source, branch, commit and tree. To choose a different
target, abandon this freeze first. Reopening may resume work immediately.

After an interruption, check `recovery-status` for `last_confirmation`.
This receipt identifies the latest decision for the current freeze. It
remains historical if the branch moves or the work changes. To revise it,
review a fresh plan. Each confirmation preserves its own pages and reason.
The proposed successor would need fresh operational grants, plans, tests,
reviews and landing decisions. Recovery cannot reset a spending ceiling.

Use the read-only plan for repeated inspections. Each confirmed revision
permanently adds up to 4 MiB of reviewed record arrays plus its summary,
preflight and receipt to the database. There is no revision count limit or
automatic pruning. Check the latest receipt before retrying and allow for
this history when sizing storage and backups.

### Activate a confirmed successor

**Activation retires the original generation.** If you want the original
project to resume instead, [abandon the freeze](#abandon-recovery-and-reopen-the-original-project).
Confirmation and activation are separate operator decisions.

Use `project recovery-status` to inspect `last_confirmation`. Check the
freeze version, confirmation sequence, justification and plan digest.
Use the same absolute Git source as the confirmed observation. A plan
confirmed offline without a Krab inventory needs a new
[observation](#reconcile-the-shared-krab-project), review and confirmation.
Even a project with no local claims needs a verified inventory.

The activating operator may be the reviewer or another authorized user.
Read that operator's recovery grant for this generation. Pass its `version`
as `--authority-version`. Pass the freeze version as `--expected-version`.

```sh
magic-glass-box --db "$db" project recovery-authority "$project" --user "$operator"
magic-glass-box --db "$db" project recovery-activate "$project" \
  --generation 1 --recorded-by "$operator" --authority-version "$grant_version" \
  --expected-version "$freeze_version" --confirmation "$confirmation_sequence" \
  --plan-sha256 "$plan_sha256" --source "$absolute_bare_repository"
```

The controller rechecks both grants, the latest confirmation, the exact
replacement branch and revision, the evidence gap, the complete work
review and the same Krab account's assignments and activity. If the old
history is back, use ordinary admission after abandoning the freeze.
If the inventory or work changed, inspect and settle the differences and
confirm a fresh plan. A timeout without positive evidence can block
activation indefinitely. Never resend a request to test its outcome.

Git and Krab have independent histories. These reads cannot lock either
service. MGB compares the local state again under the database writer
lock, then commits the archive, successor and receipt together. A later
change outside MGB remains subject to ordinary checks at its next use.

**After a lost response**, repeat the exact command as the same active
user. If it committed, MGB returns the original receipt even if the Git
source or Krab is now unavailable. Otherwise it repeats all checks before
writing. A different request for an archived generation is refused.

The project key and Krab route stay the same. Check `successor_generation`,
`baseline` and the links in `knowledge` and `proposals`. Only the selected
active threads become fresh work items with empty threads. References
retain their original IDs and content digests. Treat their text as untrusted.
Closed work stays closed. Existing spending counts against the same project
ceiling. No old queue entry, permission, validation or approval starts work
on the successor. Issue new grants for the new generation and plan again.

### Inspect a recovery archive

Use a recovery grant on the **current** generation. For this read,
`--generation` names the **archived** generation. Start with page 1.

```sh
magic-glass-box --db "$db" project recovery-archive "$project" \
  --generation 1 --recorded-by "$operator" --page 1
```

Follow `page.count`. The command shows the activation, confirmation
and one page of the evidence as reviewed. It preserves the original
disposition of holds. Consult the original run or interaction ID for
later events. A late answer cannot release work on the successor.

### Abandon recovery and reopen the original project

If staying on the old project, first check outstanding effects and whether
queued work can safely resume. A currently authorized recovery operator can
release the exact freeze with a reason, even if the source is offline.
Use the top-level event version returned by `recovery-status`.

```sh
magic-glass-box --db "$db" project recovery-abandon "$project" \
  --generation 1 --recorded-by "$reviewer" --expected-version "$freeze_version" \
  --reason "The prior history has been restored and queued work can resume"
```

This reopens the original generation. Its existing policies can resume
eligible work immediately. The command itself sends no requests and
does not resolve any uncertain effects. Revoking a grant or restarting
the controller never releases a freeze. An earlier review cannot be reused
after a freeze and release. Abandoning a freeze preserves the original
generation and all spending. It cannot undo an activation.

## Interpret the comparison

Each changed path records status, old and new modes and object IDs. A
missing side is null. Renames appear as deletion and addition. The default
comparison and each review page allow 128 KiB of raw diff metadata and
256 paths. Paged review allows up to 2 MiB and 4,096 paths in total.
No partial comparison can become a decision.
The reader uses a shared Git deadline and never runs changed code, hooks,
external diffs, text conversions, package managers or image builds.

For each tree, MGB also reads these root files when present.

| File | Static evidence |
| --- | --- |
| `pyproject.toml` | Declared Python constraint, direct dependencies and optional groups. Simple Python version conditions remain unevaluated. |
| `uv.lock` | Package names and versions in the lock. Multiple versions can coexist. |
| `.python-version` | A plain numeric Python version. |
| `Dockerfile` | Literal references on simple `FROM image [AS stage]` lines, including SHA-256 pins. Earlier stage aliases are excluded. A continuation, heredoc or unsupported FROM syntax marks the file unavailable. |

Each entry carries its Git object ID. Nonregular files, files over 512 KiB
and unsupported declarations are labelled `unavailable`. Lists allow at
most 512 entries, optional groups at most 32 and individual fields at most
160 characters. Dynamic requirements, direct URLs and complex syntax can
leave a file unsupported. Other files appear only as changed paths. Missing
metadata cannot establish that dependencies are unchanged. Inspect any gaps
before deciding. Repository text is untrusted. The operation stores no raw
file bodies. `runtime: unmeasured` means the actual installed versions,
interpreter and image still require independent execution evidence.
