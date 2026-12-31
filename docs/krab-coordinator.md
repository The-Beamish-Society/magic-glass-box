# Krab coordinator hooks

Magic Glass Box can use an operator-owned Imitation Krab identity without
copying its bearer token into the repository, the control-plane database, a
worker workspace, or command output. The control plane retains only a
`file:/...` credential reference and the stable Krab user ID returned by
`whoami`. Every later command resolves the private file, authenticates again,
and rejects a token that now belongs to a different user ID.

Krab remains authoritative for project membership and roles, session
participation, item transitions, optimistic versions and inbox cursors.
These hooks do not recreate that authority in MGB and do not shell out
to Krab's raw CLI.

## Independent reviewers

Use a distinct Krab user for each independent reviewer. An administrator
assigns the role on each project. Rotating a token preserves the same
identity and history. Put findings in the body of a message
to the coordinator. Keep titles neutral because members and coordinators
can see them across the project.

A project may report the `reviewer` role alongside `member`, `coordinator`
and `admin`. A reviewer can see shared claim status, assignment, version and
round. Their messages and review notifications are limited to conversations
they took part in. Gaps between visible activity sequence numbers are normal.
Each event must advance beyond the requested cursor and the previous event.
An empty page keeps the cursor unchanged. A reviewer on one project can still
coordinate another. Only a coordinator or administrator on the target
project can approve a claim or supply its recovery inventory. MGB checks
the role again after the inventory read.

## One-time binding

The token's parent directory must be private to the operator (`0700`) and the
regular token file must be private (`0600`). It may not be a symlink or a
multiply linked file.

```console
magic-glass-box init
magic-glass-box krab instance-add local-krab \
  --url http://127.0.0.1:8765
magic-glass-box krab identity-add local-krab \
  --token-file ~/.config/imitation-krab/coordinator.token
```

`identity-add` verifies the credential immediately. It stores the stable user
ID, cached handle, token version, and credential reference—not the token.

Every instance registration has an explicit wire-schema contract. New and
migrated registrations default to schema 7. MGB does not inspect a server
version to change that selection. After the operator has separately deployed
and verified a compatible Krab server, the selection can be advanced with an
optimistic version check:

```console
magic-glass-box krab instance-contract local-krab \
  --schema-contract 8 --expected-version 1

# After separately verifying the Krab 0.8 atomic-review contract:
magic-glass-box krab instance-contract local-krab \
  --schema-contract 9 --expected-version 2
```

Each selection increments `contract_version` and appends an immutable audit
event. The current contract and version are visible in the control-room
snapshot. Select the contract explicitly. If the server cannot honor it,
the operation fails visibly and MGB never retries under an earlier contract.

**Krab 0.8.5 uses database schema 11. MGB still uses contract 9** for the
atomic claim-review operations introduced with Krab 0.8. Existing contract-9
instances need no configuration change for reviewer roles. Krab 0.8.3
uses database schema 10 and supports the same atomic operations.

## Read-only operations

```console
magic-glass-box krab projects local-krab --as-user coordinator
magic-glass-box krab sessions local-krab magic-glass-box \
  --as-user coordinator
magic-glass-box krab inbox local-krab magic-glass-box \
  --as-user coordinator --unread --limit 50
magic-glass-box krab item-show local-krab magic-glass-box \
  ses_<id> itm_<id> --as-user coordinator

magic-glass-box krab claims local-krab magic-glass-box \
  --as-user coordinator --kind issue --external-id owner/repository#42
```

Project activity remains metadata-only. The identity inbox and item view are
deliberately private-content operations and return bodies or notes only to the
authenticated participant. MGB does not persist those bodies or notes as part
of these commands.

`inbox --unread` starts after Krab's durable acknowledgement cursor. An
explicit `--after N` is an independent cursor read; the two modes are mutually
exclusive. Reading never acknowledges an event.

Unfiltered claim queues remain available under every selected contract. The
exact, case-sensitive `--external-id` query requires schema 8 or later. Under schema 7,
MGB rejects it locally rather than guessing that a newer server might accept
it.

Krab 0.8.1 and later may add bounded `capacity_warnings` to ordinary inbox
metadata. MGB validates and returns those trusted route-capacity facts without
persisting private inbox content or treating a warning as workflow authority.

## Verify an inbox acknowledgement

For an uncertain inbox acknowledgement on a registered project, take
the operation ID from the recovery work review. Use the same account
in a private terminal. Like every inbox read, this can display private
content.

```console
magic-glass-box krab inbox local-krab magic-glass-box \
  --as-user coordinator --limit 1 --reconcile-ack "$operation_id"
```

This option records local evidence only when Krab's monotonic cursor
has reached or passed the requested position. MGB verifies the project
identity, generation, operation and account. The outcome is `observed`.
It establishes the cursor position without attributing it to a particular
request. The original key stays closed. If the cursor is behind, the hold
remains. Ordinary inbox reads leave the operation untouched.

## Explicit mutations

Every mutation requires a caller-chosen idempotency key. For a project
registered in MGB, writes target generation 1 unless you pass
`--generation N`. A freeze blocks new writes. MGB records the intent
before sending. Use the recorded outcome to choose what to do next.

- After a verified success, only an exact replay with the same key and
  payload can use the existing receipt.
- After a definite refusal, such as a stale version or a full queue,
  address the cause and use a new key. The refusal stays in the audit
  record. A later refusal cannot replace an earlier success.
- After a timeout, invalid return, conflicting idempotency key or lost
  receipt, stop. Both the key and affected operation stay blocked across
  restarts. Do not switch keys or send a probe. An inbox hold applies to
  that account. A session creation hold applies to the same creator,
  label and participant set.

See [Krab recovery](baseline-observations.md#reconcile-the-shared-krab-project).

A successor needs fresh evidence for a claim. The same external reference,
claim ID or assignee cannot establish ownership. A reply or status change
needs a delivery in the current scope. Shared inbox acknowledgement and
session closure remain blocked on successor generations.

The standalone coordinator can still serve projects outside MGB. For
those projects, retries must reuse the exact key and payload.

```console
magic-glass-box krab session-create local-krab magic-glass-box \
  --as-user coordinator --label "M15 review" \
  --participant coordinator --participant reviewer \
  --idempotency-key mgb.session:<stable-key>

magic-glass-box krab send local-krab magic-glass-box ses_<id> \
  --as-user coordinator --to reviewer --title "Review candidate" \
  --body-file ./request.md --idempotency-key mgb.item:<stable-key>

magic-glass-box krab send local-krab magic-glass-box ses_<id> \
  --as-user coordinator --to producer --title "Changes requested" \
  --body-file ./changes.md --in-reply-to itm_<request-id> \
  --idempotency-key mgb.item:<stable-reply-key>

magic-glass-box krab item-status local-krab magic-glass-box \
  ses_<id> itm_<id> --as-user coordinator \
  --status open.needs_changes --expected-version 2 \
  --note-file ./changes-requested.md \
  --idempotency-key mgb.status:<stable-key>

magic-glass-box krab inbox-ack local-krab magic-glass-box \
  --as-user coordinator --through 42 \
  --idempotency-key mgb.inbox:<stable-key>

magic-glass-box krab claim-submit local-krab magic-glass-box clm_<id> \
  --as-user producer --kind issue --session ses_<id> --to reviewer \
  --expected-version 3 --body-file ./submission.md \
  --idempotency-key mgb.claim-submit:<stable-key>

magic-glass-box krab claim-review local-krab magic-glass-box clm_<id> \
  changes_requested --as-user reviewer --kind issue --session ses_<id> \
  --expected-version 4 --body-file ./review.md \
  --idempotency-key mgb.claim-review:<stable-key>
```

Message bodies and review notes are file inputs so private text does not need
to appear in the process argument list. They are read once with Krab's byte
limits and strict UTF-8 validation. Status changes require the observed item
version; changes-requested and rejected outcomes require a note. Inbox
acknowledgement is separate and monotonic, so an operator can process an event
before marking it handled.

Reply creation is enabled only under a selected schema-8-or-later contract.
For a new item MGB omits `in_reply_to_item_id`; when creating an actual reply it
sends the exact non-null request item ID. Krab always emits the response field,
using explicit `null` for a new thread and the exact request item ID for a
reply, and MGB requires that field on private item and inbox responses. Schema
7 omits the request field, accepts legacy omission or explicit null on
responses, and still rejects a present contradictory binding.

Atomic submission and verdict commands require selected contract 9. MGB
validates the updated claim, optimistic version, review round, receipt item,
claim link, creator/recipient route, response body, and notification sequence
as one correlated result. `changes_requested` returns the assigned claim to
`active`; `approved` completes it as `done`. The operation does not select a
reviewer, infer a workflow, or persist the untrusted submission/verdict body.

Closing a session is also explicit and idempotent. Krab permits it only for the
session creator or a project admin and only after every item is terminal.

## Cross-version compatibility proof

The development proof starts only an ephemeral loopback Krab server and uses
temporary Krab and MGB databases. It never probes or changes a registered Krab
instance. Pass the expected database schema with `--krab-schema` (default 7).
The proof reports the checked schema as `krab_database_schema` and the
selected wire contract as `mgb_schema_contract`. Schemas 7 through 10 retain
the legacy `krab_schema_contract` alias for the database schema. The proof
never retries under another contract.

```console
PYTHONPATH=src python scripts/check_live_krab_transport.py \
  --krab-source ../imitation-krab/src \
  --krab-schema 11 \
  --expected-source-commit 24824ff7dd604873b3decb7d2f4a9ed911dc5426
```

This example expects a clean checkout of Krab `v0.8.5`. To exercise the
pinned release without switching the sister checkout, run
`PYTHONPATH=src python -m unittest tests.test_live_krab_transport` with
the Krab commits available locally. The tests create temporary detached
checkouts. When an expected commit is supplied, the proof checks the exact
40-character commit and a clean checkout. The proof also reads Krab's published
resource schema and verifies that reply metadata is absent under schema 7 or
required, nullable, and private-surface-only under schema 8 or later. It then exercises
the live HTTP transport, idempotent replay, private inbox, project activity,
and interaction acceptance. Schema 8 additionally proves exact reply binding,
missing/wrong-link rejection, and exact/no-match/project/kind work-claim
filtering. Database schemas 9 through 11 also exercise the published
submission and review schemas, submission replay, changes requested,
resubmission and approval through MGB contract 9.

The schema 11 proof checks two reviewers in the same session on the same
claim. It compares their filtered activity to the coordinator's view and
checks that an empty page preserves the cursor. Both reviewers see the same
claim metadata. The control room still reads shared claims through the
coordinator. The proof checks the roles Krab actually returned for both
projects and records them in `coordinator_roles`. It fails if the coordinator
is missing the reviewer role on the second project.

Local tests use an existing sibling checkout. Without it, the role,
activity and claim checks still run and the live class skips. Both required
GitHub Actions test lanes fetch the four pinned public Krab snapshots
into a temporary repository and run the live class. A failed fetch fails
the check. No token or running daemon is needed.

Release evidence must pin an exact clean Krab commit. The proof only uses
its temporary instance and leaves registered instances unchanged.

## Intended use

This is an operator/coordinator edge over the existing typed Krab client. It is
not a worker capability: sandboxed agents continue to receive only their
run-scoped MGB gateway. It is also not an autonomous inbox consumer. A future
supervisor policy may decide when to read or acknowledge coordinator work, but
this surface makes those decisions possible without handing MGB or a worker an
unrestricted Krab command client.
