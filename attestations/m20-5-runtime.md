# M20.5 runtime verification

This is the first record. Run its checkout comparison at `1275bb2e`.
For the repaired checkout use the [second record](m20-5-remediation.md).

The builder tested `841de498b1a83e17b5dca0d854c7c445547f9de8` against
the [M20.5 exit criteria](../docs/roadmap.md#milestone-205-python-313-runtime-baseline).
The [verification record](mutation/m20-5-python-runtime-v1.json) contains
the interpreter, platform, lock, wheel, image and campaign identities.
Independent review and the decision to merge are separate.

## What changes for an operator

Install MGB with Python 3.13 or newer. Recreate development environments
from the updated lock and rebuild the Python images. CI runs 3.13 as the
oldest supported version. Existing deployments and credentials stay in
place until their operator changes them. This change introduces no new
database schema or application dependency.

## What the builder checked

On macOS arm64 with Python 3.13.13 and SQLite 3.50.4, `make quality`
passed formatting, lint and all 2,425 tests. There were no skips or
unclosed-database warnings. Aggregate statement and branch coverage was
89.51% against the 85% floor.

- A clean wheel installed on CPython 3.13.13 and was refused on 3.12.10.
  From outside the checkout the installed CLI initialized a private ledger
  and reopened it for status. The optional connector installed and started
  its help command. The frozen lock exported byte-for-byte to the checked-in
  requirements file.
- Database tests exercised schema upgrades, exclusive-lock version checks,
  foreign-key restoration, commit, rollback and restart. On 3.13 the same
  79-test sample produced 116 unclosed-database warnings before the fixture
  cleanup and zero afterwards.
- All six local Linux arm64 images reported 3.13. They were built at
  `dc3df749`. Only four test files changed between that build and
  `841de498`. The build inputs were identical. Worker and validator
  dependency checks passed. The networkless gateway and simulated provider
  denied direct network access, unauthorized operations and worker-selected
  destinations and models. These checks used the explicit allowance for
  unenforced host storage quotas. They used no paid provider.
- Docker Desktop rewrote the state and socket paths. Inspection correctly
  refused the deployment. On native Linux the first run exposed the proof
  script's fixed group and temporary-directory ownership assumptions.
  After repair the disposable controller used the local socket group,
  ran as `65532:65532` with no network and a read-only root, passed
  inspection and cleaned up. This exercised the host-authority mode on
  a trusted test machine. It did not deploy a controller or change SSH.

## Scope and limitations

The [clean focused run](mutation/m20-5-python-runtime-v1/stats.json)
killed **777 of 900 selected mutants (86.33%)** in 116 seconds.
All 123 survivors count against the score. The
[13 function groups](mutation/m20-5-python-runtime-v1/groups.json) cover
database setup and migration, deployment inspection, worker shutdown,
gateway reads and decoding, and archive extraction. The score describes
that selection only.

The first run produced 720 kills out of 886. Its per-function check failed
because Mutmut generated no mutants for the snapshot context manager.
The final run retained every nonempty target and added regression tests.
Separately, changing commit to rollback and rollback to commit in an
isolated copy each failed a snapshot test. Neither manual fault contributes
to the Mutmut score.

Survivors include diagnostic changes, SQLite defaults and differences in
file handling. Supplemental checks on the measured code verified connection
handoff between threads, rejection of malformed mount destinations, and
bounded reads from a non-seekable archive. These checks do not establish
that all survivors are equivalent.

## Verify this checkout

Use the locked development environment. Run at the measured commit with
the evidence files present or at the subsequent evidence-only commit.
A later change to a copied input invalidates this comparison.

```sh
.venv/bin/python scripts/check_mutation_score.py --stats attestations/mutation/m20-5-python-runtime-v1/stats.json --minimum 80
.venv/bin/python -B - <<'PY'
import hashlib
import json
from pathlib import Path
from tests.test_quality_gate import (
    campaign_input_record_sha256, tracked_mutation_campaign_inputs,
)

record = json.loads(Path("attestations/mutation/m20-5-python-runtime-v1.json").read_bytes())
files = tracked_mutation_campaign_inputs()
inputs = record["campaign_inputs"]
assert len(files) == inputs["file_count"]
assert campaign_input_record_sha256(files) == inputs["record_sha256"]
for name, digest in record["runtime_proof"]["locks_sha256"].items():
    assert hashlib.sha256(Path(name).read_bytes()).hexdigest() == digest
result = record["result"]
data = {}
for key in ("stats", "groups"):
    raw = Path(result[key + "_file"]).read_bytes()
    assert hashlib.sha256(raw).hexdigest() == result[key + "_sha256"]
    data[key] = json.loads(raw)
assert len(data["groups"]) == 13
for key, count in data["stats"].items():
    assert count == result[key] == sum(group[key] for group in data["groups"].values())
assert result["selected"] == result["total"] == result["killed"] + result["survived"]
print("Campaign inputs, locks, outcome counts and export digests match.")
PY
```
