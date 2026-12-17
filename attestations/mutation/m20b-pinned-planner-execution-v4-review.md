# M20B maintainer ruling on test evidence

On 2026-12-17 the maintainer **accepted G4-20 as a historical limitation**
for `83dcc77c22c0bc89a438401c4e6692729ca22ceb`. Five Gates recorded
**5 / 5 / 5 / 3 / 5, NEEDS REVIEW**. This ruling supplies the human decision
on the medium finding. It leaves the reviewers' scores and the
[v4 mutation result](m20b-pinned-planner-execution-v4.json) unchanged.

## G4-20 · Seven tests without recorded RED evidence

These tests captured behavior the implementation already provided. They
protect against regressions, but they cannot establish that a failing test
preceded the implementation. Replaying a fault today can demonstrate what a
test detects. It cannot recover the original development sequence.

Keep the tests. Changing working code to manufacture a failure would
misrepresent the history. The [RED-first rule](../../CONTRIBUTING.md#behavior-changes-are-red-first)
continues to apply to future changes, including changes to these behaviors.

### Tests covered by this decision

The ruling covers only the introduction of these methods. Later changes
to their assertions fall outside this decision.

| Introduced in | Test | Behavior covered |
| --- | --- | --- |
| `a7135c8` | [`test_planner_cancelled_after_submitting_fails_selection`](../../tests/test_work_planning_execution.py#L445) | Cancellation after submitting a refinement or plan fails the selection. |
| `362c090` | [`test_github_quality_aggregator_propagates_every_terminal_failure`](../../tests/test_quality_gate.py#L658) | The aggregate rejects failed, skipped and cancelled jobs. |
| `362c090` | [`test_github_required_jobs_cannot_mask_step_failures`](../../tests/test_quality_gate.py#L702) | Required jobs cannot hide a failed step with `continue-on-error`. |
| `362c090` | [`test_exhausted_latest_correction_launch_fails_the_selection`](../../tests/test_work_planning_supervision.py#L321) | Exhausting the latest correction launch fails the selection. |
| `362c090` | [`test_stale_exhausted_launch_does_not_fail_a_requeued_run`](../../tests/test_work_planning_supervision.py#L351) | A stale launch failure leaves the requeued run eligible. |
| `362c090` | [`test_exhausted_launch_sweep_is_bounded_per_discovery`](../../tests/test_work_planning_supervision.py#L380) | Each discovery pass respects its limit on exhausted launches. |
| `362c090` | [`test_launch_and_advance_failures_share_one_discovery_budget`](../../tests/test_work_planning_supervision.py#L407) | Launch and advance failures share the same discovery budget. |

A retrospective check ran the original tests at each introducing commit.
One passed at `a7135c8` and six passed at `362c090`. Git confirmed that
`src/` and `.github/workflows/` matched their respective parents,
`1360e4c` and `b49677f`, byte for byte.

## Informational findings for future reviewers

- **G4-24.** The [workflow check](../../tests/test_quality_gate.py#L135)
  counts direct references to `os`. An alternate import can read a runner
  variable without triggering that check. When reviewing changes to the
  aggregate, inspect how it reads its environment and exercise unsuccessful
  job results with runner variables present.
- **G4-26.** The [attestation verifier](../../tests/test_quality_gate.py#L247)
  checks input identity, consistent totals, digest format and the kill floor.
  Plausible but incorrect counts, a commit ID or a statistics digest can
  still pass those checks. To verify a campaign independently, compare the
  named commit and digests with the [retained artifacts](../README.md) and
  recount the selected outcomes from the raw metadata.
