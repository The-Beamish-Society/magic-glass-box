# Workflow analytics

**Unscheduled design note · 2026-12-16**

What did it take to resolve this work item, and what did the effort buy us?
Start with a work item and its outcome. Let an operator follow a surprising
number back to the decisions, tests, corrections, and reviews that explain it.
Never use lines or tokens to rank people or agents, set productivity targets,
or decide whether a change may land.

## A small patch with a long investigation

Suppose an accepted fix adds eight lines and removes six. Across the workflow
the agents used 112,000 tokens, or **8,000 tokens per changed line**. An
operator opening that figure could see the following illustrative breakdown
if each activity had separately metered calls.

| Activity | Tokens | What the evidence shows |
| --- | ---: | --- |
| Investigation | 28,000 | A reproducer exposed a race across three modules. |
| Planning | 16,000 | The team recorded why it chose a narrow locking change over two alternatives. |
| Implementation | 8,000 | The producer changed the critical section. |
| Testing | 24,000 | The producer developed a deterministic regression test and recorded its failure on the base. |
| Independent review | 26,000 | The reviewer flagged a potential deadlock and requested changes. |
| Correction | 10,000 | The producer fixed lock ordering and the regression passed. |

The operator can now ask whether the project should document its lock order.
Making the patch longer would lower the ratio without helping the next team.

## Follow the evidence

- **What was consumed?** Show reported input and output tokens, cached input,
  estimated cost where priced, elapsed time, and measured compute time where
  available. Distinguish provider usage from human waits and test execution.
  A test runner can spend an hour on a suite without consuming a model token.
- **Where did it go?** Follow the work item through its linked workflow,
  stage, role, run, attempt, invocation, review round, and candidate. Show
  retries and replacements. When a producer call spans design, coding, and
  testing, keep it together. Leave unsupported attribution unknown.
- **What changed?** Link to authorized evidence of the chosen approach and
  alternatives, the failing and passing checks, review findings, corrections,
  and final disposition. Distinguish a participant's account from a verified
  test result or a maintainer's decision. An absent rationale stays unknown.

Use [work memory](work-memory.md), [candidate identities](candidates.md),
[workflow history](workflow-templates.md), and
[provider accounting](inference-connectors.md) where available. Preserve the
[control room's redaction rules](control-room.md) and project access boundaries.
Show permitted metadata and references only. A link grants no additional
access. Keep prompts, responses, private model reasoning, transcripts, and
work-log bodies out of the analytics view.

## Count consistently

1. **Count each invocation once.** Sum reported input plus output. Cached
   input and reasoning output are subsets. Include reported usage from failed
   attempts and retries. Show reporting coverage and label partial totals.
   Missing usage, reservations, and conservative budget charges cannot supply
   observed token counts. Keep estimates separate from invoices.
2. **Count the final diff once.** For an accepted change, compare the pinned
   source with the exact accepted head. Count text additions plus deletions,
   displaying both. A replacement counts as a deletion and an addition.
   Avoid counting intermediate rewrites or unrelated upstream changes. Show
   source, tests, docs, and generated files separately where identifiable.
   Flag binary changes and pure renames. A missing reliable base or zero
   changed lines makes the ratio unavailable.
3. **Name the scope.** For tokens per changed line in an accepted patch,
   divide all attributable tokens through acceptance by the final changed-line
   count. Include planning, production, testing, review, and correction calls.
   Use that same denominator for producer tokens, review tokens, and estimated
   cost per line. Show correction tokens as a share of total tokens, cached
   input as a share of input tokens, review rounds, and first-pass acceptance.
   Keep technical approval, maintainer acceptance, and confirmed landing
   distinct.
4. **Keep work without a diff visible.** Report tokens and estimated cost per
   completed item, including investigations and standalone reviews. Preserve
   abandoned and unresolved work as separate outcomes. For a group of changes,
   divide summed tokens by summed changed lines over the same eligible items.
   Show sample size, exclusions, and reporting gaps alongside the result.

## Questions worth revisiting

Compare similar work by project, work type, language, workflow revision,
profile, provider, and model. Account for different tokenizers, prices, and
cache behavior. Look at quality outcomes and elapsed time alongside usage.

- Does better project context reduce repeated investigation?
- Does a more expensive model reduce total cost by avoiding correction rounds?
- Which issues does a five-reviewer workflow catch, and what does it cost to
  resolve them? A review-only workflow can use findings and candidate identity
  even when it produces no patch of its own.
- On equivalent tasks, how do replacement coordinators or structured
  agent-to-agent messages affect cost, latency, and review quality?

These comparisons suggest experiments. They cannot establish a cause by
themselves or authorize a research run.

## Current milestone guidance

When changing related records for already scheduled work, preserve existing
identities, evidence links, and distinctions between measured and unknown
usage. Leave gaps visible. This proposal adds no new instrumentation, storage,
dashboard, quality gate, or milestone prerequisite.
