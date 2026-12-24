# H-CI review record

The builder measured `52df87ad722b4690b22b90f5c3c4053532a5b8e1` on top of the
[PR #14 merge](https://github.com/The-Beamish-Society/magic-glass-box/pull/14).
The subsequent evidence commit changes only files under `attestations/`.
The [CI contract](../CONTRIBUTING.md#github-quality-check) describes the
protected context and the observed repository settings.

## Why the progress tests changed

The [post-merge run](https://github.com/The-Beamish-Society/magic-glass-box/actions/runs/51651748744)
timed out while waiting for a provider response. A 200 ms delay before the
worker read the mailbox reproduced the error and broke a second test on
the same path. The tests gave the scheduler only 100 ms before expiry.

Both tests now use real mailbox traffic. The provider waits until the
worker observes two distinct heartbeats. Only the worker's test clock
advances with them. The reply arrives after the original deadline.
Removing the deadline renewal broke both tests. With renewal intact, three
delayed repetitions on each Python version passed. A separate 300 ms delay
before supervisor drain showed that workers could finish before the
test observed an overdue claim. The healthy worker now waits for the stop
signal.

The original Python 3.15 Mac preflight failed a neighboring test. A
50 ms timer could release the worker before the exact-deadline decision.
The test now holds that worker until cleanup. Changing the overdue check
from `>=` to `>` failed the revised test. Both affected modules passed on
macOS (84 tests). All four scheduling regressions passed three delayed
repetitions on each Linux interpreter. Production timeout and retry
behavior are unchanged.

## Builder checks

Both Linux arm64 checkouts used the hashed development lock and the CI
dispatch in `make test`. Each ran Ruff and installed the wheel without
dependencies outside the source tree. All eight commands printed their
own help. A separate clean `make setup` on Python 3.15.3 also passed
at `c524c648`, which differs only in the supervisor test file. The Linux
suites skip the optional Imitation Krab integration because its separate
checkout is absent.

| Python | Suite result | Branch-aware coverage |
| --- | --- | --- |
| 3.13.15 | 2,437 tests, 1 skipped | 89.38% |
| 3.15.3 | 2,437 tests, 1 skipped | Measured on 3.13 only |

The pinned [Beamish workflow](https://github.com/The-Beamish-Society/.github/blob/5de12d1402fff50cb84402b90b12717981f283dd/.github/workflows/check.yml)
planned lint, two test jobs and packaging. Its verdict rejected failure,
cancellation, skip and missing results for each dependency. The local
`quality` wrapper accepted only success. Actionlint and offline zizmor
passed at the shared workflow's threshold. All seven pinned checkout
steps disable credential persistence.

The workflow configuration and local replays cannot prove live GitHub
cancellation or on-runner credential handling. Inspect those on a real
superseding PR run before closing H-CI. No branch settings changed.

## Focused mutation check

The [unmodified Mutmut export](mutation/h-ci-wheel-v1/stats.json)
reports 117 of 125 killed (93.60%). All eight survivors count against
the score. Two changed diagnostics. Six changed the inline import probe
that the unit test intercepts. Executing those six probes separately
against the installed wheel at `c524c648` failed in each case. The original passed.
These supplemental trials contribute no kills.

Mutmut 3.8.1 targeted `scripts/check_wheel.py` in a clean workspace with
three workers and `tests/test_ci_contract.py::WheelContractTests`. The
first attempt produced no mutants because package coverage omits scripts.
For this campaign the source directory was `scripts`, the package was
copied as support code, and the covered-lines filter was disabled so the
entire checker was eligible. No application coverage settings changed.
The export SHA-256 is `4ed837f6480022a3e247a5d16bf211721f700a70350953aa790d0f9cdd62704e`.
The raw metadata SHA-256 is `c41418d7671aa6c84d81251bd9cbaa55dd110206c90fd51196a192d42968e64d`.

## Short replay

With Python 3.13 and the development dependencies, run these from the
checkout root. The focused tests use temporary files and local subprocesses.
The package smoke additionally requires the locked build backend.

```sh
PYTHONPATH=src:. python3 -B -m unittest tests.test_ci_contract
PYTHONPATH=src:. python3 -B -m unittest tests.test_quality_gate -k github -k beamish_jobs
python3 scripts/check_mutation_score.py --stats attestations/mutation/h-ci-wheel-v1/stats.json --minimum 80
```

Run `make package` in the development environment for the actual wheel
build, isolated install and console checks.
