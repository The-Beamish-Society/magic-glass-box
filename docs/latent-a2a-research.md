# Latent A2A research program

**Status:** Round 2 complete; the no-spend Round 3 observation packet is
prepared; R2A remains open for one instrumented multi-reviewer measurement;
R2B, R2C, and R2D are closed

**Disposition date:** 2026-12-11

## Product decision

No current evidence justifies a local-reviewer GPU deployment, cross-process KV
state transfer, a learned cross-model interlingua, or a production latent
broker. Nothing rules those mechanisms out. The program remains at the first
demand gate and will spend no GPU budget until an ordinary text-and-cache
baseline leaves a material operator-valued residual.

This research is not on the MGB product critical path. Ordinary coordination
messaging, M25's typed-payload extension seam, and the Python control plane must
work without it. No mathematical payload can authorize an MGB action.

## Verified Round 2 record

The original Round 2 packet and the sealed Gemini and Claude synthesis
manifests were reverified on 2026-12-11. The three synthesis reports are:

| Lane | Synthesis digest | Seal status |
| --- | --- | --- |
| Codex demand/systems | `33141ce872c33161d4423ee134ce068804a74e395ac68a3c8d2cf80d418d1031` | Current file digest; its sealed primary manifest is `0e500244c9f3c7bf70ecce19c4acf9bbd0ee7ba0bc785def5678b48638e6b7ce` |
| Gemini quality/statistics | `98988cf9785a798df308903c91c3f152be63efb6f9c72ec4608ce1a6371895f5` | Present in and verified by the lane's synthesis `SHA256SUMS` |
| Claude authority/security | `ca97bd6a644a8d913c7c41551fb86b3e7a3206add1c84a6866e63f6ea6b286e7` | Present in and verified by the lane's `SYNTHESIS.sha256` |

The reports share the Round 2 charter and evidence, so agreement on gate order
is shared-source agreement. The useful independent result is that both peer
reviewers found substantive defects in the quality and quarantine designs by
different routes. No lane measured a positive production benefit.

## Round 2 findings

### Demand

- M18 R20 used only one reviewer per candidate and round. Its eligible
  cross-reviewer repeated input is therefore exactly zero. Its repeated
  intra-seat conversation is an ordinary provider/resident-cache question.
- Panopticon run 14 served 91.24% of input tokens from cache. The remaining
  8.76% is only a ceiling on avoidable work: it mixes first use, expiry,
  routing, eviction, and potentially reusable prefixes.
- Nearly all of that non-read input was recorded as cache creation. Under the
  reviewed price examples it represented roughly 35%–47% of spend, but three
  long quota pauses likely forced cache expiry. Historical aggregates cannot
  identify the avoidable share or its critical-path cost.
- In the synthetic five-seat comparison, putting common material first let an
  ordinary modeled cache serve 98%–99% of serially shared prefixes. With two
  simultaneous cold arrivals, 9%–15% remained in flight and unavailable to a
  peer. One-seat prewarming or staggered admission must be tested before KV
  serialization receives credit.
- Reference-only prompts are not automatically cheaper. If every seat later
  reads the whole artifact after its seat-specific instructions, the modeled
  uncached input grew by 58% on the short fixture and 148% on the long fixture.

### Reviewer quality

- Rerunning seeds does not create independent candidates. Treating seed runs
  as independent can inflate the non-inferiority false-positive rate far above
  its nominal level.
- A 60–120 candidate screen can reject a poor configuration and estimate
  discordance. It cannot honestly establish the charter's two-percentage-point
  non-inferiority claim.
- At the synthesis's illustrative 12% discordance, 80% power requires about
  2,389 unclustered eligible pairs for one comparison and more after
  multiplicity and repository clustering. This is a planning estimate, not a
  commitment to collect that corpus.
- Five same-model seats help only if their misses differ. The modeled recall
  gain falls from 31.0 points at miss correlation 0.20 to 4.7 points at 0.90,
  while unfiltered false positives accumulate. No local panel was run, so its
  actual quality and diversity remain unknown.

### Context restoration

- Cross-process KV restoration is narrower than the original idea. It matters
  only when required isolation prevents a shared resident engine and when the
  complete restore lifecycle beats the best resident-prefix baseline by at
  least 25% in cost or critical-path time.
- Any experiment requires exact model, tokenizer, template, runtime,
  quantization, position, mask, and adapter identity; no top-token changes;
  maximum logit error at or below `1e-4`; scoped invalidation; and full charges
  for creation, validation, transport, memory, and cleanup.
- Hybrid recurrent/linear-attention state cannot be treated like a pure
  Transformer prefix trie. The reviewed Qwen3.5-9B example carries roughly
  49.5 MiB of recurrent state per checkpoint.

### Interlingua authority

- Shared-evidence review has no demonstrated need for content transfer.
  Builder-to-reviewer latent edges remain forbidden.
- A mathematical payload, broker pass, detector result, or audit translation
  is never authority. Deterministic checks validate framing and scope;
  heuristics may flag or quarantine but do not certify safety.
- Payload consumption taints the disposable session and every derivative.
  Only a positive textual item independently verified from authorized source
  evidence may leave quarantine. Approvals, severity downgrades, rankings, and
  “no findings” clearance cannot be released from a tainted seat.
- Therefore a latent reviewer cannot replace an untainted MGB gate reviewer.
  Its maximum review value is to propose additional checkable leads that an
  ordinary untainted validator still verifies. Any future economic case must
  include that duplicate validation cost.
- Peer review found that the draft route breaker could allow work and release
  after crossing its threshold. Before any implementation, threshold crossing
  and route opening must be atomic, freshness and scope must be rechecked at
  consumption, rejected raw payloads must remain operator-only, scheduled
  envelopes need a reserved null symbol, and semantic-gap tests need held-out
  within-rendering controls rather than net accuracy alone.

## Current stage disposition

| Stage | Status | Minimum condition to reconsider |
| --- | --- | --- |
| R2A: workload demand | Open for one measurement | Measure real multi-reviewer residual cost and critical-path latency against the best ordinary text/cache baseline. |
| R2B: local reviewer quality | Closed | R2A remains at or above 25%, the corrected protocol is frozen, the owner rules on screen authority, and a separate GPU budget is authorized. |
| R2C: context restoration | Closed | R2A and R2B pass; required process isolation prevents shared resident caching; a separately authorized exact-restore experiment is justified. |
| R2D: interlingua | Closed and unscheduled | A task-specific content-transfer need survives R2A–R2C and strong typed-text baselines; corrected containment tests pass; the owner issues a new authorization. |

## Next experiment: one R2A measurement

The next round is not a broad “Round 3” latent build. It is one bounded demand
measurement on a real candidate with at least two reviewers authorized to read
the same immutable evidence in the same round.

The preparation packet is staged outside the product repository in the
adjacent research workspace at `latent_a2a_research/round3/`. It pins the
question, admission record, observability limits, output schema, and a
standard-library content-free observer. The observer's RED-first tests are
green, and a read-only compatibility exercise accounted for 100 launches in
13 multi-reviewer groups from one retained Panopticon run. That historical run
is not R2A evidence. No provider launch, spend, GPU, product change, or later
research stage is authorized by the packet.

Before a run, freeze:

- candidate, evidence grants, reviewer obligations, model, tool schemas,
  output limits, arrival schedule, cache policy, and adjudication rubric;
- every caller-visible rendered prompt, plus an explicit record of any hosted
  system, tool, or internal-turn framing that remains unobservable;
- content-free in-memory instrumentation that records run-scoped digests,
  scope labels, eligible-prefix lengths, actual cache service, timings, and
  normalized provider or quota debits; and
- one primary operator metric, with evidence validity and verified findings as
  non-compensating checks.

Report same-seat history reuse separately from prefixes shared across seats
only when telemetry can attribute the source. Otherwise publish the split as
unknown and retain caller-visible prompt-overlap bounds. The first run
preserves the normal reviewed prompt order and does not claim cache-source
attribution that the hosted CLI cannot expose.
If a possible residual survives at or above 10%, separately design a binding-
preserving shared-prefix-first comparison and, only when evidence reads are
charged, a reference-based layout. Measure the group from admission through
its last required result; summed seat time is not critical-path latency.
Charge prewarming, cache writes and reads, evidence retrieval, output, waiting,
memory, and cleanup.

Apply the frozen charter literally:

- if every operator-valued residual is below 10%, stop the latent/KV path for
  that workload;
- from 10% to below 25%, apply ordinary prompt/cache scheduling improvements
  and remeasure once; and
- at or above 25% after ordinary hygiene, present the evidence for a separately
  capped R2B decision. R2B does not open automatically.

This measurement requires hosted review usage but no cloud GPU. Designing it
does not authorize provider spend or product changes. Moving a route marker
away from the first line is a security-sensitive guard change and must receive
normal product review if the measurement shows it is worth pursuing.

## Decisions intentionally deferred

- whether `R_tokens` is a headline aggregate or only cross-seat reuse; the
  recommended report includes all authorized repeat and splits same-seat from
  cross-seat because they have different remedies;
- whether an exploratory R2B screen may authorize only a capped systems timing
  experiment or whether full two-point confirmation is required first;
- exact model, GPU, corpus, and dollar budget for R2B, because R2A has not
  justified any of them; and
- every production broker, codec, translator, retention, and Rust-language
  decision, because no payload route is open.

## Non-claims

Round 2 ran no local reviewer, restored no state, sent no mathematical payload,
observed no cache serving one reviewer from another, and measured no mechanism's
cost or latency saving. Its prompt comparisons are controlled models of cache
eligibility, not observed provider behavior. The program should retain those
limits whenever these findings are cited.
