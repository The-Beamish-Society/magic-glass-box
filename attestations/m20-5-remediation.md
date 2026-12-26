# M20.5 review fixes and verification

Use Python 3.13 or newer, recreate the development environment and rebuild the
worker images. The new worker timeout travels with the storage-enabled launch
plan. There is no database migration or new credential to configure.

The first [runtime record](m20-5-runtime.md) describes the earlier checkout.
The [second record](mutation/m20-5-python-runtime-v2.json) covers the fixes in
`9b1bea4b` and the stronger tests in `7773656c`. Only files under
`attestations/` changed between that measurement and the M20.5 merge.
These are builder results for that historical revision.
Independent review and the decision to merge remain separate.

## Findings from the review of `1275bb2e`

- **G3-1**. If the host disappears, the worker now stops waiting for
  missing storage markers. The seed, command, status, finish and gateway
  phases each have a fixed deadline. Gateway traffic cannot extend it.
  Each budget is the configured run timeout plus 60 seconds, or six hours
  plus 60 seconds for a direct invocation. The host still enforces its
  original run budget. A command timeout stops descendants and publishes
  no success marker. The host must still reconcile leases and reservations.
  See [worker storage](../docs/worker-storage.md).
- **G3-2**. The [appliance proof](../scripts/check_remote_runner_appliance.py)
  tries the remaining cleanup steps if a Docker command fails, times out
  or cannot start. It reports the original proof error and cleanup failures.
  Incomplete cleanup alone also fails the proof. Unexpected files remain
  for the operator to inspect.
- **G4-1**. The [controller tests](../tests/test_live_remote_appliance_ssh.py)
  exercise the complete local proof with Docker calls simulated. Disposable
  copies detected all six reported changes to socket group bounds, directory
  permissions, forced removal, volume removal and marker deletion.
- **G4-2**. Tests exercise defaults and explicit overrides. Reverting either
  M18 image, the M20 image, any of the three runtime proof images or the
  gate policy example failed a test in each of seven isolated trials.
- **G4-3**. The [quality tests](../tests/test_quality_gate.py) check the
  published exports, counts, completion and kill floor, including old
  records. They flag a changed input digest as historical. The command
  below checks the exact inputs of the M20.5 merge.

## What ran

The first fix passed all 2,440 tests with 89.52% aggregate statement and
branch coverage. At `7773656c`, `make quality` passed formatting, lint and
**2,440 tests with 89.52% coverage** on Python 3.13.13, with no
skips or unclosed database warnings. The 85% floor applies to the aggregate.
All 304 tests in the eleven changed test files also passed in a separate
clone with the review interpreter outside the reviewer sandbox.

The wheel, images and live probes used `9b1bea4b`. Only three test files
changed before the final measurement. The build and runtime inputs match.

- The wheel installed on 3.13.13 and was rejected on 3.12.10. The installed
  CLI created and reopened a ledger. The optional connector installed and
  its help command ran. The dependency audit reported no known vulnerabilities.
- All six rebuilt local images ran Python 3.13. The networkless gateway and
  simulated provider checks ran with the explicit allowance for unenforced
  host storage. Both denied direct network access. No paid provider ran.
- Separately, the rebuilt worker passed the Docker tmpfs proof with quotas
  enforced. It retained a valid result, contained byte and inode exhaustion,
  refused excess concurrent demand, and released a crashed run's reservation
  after cleanup. Each of the five orphan scenarios also exited with code 2
  and a timeout diagnostic using a short test budget in an isolated container.
- On the native Linux arm64 Forge, the host-authority controller ran without
  networking, with a read-only root and UID and GID 65532. Its deployment
  checks and cleanup passed. This proof did not deploy a service or change SSH.

## Mutation scope

The first expanded run killed 1,382 of 1,601 selected mutants. It missed
reversed deadlines and a skipped privilege drop. After strengthening the tests,
all nine isolated fault trials failed as expected. The clean rerun at
`7773656c` killed **1,395 of 1,601 (87.13%)** in 148 seconds. The 205
survivors and one timeout count against the score. The inverted seed wait
timed out in Mutmut even though the isolated test caught it. Other survivors
include diagnostic text and boundary changes. No equivalence is assumed.

The [21 groups](mutation/m20-5-python-runtime-v2/groups.json) include the
13 original targets plus storage supervision, the relay, sandbox planning
and Docker execution. The run used 124 selected tests and eight workers.
The builder reconciled every group and the [totals](mutation/m20-5-python-runtime-v2/stats.json)
with the raw per-mutant results and matched all 424 inputs. The score covers
this selection only. Manual trials and earlier runs contribute no kills.

## Replay the fixes

The first review could not independently reproduce every host check.
It encountered sandbox restrictions on temporary files, loopback, Docker
and dependency installation, along with a time limit on the full suite.
The following 28 tests exercise the fixes without Docker or a live service.
Use the locked development environment at the repository root.

```sh
PYTHONPATH=src:. python3 -B -m unittest \
  -k storage_watchdog -k timed_out_command -k supervisor_records_exact_exit \
  -k supervisor_accepts_exact_exit -k relay_deduplicates -k enforced_workspace \
  -k runtime_environment_cannot -k writable_host_storage -k constructor_discovers \
  -k test_local_ -k failed_cleanup -k python_313 -k explicit_ten_dollar \
  -k gate_policy_and_evidence -k runtime_attestation \
  tests.test_executor tests.test_worker_storage_transport tests.test_worker_transport \
  tests.test_live_remote_appliance_ssh tests.test_live_m18 tests.test_live_m20 \
  tests.test_live_openai_chatgpt tests.test_live_runtime_adapters \
  tests.test_worker_storage_lifecycle tests.test_schema_contracts tests.test_quality_gate
```

### Replay the historical M20.5 measurement

Run the following block from a clean checkout of the M20.5 merge
`aaa75b5a95763a80d8b27aa83501972b666367dd` with its locked development
environment. That revision includes the record and all 424 measured inputs.
Later changes to the CI files, including additions under `.github/`, change
the input set. The exact comparison is expected to fail on those revisions.

```sh
python3 scripts/check_mutation_score.py --stats attestations/mutation/m20-5-python-runtime-v2/stats.json --minimum 80
PYTHONPATH=src:. python3 -B - <<'PY'
import hashlib
import json
from pathlib import Path
from tests.test_quality_gate import (
    campaign_input_record_sha256, runtime_campaign_matches,
    tracked_mutation_campaign_inputs,
)

record = json.loads(Path("attestations/mutation/m20-5-python-runtime-v2.json").read_bytes())
files = tracked_mutation_campaign_inputs()
assert len(files) == record["campaign_inputs"]["file_count"] == 424
assert runtime_campaign_matches(record, campaign_input_record_sha256(files))
for name, digest in record["runtime_proof"]["locks_sha256"].items():
    assert hashlib.sha256(Path(name).read_bytes()).hexdigest() == digest
result = record["result"]
assert len(json.loads(Path(result["groups_file"]).read_bytes())) == 21
assert result["score_percent"] == f"{100 * result['killed'] / result['total']:.2f}"
print("Historical M20.5 inputs, locks, result digests, counts and score verified.")
PY
```
