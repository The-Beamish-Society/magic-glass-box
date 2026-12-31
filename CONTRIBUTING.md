# Contributing

## Behavior changes are RED-first

For every behavior change:

1. Add or modify a test that describes the intended behavior.
2. Include the meaningful happy path and sad paths at the same boundary.
3. Run the focused test and observe it fail for the expected reason (**RED**).
4. Make the smallest production change that satisfies the test (**GREEN**).
5. Refactor only while the suite remains green.

A test that passes before the behavior change does not establish the RED step.
Bug fixes start with a reproducer. Test-only, documentation, and mechanical
changes should still be verified in proportion to their risk.

An independent review can expose a missing assertion for behavior that the
candidate already implements correctly. That is a test-only evidence repair,
not permission to perturb correct production code so the parent becomes red.
Before accepting such a regression, replay the reviewer's concrete fault or an
equivalent narrowly scoped mutation and observe the new test fail for that
reason, then restore the candidate and observe it pass. Record the fault and
both outcomes. This fault-injection RED rule does not apply when production
behavior changes: those changes still require a failing reproducer first.

The [M20B maintainer ruling](attestations/mutation/m20b-pinned-planner-execution-v4-review.md)
accepts missing RED evidence only for the original seven characterization
tests named in G4-20. It grants no exception for future changes.

## Quality gates

Create the development environment once, then use the Makefile entry points:

```console
uv sync --frozen --extra development
make test
```

`uv.lock` is the authoritative resolution and
`requirements-development.lock` is its hashed, auditable export. Run
`make dependency-lock` only as a deliberate toolchain update, review both
generated files, then run `uv sync --frozen --extra development`. Every gate
defaults to `.venv/bin/python`, so the test runner, Ruff, coverage, Mutmut,
pip-audit, and the mutation-score checker use one dependency set. An explicit
interpreter remains supported, for example `make PYTHON=/opt/python/bin/python
test`. The mutation command is independently overridable and may contain
arguments, for example `make MUTMUT='uv run mutmut' mutation`. On a machine
with sufficient CPU and memory, Mutmut's worker count can be selected explicitly
without changing the portable default:

```console
make MUTMUT_RUN_ARGS='--max-children 20' mutation-clean
```

Run the fast gate while developing:

```console
make quality
make dependency-audit
```

Provider-neutral service-sidecar changes also have a focused contract,
persistence, orchestration, and real-Unix proof:

```console
make service-sidecar-test
```

The project requires at least **85% aggregate statement-and-branch coverage**
over the `magic_glass_box` package, using Coverage.py's combined percentage
with branch measurement enabled. Coverage is a floor and a gap-finding tool,
not a substitute for assertions that demonstrate useful behavior. Per-module
percentages remain useful review signals, but they are not silently promoted
into a different release policy; low-risk diagnostics and high-risk authority
boundaries do not become equivalent merely because they occupy one module.

## GitHub quality check

From a clean checkout, select Python 3.13 or 3.15 as `python3`, run
`make setup`, then `make check`. Setup creates `.venv` and installs the
hashed development lock. If you already use the frozen uv environment,
sync it after a lock change. Keep different interpreters in separate
environments.

[The caller](.github/workflows/quality.yml) pins
[Beamish check v1.1.0](https://github.com/The-Beamish-Society/.github/blob/5de12d1402fff50cb84402b90b12717981f283dd/.github/workflows/check.yml).
The shared workflow runs on Ubuntu 24.04 with read-only contents access,
checkout credential persistence disabled and a 35-minute limit per
Makefile job. Its concurrency key uses the PR number for pull requests
and the commit SHA for pushes. A newer run on the same pull request
cancels the superseded run. Keep concurrency in the shared workflow.

| Check | What runs |
| --- | --- |
| `test (3.13)` | Full suite with the combined statement and branch floor of 85%. |
| `test (3.15)` | Full suite on the newest supported stable Python. |
| `lint` | Ruff format check and lint on 3.15. |
| `package` | Build with the locked backend offline. Install only that wheel into a fresh environment, verify the import location and run every declared command with `--help`. |
| `workflows` | Actionlint and the offline zizmor audit at medium severity and above. |
| `sealed` | Shared verification of checksum lists present on the base. |

When `GITHUB_ACTIONS=true`, `make test` requires the
[Krab transport checks](docs/krab-coordinator.md#cross-version-compatibility-proof)
on both Python versions. Fixture setup fetches four public Krab commits
by ID from GitHub. An unavailable commit fails the run. Outside CI,
the tests use `../imitation-krab` when available. A missing sibling
skips only the live class and never triggers a download.

Each `make package` run builds in a fresh temporary directory from the
current `pyproject.toml`, `README.md`, `LICENSE`, `src/` and `schemas/`.
This includes uncommitted edits. Local build output and generated package
metadata stay in the checkout and cannot supply a deleted module. If a
new packaging input lives elsewhere, update
[`stage_source`](scripts/check_wheel.py) and its contract test together.

The shared workflow calls `make test` on both interpreters. Under GitHub
Actions it selects `make coverage` for 3.13 and plain discovery for 3.15.
A different version fails the job. Local `make test` remains plain
discovery. `make check` runs lint, coverage and packaging on the selected
local interpreter. Update the caller, Makefile and contract tests together
when changing the supported endpoints.

The shared verdict requires every dependency to succeed. The repository's
always-running `quality` job accepts only a successful shared call.
A failure, skip, cancellation or missing result cannot produce a successful
`quality` check. An interrupted workflow may itself be cancelled. Keep
`quality` as the one required context while that is the branch policy.

### Repository policy

As of 2026-12-25, the [main ruleset](https://github.com/The-Beamish-Society/magic-glass-box/rules/30515255)
requires `quality` from GitHub Actions (integration 15368). It does not
require the branch to be up to date. It blocks deletion and force pushes
and permits merge commits only.

The ruleset requires one approval and resolved review conversations
for ordinary PRs. GitHub's [additional approval rule for unattributed
Copilot PRs](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-rulesets/available-rules-for-rulesets#additional-approval-for-unattributed-copilot-pull-requests)
is enabled. Changes to the diff dismiss stale approvals. There is no
separate last-push approval requirement. The development App reported
`never` for its own bypass permission. Administrator bypass was not visible
to the App.

The ruleset requires code owner review (`require_code_owner_review: true`).
[CODEOWNERS](.github/CODEOWNERS) assigns `.github/` and the two named
CI test modules to both maintainers. Either eligible owner can supply the
required review on a covered change. GitHub reads CODEOWNERS from the PR's
base branch, so ownership takes effect once the file lands there.
When changing ownership, update the [policy test](tests/test_codeowners.py)
and verify each owner's write access. The test checks the declared paths
and names. GitHub determines who can approve.

Recheck the external rules with an account that can read them. The last
command checks GitHub's parsing of the file once it exists on `main`.

```console
gh api repos/The-Beamish-Society/magic-glass-box/rules/branches/main
gh api repos/The-Beamish-Society/magic-glass-box/rulesets/30515255
gh api 'repos/The-Beamish-Society/magic-glass-box/codeowners/errors?ref=main'
```

The shared workflow audit is required. An installation failure fails its
job. `make dependency-audit` is a separate operator check. If the advisory
service is unavailable, record an incomplete audit and retry. CodeQL,
mutation campaigns, Docker, SSH and paid provider proofs are outside this
workflow. A green check supplies no evidence for those activities.

## Mutation testing cadence

Choose the scope before running Mutmut. **Clean** means starting from a
fresh generated workspace. A focused campaign can be clean.

| When | Required scope |
| --- | --- |
| Substantial behavior changes, checkpoints, and review fixes | Before merge, focus on the changed behavior and the authority checks it affects. |
| Milestone closeout | Run a clean campaign over the changed subsystems and their affected dependencies, including relevant shared code outside the diff. |
| Major release | Run `make mutation-clean` across the whole package with no target or test filters. |

For example, a change to who may approve a plan needs focused mutation tests
of the decision. At milestone closeout, include the storage and producer
admission paths that enforce it.

Use a matching target such as `make mutation-work-planning` or
`make mutation-work-planning-execution` when it covers the required scope.
For a clean run over specific modules, set `MGB_MUTMUT_ONLY` for that
command only. This example selects the planning view and CLI.

```console
MGB_MUTMUT_ONLY=src/magic_glass_box/planning_view.py:src/magic_glass_box/planning_cli.py make mutation-clean
```

The ordinary `make mutation` reuses generated state for iteration.

Record the measured commit, campaign inputs, selected targets, any test
filters, and the complete outcome counts. Resume only with unchanged inputs
and selection. A changed test, helper, or other campaign input requires a
fresh run for the applicable scope. A focused score describes only its
selection.

Mutmut generates mutants on covered source lines. Every required campaign
must finish and kill at least **80%** of all selected mutants
(`killed / total`). Untested, skipped, suspicious, timed-out, and surviving
mutants count against the score. Document equivalent mutants and exclude
them narrowly in code.

## End-of-phase review gate

1. Pin the candidate to one Git commit. Run quality, focused mutation, and
   applicable live proofs on that commit.
2. Have an independent reviewer inspect the whole milestone scope, including
   architecture, security boundaries, failure behavior, and tests.
3. Treat unresolved severity 0 or severity 1 findings as release blockers.
   Record any deliberately accepted lower-severity findings and their rationale.
4. Start fixes with a RED regression test, rerun the affected gates, and
   review the resulting commit again.
5. Run the applicable clean campaign on the final candidate after review
   and remediation where possible. If a review gate needs the result, run
   it before that gate. Verify the evidence still matches the candidate
   before closing the milestone or release.

Review working notes belong in the ignored `docs/internal/` directory. The
tracked product and contributor documentation must still contain every durable
decision needed to understand or verify the shipped behavior.

## Review against the owned threat boundary

Use the architecture rule **outside scary, inside safe** when proposing or
reviewing defensive code. Inputs crossing from repositories, workers, imports,
external services, and sidecars are untrusted and must be validated at their
boundary. State already published beneath MGB's private control-plane root is
trusted and should use normal operating-system, SQLite, digest, atomic-write,
and locking guarantees.

Do not add complexity solely to model a same-UID attacker racing private MGB
files, a compromised operator account, or a hostile kernel/container runtime.
Those conditions have already defeated the application's trusted computing
base. A defensive branch should name the boundary it protects and a realistic
failure it prevents; otherwise it does not belong in the core.
