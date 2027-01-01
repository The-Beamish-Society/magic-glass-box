# Published JSON Schema boundary

The files in `schemas/` are portable Draft 2020-12 structural contracts. They
describe object shape, required fields, scalar types, enums, item counts, and
the path and identity constraints that standard JSON Schema can express.
Examples in `examples/` must pass both those schemas and the corresponding
runtime parser.

Milestone 13.5 publishes `gateway-catalog-v1.schema.json`. The catalog embeds
only schema documents referenced by the run's granted operations and is capped
at 512 KiB. Its operation registry also drives exact gateway request fields,
handler selection, response top-level fields, provenance labels, and follow-up
actions; the portable schema validates the outer discovery document.

Milestone 7B publishes separate contracts for the operator-authored gate-policy
request, the resolved immutable policy manifest, and review/validation evidence:
`gate-policy-request-v1.schema.json`, `gate-policy-v1.schema.json`, and
`gate-evidence-v1.schema.json`. The request permits mutable image references;
the durable policy contains only resolved immutable image IDs.

Milestone 7C adds `integration-fold-v1.schema.json`,
`landing-plan-v1.schema.json`, `landing-receipt-request-v1.schema.json`, and
`landing-receipt-v1.schema.json`. Exact command derivation, nonce hashing,
outcome-to-observed-revision binding, and durable ledger relationships remain
runtime checks; the portable schemas provide structural preflight.

Milestone 7D adds `inference-connector-v1.schema.json`,
`inference-grant-v1.schema.json`, `inference-invocation-request-v1.schema.json`,
and `inference-invocation-response-v1.schema.json`. Runtime validation also
checks exact connector/grant compatibility, UTF-8 byte ceilings, full response
correlation, outcome consistency, and absolute transport deadlines. Schema v16
makes those contracts the exclusive normal inference-dispatch path and records
the complete connector authority tuple with each durable invocation outcome.
Schema v17 adds a durable `dispatching` state that is committed before the
connector call and may be finalized exactly once, preserving uncertainty when
post-dispatch persistence fails.

Control-plane schema v18 adds immutable attempt-owner takeover events and
increments optimistic attempt authority on every expired-lease claim. This is
an internal SQLite transition contract, not a new portable JSON document.

Milestone 8B extends both published invocation-response schemas with optional
`retry_after_seconds`. Portable validation bounds it to 1 through 2,592,000
and permits it only on an explicitly `failed` outcome. Runtime validation
enforces the same rule before the control plane classifies the provider error;
the timing field by itself never makes an ambiguous call replayable. Control-
plane schema v20 adds the internal `paused` run state and immutable provider-
recovery identity ledger.

Control-plane schema v21 adds immutable attempt recovery-checkpoint selections
and append-only application receipts. These are internal SQLite records over an
existing bounded result manifest, not a new portable worker-authored document.

Control-plane schema v22 adds append-only landing-plan nonce generations and
allows successful reported provider accounting to exceed its pre-dispatch
reservation. The portable inference-response v2 contract permits usage only on
successful outcomes; failed and ambiguous outcomes must carry `null` usage.
Connector-owned request expansion remains bounded separately from the worker's
request-byte authority.

Milestone 10 publishes `service-sidecar-v1.schema.json`,
`service-operation-v1.schema.json`,
`service-operation-request-v1.schema.json`, and
`service-operation-response-v1.schema.json`. Runtime validation additionally
enforces exact registration/operation authority, recursive credential-field
rejection, UTF-8 input limits, revision lengths by Git object format, response
correlation, and outcome/receipt consistency. Control-plane schema v23 adds
immutable registrations and operations plus one-way durable invoke/reconcile
attempts; raw provider payloads are never part of that ledger. A successful
receipt may optionally carry one bounded normalized JSON object or array. The
result is stored with the receipt and covered by its durable digest; receipts
without a result retain their original canonical shape.

Control-plane schema v24 adds append-preserving project capability bindings,
binding events, and immutable operation-to-binding pins. Binding creation
requires a core-defined capability version and mode plus an exact advertised
sidecar mapping. Unbinding disables new project-routed operations; it does not
rewrite existing operation authority. Published service schemas enforce the
core-owned modes for the currently defined `work.get`/`work.list` v1,
`change.get`/`change.list` v1, and `checks.read` v1 reads plus `refs.publish`
v1, `work.state` v1, `change.open` v1, and `landing.invoke` v1 effects while
still permitting operator-only extension names that cannot be project-bound.

Milestone 14.1 publishes v2 generations of the four service-sidecar contracts.
V1 remains accepted with its exact repository-shaped canonical bytes. V2 uses
one core-owned resource tuple with `repository` and `work_project` as the only
initial kinds, renames the target reference to `object_id`, and forbids Git
object revisions on non-repository targets. Runtime validation additionally
requires matching schema/protocol generations and identical mapping/target
resources. Control-plane schema v42 stores the kind and external ID separately
and migrates every legacy v1 operation as a repository while preserving its
immutable spec and digest.

Milestone 14.2 publishes `work-item-list-result-v1.schema.json`. `work.get` v1
uses the existing work-item v1 contract; runtime validation requires the
controller form to be canonical. The list result holds at most 100 normalized
references and no provider cursor, status, query, URL, or raw description.
Runtime validation additionally enforces UTF-8 byte ceilings and independently
unique object and external IDs. Control-plane schema v43 adds an immutable link
from each explicit service import to the exact successful operation attempt;
the operation and receipt digests remain in their existing append-only ledgers.

Milestone 14.3 publishes `work-item-state-result-v1.schema.json` and adds
`work.state` v1 as a core-owned effect. The initial version can only request
and confirm `done` for one exact work object. Its success result contains no
provider status name or ID, transition ID, query, or raw response. Both v1 and
v2 service-schema generations pin its effect mode; invoke/reconcile durability
remains the existing service-operation protocol.

Milestone 15 publishes `execution-status-result-v1.schema.json` and
`execution-evidence-result-v1.schema.json`. Status binds one remote execution
identity to the exact candidate revision, object format, raw-source archive
digest, recipe digest, image digest, lifecycle timestamps, and terminal exit
status. Evidence requires a terminal status and adds exact duration, bounded
captured-output identity, and one digest-bound gzip-tar artifact bundle. Both
service-schema generations pin `execution.submit` and `execution.cancel` as
effects and `execution.inspect` and `execution.collect` as reads. Runtime
validation additionally proves operation/submission provenance, exact
controller and resource continuity, lifecycle consistency, timestamp-derived
duration, and result/receipt correlation.

Milestone 11 adds `provider-landing-v1.schema.json` and
`provider-landing-receipt-v1.schema.json`. The authority binds one queue/policy/
candidate/evidence snapshot to the exact project capability binding and service
operation. The receipt binds the provider's normalized service receipt, actual
observed integration revision, closed-reference set, and truthful
`head_enforced` assurance. Control-plane schema v25 stores those documents and
allows a landing receipt to originate from exactly one manual plan or provider
landing.

Control-plane schema v26 adds an internal immutable binding for
changes-requested runs. The binding joins one run to the prior policy and
candidate, the current failed independent-review evidence, and the exact
candidate-pinned `review` work-log entry authored by that reviewer attempt. It
is a relational control-plane invariant rather than a portable interchange
document, so it adds no public JSON Schema.

Control-plane schema v27 adds the independent maintainer-disposition lane. The
portable input is published as
`schemas/maintainer-review-request-v1.schema.json`: one bounded `approved` or
`changes_requested` decision with summary and details. Storage binds that input
to the policy's complete exact-candidate tuple and records it append-only.
Schema v27 also adds an internal immutable binding from a correction run to the
current `changes_requested` maintainer review. That relational binding has no
portable interchange schema. Gate-policy v1 remains backward compatible: the
optional `maintainer_approval` member may only be present as `true`, so omitted
legacy policies retain their original canonical bytes and revision digests.

Control-plane schema v28 adds the immutable workflow-template definition,
saved-configuration versions, and exact workflow-execution pins used by M12A.
`schemas/workflow-configuration-v1.schema.json` publishes the operator-authored
configuration surface: review separation, optional maintainer gate, immutable
validation image IDs and commands, correction-round ceiling, and explicit
manual or provider landing mode. Producer and reviewer profile bindings remain
relational control-plane authority and are supplied separately; the runtime
requires their workspace modes and selected separation rule to agree with the
configuration.

Control-plane schema v29 adds the M12B director ledger: immutable workflow run
and gate bindings, typed exact-head review-verdict authority, correction-round
state, durable workflow rulings, and workflow-scoped supervisor actions. The
portable `schemas/work-log-entry-v2.schema.json` contract is deliberately
narrower than the general work-log v1 contract: it is only a `review`, requires
an explicit `approved` or `changes_requested` outcome and exact candidate
revision, and requires actionable details for changes requested. Runtime and
storage additionally prove that the author is the policy-bound reviewer
attempt for that exact head; portable schema validation alone cannot grant
review authority.

Control-plane schema v30 adds immutable workflow-to-landing bindings, explicit
provider targets, and workflow completion records. Landing plans and provider
operations continue to use their existing published contracts; workflow
authority is relational and is rechecked against the exact active execution,
version, configured mode, queue item, provider resource, and merge method at
issuance and closeout. Schema v30 also permits one `outcome` work-log entry
authored by the trusted control plane rather than a worker attempt. That entry
names its actor and workflow execution, and the database transaction that
creates it also records completion, seals the thread, and completes the
execution. No new worker-authored portable document is introduced.

Control-plane schema v31 adds an immutable workflow landing-chain record for a
bounded correction stack. It binds every workflow round's candidate and gate
policy from the execution's pinned source through the final reviewed head, and
records the exact chain digest before the integration queue can return from
`refold_required` to `queued`. This is relational control-plane authority, not
a new portable input. It is accepted only when all rounds are contiguous,
changes-requested provenance is exact, every round stays in one project/thread/
ref/object-format scope, the final gate remains ready, and the current
integration ref still equals the workflow source.

Control-plane schema v32 replaces the implementation prescription's fixed
producer/reviewer configuration columns with immutable named-role bindings.
The existing configuration manifest and digest are preserved exactly. Built-in
definitions now pass through one bounded generic parser and an exact local
catalog, while each director still refuses definitions it does not implement.

Control-plane schema v33 registers the fixed `discovery-v1` prescription and
publishes `discovery-configuration-v1.schema.json`,
`discovery-trace-v1.schema.json`, and `discovery-ruling-v1.schema.json`.
Discovery configurations pin distinct read-only investigator and coordinator
profile revisions plus bounded output ceilings. Runtime validation additionally
enforces UTF-8 limits, safe relative evidence paths, unique semantic keys, and
source-reference relationships. A `GO` ruling is the only disposition that may
carry a work-ready brief, and that brief contains at most five MUST items.

Control-plane schema v34 adds relational Discovery execution, run-binding,
trace, ruling, and event records; it does not add another portable document
contract. An execution pins the exact v33 inputs, Krab routing, and one human
decision-owner identity before either role runs. Trace and ruling rows retain
their producing run and active attempt, canonical digest, and idempotency key.
The gateway accepts them only from the configured role at its fixed stage and
source. `ASK_HUMAN` rulings bind an open decision-owner interaction, while a
final `GO` or `NO_GO` after a question must reference the latest answered
interaction. These are control-plane authority relationships beyond the
portable JSON schemas.

Control-plane schema v35 extends the private supervisor-action ledger with the
version-bound `discovery.advance` operation and an exact Discovery execution
foreign key. The table-level checks keep run, implementation-workflow, and
Discovery subjects mutually exclusive. This is durable control-plane state,
not a portable document or a new worker-facing capability. Existing actions
are preserved during migration with a null Discovery subject.

Control-plane schema v36 registers the fixed `advisory-review-v1`
prescription and publishes `advisory-configuration-v1.schema.json`,
`advisory-blind-review-v1.schema.json`,
`advisory-challenge-review-v1.schema.json`, and
`advisory-report-v1.schema.json`. Runtime validation additionally enforces
bounded UTF-8 artifacts, safe evidence paths, semantic-key uniqueness,
cross-reviewer references, distinct read-only role identities, and the final
report's literal `advisory_only` authority.

Control-plane schema v37 adds relational advisory execution, phase-bound run,
blind-review, challenge-review, report, and event records. One execution pins
the exact candidate and configuration inputs. Its seven runs preserve
structural blindness and exact active-attempt provenance without creating an
integration-gate relationship.

Control-plane schema v38 adds the version-bound `advisory.advance` supervisor
operation and exact advisory-execution foreign key. Table checks keep run,
implementation, Discovery, and advisory action subjects mutually exclusive.
The migration preserves existing action rows with a null advisory subject;
the new subject is private control-plane state, not a portable document or a
new source of review authority.

Control-plane schema v39 adds one immutable optional scope binding from an
implementation execution to a completed Discovery `GO` ruling. Starting the
implementation through this path requires an exact match on project, context,
work item and version, work thread and generation, and source revision. The
binding references the original immutable ruling instead of copying its brief
into a second authority store. Unscoped implementation executions remain
compatible while M13D is introduced and proven.

`workflow-scope-review-v1.schema.json` defines the bounded reviewer-authored
input for M13D scope discipline. It carries one result for every immutable
Discovery `MUST` plus optional base/head `PROBE` observations. It deliberately
does not accept a probe classification, gate result, or verdict. MGB derives
the four-state probe matrix mechanically: head-only findings are regressions,
base-and-head findings are follow-up proposals, base-only findings are
resolved, and absent-on-both probes are clean. A failed `MUST` or regression
requires changes; no other row can block. The portable artifact alone grants
no review authority.

Control-plane schema v40 supplies the relational acceptance path. It accepts
the artifact only from the scoped implementation's current reviewer, review
stage, correction round, exact gate policy and candidate HEAD, live run, and
active attempt. The submitted `MUST` key set must equal the immutable brief's
set. The retained row stores the canonical input, digest, attempt provenance,
and mechanically derived expected review outcome; it is append-only. A scoped
review-v2 work-log verdict is rejected unless the same attempt has first
recorded this artifact and repeats its derived outcome. The director uses that
derived value—not reviewer-authored prose or a free-form label—when recording
independent-review gate evidence.

Control-plane schema v41 adds internal operability authority rather than a new
portable interchange document. Every run/provider-grant binding receives a
finite invocation allowance with an atomic dispatch count, including migrated
protocol-v1 bindings. Existing successful, failed, ambiguous, or in-flight
dispatches are conservatively counted during migration; preflight denials are
not. The same migration adds durable keyset cursors for bounded, fair
supervisor escalation discovery across restarts. Agent-profile JSON may opt
into `provider_invocation_limit` from 1 through 10,000; omission preserves old
profile digests and pins the default of 64 only when a new run is created.

Milestone 18 publishes `workflow-policy-v1.schema.json` and
`workflow-activation-v1.schema.json`. The portable policy names the exact
`implementation-v1` prescription revision, evidence floor, symbolic validation
obligations, hard resource maxima, manual wake rule, required semantic
capabilities, permitted landing methods, and whether explicitly deferred
validation is permitted. It contains no project, profile, provider, controller,
credential, command, or repository identity. Canonical ordering gives the same
policy the same digest across projects.

Control-plane schema v46 stores immutable policy revisions separately from one
owner-acknowledged activation lineage per project. An activation binds one
exact policy digest to one exact local workflow-configuration version,
validation mappings, active capability/controller bindings, reduced resources,
human-turn-only role wakes, one permitted merge method, and named retired
rules. Runtime validation proves all relational and availability constraints;
the portable schema supplies structural preflight only. Activated execution
starts pin the exact activation version and recheck every required binding.
Pre-v46 histories and workflows created before a project's first activation
remain visible as `pre_policy`; they are never represented as conforming and
receive no synthetic backfill. After activation exists, a new start cannot omit
its expected activation version to select that compatibility path. Activation
reads expose a bounded availability fact, and the control room reports an
unavailable current activation without exposing its local binding document.

Control-plane schema v47 publishes `workflow-manual-wake-v1.schema.json` and
`workflow-responsibility-v1.schema.json`. Each activated producer or reviewer
run receives one durable `human_turn_only` wake addressed to the execution's
named owner. Attempt admission requires that exact wake revision to be
acknowledged by that recipient; a replacement run receives a new wake and
cannot inherit an earlier acknowledgement. Delivery is not acknowledgement,
and unactivated histories receive no synthetic wake authority.

Responsibility is a derived projection, not another mutable ownership ledger.
Every activated stage resolves to one named holder and reason from exact
execution, ruling, run, wake, queue, and target revisions. Missing required
facts resolve to control-room attention instead of an empty or guessed owner.
Open closeout obligations, integration-target holds, and exhausted current
supervisor actions remain owner responsibility even when ordinary bounded
terminal history would otherwise omit the execution. The same activation
enforces its correction-round and seat bounds, atomically admits attempts under
one host-wide concurrency ceiling across projects, and opens a non-extendable
owner ruling when pre-landing wall time is exhausted.

Control-plane schema v48 publishes the bounded provider-effect and landing
evidence surfaces:

- `workflow-provider-intent-v1.schema.json` binds project/work identity,
  candidate/gate identity, exact refs, proposal metadata, merge method, and an
  empty secondary-effect declaration;
- `ref-publication-readback-v1.schema.json`,
  `change-open-readback-v1.schema.json`, and `landing-readback-v1.schema.json`
  normalize authoritative provider observation without URLs, credentials, raw
  responses, or provider-specific commands;
- `workflow-provider-effect-v1.schema.json` projects the durable operation and
  its confirmed, failed, uncertain, or pending fact state;
- `workflow-landing-proof-v1.schema.json` binds the exact portable policy,
  activation, provider landing, receipt, expected candidate/tree, normalized
  read-back, and mechanically derived disposition; and
- `integration-target-hold-v1.schema.json` projects the optimistic owner-lifted
  hold created when landing proof is missing or mismatched.

Runtime correlation is stricter than structural preflight. It proves every
read-back identity, ref, revision, and candidate against the immutable service
operation. Durable conformance separately compares the observed proposal
metadata and secondary effects with the intent. An activated target is derived
only from a confirmed, conformant `change.open` fact. Before the first provider
effect, all three capabilities required to publish, open, and land the intent
must still be available; losing a later capability rejects the whole intent
rather than publishing a partial result when the intent is initially admitted.
The v1 change and landing read-backs remain parseable compatibility contracts;
they cannot satisfy the current activated proof.

Control-plane schema v49 publishes the owner closeout surfaces:

- `workflow-closeout-declaration-v1.schema.json` contains only an explicit
  schema version and bounded deadline-bearing `deferred_validation`
  obligations;
- `workflow-closeout-obligation-v1.schema.json` projects the exact policy
  obligation, local validation, immutable passing baseline evidence, deadline,
  derived pending/overdue state, optimistic version, and optional resolution;
  and
- `workflow-closeout-v1.schema.json` projects the immutable declaration and
  closeout proof, normalized delivery facts, open/overdue counts, and truthful
  `closed` or `closed, N open` summary. See [closed workflow projections](#closed-workflow-projections)
  for the handling of plan identity across schema versions.

Runtime acceptance additionally proves activation-owner authority, a future
deadline, policy/activation membership, passing baseline evidence, exact
proposal metadata and closure, the conformant landing proof and receipt, and
the absence of undeclared secondary effects. These relational checks cannot be
granted by the portable schemas. Schema v49 is future-only: existing and
pre-policy histories receive no synthetic declaration, obligation, or proof.

Control-plane schema v50 publishes
`workflow-correction-ceiling-extension-v1.schema.json`. A continued
`correction_limit` ruling may create at most one immutable exception for an
execution, names its configured, exceeded, and newly authorized round bounds,
and is authorized only by the activated project's pinned owner. It advances
exactly one round, cannot be reused, cannot exceed the absolute round bound,
and cannot be created before the configured ceiling is reached. Pre-policy
compatibility retains its prior active-user authority but receives the same
explicit single-use artifact and bounds.

Control-plane schema v51 publishes observed provider facts without granting
them authority merely because they are well formed:

- `change-open-readback-v2.schema.json` adds bounded provider-interpreted
  closure references and normalized secondary effects;
- `landing-readback-v2.schema.json` replaces request-echoed merge method and
  graph reachability with observed commit parents, exact commit message,
  bounded first-parent status, closure references, and secondary effects; and
- `workflow-provider-effect-v2.schema.json` distinguishes durable confirmation
  from conformance with the immutable intent.

Activated change-open and landing operations opt into those observations. A
valid mismatch is stored with `conforms_intent=false`, returns a dedicated
owner-visible action, and cannot derive a landing target. Migration never
upgrades an old v1 change-open fact into v2 authority. For squash, conformance
requires the reviewed tree, exactly the authorized base as sole parent, the
authorized title/body commit message, membership on the observed primary's
first-parent chain, and no undeclared closure or ref-deletion effect. A missing
read-back is uncertain; an absent or truncated first-parent observation is a
mismatch and opens the ordinary immutable landing hold.

Control-plane schema v52 reconciles the remaining bounded M17 lifecycle and
review contracts:

- `workflow-manual-wake-v1.schema.json` distinguishes requested, delivered,
  acknowledged, expired, and escalated wake state; projects the observed wake
  binding; and retains the latest recipient-authored availability fact without
  treating availability as acknowledgement;
- `integration-target-hold-v1.schema.json` distinguishes landing-proof holds
  from a workflow-requester/activation-owner `post_landing_regression` hold,
  with exact placer and idempotency provenance while preserving owner-only lift
  authority;
- `workflow-reviewer-measurement-v1.schema.json` binds one bounded command and
  result summary to exact gate inputs, reviewer attempt, architecture,
  interpreter, code origin, non-zero collected/executed counts, relevant tool
  presence/version, structured-result semantics, and output digest; the stored
  control-plane record separately binds the observed sandbox image and pinned
  read-only profile; and
- `workflow-round-cause-v1.schema.json` gives each reviewer, maintainer, or gate
  correction one canonical finding-class set and exact source provenance.

Reviewer measurements are accepted only during the exact active gate-bound
reviewer attempt, from its pinned read-only profile and observed image, and
only when that profile has no credentials or provider-invocation authority.
They never create gate evidence or affect readiness. Correction causes live in
the immutable workflow event stream; a correction-limit event also contains a
canonical count of finding classes accumulated across prior rounds and the
final rejected correction request. Existing executions and holds migrate
without synthetic measurements, availability claims, coordinator actions, or
new workflow authority.

Control-plane schema v53 gives terminal run attempts one bounded failure class:
`agent_failure`, `gateway_timeout`, or `provider_ambiguous`. The detailed
provider response remains outside the durable attempt row. The same migration
preserves the correction-ceiling and workflow-ruling relations while adding the
`no_candidate_changes` ruling kind. The landing-authority mismatch ruling and
its recovery shape predate schema v53.

Control-plane schema v54 pins each registered Krab instance to an admitted
schema contract (7 or 8) and records contract changes in an immutable event
stream. Schema v56 widens only that admitted set to include Krab schema 9; it
does not infer compatibility or silently upgrade an existing registration.

Control-plane schema v55 records quota-backed worker-storage pools, exact
per-attempt byte/inode reservations, the admitted enforcement document, final
measurements, release reason, and append-only pool and reservation events. A
reservation is authority for one attempt only; it does not make an unenforced
host directory satisfy the worker-storage contract.

Control-plane schema v57 supplies the M20A planning-authority kernel. It stores
versioned project-local selection and disposition grants, immutable pinned
selections, readiness assessments, work-plan revisions, exact human
dispositions, and an append-only transition stream. The typed plan carries
scope, exclusions, intended changes, affected components, RED/happy/sad
verification, required evidence, dependencies, sequencing, risks, assumptions,
questions, and declared external effects. A corrected plan digest explicitly
binds the prior plan and changes-requested disposition. Only the latest
selection for a work item and active work thread can project an effective
approval; later selection, pin drift, or thread completion makes older approval
history stale without rewriting it. Plan revisions are bounded by the pinned
workflow configuration, and selection listings impose a finite read limit.

Control-plane schema v58 supplies M20B's pinned planner execution.
`work_planning_run_bindings` binds one run to one selection and plan sequence.
It records the selection version at binding and, for a correction, the exact
prior plan and `changes_requested` disposition the run must answer. A selection
has at most one binding per plan sequence, and a binding can be neither updated
nor deleted. Readiness assessments and plans gain an idempotency key that is
unique within their authoring run. `work_planning_rulings` records the owner
ruling a selection needs at its correction ceiling: at most one open ruling per
selection, an immutable identity, no deletion, and no change once resolved.
`work_planning_correction_extensions` records the single final correction that
a `continue` ruling authorizes: one per selection, never updated or deleted.
That extension raises the configuration's plan-revision bound by exactly one
for that selection. Selections gain the states `ruling_required`,
`replan_required`, `failed`, and `cancelled`; the transition stream gains
`work_planning.planner_run_created`, `work_planning.ruling_opened`,
`work_planning.ruling_resolved`, and `work_planning.failed`; and
`supervisor_actions` gains the `planning.advance` kind, bound to one selection
version. Migration from v57 rebuilds the selection, event, and action tables
and preserves their rows. A v57 selection that was still in flight has no run
binding. A refinement or plan whose v57 planner run has succeeded stays with
its selector or disposition owner. The supervisor fails every other in-flight
v57 selection with a named cause instead of waiting on a planner that was
never bound. That includes one still awaiting readiness: it is refused its
planner run, because no profile version stored at v57 carries the planning
submission capabilities. Approved v57 selections are unchanged.

M20B publishes `work-readiness-v1.schema.json` and `work-plan-v1.schema.json`,
the planner's wire contract for `planning.readiness.submit` and
`planning.plan.submit`. Both reject unknown fields, a `schema_version` other
than 1, duplicate list entries, and empty or whitespace-only text. A readiness
assessment is either `work_ready` with no `missing_information` or
`needs_refinement` with one to 32 entries. A work plan holds at most 64 entries
in each list and at least one in scope, intended changes, affected components,
RED tests, happy-path checks, sad-path checks, required evidence, and
sequencing. `examples/work-readiness.json`,
`examples/work-readiness-needs-refinement.json`, and `examples/work-plan.json`
pass both the schemas and the runtime types.

Whitespace-only text means text that Python's `str.strip` empties: 29 code
points, among them U+0085 and U+001C to U+001F. Each schema's `pattern` lists
them by code point instead of writing `\S`. JSON Schema reads `pattern` as an
ECMA-262 regular expression, where `\s` leaves out those five code points and
takes in U+FEFF, so the shorthand would let a validator in that dialect pass
text the runtime refuses as blank and refuse a lone U+FEFF the runtime accepts.

Three runtime guards on these two documents are not expressed by the portable
schemas. Text is limited in UTF-8 bytes rather than characters; each schema
carries the limit as an `x-max-utf8-bytes` annotation, which a standard
validator does not enforce. Text containing NUL is refused. The whole document
is bounded as well: its canonical JSON encoding (sorted keys, no insignificant
whitespace) may not exceed 24,576 UTF-8 bytes for a readiness assessment or
65,536 UTF-8 bytes for a work plan, so a document that respects every per-field
limit can still be refused.
`tests/test_work_planning_schemas.py` puts each shared rule to both validators
and holds each of these runtime-only guards in a test of its own.

M20D publishes the [plan disposition schema](../schemas/work-plan-disposition-v1.schema.json)
for the [local operator](work-planning.md). Decisions use schema version 1,
a nonblank summary and up to 32 unique details. A request for changes needs
at least one detail. The same runtime text checks apply, with a 24,576-byte
canonical document limit. The command binds this document to the selection
version, plan ID and plan digest supplied separately. That digest includes
the selection, inputs, readiness, authoring run and attempt, plan sequence,
feedback chain and plan text. Identical proposals from different runs have
distinct identities. This interface uses the existing database schema.

Control-plane schema v69 adds `baseline_policy_pins` for gate policies
created after an admitted change, `baseline_dispositions` for human impact
decisions per work thread, and `baseline_amendments` with separate
`baseline_amendment_decisions` for proposed project prose. Accepting an
amendment writes a context revision and its decision atomically. A missing
pin cannot establish freshness across an intervening change, including
a round trip to the same commit. The v68 upgrade preserves existing
receipts and uses the last admission for each active project. A conflicting
receipted ref, incompatible object format or outstanding landing can
require reconciliation. An incompatible ref stays in its original format.
`baseline_deferred_targets` holds that ref until the operator settles
any issued authority and makes a fresh compatible admission. See
[review and landing](baseline-observations.md#review-and-landing).

Control-plane schema v68 adds `baseline_notices` and
`baseline_acknowledgements`. Both are append-only and identify a run and
an exact admission sequence. Each receipt also identifies the running
attempt that acknowledged it. Admission and the v67 upgrade share the
`baseline_notice_targets` view. It covers running, waiting and paused
work plus queued or preparing independent candidate assignments.
The upgrade records only a mismatch with the latest admission and never
fabricates a receipt. New planning selections
include the admitted commit and tree in their environment digest when
available. The exact-selection index includes the latest change sequence,
so a return to the same commit allows a new plan. Existing selections lack
this history. After an intervening change, select again even if the old
source now matches. The migration preserves original decisions and digests.

Control-plane schema v67 adds the append-only `project_recovery_activations`
table. Each row names the archived scope, its unique successor scope, the
new charter version, the exact confirmation, the activating operator's grant
version and the mapping from selected threads to new item, version and
thread IDs. One public project and predecessor generation identify one
activation. The migration creates no successors and rewrites no history.

The confirmed plan retains the selected knowledge references, reviewed
pages and source observation. The activation links that evidence to the
successor. Until a normal admission replaces it, `project baseline` reports
`admitted.decision` as `recover` with a null decision sequence and the
activation receipt. The original observation stays with its original
scope. A new comparison uses the replacement commit and tree and the
successor charter version. An activation creates no baseline permission,
synthetic observation or ordinary admission decision.

Control-plane schema v66 records evidence about a shared Krab project.
It makes no changes to Krab. The migration creates empty tables and leaves
existing claim IDs and recovery decisions in their original scope.

- `krab_inventories` stores each bounded observation with its generation
  scope, authenticated reader, recovery operator, grant and freeze versions.
  Its digest covers both assignment lists and activity. A missing row
  differs from an observed empty list. There is no shared transaction
  between Krab and SQLite.
- `krab_claim_uses` pins a run or Discovery execution to a specific
  assignment, including the assignee, version, review round, state, kind
  and digest of the external reference. A legacy claim without evidence
  requires settlement. A later assignment may reuse the same claim ID.
- `krab_operations` records the scope, route, actor and digest of the
  idempotency key before a managed write. A matching `krab_receipts` row
  records the verified return, including a definite refusal (HTTP status
  only) or a verified question held without a local interaction. Missing
  returns remain uncertain across restart. A later authenticated inbox
  read can establish an acknowledgement's effect. Its receipt records
  both `through` and `observed_through` to distinguish this evidence from
  a returned acknowledgement. An acknowledgement targets the authenticated
  inbox. A session creation targets a digest of the creator,
  label and participant set. No message text or credential is stored.
- `krab_interaction_replies` records the response event and its available
  reply binding. `krab_reply_holds` records ambiguous deliveries by
  interaction and item. General recovery pages use digests of private
  session and item IDs. A late answer cannot queue an archived run.

Control-plane schema v65 separates a project's public identity from the
generation that owns its work. Existing projects keep their IDs, Krab
routes, activity flags, context versions and history. Migration creates
no successors. Confirmation still leaves the original generation frozen.

- `projects.id` identifies the scope that owns a run, work item, plan,
  baseline, binding or workflow. Those foreign keys stay with that scope.
  `current_projects` resolves a key to the single unarchived scope.
  A suspended project still owns its key.
- `projects.public_id` is the first scope's ID. Project lookup returns it
  as `id`, alongside `scope_id` and `generation`. Recovery decisions use
  the public ID and generation together. Project spending and reservations
  use the public ID and budget account across generations.
- `frozen_projects` includes archived scopes and each scope whose own
  last recovery decision is a freeze. Starting a new generation cannot
  release a queued action from a previous one. Historical records use their
  own IDs and pinned versions, including the original workflow policy.
- Baseline and work-planning authority changes and new project capability
  bindings require a matching `generation`. Omission selects generation 1.
  Read the current number from `get_project` or the recovery authority
  record. A workflow activation already names an exact configuration
  version and capability bindings from that scope. The control room
  lists only the current activation for each project.

Control-plane schema v64 adds append-only `project_recovery_confirmations` for
[successor plans](baseline-observations.md#review-and-confirm-a-successor-plan).
Each row references an exact freeze and a generation-scoped authority version.
Sequence numbers start at one per freeze. The previous sequence is part of
the next plan. The row preserves the justification, preflight and complete
review. SHA-256 of the canonical UTF-8 `evidence_json` equals `plan_sha256`.
Its summary binds the preflight digest, computed over `preview_json` with
`recovery_preview_sha256` omitted. Migration leaves existing freezes in place
with no confirmations. A decision creates no generation, work or grant.

Control-plane schema v63 adds append-only `project_recovery_events` for
[recovery freezes and abandonment](baseline-observations.md#freeze-starts-and-publication).
Events reference the exact operator grant, project and generation. A freeze
stores the preflight and complete review digest. Abandonment records a
reason against the current version. The `frozen_projects` view selects
the last decision of each current generation. Existing projects start
unfrozen. No admission, execution pin, permission or service operation
changes during migration.

Control-plane schema v62 adds append-only `project_generations` and
`recovery_authority_versions` for [recovery inspection](baseline-observations.md#check-what-recovery-would-need).
Existing and newly registered projects start in generation 1 with their
original creation time and no recovery grants. Grant versions belong to
one project, generation and user. Migration leaves ordinary permissions,
admissions, work and spending records in place. A preview creates no rows.
No operation activates another generation in this version.

Control-plane schema v61 adds append-only `baseline_authority_versions`
and `baseline_decisions` for [baseline admission](baseline-observations.md#decide-on-a-baseline).
Migration preserves existing observations and starts with no grants or
admissions. A decision references the observation, project, user and
authority version and retains the exact preview and digest. The most recent
`admit` determines the baseline even after subsequent declines. Earlier
decisions remain attributable after a grant changes. This migration leaves
project contexts, plans, execution pins, reviews and landing records intact.

Control-plane schema v60 adds the append-only `project_observations`
table for [branch observations](baseline-observations.md). Each entry
pins a project context, source ID, branch, observation time and the
comparison facts. Migration from v59 creates an empty history. It leaves
the project, approved plans, run pins and integration records unchanged.

Control-plane schema v59 adds `workflow_plan_bindings` for
[M20C implementation admission](workflow-templates.md#implementation-admission).
Each new execution pins one approved disposition and the selection version
seen at start. The disposition identifies the immutable plan revision and
readiness assessment. The binding cannot be updated or deleted. Migration
creates an empty table, preserving older executions and their audit records
without attributing a later approval to them. Those executions remain
readable and cannot authorize new delivery work.

Workflow and control-room reads compute `plan_blocker` from the current
selection and its pins. It is a reason string for a blocked active execution
and null otherwise. This live field can change without a workflow version
change. It leaves the original binding, events and execution digest intact.
The corresponding activated responsibility reason is `work_plan_blocked`.

Workflow and assignment reads expose `plan_binding` or null. Candidate and
gate records include the same identity when their producer has a binding.
This projection leaves the stored candidate and evidence digests unchanged.
New closeout proofs include the binding in the hashed document. Existing
proofs are verified against their original bytes.

When an owner reconciles an already-landed workflow after plan drift, the
immutable `workflow.completed` event adds `metadata.reconciliation`. Its
`request` records the receipt ID, expected execution version, owner ID,
reason and optional declaration digest. The decision retains the observed
plan blocker, original and current item version IDs, current selection ID
and `thread_retained`. The original plan binding remains on the event and
completion. With `thread_retained` true, the outcome belongs to the delivered
version and the same thread stays active for newer work. See
[landed reconciliation](workflow-templates.md#closing-an-already-landed-result-after-plan-drift).

M18 external-review remediation R4 publishes
`state-backup-manifest-v1.schema.json`. The manifest inventories one coherent
SQLite online snapshot and the retained-result set referenced by that exact
snapshot, records the application version and optional build revision, and
states the excluded reconstructable, ephemeral, and externally managed state.
Runtime verification is intentionally stronger than portable structural
validation: it enforces private ownership and modes, exact directory contents,
canonical JSON, file and inventory digests, the current database schema,
SQLite integrity and foreign keys, and database-to-result agreement before a
backup is published or restored.

The same remediation aligns portable worker-facing contracts with their
runtime parsers. Service-operation response v1 and v2 now express outcome,
HTTP-status, error, retry, and receipt consistency. Discovery, advisory, and
scope-review documents reject blank required text and unsafe repository paths.
Closeout declarations reject duplicate obligations and blank reasons, while
closeout obligations distinguish open deadline state from resolved provenance.

Schema validation is useful adapter-side preflight, but it is not an acceptance
decision. Magic Glass Box's runtime acceptance paths are authoritative and
additionally enforce invariants that portable JSON Schema cannot express,
including:

- UTF-8 byte limits rather than Unicode code-point counts;
- uniqueness by one property of an object, such as artifact path;
- strictly increasing supervision schedules;
- relationships between fields and records; and
- repository-relative, portable-identity symlink-graph containment at
  workspace capture and destination application.

An input that passes a published schema may therefore still be rejected by the
runtime boundary that would act on it. Context-dependent graph checks are not
claims that every in-memory record constructor re-audits already admitted
private state. The conformance tests deliberately cover both the shared
structural surface and these documented runtime-only guards; they do not claim
that two different validation languages accept identical input sets.

## Closed workflow projections

The [v1 closeout schema](../schemas/workflow-closeout-v1.schema.json) applies
to the `closeout` object in workflow show and list results once its status
is `closed`. A pending declaration has status `declared` and has no sealed
proof or closeout `plan_binding`. The control room presents a summary.

| Source | Meaning of `plan_binding` |
| --- | --- |
| Proof sealed on schema 59 or later | The [complete identity](../examples/workflow-closeout.json) of the approved selection, environment, readiness assessment, plan revision and disposition |
| Current read of a pre-59 proof | Explicit `null` because the original proof recorded no approval identity |
| Archived pre-59 projection | The field may be absent |

The optional property preserves older v1 documents. Consumers that validate
new output with a cached copy of the schema must refresh it. A binding object
requires all ten fields and accepts no extra properties. It contains no plan
text. The proof digest covers the original sealed document. Reading old proofs
never adds an approval to their bytes, and later obligation resolution changes
the summary without changing the proof digest.
