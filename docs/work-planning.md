# Work planning

Select an imported work item, inspect the planner's proposal, then record a
human decision on that exact revision. Approval permits a separate
[implementation start](workflow-templates.md#implementation-admission).
The candidate still needs its own review, validation and landing authority.

## Select work

Use an active project with a saved implementation configuration. Its planner
profile must use the project's Krab instance, a read-only workspace,
`gateway_only` networking and the `run.describe`, `planning.readiness.submit`
and `planning.plan.submit` capabilities. The selector and decision maker need
their respective project-local grants. Grant administration remains internal.
Handles identify local users for permission checks and attribution. Anyone
controlling the local CLI or private browser session is a trusted operator.

Use `control-room show` to find the project's `context_version_id`. Read the
item and configuration before selecting. The item supplies `work_item_version_id`,
`work_thread.generation` and `work_thread.version`. Use a full source commit ID.
The following examples assume shell variables set from the reviewed inputs.

```sh
magic-glass-box --db "$db" work-item show "$item"
magic-glass-box --db "$db" workflow config-show default --project "$project"
magic-glass-box --db "$db" planning select default \
  --project "$project" --work-item "$item" --planner "$planner" \
  --source-revision "$commit" --selected-by "$selector" \
  --expected-configuration-version "$config_version" \
  --expected-context-version "$context_id" --expected-work-item-version "$item_version_id" \
  --expected-thread-generation "$generation" --expected-thread-version "$thread_version" \
  --idempotency-key "$selection_key"
```

If the project has an [admitted baseline](baseline-observations.md#after-admission),
use its exact commit for `--source-revision`. A later change requires a new
selection and approval. The current selection and its original decision
remain readable.

Save the returned selection `id`. Reuse the same key and arguments for a retry.
The supervisor advances the saved selection and schedules the planner.
Selection itself creates no producer. A planner returning `needs_refinement`
must finish successfully before the selector acts. Read
`readiness.assessment.missing_information`, import the corrected item under the
same source and external ID, then select the new version with a new key.

## Review a proposal

```sh
magic-glass-box --db "$db" planning list --project "$project" --state planned --limit 20
magic-glass-box --db "$db" planning show "$selection"
```

The list defaults to 100 entries and accepts 1 through 100. Omit `--state` to
see every state. The [control room](control-room.md) and list omit artifact
text. The detail command returns readiness, plans, feedback, rulings, runs and
events. Treat planner text as untrusted. CLI JSON escapes terminal controls,
bidirectional formatting marks and Unicode line separators. Parsing the JSON
restores the original text, so review the escaped output before passing it
through tools that render those characters literally.

Check `responsibility.next_action`
for `disposition_current_plan`, then review `current_plan.plan` against the
brief and charter. Keep the selection `version`, `plan_id` and `plan_sha256`
from that read. The selection's own `content_sha256` identifies a different
object.

Write a [decision document](../schemas/work-plan-disposition-v1.schema.json).
For [changes requested](../examples/work-plan-disposition.json), include
at least one actionable detail. For approval use `"decision": "approved"`
and a nonblank summary. An empty details array is allowed for approval.
The runtime enforces 8,192 UTF-8 bytes for the summary, up to 32 distinct
nonblank details of 2,048 bytes each and 24 KiB for the canonical document.
The [browser form](control-room.md) also has a 16 KiB limit after URL
encoding. A valid decision can exceed that transport limit. Use the CLI
with the same selection version, plan ID and digest for large decisions.
Each JSON array entry is one detail, including any embedded newlines.

```sh
magic-glass-box --db "$db" planning disposition "$selection" \
  --plan "$plan_id" --plan-sha256 "$plan_sha256" --expected-version "$version" \
  --recorded-by "$owner" --spec "$decision_file"
```

The planner cannot review its own proposal. A refusal leaves the prior state
intact. Reload and inspect the current record before trying again. A correction
carries the prior plan and feedback into the next planner run. Review the new
revision afresh. At the correction ceiling, wait for `resolve_ruling` and read
the latest version before deciding.

```sh
magic-glass-box --db "$db" planning resolve-ruling "$selection" \
  --decision "$decision" --reason "$reason" --expected-version "$version" \
  --resolved-by "$owner"
```

Use `continue` for one final correction on current inputs, `replan` for a
materially revised selection, or `cancel` to stop. Stale pins or a spent
extension rule out `continue`. Check `approval_effective` and `stale_reasons`
before starting implementation. A recorded approval can remain in the
history after it ceases to authorize a new start.

## Local Docker proof

This disposable exercise uses real Git, SQLite, Docker, the worker gateway and
the production directors. It drives the directors explicitly between decisions.
The three roles run deterministic scripts with separate profiles and identities.
No AI provider, live Krab service, remote repository or credentials are required.
Use a host with Docker storage enforcement and the pinned Python base image
available locally. Run from the repository root with the development environment
installed.

```sh
export PYTHONPATH=src
docker build --network=none --pull=false -f docker/m20-proof.Dockerfile \
  -t magic-glass-box/m20-proof:py313 .
state="$(mktemp -d)/labels-proof"
db="$state/control-plane.db"
.venv/bin/python scripts/check_live_m20.py prepare --state "$state"
```

1. Inspect the returned plan for the corrected labels item. The first item
   lacked a decision about blank input. The fixture reimports it with a
   `ValueError` requirement. Use the disposition command above with the
   returned selection, plan ID, digest and version, and fixture handle `owner`.
   Request an explicit test for whitespace-only labels with tabs and mixed
   spaces. This scripted producer handles that one exercise.
2. Run `.venv/bin/python scripts/check_live_m20.py revise --state "$state"`.
   Inspect the new plan, then record your decision with its new ID, digest and
   version. Stop if you do not approve. The driver never supplies the owner's
   positive decision.
3. After approval, run
   `.venv/bin/python scripts/check_live_m20.py finish --state "$state"`.
   Repeating this command after success must return the same workflow and
   candidate. Preserve the private state directory for local audit.

### Observed on 2026-12-18

Five worker runs succeeded across two item versions. The first planner
returned the missing blank-label decision to the selector. The next planner
produced plan 1. A human requested the whitespace cases, a correction run
produced plan 2, and the human approved that exact revision. Attempts to
start early, to approve as the planner and to approve plan 1 after revision
were refused. The producer demonstrated failing regressions before the fix.
A separate reviewer checked the result and a Docker validation ran the tests
against the same candidate.

| Record | Value |
| --- | --- |
| First plan SHA-256 | `ad72f702b3cd3abcd66c63c363479f05c8b3dc169ac7264239c2ebc65241dfb8` |
| Approved plan SHA-256 | `72b9b6ab7ae7fd580e3dfdac9beb339bec8dcc35972027890a322cfdeb842665` |
| Fixture commit | `1076204c6b4c06119522c21597b298cd43d2e41a` |
| Fixture tree | `272d6e44992176b43abba92ef350053a33380c1e` |
| Independent review and local validation | Both passed |
| Maintainer approval | Pending |
| Landing | None |

The workflow, candidate, gate policy and both evidence records retained the
same approval binding. Restarting the final phase returned an identical
report. These results cover the local decision and execution path. They do
not measure model judgment or authorize publication.
