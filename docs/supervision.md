# Autonomous supervision

Magic Glass Box can advance explicitly opted-in work from one long-lived local
process. The supervisor is a dispatcher over durable state, not a second source
of authority: run versions, attempt ownership leases, and SQLite transactions
still decide whether an operation may happen.

Start it with:

```console
PYTHONPATH=src python3.13 -m magic_glass_box --db ./control-plane.db \
  supervisor run --poll-interval 2 --max-workers 4 \
  --max-discoveries-per-tick 240
```

The process initializes or migrates the database, prints its bounded service
configuration, and then performs reconciliation, escalation, and dispatch
passes until stopped. `SIGTERM` and `Ctrl-C` both enter the same graceful
shutdown path. That path stops discovery, waits up to 30 seconds for in-flight
dispatcher work, and then leaves any remaining claims for lease-based recovery.
`--run-timeout` controls the agent wall-clock limit; `--action-lease-seconds`
controls only claims on durable dispatcher work. `--action-timeout` bounds the
entire coordinator call and must exceed the agent limit. When omitted, it is
the run timeout plus five minutes for setup, result capture, and cleanup.
`--log-level` selects stderr diagnostic verbosity and defaults to `WARNING`.
`--max-discoveries-per-tick` bounds the total source rows inspected in one
pass from 13 through 1,024. The supervisor splits that budget across every
action and escalation class, so one large queue cannot starve another.

Transient discovery failures use exponential backoff capped at 60 seconds.
The supervisor does not shorten that delay into another discovery pass merely
to maintain ownership; it renews live action and escalation claims separately
at the lease-heartbeat cadence. Operational diagnostics contain generated
object IDs and sanitized exception class names, never exception messages,
private interaction content, provider output, or credentials.
Lost action/escalation leases and outcome-persistence races emit that same
sanitized metadata instead of disappearing silently.

## Explicit run policy

Automatic launch is never implied by importing work or creating a run. A run
opts in by pinning a strict v1 policy at creation:

```console
PYTHONPATH=src python3.13 -m magic_glass_box --db ./control-plane.db \
  run create --project box-project --profile Worker \
  --work-item wki_<id> --requested-by operator \
  --supervision-policy examples/supervision-policy.json
```

Omitting `--supervision-policy` pins the safe manual default: automatic
execution is disabled and all escalation schedules are empty. Retry and
reassignment successors inherit their predecessor's exact policy.

The published contract is
[`schemas/supervision-policy-v1.schema.json`](../schemas/supervision-policy-v1.schema.json).
The portable schema checks each schedule's shape and entries; the runtime
semantic validator additionally requires strict increasing order. See
[schema-contracts.md](schema-contracts.md). Every schedule contains at most
eight entries and is bounded to 30 days. Its fields are:

| Field | Meaning |
| --- | --- |
| `auto_execute` | Permit the supervisor to claim a queued run and invoke its pinned runtime. |
| `retry_backoff_seconds` | Finite delays between attempts to process a failed dispatch or reminder. The schedule allows one initial attempt and one per delay. A delivery hold can prevent another network request. |
| `interaction_escalation_seconds` | Ages at which an open interaction becomes eligible for a Krab reminder. |
| `attempt_idle_escalation_seconds` | Ages since the latest owner heartbeat that become control-room escalation records. |
| `attempt_lease_expired_escalation_seconds` | Ages since lease expiry that become control-room escalation records. |
| `other_attention_escalation_seconds` | Ages for orphaned active runs, waiting runs without an interaction, and unavailable provider authority. Authority age begins at its first real revocation, expiry, missing/revoked connector, or unsupported historical-direct condition. |

A threshold of zero means “on the first pass at or after the condition begins.”
Schedules are evaluated against the database's UTC clock. Policy is immutable
once the run exists.

`auto_execute` governs new worker launches. Lease-aware reconciliation remains
active for already-started work even under the manual policy: leaving a dead
owner's run permanently stuck is not a safe manual mode. Reconciliation still
cannot take an attempt before its existing ownership lease expires.

## Durable dispatcher ledger

Discovery first inserts a version-bound `supervisor_action`; execution never
runs directly from a query result. The unique action identity is its operation,
subject ID, and subject version. A process then atomically claims that row under
a short lease before calling the coordinator.

Every action query has a per-class SQL `LIMIT` and skips versions already in
the durable ledger. Escalation discovery uses per-class keyset pages and stores
its cursor in SQLite. Cursors wrap after reaching the end, so later age
thresholds are revisited, but a replacement process resumes the prior scan
position instead of repeatedly starting at the oldest row. The combined
candidate count stays below the configured tick budget while each class makes
progress across restarts.

This gives two independent safety layers:

1. competing supervisors cannot own the same durable action concurrently; and
2. the coordinator must still atomically claim the queued run or expired
   attempt under the existing lifecycle rules.

While an action is running, its dispatcher renews the claim without changing
the claim's optimistic-lock version. Polling and shutdown waits are capped by
the renewal cadence, so a healthy owner does not silently lose a long-running
claim. If a coordinator call exceeds the action timeout, the supervisor stops
renewing that claim, stops discovery, performs its bounded drain, and exits
nonzero so a service manager can replace it. Python worker threads are not
force-killed in-process. If the process dies, an action deadline is exceeded,
or a bounded shutdown expires, a replacement may reclaim the action after
lease expiry. The underlying run or attempt transition remains the final
defense against duplicate worker launch or premature recovery. An obsolete
action settles without repeating the effect. Operational failures retain only
a safe exception class. Only the exact base storage-boundary failure and
explicit run-orchestration failures use the pinned finite backoff. Semantic
storage failures such as conflicts and missing records, plus unclassified
director, policy, or programming failures, become `exhausted` after their first
claim instead of replaying an unknown effect; the current workflow projection
returns responsibility to its owner and the control room retains the exhausted
action. Classified failures still become `exhausted` after their final attempt.
There is no unbounded or catch-all retry loop.

During a [recovery freeze](baseline-observations.md#freeze-starts-and-publication),
only `run.reconcile` and `attempt.reconcile` can claim work on that project.
Other pending actions and expired claims with retries left wait for release.
If a freeze blocks a start after the supervisor has claimed it,
`RecoveryFrozenError` is an explicit exception to the conflict rule. The
supervisor defers the current action and restores the attempt it just
claimed. An obsolete action can still settle.

Answered interactions queue their run only when the previous attempt is gone.
An opted-in queued run is then discovered by the same normal action path; no
special in-memory resume signal is required.

Active `implementation-v1` workflows use the same durable action ledger. One
`workflow.advance` action is unique to the execution version that represents a
logical build, review, maintainer, landing, or completion stage. The director
may perform several
idempotent micro-steps while that action remains pending—for example creating a
producer, materializing its candidate, binding a policy, and creating the exact
reviewer. Waiting for a worker or maintainer defers the claim without consuming
its finite retry budget. A stage transition increments the execution version,
settles the old action, and makes exactly one next-stage action discoverable.

Failed producer/reviewer runs, a successful producer result with no candidate
changes, missing typed verdicts, failed validations, provider landing failures,
landing-authority mismatches, cancellations, and an exhausted correction budget
open a durable workflow ruling. The no-change case is the narrow
`producer_failed` outcome; candidate integrity, recovery, and storage failures
remain operational errors and fail closed. An open ruling stops action
discovery for that execution and appears in the control-room attention
projection. `workflow ruling-show` and `workflow ruling-resolve` provide the
explicit operator boundary. A correction-limit ruling may authorize one
additional bounded round. A validation-failed ruling may rerun that exact
immutable validation once, and an exact failed-provider-landing ruling may
authorize one retry of that attempt. Each retry requires its own ruling; neither
path can alter the pinned command, image, policy, or candidate. When validation
has instead exposed a candidate defect, the resolver may name a current exact-
policy `changes_requested` maintainer review that they authored. Resolution
then advances to one bounded correction round at the failed head, binds that
review into the producer's structured `changes_requested` input, and requires
fresh independent review and validation. Without that explicit review ID,
`continue` retains its immutable-validation retry meaning. Other rulings can
only cancel.

For activated workflows, only the activation's pinned owner may resolve a
ruling, including cancellation. A correction-limit continuation is available
only after the configured ceiling is reached and consumes the execution's one
immutable, single-round ceiling-extension artifact. Pre-policy histories retain
their prior active-user compatibility authority without gaining activated
policy status.

Waiting at landing is not an operational failure and does not spend retry
budget. Manual workflows wait for an explicitly issued plan and receipt;
provider workflows wait for their explicit target and active capability;
dependency or ref drift waits for the existing queue's dependency/refold
actions. A landed receipt advances through a separate `completion` version so
a replacement supervisor can finish the atomic closeout after process death.

Active `discovery-v1` executions follow the same restart-safe shape through a
version-bound `discovery.advance` action. The Discovery director creates at
most the exact pinned investigator or coordinator run for the current stage,
then defers without spending retry budget while that run is active. A terminal
investigator must have produced its exact typed trace; a terminal coordinator
must have produced a final `GO` or `NO_GO` ruling. Those evidence IDs and
digests are retained in the stage-transition event before the next version is
discoverable. Failed runs and successful runs missing required evidence fail
the prescription explicitly. `ASK_HUMAN` remains on the ordinary durable
interaction path, so a replacement supervisor can continue after the answer
without an in-memory wake-up.

Active `advisory-review-v1` executions use a distinct version-bound
`advisory.advance` action. The bounded director creates three blind reviewer
runs, three fresh challenge runs using the same pinned profile revisions, and
one separate coordinator run. It defers without consuming retry budget while
any required run remains active. A phase advances only after every required
run succeeds with its exact typed artifact; a failed run or a successful run
without evidence fails the advisory execution explicitly. Completion requires
the coordinator's `advisory_only` report. A stale action is harmless, and a
replacement supervisor reconstructs every decision from the execution ledger
rather than process memory.

Selected work-planning prescriptions use the same ledger through a
version-bound `planning.advance` action. Discovery enqueues one action for each
version of a selection in `selected`, `needs_refinement`, `ready`, `planned`,
or `changes_requested`, in bounded batches, oldest first. The director creates
at most one read-only, gateway-only planner run for the exact selection and
plan sequence, then defers without spending retry budget while that run is
`preparing`, `running`, `waiting_for_input`, or `paused`, or while its queued
launch action can still run. The initial run must submit typed readiness and,
when ready, plan artifacts through the gateway. A correction run receives the
exact prior plan and human disposition and may submit only its corrected plan.
Correction-ceiling continuation
requires one durable project disposition-authority ruling; after that bounded
extension is used, the owner must replan or cancel. Replacement supervisors
reconstruct responsibility from selection, run, artifact, disposition, and
ruling records rather than planner transcripts.

A selection whose planning cannot proceed ends in `failed` with one
`work_planning.failed` event that names the cause; it never stays in flight
waiting on a step nobody can take. The causes are:

- the bound planner run ended without its required artifact, or ended in any
  state other than `succeeded` (the event names the run);
- the planner run could not be admitted, for example because a pin changed
  after selection, the selector's account was deactivated, or the pinned
  profile no longer meets the planner contract (the event carries the refusal
  and no run);
- the queued planner run's exact `run.execute` action exhausted its finite
  launch policy (the event names the run, action, and last error code);
- the selection's current `planning.advance` action was exhausted, by one
  failure that is not retryable or by four attempts lost to storage faults or
  abandoned leases, while the next step was one only the director takes (the
  event names the action and its last error code);
- the selection was in flight when schema 58 arrived and the director would
  have to wait on, or build on, a planner run that was never bound to it: it
  is `ready` and awaits a plan, the M20A run that wrote its refinement or plan
  has not succeeded, or changes were requested on its plan.

A lost race and a transient storage fault are not causes: the first completes
the stale action, and the second is retried with backoff.

An exhausted action alone does not end a selection that something else can
still move. A wait that defers cleanly does not forgive earlier failed
attempts, so four faults spread over a long wait exhaust the action while the
planner is healthy. The selection stays in flight while its latest bound
planner run is `preparing`, `running`, `waiting_for_input`, or `paused`: the
planner's submission moves it to a new version with a new action. A `queued`
run stays in flight only while its exact `run.execute` action remains pending
or claimed; exhaustion proves no launch path remains.
It also stays where it is once the run that wrote its refinement or current
plan has succeeded and that record waits on the selector or the disposition
owner. Discovery fails it only when neither holds: no planner run is bound for
the artifact it awaits, or the run ended without what it owed.

A refinement or plan that schema 57 recorded from an M20A planner run is
treated the same way once that run has succeeded. The director leaves it with
its selector or disposition owner, so a migrated plan can be approved whether
the owner or the supervisor reaches it first. Requesting changes on it ends
the selection, because a correction needs the bound run that wrote the plan.
While that run is live, or once it has ended any other way, the selection
fails.

A migrated selection that is still `selected` has nothing written for it yet,
so the director asks for its planner run as it would for a new selection,
whatever became of its M20A run. Admission refuses that run: the profile
version the selection pins was stored at schema 57, which had no planning
submission capability, so it cannot carry the planner's gateway contract. The
selection fails with the refusal as its cause.

The director does not invent a second wall-clock deadline. Launch is bounded by
the exact `run.execute` action's finite retry policy: while that action can run,
the queued planner remains live; once it exhausts, discovery fails the
selection and retains the action for the control room. Preparing and running
attempts remain bounded by their leases and run timeout.

`failed` is final for that exact selection. Its pins cannot be selected again:
the same work-item version, context version, source revision, planner profile
version, configuration version, and thread generation name the same selection.
Recovery is a materially new selection, for example at a new source revision
or after the work item or project context changes; the failed selection then
reports `superseded_selection`. If the planner profile lacked the planner's
gateway contract, as every profile stored at schema 57 does, it first needs a
new version that carries it; until then selection is refused.

Selection is an admission fact. Revoking a selector's selection authority
after a selection was admitted stops further selections by that user; it does
not stop the read-only planning already admitted, whose plan still needs a
current disposition authority to become effective.

Each selection record projects one `responsibility`: the kind of actor that
must act next, its `subject`, and the single `next_action`. The subject is the
pinned planner profile's name for `planner`, the selector's handle for
`selector`, `project_plan_disposition_authority` for `plan_disposition_owner`,
and `control_plane` otherwise.

| State | `kind` | `next_action` |
| --- | --- | --- |
| `selected` | `planner` | `submit_work_readiness` |
| `needs_refinement`, authoring run still live | `control_plane` | `await_readiness_authoring_run` |
| `needs_refinement`, authoring run succeeded | `selector` | `refine_work_item` |
| `ready` | `planner` | `submit_work_plan` |
| `planned`, authoring run still live | `control_plane` | `await_plan_authoring_run` |
| `planned`, authoring run succeeded | `plan_disposition_owner` | `disposition_current_plan` |
| `changes_requested` | `planner` | `submit_corrected_work_plan` |
| `ruling_required` | `plan_disposition_owner` | `resolve_ruling` |
| `replan_required` | `selector` | `create_materially_revised_selection` |
| `approved` | `implementation_director` | `admit_producer` |
| `failed` | `selector` | `inspect_failure` |
| `cancelled` | `selector` | `none` |

Staleness overrides the table for a selection that is `selected`,
`needs_refinement`, `ready`, `planned`, `changes_requested`, or `approved`.
Once any of its pins is stale, the responsibility is the selector's with
`create_materially_revised_selection`; once a newer selection supersedes it
(or supersedes a `replan_required` selection), nothing remains to do and the
next action is `none`. A stale approval is not effective and admits no
producer. `ruling_required`, `failed`, and `cancelled` keep their own entry.

## Provider recovery

An explicit provider quota, rate-limit, or overload refusal creates one active
provider-recovery record and moves the same run to `paused`. The provider
invocation outcome, bounded retry delay, eligibility timestamp, category,
attempt, and recovery identity are committed atomically; prompt and response
content are not retained. Ambiguous calls and ordinary upstream failures do
not enter this path.

The attempt heartbeat reports the pause to its current owner, which stops the
container through the normal run-labeled cleanup path. A clean or failed exit
while the run is paused closes the disposable attempt as `interrupted` and
leaves the run paused. If the owner dies instead, ordinary lease-expiry
reconciliation performs the same cleanup; eligibility never authorizes the
supervisor to overlap a live attempt.

Every discovery pass also checks eligible recovery records. A run can move
from `paused` to `queued` only after its active attempt is gone and it has no
open interaction. Human answers remain accepted while provider recovery is
active, so an unanswered question cannot be skipped and an answer cannot be
lost. The recovery transition is optimistic, audited, and idempotent. A manual
policy stops at `queued`; only an immutable policy with `auto_execute` creates
the normal `run.execute` action. Cancellation settles the recovery as
`cancelled` and prevents a later wake-up.

The supervisor advances an interaction only after durable state says it is
answered. It sends age-based reminders but does not scan Krab activity and
guess which message is a response. An operator explicitly binds the response
item through the CLI or loopback control room. For Krab schema-v8 metadata,
MGB requires its trusted `in_reply_to_item_id` to equal the exact request; the
legacy absent-field form remains accepted during rolling compatibility.
Automated inbox consumption requires a later durable cursor and acknowledgement
loop rather than an ad hoc background poller.

## Escalation and privacy

Each escalation is unique by condition, subject, and configured threshold.
Local conditions become delivered control-room records immediately. Open
interactions use Imitation Krab's item-reminder endpoint with an empty JSON
object and a durable idempotency key. Before delivery, Magic Glass Box verifies
that the interaction is still open. An answer that wins the race causes the
reminder to be dismissed. After a recognized Krab capacity refusal (HTTP 429), the next
scheduled attempt derives a fresh delivery key. The escalation identity
and retry budget stay fixed. A timeout or lost lease alone never rotates
the key. If a send times out, later attempts check the existing intent
and stop before another send. As long as the question stays
open, a conflict counts as a failed attempt. After the configured delays the
escalation stays visible as `exhausted`. Check the question and the
[Krab recovery record](baseline-observations.md#reconcile-the-shared-krab-project)
before taking action. Exhaustion never answers the question.

Reminder delivery runs in a separate bounded worker
pool, carries an explicit HTTP timeout shorter than its renewable claim lease,
and therefore cannot stall the supervisor's action-discovery loop.

The escalation ledger contains IDs, kinds, thresholds, state, retry metadata,
and optional Krab event sequence only. It contains no question, answer, prompt,
work-log entry, response body, or transcript. A reminder identifies the
existing private item; it does not create or copy another message.

The CLI and browser control room expose:

- every visible run's pinned supervision policy;
- active, resumed, and cancelled provider recoveries with bounded eligibility
  metadata;
- pending, claimed, succeeded, and exhausted dispatcher actions;
- escalation threshold, channel, and delivery state;
- safe error classes for exhausted work; and
- `age_seconds` for current attention conditions.

## Proof boundary

Run the repeatable supervisor proof with:

```console
make live-supervisor
```

It uses the real database and schema-v10 supervision tables, action and
escalation ledgers, supervisor threads, lifecycle transitions, attempt leases,
and two competing supervisor identities. A deterministic actuator stands at
the already-tested coordinator interface, so this proof needs neither Docker
nor a model provider. The separate runtime-adapter proof exercises the real
coordinator and Docker path.

The proof demonstrates an explicitly automatic queued run, an answered run, a
manual queued run, one expired attempt, one still-live attempt, and a stalled
interaction with two thresholds. Every expected operation occurs once and all
durable evidence is checked after both supervisors finish.

`scripts/check_live_krab_transport.py` separately sends and idempotently
replays the empty-body reminder against a real local Imitation Krab HTTP API,
then verifies that private request and response content never enters Magic
Glass Box state.
