# Native coordination messaging

**Status:** accepted architecture direction for M25; not implemented

**Decision date:** 2026-12-11

## Decision

Magic Glass Box will own the bounded coordination-messaging semantics required
to operate its projects. Imitation Krab remains the current carrier and a
supported compatibility transport while it enters maintenance mode. MGB will
not remove Krab routes until an operator performs an explicit, evidenced
per-project or per-route cutover.

This is a coordination fabric, not a general chat product. It exists so a
human, agent, replacement agent, reviewer, and supervisor can exchange durable
work-scoped information without sharing a terminal, a vendor session, a raw
messaging client, or reusable credentials.

## Why this belongs in MGB now

Krab validated the important ideas early: durable private delivery, stable
identity, explicit roles, bounded queues, optimistic transitions, replies,
acknowledgement, and safe coordinator recovery. MGB now needs those semantics
to evolve in lockstep with its project roles, work items, assignments,
supervision, browser workspace, runtime gateway, and eventual typed-payload
research. Keeping that expanding product contract in a separate maintenance-
mode project would either stall MGB or force orchestration concerns back into
Krab.

The work was not wasted. Krab is the reference behavior, current production
carrier, compatibility fixture, and migration source. MGB is taking ownership
because the product boundary changed, not because the earlier boundary was
wrong.

## Product boundary

Native coordination includes only what governed project work needs:

- project- and role-scoped routes;
- bounded send, reply, list, read, acknowledge, and close operations;
- durable delivery state, cursors, idempotency, capacity, and backpressure;
- human and agent inbox surfaces over the same meanings;
- restart-safe supervision, aging, and escalation; and
- explicit carrier selection, compatibility, drain, and cutover evidence.

It does not include social discovery, public rooms, presence, reactions,
arbitrary bots, rich-media chat, transcript capture, hidden-reasoning exchange,
or provider-native escape hatches. Attachments, fan-out groups, search, and
streaming are excluded from the first native slice unless a concrete M25 proof
cannot be completed without one.

## Authority and trust

The envelope and its server-attested delivery metadata are trusted MGB state.
The body is untrusted participant content even when its sender is authorized.
No body, subject, translator output, embedded command, or model-generated prose
may grant a capability or cause a durable privileged transition.

Questions, approvals, choices, review verdicts, correction requests, landing
receipts, credential grants, and provider effects remain typed MGB records with
their own actor, target, expected version, and policy checks. A message may
reference one of those records and explain it to a participant. It cannot
create or resolve one by being parsed.

MGB's private state directory remains trusted control-plane state after input
has crossed its validation boundary. Ordinary atomic writes, transactions,
foreign keys, restrictive filesystem permissions, coherent backup, and the
existing recovery discipline apply. The implementation should not treat every
internal read as a hostile local-shell race. The hostile boundaries are the
worker, browser input, carrier response, imported body, and future opaque
payload at admission time.

## Conceptual envelope

M25A will freeze schemas RED-first. The conceptual contract contains these
facts without committing the roadmap to table or JSON names:

| Fact | Purpose |
| --- | --- |
| Message ID and idempotency key | Give one logical send a stable identity across ambiguous retries. |
| Project/work scope, route, and transport generation | Prevent cross-project delivery and bind exactly one authoritative carrier. |
| Sender principal and recipient route | Bind production to exact authority while allowing a durable role or assignment route to survive worker replacement. |
| Correlation and reply IDs | Preserve a bounded thread and typed-interaction relationship without inferring one from prose. |
| Content type, trust class, size, and digest | Validate framing and distinguish untrusted content from control metadata. |
| Route sequence and timestamps | Support deterministic pagination, cursors, aging, and restart. |
| Delivery, read, handled, acknowledgement, and close state | Record only distinctions MGB can honestly attest. |
| Retention and expiry | Bound private content independently of immutable authority evidence. |

The ordinary first content type is bounded UTF-8 text. Message bodies are
available only through authorized project routes. They do not appear in the
global control-room projection, work log, gate evidence, provider records,
diagnostic exceptions, or immutable audit metadata. The audit trail records
the envelope identity, digest, actors, carrier, and state transitions—not the
body. MGB does not accept agent transcripts, chain of thought, provider request
bodies, credentials, or arbitrary files as ordinary message content.

Deletion or expiry of a body does not rewrite authority history. The retained
envelope records that content expired under the selected policy and preserves
only the minimum digest and lifecycle evidence needed to explain the system.

## Principals and surfaces

A human principal binds to one active local MGB user and explicit project
authority. An agent principal binds to the exact project, role, profile,
assignment, run, attempt, and capability lifetime that created it. It does not
impersonate the human who launched the work or retain a reusable login after
its authority expires. System sends name the exact supervisor operation that
created them.

A recipient route is durable separately from a disposable agent principal. It
may name a direct human, project role, work-item/thread role, or assignment.
MGB authorizes the current consumer against that scope. A compatible
replacement can therefore receive unread assignment messages after acquiring
the durable assignment; it does not inherit the dead attempt's vendor session,
credentials, or private runtime inbox. The first slice does not need arbitrary
user-created group chat to provide that continuity.

The service layer is the sole semantic API. The loopback workspace, CLI,
networkless worker gateway, supervisor, and carrier adapters call the same
operations and receive the same IDs and versions. A model runtime's built-in
agent-to-agent messaging can be used as an ergonomic delivery adapter when it
can preserve the MGB envelope and receipt contract. Vendor messaging is never
the only durable record and never changes project authority by itself.

## Delivery semantics

MGB should promise durable accepted state and deterministic replay, not
magical exactly-once delivery. A stable message ID plus caller idempotency key
deduplicates one logical send. A monotonic sequence belongs to one route and
transport generation. Explicit cursors and acknowledgement make recovery
observable. Accepted, carrier-delivered, participant-read, handled,
acknowledged, and closed are separate only when MGB has evidence for them.

Mailbox item count, total bytes, message size, page size, send rate, and retry
work all have configured ceilings. Capacity refusal is visible and does not
discard an accepted item. A handled-message policy may close items after MGB
has durably consumed the state they carried, preventing the historical failure
where already-processed messages filled every route. Such a close is labelled
as policy handling; it never claims that a person read or approved the body.

Ambiguous carrier responses are reconciled by stable identifiers before
another send. The supervisor owns bounded retry, aging, reminders, and stale-
delivery attention. It does not fabricate a reply, advance a typed interaction
from prose, or acknowledge on behalf of a participant.

## Carrier generations and Krab cutover

Each project route selects one carrier at one optimistic transport generation.
The initial carrier may be Krab. Native delivery becomes another carrier only
after M25's contracts and proofs pass.

A Krab-to-native cutover is:

1. stop admitting new sends to the old generation;
2. drain or explicitly resolve every open interaction and accepted delivery;
3. record the final Krab cursor, bounded outstanding-item disposition, and
   generation checkpoint;
4. fence the old generation;
5. atomically activate native delivery at the next generation; and
6. admit new sends only after that activation is durable.

MGB never dual-writes one logical message, silently falls back after a carrier
error, or bulk-imports Krab bodies and transcripts. Historical private content
stays in Krab. MGB retains bounded Krab object references and cutover evidence.
A return to Krab is a new explicit generation after native work is drained or
resolved, not an automatic failure path. Different projects may select Krab
and native carriers concurrently throughout the compatibility window.

Krab contract 9 remains a pinned compatibility fixture. Maintenance fixes may
address security, correctness, or declared wire compatibility. MGB does not
require new Krab orchestration features to complete M25.

## Structured and latent payload seam

Ordinary messaging must work without latent-A2A research. M25 reserves only a
content-type registry, bounded payload reference, provenance, trust class, and
route policy so a later milestone does not need to redesign addressing and
delivery. Round 2 leaves the interlingua stage closed and unscheduled; the
current disposition and demand gate are recorded in
[latent-a2a-research.md](latent-a2a-research.md).

A future mathematical interlingua is not an ordinary message body. The broker
performs deterministic framing and authority checks plus explicitly imperfect
heuristic anomaly detection. A suspicious payload and every derivative remain
quarantined; action effects are held; a scoped route kill and a separate
operator-controlled global kill are available. Audit translators may render a
human interpretation, but that output is not proof of semantic equivalence or
permission to act.

The ordinary ledger keeps a digest and provenance. Raw mathematical payloads,
when separately authorized for research, live in an encrypted, quarantined,
expiring evidence store. Inspectable ordinary evidence and the normal MGB gates
remain mandatory for every privileged decision. Promotion of that seam is a
separate research authorization after the demand, quality, containment, and
semantic-gap gates pass.

## Delivery plan and proof

M25 is split into four independently reviewed checkpoints:

1. **M25A:** principals, envelope, route generations, retention, and ledger;
2. **M25B:** mailbox operations, gateway capability, supervision, capacity,
   retry, and runtime-adapter ergonomics;
3. **M25C:** authorized human inbox, safe rendering, attention, and typed-
   action separation; and
4. **M25D:** Krab bridge, drain, explicit cutover, coexistence, and rollback.

The milestone exit proof is defined in [roadmap.md](roadmap.md). It must include
one human, two role-separated agents on at least two runtime adapters, restart
and lost-response recovery, capacity and hostile-content cases, authority
negatives, one owned Krab-to-native cutover, and one still-live legacy Krab
project. Passing tests alone does not authorize cutover of a real project.

## Decisions intentionally deferred to M25A

- default body-retention duration and project-level override bounds;
- whether content storage shares the private control database or uses a
  separately backed-up private store behind the same service boundary;
- the minimum route topology needed beyond direct human, agent, and system
  recipients;
- how runtime-native messaging adapters report weaker delivery receipts; and
- the length and release criteria of the Krab compatibility window.

These decisions require concrete schemas, RED-first happy and sad paths,
branch-aware coverage, meaningful mutation checks, and a live proof. They are
not reasons to pull M25 ahead of the M20-M24 dependency chain.
