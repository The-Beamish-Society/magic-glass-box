# M20 remediation evidence

The builder tested `65d2a03329cb82fb4da3674fc847425a8a79bb6c`. The evidence
commit changes only `attestations/`. Independent review remains with Five Gates.

## Ruling admission · G2-1, G4-1 and G5-1

At the correction limit, storage checks the current pins in the same
transaction that would create a ruling. The director records one durable
failure for a refused admission. A version race or temporary storage failure
still propagates. Current work can still request a ruling. A ruling opened
before supersession remains visible.

Three regressions in [RulingOpeningTests](../tests/test_work_planning_rulings.py)
failed against the original implementation. The storage call accepted stale
pins and both direct advancement and supervisor discovery produced
`ruling_required` instead of `failed`. All three passed after the fix.
Six supervisor and four direct replay cases passed. Fault injection also
verified that the director distinguishes lost races and storage failures from
a durable refusal.

The [lease regression](../tests/test_supervision.py) failed when `continue`
was separately replaced by `break` in the action and escalation loops. A
finished worker or one at its deadline must not prevent renewal of a later
claim. These manual checks add nothing to the mutation totals.

## Results · G4-2 and G4-3

| Measured commit | Scope | Killed / selected | Score |
| --- | --- | ---: | ---: |
| [2243b895](mutation/m20-integrated-review-v1.json) | Integrated M20A–D, 87 modules | 95,216 / 114,072 | 83.47% |
| [65d2a033](mutation/m20-integrated-remediation-v1.json) | Remediation, six functions, 52 selected tests | 428 / 450 | 95.11% |

Both used clean result directories and counted every selected outcome in
the denominator. The original record covers the code at the merge. Four of
424 inputs changed for the repairs. The second row covers just the selected
functions. The [M20B ruling](mutation/m20b-pinned-planner-execution-v4-review.md)
still applies only to its seven historical tests. The M20B v5 campaign remains
pending.

The 22 survivors included nine changes to SQL capitalization, seven to
identifier validation or prefixes, three to the missing correction message
and two to lease log messages. The last changed the ruling check from
`plan_sequence > 1` to `> 2`. Every valid configuration allows the first
correction. Separate probes confirmed the 64-byte identifier limit, ruling
prefix and missing correction diagnosis. Those probes remain outside the
measured suite and all 22 survivors count against the score.

The builder ran these checks outside the reviewer sandbox.

- `make quality` passed on Python 3.11.15 with Ruff, 2,413 tests and
  89.48% branch-aware coverage. The full run included all 121 workflow
  director tests. All 42 transport tests also passed separately with temporary
  directories and loopback available.
- A fresh local Docker `prepare` ran refinement and plan 1. Both `revise`
  and `finish` refused to proceed without their respective human decisions.
  The pending plan was unchanged. No decision was reused.
- The repaired code also verified the retained [M20D exercise](../docs/work-planning.md#local-docker-proof)
  with the original human change request, plan 2 approval, producer and
  independent review. That earlier exercise stopped at maintainer approval.
  The fresh run did not repeat the human or implementation stages.

## Short replay

With the development dependencies installed, these 25 tests took 18 seconds
on the builder's host using the review interpreter. They exercise the changed
behavior without Docker or a live service.

```sh
PYTHONPATH=src python -B -m unittest \
  tests.test_work_planning_rulings.RulingOpeningTests \
  tests.test_planning_control_room.PlanningSnapshotTests.test_new_selection_cannot_hide_an_earlier_unresolved_ruling \
  tests.test_supervision.SupervisionDatabaseTests.test_lease_renewal_skips_inactive_workers_without_skipping_later_claims \
  tests.test_work_planning_execution.WorkPlanningExecutionTests.test_correction_runs_receive_exact_feedback_and_ceiling_needs_owner_ruling \
  tests.test_work_planning_execution.WorkPlanningExecutionTests.test_director_creates_one_exact_pinned_read_only_planner_run \
  tests.test_live_m20
```

## Check both records from the repaired checkout

Use a checkout of `20f2b498` or the identical merge tree at `0d5f05b`.
Later changes to the roadmap or other measured inputs invalidate the
comparison. The following checks the current inputs and both exports. It reconstructs
the earlier manifest using the four previous digests recorded from the
original campaign. This works in a shallow checkout. To compare the original
files directly, use the [integrated check](README.md#m20-integrated-review)
at `b0f4f836`, before the four inputs changed.

```sh
python scripts/check_mutation_score.py --stats attestations/mutation/m20-integrated-remediation-v1/stats.json --minimum 80
python - <<'PY'
import hashlib
import json
from pathlib import Path
from tests.test_quality_gate import campaign_input_record_sha256, tracked_mutation_campaign_inputs

root = Path("attestations/mutation")
inputs = tracked_mutation_campaign_inputs()
for unit in ("remediation", "review"):
    record = json.loads((root / f"m20-integrated-{unit}-v1.json").read_bytes())
    expected = record["campaign_inputs"]
    if len(inputs) != expected["file_count"] or campaign_input_record_sha256(inputs) != expected["record_sha256"]:
        raise SystemExit(f"{unit} input mismatch")
    result = record["result"]
    for name in ("stats", "groups" if unit == "remediation" else "modules"):
        path = Path(result[name + "_file"])
        if hashlib.sha256(path.read_bytes()).hexdigest() != result[name + "_sha256"]:
            raise SystemExit(f"Digest mismatch for {path}")
    stats = json.loads(Path(result["stats_file"]).read_bytes())
    if any(stats[k] != result[k] for k in ("total", "killed", "survived", "timeout", "no_tests")):
        raise SystemExit(f"{unit} total mismatch")
    if unit == "remediation":
        groups = json.loads(Path(result["groups_file"]).read_bytes())
        if len(groups) != 6 or any(sum(row[k] for row in groups.values()) != v for k, v in stats.items()):
            raise SystemExit("Function totals differ from the scoped export")
        inputs.update(record["previous_input_digests"])
print("Both input manifests and published results match.")
PY
```
