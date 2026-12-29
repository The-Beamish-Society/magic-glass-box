# Native coordination messaging

**Planned for [M25](roadmap.md#milestone-25-native-coordination-messaging).**
The architecture decision dates to 11 December 2026. The schemas,
implementation and migration are still ahead. Krab carries messages through
M24 and remains a supported choice for existing routes after M25.

## What changes for a project

A reviewer requests changes and sends a note explaining the problem.
The producer's worker stops before reading it. The replacement should see
the unread note once it has authority for the assignment. It should find
the actual decision in the review record even if the note expires. A reply
saying “fixed” leaves the request open until the workflow records the
appropriate action.

MGB will support this exchange directly. It needs to coordinate delivery
with project roles, assignments, worker replacement, the human workspace
and supervision. Krab supplies the existing behavior and the compatibility
fixture. It can stay small and in maintenance mode while MGB owns those
connections.

The first release covers bounded text sent to a project participant or
work route. General chat, public rooms, presence, arbitrary bots, rich media
and transcript capture stay outside the product. Defer attachments, group
fan-out, search and streaming.

## Who can act

| Participant | Identity and access |
| --- | --- |
| Human | Resolve the active local user, project permissions and recipient scope at the time of the operation. |
| Agent | Bind the sender to the project generation, role, profile, work assignment, run, attempt and capability lifetime. Check the current lease. The worker has no reusable login. |
| Supervisor | Identify the system operation, its purpose and the route it may use. Never attribute a system action to a participant. |

A durable route may address a human, project role, work-item or thread role,
or assignment. A worker's access expires separately. A replacement needs
a fresh grant for the same scope before it may see unread work. Fence the
previous attempt even if its client reconnects. Enforce reviewer separation
on replies, relayed messages and history as well as on direct sends.

A **project generation** identifies the active project and its work history.
A **transport generation** identifies the single authoritative carrier for
one route. Replacing a worker changes neither. [Project recovery](roadmap.md#m21b2e-recovery-cutover)
does not migrate mail. Switching carriers does not transfer work or activate
a project. The [same Krab project](roadmap.md#work-on-the-shared-krab-project)
can span the archived and successor project generations. MGB must correlate
claims, verdicts and deliveries to the generation that started them.
A matching project or role alone never grants successor access.

## What a message can establish

MGB validates external input at admission, including worker and browser
requests and carrier responses. The controller attests the routing facts
it can verify. The subject and body remain untrusted participant text.
Authenticated authorship alone cannot establish the truth of a statement.

Questions, answers, approvals, choices, review verdicts, correction requests,
landing receipts, grants and provider effects have their own typed records.
They require an authorized actor, exact target, current version and applicable
policy. A message can link to one of those records. Display or delivery of
the message cannot create, answer, approve, cancel or resolve it. Never run
embedded commands. Never treat a timeout as a decision.

Inside MGB's private state, use the existing transaction, backup and
recovery discipline. Make durable changes and their audit records agree on
restart. Validate anything that crosses the boundary again.

## Restore an older snapshot

An MGB [backup](state-backup.md#restore-contract) captures one point in
time. A carrier or recipient may have moved on. In M25A, restore a snapshot
taken before a delivery, a route change and a body expiry. Start with
affected routes paused and bodies unavailable. Recheck access, retention
and deletion records before displaying any restored text.

Reconcile the authoritative generation, sequence, cursors and send receipts
against surviving evidence outside the snapshot. Preserve deduplication
across the gap. Never replay a send to find out whether it succeeded.
If the evidence is missing, keep the affected work paused, keep uncertain
bodies hidden and show the operator what still needs resolution. Prove
both outcomes with fixtures and repeat against the bridge in M25D.

## Envelope and private content

M25A will establish schemas with failing tests first. Preserve the following
facts without prescribing table or field names here.

| Fact | Why it matters |
| --- | --- |
| Stable message ID, sender-scoped idempotency key and request digest | Reconcile an ambiguous response. Refuse reuse of a key for different content or a different target. |
| Project generation, work scope, recipient route, carrier and transport generation | Prevent cross-project delivery and identify which carrier owns the send. |
| Verified sender and authority reference | Attribute the operation without embedding credentials. |
| Correlation, reply and typed-record references | Recover a thread and find its decisions without interpreting prose. |
| Content type, trust class, UTF-8 byte count and digest | Bound input, apply policy and recognize the reviewed content. |
| Route sequence, timestamps and version | Resume pagination, detect stale updates and measure age within a transport generation. |
| Delivery facts, handling actor and evidence | Distinguish an accepted send from a read, acknowledgement or closure. |
| Retention and expiry | Explain why a body is no longer available while keeping the minimum audit evidence. |

Keep bounded text accessible only through an authorized project inbox.
Escape participant text in every view. Omit bodies from fleet summaries,
work logs, gate evidence, provider records, exceptions and immutable audit
metadata. Restrict even metadata to the viewer's permitted scope. Do not
accept agent transcripts, hidden reasoning, provider request payloads,
credentials or arbitrary files as message content. Body expiry leaves
the minimum lifecycle evidence and a visible expiry marker.

## Delivery and recovery

The CLI, loopback workspace, [worker gateway](agent-gateway.md), supervisor
and carrier adapters share one service contract. Expose only `send`,
`reply`, `list`, `read`, `acknowledge` and `close` to authorized participants.
Keep workers networkless. Hold carrier credentials on the host. A runtime's
built-in messaging may provide an adapter if it preserves MGB's identity,
scope and receipts. Durable work must remain available across runtimes.

1. **Accept.** Check the route, recipient, current authority and limits.
   Persist the logical send before reporting acceptance. An identical retry
   returns the same identity. Preserve accepted items under backpressure.
2. **Deliver.** Use a monotonic sequence within each route generation.
   Persist progress before advancing the cursor. After restart or a lost
   response, reconcile by stable identifiers. When the carrier cannot
   establish the outcome, show uncertainty and hold further delivery attempts
   until repetition is safe and authorized.
3. **Handle.** Record accepted, carrier-delivered, participant-read, handled,
   acknowledged and closed states only where the evidence supports them.
   Allow an explicit policy to close a handled item once its effect is
   durably recorded. Identify that policy as the actor. This frees capacity
   without claiming a human read the text or approved anything.
4. **Supervise.** Bound item count, total bytes, body and page size, send
   rate and retry work. Surface capacity warnings and refusals. Age pending
   deliveries and unanswered requests into attention and escalation. A
   reminder cannot fabricate a response or an acknowledgement.

**Capacity rehearsal.** Fill a route with handled but unclosed items. Verify
that the next send is refused without losing a message. Enable the handling
policy, recover space and retry the same logical send. A pending question
must remain pending. Repeat across a restart and a lost response. The
promise is durable acceptance and deduplication within the stated scope.
Physical delivery may happen more than once.

## Move one route from Krab

Keep the [Krab contract 9 adapter](krab-coordinator.md) available for
compatibility. Krab remains authoritative for its own accounts, sessions,
claims and historical content. No new Krab orchestration features are
required. Different projects may use different carriers concurrently.

For the route selected by an authorized operator, verify its current
transport generation and record the requested change.

1. Pause new sends to the old generation. Record a drain deadline and
   keep the route visibly paused through restart.
2. Drain accepted deliveries and resolve outstanding interactions explicitly
   through their own authorized operations. If an outcome is unknown or the
   deadline passes, stop the cutover and alert the operator. Keep unresolved
   sends pending. A timeout never authorizes a retry or switch.
3. Record the final Krab cursor, outstanding-item dispositions and generation
   checkpoint. Retain bounded object references. Leave private history in Krab.
4. Fence the old generation and atomically make the new carrier authoritative
   at the next generation. Require the same expected generation at commit.
5. Open the new route only after durable activation. On restart, read the
   recorded outcome before offering another action.

**Abandon before fencing.** An authorized operator may cancel a paused
cutover, including a stalled drain. Check the exact operation, current
authority, expected generation and unfenced state in the same transaction
that records cancellation and reopens Krab. Preserve every outstanding
receipt, original send identity and unresolved outcome. Resume unrelated
sends only. A stale cutover cannot commit after cancellation.

Race cancellation against activation and restart after each outcome. Recover
the paused original, the reopened original or the single new route from the
durable record. If activation won, reject the cancellation. If the outcome
cannot be established, keep sends paused until reconciliation.

Never dual-write, silently fall back or bulk-copy private bodies. A return
to Krab requires a fresh explicit generation after the same drain and
resolution checks. Keep the migration record available for audit. Passing
the [M25 exit proof](roadmap.md#milestone-25-native-coordination-messaging)
gives no permission to move production routes.

## Decisions and future work

Set body retention and override bounds, storage and backup placement,
minimum route topology, handling of weaker runtime receipts and criteria
for ending the compatibility window during M25A. Prove each assumption
with happy and sad paths, focused mutation checks and the staged live proof
before relying on it.

Ordinary messaging must work with bounded text alone. Reserve room in the
design for content types, bounded payload references, provenance and route
policy. [Seat quarantine](roadmap.md#horizon-seat-quarantine-and-clean-replacement)
and [latent communication research](roadmap.md#research-before-extending-messaging)
remain unscheduled. M25 authorizes neither an opaque payload nor a broker
or translator to act on a participant's behalf.
