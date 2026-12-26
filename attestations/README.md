# Campaign attestations

This directory holds small, tracked statements about completed verification
campaigns. It is deliberately outside Mutmut's `source_paths` and `also_copy`
sets: recording a result must not change an input that the result claims to
measure.

An attestation is valid only when all of these conditions hold:

- its campaign began from a clean result directory;
- its retained input record and result statistics have the stated digests;
- every tracked file in the declared campaign input set is byte-identical to
  the recorded campaign input; and
- every tracked change after the campaign commit is outside that input set.

## M20.5 Python runtime

The [review fixes and verification](m20-5-remediation.md) cover the runtime
proofs and focused mutation campaign measured at `7773656c`. Run the
[historical replay](m20-5-remediation.md#replay-the-historical-m205-measurement)
at the M20.5 merge `aaa75b5a`, which contains the record and all 424 measured
inputs. Later CI changes cause an input mismatch. The
[original verification](m20-5-runtime.md) applies to `1275bb2e` before the
worker and appliance fixes.

## M20 integrated review

For the repaired checkout, see the [remediation evidence](m20-remediation.md).
Run its [combined check](m20-remediation.md#check-both-records-from-the-repaired-checkout)
at `20f2b498` or its identical merge tree at `0d5f05b`. It verifies the
focused results and reconstructs the original input manifest. The cadence
update changed the copied roadmap, so a later checkout will report an input
mismatch even if the application code is unchanged.
The direct comparison below is for the original inputs at `b0f4f836` and
will report a mismatch after the repair.

The [integrated M20 attestation](mutation/m20-integrated-review-v1.json)
records the clean whole-package campaign at `2243b895`. Mutmut killed
95,216 of 114,072 mutants (**83.47%**). All 18,776 survivors, 74 timeouts
and six mutants without tests count against the score. The
[module counts](mutation/m20-integrated-review-v1/modules.csv) come from
the 87 generated metadata files. They include the M20C admission and
M20D operator modules.

From the repository root, check the original
[Mutmut export](mutation/m20-integrated-review-v1/stats.json) against the
80% floor.

```console
python scripts/check_mutation_score.py --stats attestations/mutation/m20-integrated-review-v1/stats.json --minimum 80
```

To compare the checkout with the measured inputs, run the following in the
development environment. It also checks both published files against their
recorded digests. The operator retains the raw metadata and campaign log.

```sh
python - <<'PY'
import hashlib
import json
from pathlib import Path
from tests.test_quality_gate import (
    campaign_input_record_sha256,
    tracked_mutation_campaign_inputs,
)

attestation = Path("attestations/mutation/m20-integrated-review-v1.json")
record = json.loads(attestation.read_bytes())
result = record["result"]
for name in ("stats", "modules"):
    path = Path(result[name + "_file"])
    if hashlib.sha256(path.read_bytes()).hexdigest() != result[name + "_sha256"]:
        raise SystemExit(f"Digest mismatch for {path}")
inputs = tracked_mutation_campaign_inputs()
expected = record["campaign_inputs"]
if (
    len(inputs) != expected["file_count"]
    or campaign_input_record_sha256(inputs) != expected["record_sha256"]
):
    raise SystemExit("This checkout differs from the measured M20 inputs.")
print("Both summaries and the M20 campaign inputs match.")
PY
```

This result applies only to the measured inputs. Later repairs need their
own evidence. The [M20B v4 record](mutation/m20b-pinned-planner-execution-v4.json)
still lists its separate focused v5 campaign as pending.

## M20B focused campaign chain

The repository verifier reconstructs the current input record from tracked
files only, using Mutmut's declared source and copy roots plus the pinned
release's implicit `pyproject.toml` and `uv.lock` inputs. It hashes that
canonical record and compares it with the current satisfied attestation. This
works in a depth-one checkout; verification must not depend on historical Git
objects that ordinary CI does not fetch.

Attestation versions form an explicit chain. An invalidated latest version may
point to the next required version and mark that campaign pending. Once the
campaign finishes, the successor must either satisfy the exact current input
digest, successful exit, internally consistent result, and configured floor,
or remain visibly unsatisfied. The M20B verifier requires the declared floor
to be 80.00% and checks the unrounded ratio of killed to selected mutants.
A pending successor preserves the historical result without certifying the
current tree. Remove the pending marker when recording that successor.

A checkout must contain the chain. Removing its latest version or its entire
directory fails verification. Only the generated Mutmut workspace omits the
checkout integration check. Its tests still validate synthetic current and
pending chains, including incorrect counts, digests and scores.

## Retained evidence

The retained detailed artifacts may remain in the operator's gitignored
`docs/internal/` archive. Their digests, counts, command, source commit, and
result belong in the tracked attestation. If `attestations/` is later added to
Mutmut's input set, a new campaign must measure that change before its result
can be attested here.

Roadmap text at the measured commit is necessarily the pre-campaign statement
of the gate. The corresponding attestation records whether that pending gate
was satisfied; changing the copied roadmap after the run would invalidate the
exact input set.
