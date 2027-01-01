# Agent gateway

The agent gateway is the only control-plane capability exposed to a
`gateway_only` worker. Docker networking remains `none`; no Krab or provider
token enters the container. The orchestrator fixes the run identity,
credential-name policy, and operation allowlist before the worker starts.

## Profile contract

A profile opts into each operation explicitly:

```json
{
  "image": "agent@sha256:<digest>",
  "command": ["agent", "run"],
  "workspace_mode": "copy_on_write",
  "network_mode": "gateway_only",
  "provider_invocation_limit": 64,
  "credential_names": ["krab", "openai-main"],
  "gateway_capabilities": [
    "run.describe",
    "interaction.open",
    "interaction.read",
    "handoff.submit",
    "provider.invoke",
    "work.read",
    "work.append",
    "work.checkpoint",
    "work.assign",
    "work.assignment.claim",
    "work.assignment.complete"
  ]
}
```

`credential_names` are authority references, not container mounts. Interaction
operations require the `krab` name, and the orchestrator resolves the pinned
Krab identity only while performing that operation. Unknown capabilities,
duplicates, and interaction capabilities without `krab` fail validation.
`provider.invoke` requires at least one non-Krab grant name. Grant existence,
state, and expiry are checked when a profile revision is created, when a run
pins it, and again for every invocation. `provider_invocation_limit` is an
optional profile ceiling from 1 through 10,000. Existing profiles omit it and
receive the conservative default of 64 when a run binds its provider grants.
The selected value is pinned per run and grant; retry successors receive a
fresh allowance under the same ceiling.

A profile selected as a work-planning planner must use a `read_only` workspace
and `gateway_only` networking and must hold `run.describe`,
`planning.readiness.submit`, and `planning.plan.submit`. Selection refuses any
other profile, and planner-run admission checks the same contract again against
the exact profile version the selection pinned.

## Carrier contract

The container receives the request-side
`MAGIC_GLASS_BOX_GATEWAY_DIR=/run/magic-glass-box` and the response-side
`MAGIC_GLASS_BOX_GATEWAY_RESPONSE_DIR=/run/magic-glass-box-gateway-response`.
The host mailbox contains four mode-0600 regular files:

| File | Worker access | Purpose |
| --- | --- | --- |
| `request.json` | read/write | One UTF-8 JSON request followed by `\n` |
| `request.ready` | read/write | Commit for the complete request |
| `response.json` | read-only host copy | One UTF-8 JSON response followed by `\n` |
| `response.ready` | read-only host copy | Commit for the complete response |

The request directory is mounted read-only. Docker overlays only the two
request files as writable bind mounts, so the worker cannot add paths. The
trusted host writes the response commit to its private mailbox, then sends the
same bounded response and marker over Docker's stdin channel to a fixed
`/usr/local/bin/magic-glass-box-worker mailbox-deliver` helper. The absolute
image-owned path prevents runtime environment or workspace content from
selecting a different root process. That helper runs as container root and
installs the commit in a dedicated 32 MiB `noexec`, `nosuid`, `nodev` tmpfs. The agent runs
as a different non-root identity; it can read the mode-0644 response files but
cannot create, replace, chmod, or write them. Response bytes never enter Docker
command arguments or container logs, and the worker receives no Docker
authority.

This asymmetric carrier is intentional. Dynamic host rewrites of an already
bind-mounted inode are not reliably visible to a running container on every
Docker Desktop file-sharing backend, while container-to-host request writes
are visible. Host Unix sockets likewise do not cross that VM-backed boundary.
Installing the response inside the container gives native Linux and Docker
Desktop the same fail-closed protocol without granting worker networking or a
writable response path. Every live harness proves two large bidirectional
round trips through this exact path before loading remote-provider credentials.

The request files are nevertheless writable worker storage. The executor fails
closed unless the profile declares demand and the coordinator reserves one
exact durable authority from the operator-selected pool. The reference Docker
transport partitions that reservation between a
private workspace tmpfs and a 4 MiB/eight-inode request-mailbox tmpfs. A fixed
root helper creates the four mailbox files for the non-root worker, verifies
the mounted kernel limits, and relays committed frames to the host manager;
neither host path is mounted into the worker. The coordinator activates the
partition evidence before start and releases capacity only after container
cleanup. Existing harnesses that still pass
`--allow-unenforced-worker-storage` are explicitly exercising the legacy path;
that flag cannot downgrade declared demand or substitute for an enforcement
proof. See [worker-storage.md](worker-storage.md) for the lifecycle contract and
[results.md](results.md) for the matching copy-on-write workspace boundary.

A commit is a newline-terminated, canonical JSON object:

```json
{"sequence":1,"sha256":"<64 lowercase hex characters>","size":123}
```

The worker writes and flushes `request.json`, then writes and flushes
`request.ready`. Sequences are positive, strictly increasing safe integers.
The orchestrator reads a request only when its exact byte length and SHA-256
match the commit. It writes and flushes its host `response.json`, publishes the
matching sequence in `response.ready`, and then installs that exact pair in the
container-local response tmpfs. Requests are limited to 3 MiB. Responses have
a separate bounded allowance large enough for a 4 MiB provider body after the
maximum JSON-escape expansion plus its gateway envelope. Malformed frames,
duplicate JSON keys, non-finite numbers,
torn commits, oversized files, and replayed sequences fail closed.

Mailbox content is ephemeral transport state, never SQLite state. Normal run
cleanup removes it. Restart reconciliation removes abandoned mailbox files
while preserving durable `queued` and `waiting_for_input` run state.

## Request envelope

Every request has exactly four fields:

```json
{
  "version": 1,
  "request_id": "agent-generated-stable-id",
  "operation": "run.describe",
  "payload": {}
}
```

The request never carries a run ID, credential reference, URL, or token. Run
identity is bound to the mailbox by the orchestrator. A successful response
echoes `version` and `request_id`, sets `ok` to `true`, and contains `result`.
A failure sets `ok` to `false` and contains a bounded `{code, message}` error.
Unexpected storage, transport, and implementation errors are redacted.

Every final response also carries a bounded `field_provenance` list. Each row
names a JSON Pointer beneath `result` or `error`, its source, and one of three
trust classes:

- `authority` describes an MGB-enforced allowlist or contract;
- `control_metadata` describes IDs, versions, states, and correlation; and
- `untrusted_content` contains project, repository, agent, human, or provider
  text that may be instruction-shaped but cannot mint authority.

The value remains in its stable result field; the provenance row is its
machine-readable content envelope. Broad labels apply to the named subtree.
More-specific labels override the broad `result` classification. The worker
transport preserves this list verbatim. The provider bridge additionally
refuses a successful provider response unless `untrusted_response` carries the
exact provider-content label.

### `gateway.catalog`

The protocol-level `gateway.catalog` meta-operation carries no credential or
project authority and therefore is not a profile capability. `run.describe`
advertises its current version. The catalog request names that version; unknown
versions and output above 512 KiB fail closed.

The result lists only the run's granted operations. Each entry contains its
exact top-level request and result shape, field bounds, schema references,
response provenance, and required follow-up actions. Referenced Draft 2020-12
documents are embedded in `schema_documents`, so a disposable worker does not
need MGB's source tree. The same registry supplies handler dispatch, exact
request field validation, result-shape validation, and the catalog. Adding a
capability without a contract therefore fails at import rather than silently
shipping an undocumented operation. The portable outer catalog is published
as `schemas/gateway-catalog-v1.schema.json`.

## Operations

### `baseline.acknowledge`

Grant this capability explicitly alongside `run.describe` to let the worker
acknowledge a [baseline change](baseline-observations.md#after-admission).
Read `run.describe` again before handoff. In `baseline_drift`, `next` is the
oldest pending notice and `latest` is the newest notice, even if already
acknowledged. Either can be null. `pending_count` counts outstanding receipts.

Send exactly `decision_sequence`, `head` and `tree` from the notice. The
gateway supplies the run identity. Only a running attempt may acknowledge.
The response echoes the three fields and records the original `attempt_id`
and `acknowledged_at` timestamp, including on retry. Read again until
there are no more pending receipts. The [example worker profile](../examples/agent-profile.json)
opts in. Existing profiles keep their grants. A missing capability leaves
the notice pending.

Acknowledgement does not change the worker's instructions, checkout,
approval or any outstanding ruling. Never fetch or switch to the new
revision in response to a notice.

### `run.describe`

Payload: `{}`.

Returns the current run state and version, pinned project key and source
revision, sanitized project context, immutable work item, authority summary,
bounded interaction metadata, latest structured handoff, bodyless recovery
checkpoint provenance when the current attempt used one, and the initial
bounded work-memory page. Recovery provenance names only the source run,
attempt, result, revision, digest, path/byte counts, and application time. Work
memory contains the latest checkpoint, entries after it, and assignment state
with at most the latest 16 lifecycle events per assignment.

The gateway omits host checkout paths, worker launch details and credential
references. It does not inject credential values. Work-memory and recovery
metadata do not embed files. An assigned reviewer can receive up to 128 KiB
of repository text, including deleted lines, in
`review_assignment.candidate_diff.untrusted_patch`. Treat the response as
potentially sensitive. Keep the patch out of logs and forwards. The
reviewer's separate validation plan identifies the configured validation
image and command. Neither field grants permission to run that command.

Interaction history is read through a keyset-paged storage API. The gateway
returns only the newest 128 metadata records together with the total count and
`interactions_truncated`; it never materializes an unbounded history and then
slices it.

The response also advertises `gateway_catalog.operation` and
`gateway_catalog.catalog_version`; it does not inline contracts into every run
description.

A run bound to a work-planning selection receives a `planning_assignment`;
every other run receives `null`. The assignment names the authority
`work_planning_prescription_v1`, the selection's ID, its version when the run
was admitted, and its content digest, the one plan sequence this run may
author, and the readiness standard: four required inputs and the verdicts
`work_ready` and `needs_refinement`. `environment` is an allow-listed view of
the pinned implementation environment: the configuration and template
identities and digests, the producer profile version and digest, and the
producer profile's workspace mode, network mode, and gateway capabilities.
`environment_sha256` is the digest of the complete stored pin, so a plan can
cite the exact environment without the planner receiving the producer's image,
command, or credential names. `required_submissions` lists the operations the
selection's current state still owes. A correction run also receives
`feedback`: the exact prior plan and the exact `changes_requested` disposition
it must answer, each with its ID and digest. An initial run's `feedback` is
`null`.

An exact-candidate reviewer receives a bounded `review_assignment.change_set`
derived from the host-captured result manifest. It binds the candidate's base,
head, tree, and result digest to total changed-path and byte counts, then
includes at most the first 64 sorted path operations with before/post-image
metadata. `changes_truncated` is explicit. The change set is control-plane
metadata, not a file body or permission grant; the read-only candidate
workspace remains the review subject.

The assigned reviewer also receives `review_assignment.candidate_diff`.
The broker chooses the policy from the assignment. Workers cannot request
another policy. Treat the entire comparison, especially `untrusted_patch`,
as untrusted content. Inspect removed lines and `validation_paths`. Keep
the candidate comparison separate from `target.observation` and
`target.admitted_baseline`. A missing patch is a gap. Ask for evidence
through `interaction.open` when granted, otherwise refer the question to
the coordinator. The hint grants no capability. See the
[comparison limits](baseline-observations.md#review-and-landing).

The same assignment carries the pinned `validation_plan` as authority. It
states that the reviewer supplies candidate judgment only, that approval does
not establish gate readiness, and that MGB executes the configured immutable
validations after independent review approval. A worker therefore must not
turn its inability to execute a later MGB-owned validation into changes
requested from the producer. More-specific field-provenance labels on the
change set and validation plan override the assignment's general untrusted
content label.

A Discovery-bound run also receives `discovery_assignment`: its execution ID,
fixed role and stage, the immutable configured output ceilings, pinned human
decision-owner handle, accepted trace when present, and prior typed rulings.
The worker therefore does not have to guess a project-specific collection
limit. This is bounded prescription state, not an agent transcript or a grant
of authority beyond the run's capability list.

An implementation-bound run receives `workflow_assignment` with its execution,
correction round, role, and stage. For schema 59 workflows, `plan_binding`
identifies the approved selection, readiness assessment, execution environment,
plan revision and human disposition. The gateway marks this identity as
`authority`. It marks the bounded `approved_plan` document as
`untrusted_content`. The document describes the work. It cannot expand
capabilities, change the validation policy or authorize landing. Historical
executions without a recorded binding return null for both fields.

When implementation starts from Discovery, the assignment also carries the
immutable work-ready brief plus the source Discovery execution, ruling and
digest. An unscoped legacy workflow reports a null scope binding. Neither
form expands the run's capabilities or lets Discovery evidence satisfy an
implementation gate.

An advisory-bound run receives a separate `advisory_assignment`. It names the
execution, phase-specific role, exact candidate, and immutable configured
output ceilings. A blind reviewer receives no peer evidence. A fresh challenge
run receives all three completed blind reviews but no peer challenges. Only
the triangulation coordinator receives both complete evidence sets. This field
never creates an exact-candidate gate assignment or landing authority.

### Discovery evidence operations

`discovery.trace.submit` accepts exactly a published
`discovery-trace-v1` object and stable `idempotency_key`. Only the pinned
investigator may call it, during the `investigate` stage, from a live running
attempt at the execution's exact source. Storage revalidates configured output
ceilings and every work-brief, acceptance-criterion, and repository evidence
reference before retaining the canonical trace with run and attempt
provenance. The response returns its ID and digest with
`agent_action: "exit"`.

`discovery.ruling.submit` accepts exactly a published
`discovery-ruling-v1` object and stable `idempotency_key`. Only the pinned
coordinator may call it during `coordinate`, from its active attempt, and every
finding and MUST item must trace back through the accepted trace and configured
bounds. `ASK_HUMAN` must name the current open question or choice sent to the
pinned decision owner and returns `agent_action: "submit_handoff_then_exit"`.
A later `GO` or `NO_GO` must name the latest answered interaction and returns
`agent_action: "exit"`. Identical retries are idempotent; a reused key with
different evidence is rejected.

### Advisory evidence operations

`advisory.blind.submit` accepts exactly one published
`advisory-blind-review-v1` object and stable `idempotency_key` from the bound
blind-review attempt. `advisory.challenge.submit` accepts the corresponding
bounded challenge document only from a fresh challenge attempt; referenced
findings must exist in another reviewer's accepted blind artifact.
`advisory.report.submit` accepts the published report only from the separate
triangulation coordinator, and the report authority must be literally
`advisory_only`.

All three operations obtain run identity from the mailbox, retain the exact
active-attempt provenance and canonical digest, and return
`agent_action: "exit"`. Identical retries are idempotent. Wrong roles, phases,
candidate heads, inactive attempts, unknown evidence references, extra fields,
and reused keys with different content are rejected. Advisory evidence cannot
satisfy an integration gate, approve a candidate, mutate source, or authorize
landing.

### Work-planning operations

`planning.readiness.submit` accepts exactly one published
`work-readiness-v1` object as `assessment` plus a stable `idempotency_key`.
Only the run bound to plan sequence 1 of a selection may call it, from its
live running attempt, while the selection is `selected`, no newer selection
supersedes it, and its project-context, work-item, work-thread,
planner-profile, and implementation-configuration pins are current. A
`work_ready` verdict moves the selection to `ready` and returns
`agent_action: "submit_plan"`. A `needs_refinement` verdict must list the
missing information, moves the selection to `needs_refinement`, and returns
`agent_action: "exit"`. The response carries the assessment ID and digest and
the selection's state and version.

`planning.plan.submit` accepts exactly one published `work-plan-v1` object as
`plan` plus a stable `idempotency_key`. Only the run bound to the selection's
next plan sequence may call it, from its live running attempt: the initial run
after its own `work_ready` assessment, or a correction run after a
`changes_requested` disposition. The stored plan records the readiness
assessment it relies on and, for a correction, the prior plan and disposition
it responds to. The response carries the plan ID, sequence, and digest, the
selection's state and version, and `agent_action: "exit"`.

Both operations take run identity from the mailbox and retain the exact run
and attempt as provenance. An identical retry returns the stored artifact; a
reused key with different content is rejected. A run that is not bound, an
attempt that is not running, a correction run submitting readiness, a run
submitting a second plan, stale pins, and a plan past the correction ceiling
are all refused without writing. The storage kernel applies the same binding
rule to its own writers: an attempt on the pinned planner profile that is not
the run bound to that selection and plan sequence cannot author either
artifact. A whole assessment may not exceed 24,576 UTF-8 bytes and a whole
plan may not exceed 65,536; the per-field limits are in the published schemas.

A plan is not authority. Only a current project disposition authority's
`approved` disposition of that exact plan makes it effective, and approval
authorizes no code change, landing, credential, or external effect.

### Workflow scope-review operation

`workflow.scope-review.submit` accepts exactly one published
`workflow-scope-review-v1` object plus a stable `idempotency_key`. It is
available only to the reviewer of a Discovery-scoped implementation during the
review stage, from the live attempt at the exact candidate HEAD. The reviewer
supplies one pass/fail result for every pinned `MUST` and may add bounded
base/head `PROBE` observations. It cannot submit classifications or a verdict.

Storage verifies the `MUST` key set against the immutable work-ready brief and
returns `expected_review_outcome` plus derived failed-MUST, regression, and
follow-up keys. The reviewer must then use that exact outcome in its ordinary
review-v2 `work.append` entry. The append is refused when the scope artifact is
missing or the outcomes differ. Retries within the same attempt are idempotent;
a replacement attempt may submit its own exact artifact, preserving both
attempts in the audit trail without inheriting authority from abandoned work.

### Work-memory operations

`work.read` pages the bound work item's log from an optional sequence with a
limit of 1 through 16. `work.append` accepts one general v1 work-log entry or
one typed review-v2 entry, an optional assignment ID, and a stable idempotency
key. Review v2 is accepted only from a policy-bound reviewer attempt against
its exact candidate head. For a Discovery-scoped workflow, the same attempt
must first submit the scope-review artifact and the review-v2 outcome must match
MGB's derived result. The gateway supplies run identity and storage supplies
attempt/profile/runtime provenance.

`work.checkpoint` accepts one v1 checkpoint, the exact log sequence it covers,
the observed thread version, and an idempotency key. Both the version and log
head must still match. `work.assign` similarly uses the observed thread
version, selects an active target profile by name, and stores its exact profile
revision with the v1 assignment document.

`work.assignment.claim` accepts an assignment ID, observed assignment version,
and a lease of 30 through 86,400 seconds. Only a run pinned to the target
profile revision can claim it; an unexpired lease cannot be stolen.
`work.assignment.complete` accepts the observed assignment version, stable
idempotency key, and an `assignment_result` entry. The result append and state
transition are atomic. Full contracts and recovery semantics are in
[work-memory.md](work-memory.md).

### `interaction.open`

Payload fields:

- `kind`: `question`, `approval`, or `choice`;
- `recipient_handle`: the bound human's Krab handle;
- `title` and `body`: private untrusted content sent to Krab; and
- `idempotency_key`: a stable retry key.

The gateway obtains the run's current optimistic version itself. A verified
Krab delivery opens durable metadata, transitions the run to
`waiting_for_input`, and returns
`agent_action: "submit_handoff_then_exit"` when the profile also authorizes
`handoff.submit`. Profiles without that capability retain the legacy `exit`
instruction; their attempt is explicitly marked interrupted because no
replacement state was supplied.

### `handoff.submit`

The payload is exactly the bounded v1 document published at
[`schemas/handoff-v1.schema.json`](../schemas/handoff-v1.schema.json). It names
the interaction ID returned by `interaction.open`, contains work-state metadata
rather than messages or a transcript, and has a 24 KiB canonical limit.

The handoff must match the active attempt and its interaction. An identical
retry is idempotent; different content cannot replace an accepted handoff. The
gateway returns `agent_action: "exit"`. The worker should then exit
successfully; its bounded file result is captured before its container,
mailbox, and mutable workspace are removed.

### `interaction.read`

Payload: `{"interaction_id":"int_<id>"}`.

Only an answered interaction belonging to the mailbox's bound run is accepted.
The orchestrator re-fetches the response from Krab and re-verifies project,
session, creator, recipient, item ID, and status before returning transient
untrusted title/body content. The response body is not written to SQLite.

### `provider.invoke`

Payload:

```json
{
  "grant": "openai-main",
  "request": {"input": "hello"}
}
```

The grant must be named by the pinned profile. The payload has no run ID,
destination, method, credential, or worker-selected model. The orchestrator
requires a live `running` attempt and permits the enclosing run to be either
`running` or `waiting_for_input`. The latter keeps a worker alive just long
enough to submit its handoff after opening a question; a parked run with no
live attempt has no provider authority. The orchestrator checks grant and
connector authority, then atomically rechecks revocation/expiry and
reserves grant- and connector-wide cross-process concurrency immediately before
dispatch. It constructs the strict invocation from the pinned connector,
route, semantic protocol, model, scope fingerprint, byte ceilings, and absolute
deadline. Only the separately launched connector owns the upstream credential
and network transport. The reservation is released after dispatch and expires
if its owning process dies.

Immediately before connector dispatch, the same SQLite transaction atomically
consumes one unit from the run/grant invocation allowance. Exhaustion returns
`invocation_limit_exhausted` without contacting the connector. This local
ceiling is protocol-neutral: it applies to connector protocol v1 even though
v1 has no spend accounting, and independently backs up protocol-v2 budgets.
Rejected validation, concurrency, and budget preflight attempts do not consume
the allowance; a dispatch with an ambiguous outcome does.

The JSON object response is transient and explicitly untrusted. Only status,
byte counts, outcome, error category, timestamps, and the exact connector/grant
authority tuple are durable. A lost or invalid post-dispatch reply is recorded
as ambiguous and is never replayed automatically. See
[inference-connectors.md](inference-connectors.md).

An explicit quota, rate-limit, or overload response is different: the gateway
returns a redacted retryable error with a bounded delay after the invocation
and provider recovery are durably committed. The run is already `paused`, so a
worker-side vendor retry cannot dispatch another model call. Its loopback HTTP
bridge receives status 429 and `Retry-After`; the attempt heartbeat then asks
the coordinator to stop the disposable worker.

Every mailbox operation retains a worker-side deadline. Provider exchanges use
that deadline as a 30-second host-liveness window rather than an absolute model
turn limit. While a provider operation is pending, the trusted host publishes
monotonic progress frames through the root-owned response side of the mailbox;
each fresh frame renews the worker's liveness window. Replayed or frozen frames
do not. A healthy long provider stream can therefore finish, while a dead
gateway causes the worker to release the mailbox lock and fail the request.
Closing a gateway detaches from an in-flight provider handler immediately;
cleanup does not wait for a blocked upstream operation, and the handler cannot
publish into the removed mailbox.

## Replacement and recovery

When the human response is accepted, the interaction becomes `answered`. If
the original attempt is still live, the run remains `waiting_for_input` until
that worker exits; attempt finalization then returns it to `queued`. A
replacement worker receives a fresh mailbox and a clean workspace reconstructed
from the already pinned commit. It calls `run.describe` to discover the prior
handoff and answered interaction, then calls `interaction.read`. The original
worker is not kept alive while a person is thinking, and its mutable filesystem
is not inherited automatically. An explicitly automatic run is launched again
by the durable supervisor; a manual run remains queued for the operator.

A provider-paused run follows the same replacement boundary but remains the
same run rather than creating a successor. The supervisor waits for the active
attempt to close, the retry time to arrive, and every open interaction to be
answered before requeueing. Human answers remain accepted during the pause.

Configured interaction-age thresholds produce a bodyless, idempotent reminder
for the existing Krab item. The worker gateway is not involved, no second
message body is created, and Magic Glass Box retains only threshold and event
metadata. See [supervision.md](supervision.md).

If the orchestrator restarts, reconciliation waits for the attempt owner lease
to expire before removing containers, snapshots, and mailbox files. It captures
recoverable file results and leaves `waiting_for_input` interactions intact.
Preparing or running work without a durable wait is failed explicitly because
its live worker can no longer be proven. An active attempt attached to a
durable wait is closed as interrupted while its handoff remains available.

## Current boundary

The gateway brokers run context, Krab interactions, structured handoffs, named
provider grants, work-item-scoped coordination, fixed-role Discovery and
advisory evidence, and the bound planner's readiness and plan artifacts. It
does not grant transparent Internet access, relay arbitrary URLs,
expose administrator credentials, accept destinations selected by the worker,
export forge comments, or store transcripts.

Run the carrier and isolation proof with:

```console
docker pull python:3.13-slim@sha256:608ead88b4be5e5f73e861b3fc7cc07076c9565a907051140a252e4d7be36534
PYTHONPATH=src python3.13 scripts/check_live_gateway.py \
  --allow-unenforced-worker-storage
PYTHONPATH=src python3.13 scripts/check_live_provider_gateway.py \
  --allow-unenforced-worker-storage
```
