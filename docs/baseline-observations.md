# Observing a project branch

M21A gives the local operator a read-only view of a branch on an explicitly
selected bare Git repository. Use it when that repository is the authority
for the branch. A mirror describes only what reached the mirror. MGB cannot
prove that a mirror is current with a hosted service.

## Compare two revisions

Choose an existing project, a complete bare repository on the controller
and an exact commit to compare against. The repository must contain the
comparison commit. Supply its full lowercase object ID. For example, use
the source revision pinned to a plan.

```sh
magic-glass-box --db "$db" project observe "$project" \
  --source "$absolute_bare_repository" --baseline "$source_revision"
magic-glass-box --db "$db" project observations "$project" --limit 10
```

The project context selects the branch through `default_branch`. Both
`main` and `refs/heads/main` select `refs/heads/main`. The observer never
substitutes HEAD, a remote-tracking ref or a worker checkout. It reads the tip
once and pins all later object reads to exact IDs. It does not fetch, run
hooks, read changed files into a workspace or invoke a package manager.

The only write is to local control-plane state. An observation cannot
admit a baseline, approve work, stale a plan or change a run. Supply the
comparison pin on every call. [Admission](#decide-on-a-baseline) is a
separate operator decision. No worker capability is added here.

## Read the result

Each completed call appends one observation, including repeat reads and
unavailable results. Use `sequence` for ordering. History returns the newest
20 by default and accepts a limit from 1 through 500. Each row identifies
the project, context version, branch, source and observation time.
`source_id` is `local-git:` followed by the SHA-256 digest of the absolute
path as UTF-8. Use the same path for successive observations. Moving a
repository starts a separate history. Replacing one at the same path
continues that history.

- `baseline` carries the requested head and its tree when resolved.
- `remote` carries the observed head and tree, or null if unavailable.
- `previous_remote` is the last verified comparison point for this project,
  source and branch. A partial read leaves that point intact.

| Classification | Meaning |
| --- | --- |
| `in_sync` | The observed commit equals the comparison commit. |
| `remote_ahead` | The comparison commit is an ancestor of the observed tip. |
| `local_ahead` | The observed tip is an ancestor of the comparison commit. |
| `diverged` | Neither commit is an ancestor of the other. |
| `rewritten` | The tip changed and the last verified comparison point is no longer its ancestor. This takes precedence over the comparison result. |
| `unknown` | The observer could not establish the required facts. |

A rewrite describes a transition. A later read of the same tip compares it
with the supplied pin again. The earlier rewrite stays in history. Equal
trees alone cannot establish equal commits. A change between two polls
that returns to the same tip is invisible to this observer.

A successful command can report `unknown`. Inspect `unavailable` for the
stage (`source`, `remote`, `baseline`, `history` or `object_format`). It is null for a conclusive
result. For example, a shallow source cannot establish complete ancestry.
After pruning, MGB requires both confirmation that the prior tip is absent
and a successful walk of the new tip's entire history to establish a rewrite.
Git returns counts, so the output size stays small even on long branches.
An incomplete walk or expired deadline leaves the result `unknown`. Restore
missing history before retrying. If the comparison commit itself is gone,
supply an available comparison commit.

If the repository at this path switches between SHA-1 and SHA-256, supply
a comparison commit in the new format. The first read that verifies both
current revisions records `unknown` with `object_format` and retains both
the old and new tips. Their ancestry cannot be compared. Subsequent reads
compare against the verified new tip, even across a restart. This event
never admits the new repository or baseline.

Raw Git errors stay out of observations. Invalid operator input fails
before the observation is appended.

If the context or stream advances during Git I/O, the late result is refused.
Repeat the command against the current project context. No database write
lock is held while Git runs.

## Decide on a baseline

M21B records which observed head and tree the project accepts. It does
not change the repository, pull into a workspace, revise the project
context or start work. Routing that change through planning and dispatch
belongs to M21C. Review and landing invalidation belong to M21D.

Run `magic-glass-box --db "$db" init` to migrate an existing database.
No existing project starts with an admitted baseline. Only the trusted
local operator CLI configures grants. As with planning authority, handles
attribute operator actions to local users. They provide no independent
proof of human presence. Never give workers access to the operator CLI.

Inspect the user's current authority. Grant using the returned version
(`0` for a first grant). A plan disposition grant alone does not qualify.

```sh
magic-glass-box --db "$db" project baseline-authority "$project" --user "$owner"
magic-glass-box --db "$db" project baseline-authority "$project" --user "$owner" \
  --grant --expected-version "$version" --changed-by "$operator"
```

Use `--revoke` with the current version to withdraw the permission. The
controller checks the active user and project, and the exact grant version,
again when recording a decision. Revocation leaves past decisions intact.

Take `sequence` from the newest observation of this source and branch.
If it is incomplete or belongs to an earlier context, repair the source
and observe again. An older complete observation cannot replace it.
Read the preview before deciding.

```sh
magic-glass-box --db "$db" project baseline-preview "$project" \
  --source "$absolute_bare_repository" --observation "$sequence" --recorded-by "$owner"
```

Check the project and context, source ID, ref, observation time, `prior`,
`proposed`, `delta` and `effects`. The proposed pair comes from
`observation.remote`. The classification compares the operator's supplied
pin with that tip. Even `in_sync` can have a nonempty delta against the
**admitted** pair. On first admission, `prior`, `delta.before` and
`delta.paths` are null. An empty paths array means two trees compared equal.

Use the reviewed `preview_sha256` to choose `admit` or `decline`. Declining
records the choice and keeps the previous baseline. Leaving a preview
without submitting records no decision.

```sh
magic-glass-box --db "$db" project baseline-decide "$project" \
  --source "$absolute_bare_repository" --observation "$sequence" --recorded-by "$owner" \
  --decision admit --preview-sha256 "$preview_sha256"
magic-glass-box --db "$db" project baseline "$project"
```

The last command returns the admitted record and the newest 20 decisions.
After a lost reply, check that history before trying again. Either decision
consumes the preview. For a new decision, read a fresh preview.

The digest covers the canonical JSON preview excluding the digest itself.
Confirmation rebuilds the comparison outside the database write lock and
checks the selected local ref again. A changed tip, unavailable comparison,
newer observation in this stream, different context, competing decision
or changed grant requires fresh review. A failed check records no decision.
There is no lock on the Git branch. Movement after the final read needs a
new observation. A different source must contain the prior admitted pair
to make a comparison. There is no automatic reset after a rewrite or
object format change.

### When the comparison cannot be made

The last admission stays in force. If the comparison timed out, retry
the preview. For a missing or changed branch, confirm the intended ref,
observe it again and review a fresh preview. Check the selected bare
source if the proposed revision or its metadata cannot be verified.

For a prior admission error, inspect `project baseline` to find the last
admitted head and tree.
Check that the selected repository contains that pair as well as the new
one. If a rewrite or pruning removed the old objects, restore them from
a trusted archive into a complete bare copy and verify both pairs. Observe
the intended branch there and review the source change and delta afresh.
Supplying a different comparison pin to `observe` cannot repair missing
admission evidence.

A path limit error means the change list is too long. A Git output limit
error means a bounded read exceeded its byte budget. Check the size of
the raw diff and any Git diagnostics locally. A later tip may
fit if the net change shrinks. Otherwise admission stays blocked. If the old
objects are irretrievable or use another object format, the comparison can
remain impossible indefinitely. M21B has no reset or override. Preserve
the record and escalate to the project owner. A new admission without the
normal evidence would require a separate recovery policy.

## Interpret the comparison

Each changed path records status, old and new modes and object IDs. A
missing side is null. Renames appear as deletion and addition. Git returns
at most 128 KiB of raw diff metadata covering at most 256 paths. A larger
comparison stops the decision instead of presenting a partial path list.
The reader uses a shared Git deadline and never runs changed code, hooks,
external diffs, text conversions, package managers or image builds.

For each tree, MGB also reads these root files when present.

| File | Static evidence |
| --- | --- |
| `pyproject.toml` | Declared Python constraint, direct dependencies and optional groups. Simple Python version conditions remain unevaluated. |
| `uv.lock` | Package names and versions in the lock. Multiple versions can coexist. |
| `.python-version` | A plain numeric Python version. |
| `Dockerfile` | Literal references on simple `FROM image [AS stage]` lines, including SHA-256 pins. Earlier stage aliases are excluded. A continuation, heredoc or unsupported FROM syntax marks the file unavailable. |

Each entry carries its Git object ID. Nonregular files, files over 512 KiB
and unsupported declarations are labelled `unavailable`. Lists allow at
most 512 entries, optional groups at most 32 and individual fields at most
160 characters. Dynamic requirements, direct URLs and complex syntax can
leave a file unsupported. Other files appear only as changed paths. Missing
metadata cannot establish that dependencies are unchanged. Inspect any gaps
before deciding. Repository text is untrusted. The operation stores no raw
file bodies. `runtime: unmeasured` means the actual installed versions,
interpreter and image still require independent execution evidence.
