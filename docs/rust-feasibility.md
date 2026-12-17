# Rust feasibility and selective acceleration

**Status:** post-roadmap research; not a port commitment

## Decision

After the first stable MGB product boundary and its final planned milestone are
complete, profile the operating Python system and research whether Rust offers
a material advantage. Begin with the broker and other measured hot boundaries.
Do not start with a whole-application rewrite.

“Final planned milestone” means the last milestone in the product sequence the
owner has committed to for that stable boundary. It does not require exhausting
the open-ended M26+ provider wishlist.

Rust is a plausible fit for deterministic framing, bounded parsing, hashing,
high-concurrency routing, quarantine state transitions, and CPU-heavy heuristic
filters. It may also improve memory safety, deployment as one pinned binary,
and resistance to malformed input. Those are hypotheses. MGB's dominant time
may instead be model inference, provider latency, Git, containers, SQLite, or
human response. Many numerical and ML heuristics already execute in native or
GPU libraries beneath Python, in which case changing the orchestration language
may add maintenance cost without meaningful speed.

## Preconditions

The feasibility study begins only when:

- the numbered product roadmap has a stable, dogfooded Python reference;
- M25's native coordination protocol and authority boundaries are frozen by
  live proof;
- representative message, supervision, provider, and review workloads can be
  replayed without private content;
- profiling identifies a concrete latency, throughput, memory, isolation, or
  deployment problem rather than a language preference; and
- for any latent broker experiment, the latent research program has separately
  opened the relevant stage. A dormant typed-payload seam is not sufficient.

The Python reference remains the behavioral oracle during the study. Research
does not suspend security fixes or ordinary roadmap work.

## Ordered comparison

1. **Measure the Python baseline.** Profile CPU, allocation, lock contention,
   database time, IPC, serialization, hashing, filter time, provider waiting,
   and end-to-end critical path under realistic concurrency and hostile input.
2. **Apply ordinary Python remedies.** Remove avoidable copies, batch where the
   contract permits it, use existing native libraries, fix algorithmic issues,
   and remeasure. Rust does not receive credit for beating an unnecessarily
   slow baseline.
3. **Build one protocol-compatible Rust broker prototype.** Keep it out of
   process behind the same bounded, versioned carrier. Implement only the
   measured hot path; reuse the Python authority and storage system rather than
   cloning the product.
4. **Differentially test both implementations.** Replay one canonical corpus
   of valid, invalid, adversarial, oversized, stale, duplicated, reordered,
   expired, and crash-interrupted envelopes. They must produce the same
   admission, quarantine, receipt, and audit decisions.
5. **Choose explicitly:** retain Python, ship a Rust broker component, replace
   another measured component, or authorize a separate full-port study. A
   successful component prototype does not authorize a full rewrite.

An in-process Python extension is not the first experiment. A broker process
preserves crash isolation, revocation, resource ceilings, independent upgrades,
and the existing ports-and-adapters boundary. FFI can be considered later only
if measured IPC dominates and the reduced isolation is worth it.

## Measurement contract

Freeze the workload, hardware, operating system, compiler/runtime versions,
configuration, concurrency, corpus digest, and acceptance criteria before the
comparison. Measure at minimum:

- accepted and rejected envelopes per second at fixed concurrency;
- p50, p95, and p99 admission, routing, and filter latency;
- end-to-end operator critical-path change, not only a microbenchmark;
- CPU time, peak and steady resident memory, allocations, copies, and IPC
  bytes;
- startup, shutdown, crash recovery, backpressure, and saturation behavior;
- deterministic replay across process restarts and supported platforms;
- build time, binary and dependency footprint, update and vulnerability
  handling, observability, and debugging cost; and
- implementation and test-maintenance effort for equivalent behavior.

The study must predeclare a product-valued threshold after the Python profile
reveals the actual bottleneck. A faster parser that changes no capacity, cost,
or critical-path outcome is not a port justification. Memory safety or a
simpler deployable boundary may still justify a component, but that claim must
be evaluated separately from speed.

## Correctness and security parity

The Rust candidate receives no reduced standard. It must retain:

- exact protocol and schema compatibility, size and count bounds, idempotency,
  optimistic versions, transport generations, and fail-closed unknown fields;
- atomic breaker transitions, consume-time freshness and scope checks,
  single-use admission, taint propagation, scoped and global kill semantics,
  and bounded forensic retention where applicable;
- deterministic differential, property, fuzz, concurrency, crash, and resource-
  exhaustion tests;
- RED-first happy and sad paths, branch-aware coverage where the Rust tooling
  can measure it honestly, and mutation testing with the same meaningful
  80-percent kill floor; and
- reproducible builds, dependency review, a pinned compiler/toolchain, and an
  explicit unsafe-code policy. `unsafe` is denied by default and requires a
  separately reviewed, minimal justification when unavoidable.

Cross-language differential agreement is necessary but not sufficient. The
shared oracle can be wrong, so security invariants and adversarial expectations
remain independently specified.

## Full-port gate

A full MGB port is a separate research authorization. It requires evidence that
component boundaries leave a material operator problem unsolved and that a
Rust implementation can preserve migrations, SQLite recovery, provider and
runtime adapters, Docker behavior, platform support, CLI and browser semantics,
audit evidence, and the contributor workflow without an unacceptable dual-
implementation period.

If those conditions do not hold, the correct result is a Python control plane
with one or more narrowly justified Rust components—or no Rust at all.
