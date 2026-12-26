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
admit a baseline, approve work, stale a plan or change a run. For now the
operator supplies the comparison pin on every call. A later M21 slice will
manage admission and work invalidation. No worker capability is added here.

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
