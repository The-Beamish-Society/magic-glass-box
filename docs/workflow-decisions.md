# What did the operator approve?

Use this walkthrough to test what a person believes a decision will do
against what the controller records and permits. A, B and C each identify
an exact commit and tree in a disposable project.

Through [PR #29](https://github.com/The-Beamish-Society/magic-glass-box/pull/29),
the CLI on main supports [observation and admission](baseline-observations.md#decide-on-a-baseline),
[paged comparisons](baseline-observations.md#review-a-comparison-in-pages),
[recovery freezes](baseline-observations.md#freeze-starts-and-publication),
successor plan confirmation, a
[Krab inventory](baseline-observations.md#reconcile-the-shared-krab-project)
and [explicit activation](baseline-observations.md#activate-a-confirmed-successor).
[Dispatch checks and receipts](baseline-observations.md#after-admission) shipped in PR #29.
This revision also rechecks review and landing readiness.
Compare [the candidate with its base](baseline-observations.md#review-and-landing) separately from target drift.
The screen and replacement exercises describe future
proofs for M22–M24. See [delivery status](roadmap.md#milestone-21-project-baseline-drift-awareness).

## A decision that can go stale

The project has admitted A. A developer has an approved plan pinned to A.
The observer records B on the same branch. B updates a dependency lock,
changes a test expectation and removes a file. The operator opens the
comparison. Before the operator confirms B, the observer records C.

What should happen if the operator presses **Admit B**?

The current admission check refuses the stale request and leaves A admitted.
The operator has reviewed B only. A fresh comparison can offer A → C for
review. The planned workspace should explain the refusal, show what changed
and require a new decision. It must never silently substitute C.

This example assumes MGB recorded C in the same project, source and branch.
The controller also checks the selected Git ref again before recording
admission. That check cannot lock an external branch. If a local mirror
still reports B, show the source and observation time. MGB cannot attest
to changes that never reached that mirror.

## Applying the six questions

The [roadmap questions](roadmap.md#human-agent-protocol-analysis) apply to
the person, the client and the controller separately. The client can send
a stale request even when the person understood the screen perfectly.

| Question | Answer for this decision |
| --- | --- |
| Who sent what? | The observer records a fact about a selected source. The operator requests admission through a client. The controller checks the actor's authority for this project at submission. |
| What can each verify? | The operator can compare A and B against the selected repository. The controller can match the project, context, source, branch, observation, proposed head and tree, and prior admission to durable state. |
| What information is needed? | Show A → B, removed paths, the lock and test changes, any omissions and which work may need reconsideration. Describe what accepting or declining would change. |
| Who influenced it? | A repository author controls the patch, title and test expectation. The observer establishes object identity. A green result against the changed expectation alone cannot establish that the old behavior still works. |
| What catches a mistake? | The controller can catch a superseded comparison. It cannot tell whether a deliberate behavior change is right for the project. Independent evidence and a named decision maker are still needed for that judgment. |
| What is granted or owed? | Successful admission selects the project baseline. Affected work needs a disposition. Admission cannot edit a running workspace, approve a replacement plan, publish a candidate or settle a pending ruling. |

## Replay one change at a time

Use the same project for each row. Start at A except for first admission.
For each run, record the facts visible at the decision, the choice, the
controller's result and who owns anything still open. Repeat after restart.

| Variation | Expected evidence | Where to verify |
| --- | --- | --- |
| No baseline has ever been admitted | Show first admission explicitly. The comparison pin supplied to the observer cannot fill the gap. | M21B |
| B is observed and the operator declines | A remains admitted and the observation is visible. | M21B |
| B is admitted while current | The admitted pair is B. The running workspace still contains A. | M21B |
| Dispatch after each of those decisions | Observation alone leaves the plan eligible if all other checks pass. Admission of an affecting change blocks a new start under the old approval. Preserve the approval in history. | M21C |
| C arrives before confirmation | The stale request changes no admission. Display the new evidence before a fresh decision. | M21B |
| The latest read fails | Preserve the last verified pair and expose the failed read. A step requiring fresh evidence waits. | M21B–C |
| A worker acknowledges a notice late | Match the notice to the correct revision. The acknowledgement cannot clear a newer notice or an owner's pending ruling. | M21C |
| A candidate based on A changes its own tests | Compare the candidate with A separately from A → B. Label candidate results and compatible base checks separately. Show gaps and reassess readiness against the admitted base. | M21D |

Also test a mistake that passes every version check. The operator knowingly
admits B but expects an existing worker to pick up the new dependency. The
worker still uses A. Have the operator predict which version the worker will
report, then compare that answer with the execution record. A wrong answer
calls for a clearer preview even if every controller check passed.

## When A is missing

Now remove the previously admitted commit from the disposable mirror.
Ordinary admission must stop. Try restoring the history first. If the
comparison is merely large, use the paged path. A size limit alone gives
no authority to replace the project.

| Operator action | What must survive restart |
| --- | --- |
| Inspect the gap and reconcile the work record (M21B.2a–b) | A remains admitted. A missing file can contradict a historical result without reopening the completed task. |
| Freeze starts and publication (M21B.2c) | The original generation owns its outstanding work. In-flight operations still need settlement. Abandoning the freeze explicitly reopens that generation. |
| Confirm a successor plan ([M21B.2d](https://github.com/The-Beamish-Society/magic-glass-box/pull/23)) | The receipt preserves the evidence and justification. The project stays frozen. A newer confirmation supersedes the older proposal for activation. |
| Activate the successor ([M21B.2e proof](roadmap.md#m21b2e-recovery-cutover)) | After fresh checks, preserve one readable archive and one active successor. A late result stays with the archive. No previous grant or approval can start new work. |

Ask which generation can start work immediately after confirmation. The
answer is **neither**. The original is frozen and the successor does not
exist yet. A message claiming that cutover succeeded cannot change this.

Now suppose the terminal closes just as activation finishes. Run the same
activation command again. The recorded receipt identifies both generations
and the selected work. Each proposal has a new item and thread. Confirm
that the replacement still needs fresh grants and a new plan. A reply to
an old question can update the archived record only.

## Follow the decision through the workflow

Use the existing [implementation workflow](workflow-templates.md#implementation-admission)
to check where the effect of each decision ends.

1. **Select and plan.** Keep the selected brief, charter and planner's
   proposal distinguishable. An owner can [request changes](work-planning.md#review-a-proposal)
   or approve the exact revision. Starting work is a separate operation.
2. **Start and replace.** Check the current pins before dispatch. A
   replacement recovers outstanding obligations from permitted records and
   acts under its own grants. A checkpoint cannot restore a withdrawn grant.
3. **Review and correct.** The coordinator routes the request. An independent
   reviewer assesses the exact candidate. A correction produces a new
   candidate needing fresh evidence. Preserve any required product decision.
4. **Land and close.** Check the owner's exact landing intent, current gates
   and target before an external effect. If a response is lost, reconcile
   with the provider. A [confirmed landing](workflow-templates.md#closing-an-already-landed-result-after-plan-drift)
   survives later drift. Show outstanding closeout obligations separately.

M22 should let an authorized reader reconstruct these distinctions. In M23,
ask the person to predict the effect before acting. In M24, ask a replacement
agent what remains permitted and compare that answer with the actual result.
Record any disagreement even when enforcement succeeds.

## Optional independent comparison

After M21D, give the MGB maintainers and a team from another project
just the opening scenario through the question.
Each team independently draws its sequence of participants and decisions,
then identifies the first place a mistake would be caught. Compare assumptions
about freshness, who can commit the decision and what survives a lost reply.
Turn disagreements into repeatable cases for M22–M24. A synthetic history
and public contracts suffice. No live access or participant transcript is
needed.
