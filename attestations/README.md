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

The retained detailed artifacts may remain in the operator's gitignored
`docs/internal/` archive. Their digests, counts, command, source commit, and
result belong in the tracked attestation. If `attestations/` is later added to
Mutmut's input set, a new campaign must measure that change before its result
can be attested here.

Roadmap text at the measured commit is necessarily the pre-campaign statement
of the gate. The corresponding attestation records whether that pending gate
was satisfied; changing the copied roadmap after the run would invalidate the
exact input set.
