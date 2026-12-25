# H-CI review record

## Missing Git regression after `e4e68f73`

Commit `eb55e34e36658248cd9704a819b43b356be6dcde` changes only
[the quality tests](../tests/test_quality_gate.py). The next commit adds
evidence only. The Makefile stayed unchanged.

**G3-4, G4-4 and G5-3.** The old assertion checked which targets depend
on `require-git`. It passed with each of the four faults below. Even the
65 CI and quality tests passed with the no-op and false exit separately.
The renamed assertion still checks dependencies. The new
`test_require_git_refuses_an_empty_path` finds Make first, then runs
`make require-git` with an empty directory as its only search path.

Each row is one separate edit to the recipe in a disposable copy.
Run `PYTHONPATH=src:. python3 -B -m unittest tests.test_quality_gate -k require_git_refuses`
after the edit and again after restoring the recipe.

| Trial | Recipe edit | Observed failure in the new test |
| --- | --- | --- |
| noop | Replace the recipe with `@:` | Make returned 0 instead of 2 |
| success-exit | Change `exit 2` to `exit 0` | Make returned 0 instead of 2 |
| always-true | Replace `command -v git` with `true` | Make returned 0 instead of 2 |
| message | Replace the diagnostic with `unavailable` | Missing `Git is required for this gate` on stderr |

Each altered run failed one assertion. The restored recipe returned 2
with the expected diagnostic and the test passed. Both Python versions
gave these results on macOS with GNU Make 3.81 and Linux arm64 with GNU
Make 4.3 and 4.4.1. Both Mac runs passed 152 tests in the four CI modules.

Both Forge runs passed Ruff, the scheduling checks and all eight installed
commands. Each skipped the optional Krab integration without its checkout.

| Python | Suite result | Branch-aware coverage |
| --- | --- | --- |
| 3.13.15 | 2,446 tests, 1 skipped | 89.38% |
| 3.15.3 | 2,446 tests, 1 skipped | Measured on 3.13 only |

The [focused wheel campaign](#initial-focused-mutation-check) killed
194 of 196 mutations (98.98%). Two diagnostic changes survived. The four
manual Makefile trials are separate. See the [export](mutation/h-ci-wheel-v7/stats.json),
[raw outcomes](mutation/h-ci-wheel-v7/check_wheel.py.meta),
[checksums](mutation/h-ci-wheel-v7/digests.txt) and [short replay](#short-replay).

Repository protection and the shared lint workflow remain unchanged.
Live supersession and runner credential checks still need a PR.

## Make preflight after `7015d751`

Commit `2f4072a36a5b32ddeb1b1e34b3d781be7c381a96` changes only tests.
The later evidence commit changes only `attestations/`.

**G2-3.** The shared workflow asks `make -rq test` whether the test
target has work before it creates the virtual environment. The expected
exit status is 1. The [command test](../tests/test_ci_contract.py) also
checks that Make never invokes Python, even to determine its version.
The [prerequisite test](../tests/test_quality_gate.py) now matches whole
lines so that `candidate-test: require-git` cannot satisfy the check
for `test: require-git`.

Removing the prerequisite from just the test target in a disposable
copy passed the previous checks. Both new assertions failed on that
copy and passed with the prerequisite restored. This held on Python
3.13 and 3.15 with GNU Make 3.81 on macOS and 4.3 and 4.4.1 on Linux
arm64. With the prerequisite removed, Make 4.3 and 4.4.1 could still
return 1 after trying to run Python. The independent Make 4.3 trial
used the verified Ubuntu 24.04 package on the Forge.

Both Mac interpreters passed 151 tests in the four CI modules. Both
Linux arm64 suites passed Ruff, the delayed scheduling checks and all
eight installed commands. Each skipped the optional Krab integration
because its separate checkout was absent.

| Python | Suite result | Branch-aware coverage |
| --- | --- | --- |
| 3.13.15 | 2,445 tests, 1 skipped | 89.38% |
| 3.15.3 | 2,445 tests, 1 skipped | Measured on 3.13 only |

The [focused wheel campaign](#initial-focused-mutation-check) killed 194
of 196 mutations (98.98%). Two diagnostic changes survived. The Makefile
trial is separate from that score. See the [export](mutation/h-ci-wheel-v6/stats.json),
[raw outcomes](mutation/h-ci-wheel-v6/check_wheel.py.meta),
[checksums](mutation/h-ci-wheel-v6/digests.txt) and [short replay](#short-replay).

The repository and shared workflow policies remain unchanged. Live PR
supersession and runner credential handling still require observation.

## Review fixes since `1d477b14`

The measured commit `0dad4d7fe52e351d96a26bfae8bb7d4cc8a3b188` changes only
[CI contract tests](../tests/test_ci_contract.py). This evidence update
changes only `attestations/`.

- **G3-3 and G4-3**. Interrupting a wheel build must stop its process
  group and propagate the original interrupt. A build killed by a signal
  must report the negative return code and leave the exited group alone.
- **G5-2**. The coverage configuration must include branches and require
  at least 85%. The existing command test separately checks that Python
  3.13 runs the full suite under coverage and reports the result.

Five changes passed the previous tests in disposable copies. The new
tests caught each change on macOS with Python 3.13.13 and 3.15.3.

| Change in isolation | Observed failure |
| --- | --- |
| Handle timeout alone | No group termination on Ctrl-C |
| Treat only positive exit codes as failures | Missing exception for a signal exit |
| Lower the coverage floor to 84 | Minimum below 85 |
| Remove the coverage floor | Default minimum of zero |
| Disable branch coverage | Branch measurement required |

Separate macOS trials on both interpreters sent SIGINT to a caller while
a child held a file lock. The caller propagated the interrupt and the
child released the lock before timeout. A build terminated by SIGTERM
reported exit code -15. A coverage.py configuration check also confirmed
that the new test accepts 90% and rejects 84.9%.

The unmodified candidate passed all 150 tests in the four CI-related
modules on both Mac interpreters, including the live-sized streaming
response over loopback. Both Linux arm64 suites passed Ruff, the delayed
scheduling checks and all eight installed commands. Each skipped the
optional Krab integration because its separate checkout was absent.

| Python | Suite result | Branch-aware coverage |
| --- | --- | --- |
| 3.13.15 | 2,444 tests, 1 skipped | 89.38% |
| 3.15.3 | 2,444 tests, 1 skipped | Measured on 3.13 only |

A fresh [focused campaign](#initial-focused-mutation-check) killed
194 of 196 mutations (98.98%). Two diagnostic changes survived. The five
manual trials above are separate from that score. See the
[export](mutation/h-ci-wheel-v5/stats.json),
[raw outcomes](mutation/h-ci-wheel-v5/check_wheel.py.meta),
[checksums](mutation/h-ci-wheel-v5/digests.txt) and [short replay](#short-replay).

**G1-1 and G1-2** remain external decisions. Both the base and this branch
define the required `quality` job in the caller. The
[repository policy](../CONTRIBUTING.md#repository-policy) records the
existing protection settings. The [shared workflow's lint dependencies](https://github.com/The-Beamish-Society/.github/blob/5de12d1402fff50cb84402b90b12717981f283dd/ci/requirements-workflows.txt)
pin versions without artifact hashes. This change leaves both policies
intact. Live PR supersession and runner credential handling still require
observation on GitHub.

## Review fixes since `e1f7ba00`

The builder measured `4dca95cd8626410bb9bf3ae533ffca484529bb86`.
Only the wheel checker and tests changed in this round. The evidence
commit changes only `attestations/`.

- **G2-1**. The [worker tests](../tests/test_worker_transport.py) wait for
  three distinct heartbeats. With a 100 ms budget, the first renewal ends
  at 175 ms and the third heartbeat arrives at 225 ms. Renewing only once
  now fails the exchange. A second test uses a mailbox with a controlled
  clock to check expiry without progress and after a repeated frame.
  It detected duplicate renewals, adding time to the old deadline and
  doubling the initial budget.
- **G2-2**. The [drain test](../tests/test_supervision.py) finishes the
  last join exactly at the overall deadline. A previous overdue worker
  must still cause failure even when both workers have exited. Without
  overdue work the same final join succeeds. Removing the timeout check
  failed the first case.
- **G3-2**. The [wheel checker](../scripts/check_wheel.py) gives pip its
  own process group and puts temporary output in the disposable workspace.
  At timeout it kills the group before reaping pip. The [process test](../tests/test_ci_contract.py)
  failed when a child still held its lock after the original timeout.
  The revised checker released the lock. A separate live pip trial on
  each Mac interpreter shortened the 120-second build timeout to five
  seconds and used a local backend that ignored SIGTERM. Both trials
  ended with the lock released and the scratch directory empty.
- **G4-2**. The installer test supplies a stale wheel in `dist/` and
  requires the newly built wheel. Selecting the stale one failed the test.

### Verification at `4dca95cd`

The 149 tests in the four CI-related test modules passed on macOS under
Python 3.13.13 and 3.15.3. Six isolated fault replays failed as intended
on both interpreters. They do not count toward the mutation score.

Both Linux arm64 runs used the hashed development lock and passed Ruff,
the delayed scheduling checks and all eight installed commands. Each
skipped the optional Krab integration because its separate checkout was
absent.

| Python | Suite result | Branch-aware coverage |
| --- | --- | --- |
| 3.13.15 | 2,443 tests, 1 skipped | 89.38% |
| 3.15.3 | 2,443 tests, 1 skipped | Measured on 3.13 only |

A clean [focused campaign](#initial-focused-mutation-check) killed
194 of 196 mutations (98.98%). Two diagnostic changes survived. All
other outcome counts were zero. The selection remains `WheelContractTests`
for the full checker. The real child-process test in `WheelProcessTests`
ran in the regular suites. See the [export](mutation/h-ci-wheel-v4/stats.json),
[raw outcomes](mutation/h-ci-wheel-v4/check_wheel.py.meta),
[checksums](mutation/h-ci-wheel-v4/digests.txt) and [short replay](#short-replay).

The shared workflow replay and workflow lint checks passed. Live PR
supersession and runner credential handling still await verification.

## Clean builds after the review of `80d9bb0e`

**G5-1**. A repeat package check could pass after a command's source file
was deleted. Setuptools copied the old module from `build/lib` into
the next wheel. The [checker](../scripts/check_wheel.py) now stages the
[current packaging inputs](../CONTRIBUTING.md#github-quality-check) in a
new temporary directory for every build. Uncommitted edits are included.
The [contract test](../tests/test_ci_contract.py) failed on the old
checker because the build saw stale output and passed after the fix.

In a disposable checkout the original check passed with all eight
commands, then passed again with `remote_appliance_cli.py` removed.
Moving the previous output aside exposed the missing module. With the
old output restored, the revised check caught that same deletion.
Restoring the source made all eight commands pass. The 95 files in the
old build and metadata directories had identical checksums before and
after the two revised checks.

### Verification of the clean build

The builder measured `5d56682982316ef49e7fce701e18caf15be874ea`.
Only attestations changed afterwards. Both Linux arm64 jobs used the
hashed lock and passed Ruff, packaging and the delayed scheduling tests.
The optional Krab integration was skipped because its checkout was absent.
The four changed test modules also passed on macOS under Python 3.13 and
3.15 (145 tests each).

| Python | Suite result | Branch-aware coverage |
| --- | --- | --- |
| 3.13.15 | 2,439 tests, 1 skipped | 89.38% |
| 3.15.3 | 2,439 tests, 1 skipped | Measured on 3.13 only |

A fresh [focused run](#initial-focused-mutation-check) killed 174 of 176
mutations (98.86%). The two survivors still affect only the help error
and success message. The [export](mutation/h-ci-wheel-v3/stats.json),
[raw outcomes](mutation/h-ci-wheel-v3/check_wheel.py.meta) and
[checksums](mutation/h-ci-wheel-v3/digests.txt) support the
[short replay](#short-replay). Older records below refer to their
respective commits. Live PR cancellation and on-runner credential
handling still await verification.

## Review fixes since `9b279361`

Five Gates returned two medium findings. The builder tested
`98d55f9495e610b70fa7d2de5e5297fefb7be478`. Only files under
`attestations/` changed after measurement. The [short replay](#short-replay)
covers the repairs. Independent review is separate.

- **G3-1**. The [wheel check](../scripts/check_wheel.py) now gives the
  offline build 120 seconds, installation 60 seconds and the isolated
  import 30 seconds. Each command still has 30 seconds to print help.
  The [tests](../tests/test_ci_contract.py) first failed on a missing
  build timeout. Removing each deadline separately then failed the
  corresponding assertion. Both a timeout and a nonzero exit stop the
  check at the failed stage.
- **G4-1**. Replacing `.resolve()` on the module file with `.parent`
  passed the old tests. The new test runs the actual import probe in a
  temporary virtual environment. It accepts a local module and rejects
  a symlink to the same file outside the environment. With the reviewer's
  change the second import incorrectly succeeded and the test failed.
  The original probe passed both cases. Its code is unchanged.

### Verification of the fixes

Both Linux arm64 runs used the hashed lock. Ruff, the eight installed
commands and the delayed scheduling checks passed on both interpreters.
Each suite skipped the optional Imitation Krab integration because the
separate checkout was absent.

| Python | Suite result | Branch-aware coverage |
| --- | --- | --- |
| 3.13.15 | 2,438 tests, 1 skipped | 89.38% |
| 3.15.3 | 2,438 tests, 1 skipped | Measured on 3.13 only |

On macOS, the CI contract, quality gate, supervisor and worker transport
modules passed together on both Python versions (144 tests each) outside
the review sandbox. These tests need writable temporary storage and
loopback sockets. The initial 3.15 packaging attempt lacked setuptools.
After installing the hashed development lock, both versions built and
installed the wheel offline and exercised all eight commands.

The pinned Beamish plan and verdict replay, actionlint and the offline
zizmor check passed again. GitHub still reported only `quality` as
required on `main`, with the [documented settings](../CONTRIBUTING.md#repository-policy).
Live cancellation of a superseded PR run and credential handling on the
GitHub runner still need observation before H-CI closes.

### Focused mutation rerun

A clean rerun with the [same selection](#initial-focused-mutation-check)
killed 132 of 134 mutations (98.51%). Both survivors replaced diagnostic
text with `None`, one in the help error and one in the success message.
No import-probe mutation survived. No other outcomes were recorded.

The [export](mutation/h-ci-wheel-v2/stats.json) and
[raw outcomes](mutation/h-ci-wheel-v2/check_wheel.py.meta) are unchanged
from Mutmut. The [checksums](mutation/h-ci-wheel-v2/digests.txt) cover
both and the principal checker, test and configuration files. The measured
commit pins the full checkout.

## Initial review candidate

The initial run measured `52df87ad722b4690b22b90f5c3c4053532a5b8e1` on top of the
[PR #14 merge](https://github.com/The-Beamish-Society/magic-glass-box/pull/14).
The initial evidence commit `9b279361` changed only `attestations/`.
The [CI contract](../CONTRIBUTING.md#github-quality-check) describes the
protected context and the observed repository settings.

### Why the progress tests changed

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

### Builder checks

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

### Initial focused mutation check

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
PYTHONPATH=src:. python3 -B -m unittest tests.test_quality_gate -k github -k beamish_jobs -k require_git
shasum -a 256 -c attestations/mutation/h-ci-wheel-v7/digests.txt
python3 scripts/check_mutation_score.py --stats attestations/mutation/h-ci-wheel-v7/stats.json --minimum 80
```

Run `make package` after `make setup` for the actual wheel build, isolated
install and console checks. With the lock installed in another environment,
run `python3 -I scripts/check_wheel.py` using that environment's interpreter.
