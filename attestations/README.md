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

The retained detailed artifacts may remain in the operator's gitignored
`docs/internal/` archive. Their digests, counts, command, source commit, and
result belong in the tracked attestation. If `attestations/` is later added to
Mutmut's input set, a new campaign must measure that change before its result
can be attested here.

Roadmap text at the measured commit is necessarily the pre-campaign statement
of the gate. The corresponding attestation records whether that pending gate
was satisfied; changing the copied roadmap after the run would invalidate the
exact input set.
