"""Offline checks for the roadmap's delivery record and its linked guides."""

import re
import unittest
from pathlib import Path
from urllib.parse import unquote

DOCS = Path(__file__).resolve().parents[1] / "docs"
REPO = "https://github.com/The-Beamish-Society/magic-glass-box"
CONFIRMATION = "4d21507bb6eab30c7fe597d3a5c53744a4c1db43"


def heading_ids(text: str) -> set[str]:
    """Simple ATX headings used by these guides, including inline links."""
    headings = re.findall(r"^#{1,6} +(.+)$", text, re.MULTILINE)
    labels = (re.sub(r"\[([^]]+)\]\([^)]+\)", r"\1", h) for h in headings)
    return {re.sub(r"[^\w -]", "", label.lower()).replace(" ", "-") for label in labels}


class RoadmapTests(unittest.TestCase):
    def guide(self, name: str) -> str:
        path = DOCS / name
        self.assertTrue(path.is_file(), f"missing docs/{name}")
        return path.read_text(encoding="utf-8")

    def check_decisions(self, name: str, *decisions: str) -> None:
        # Guard short, reviewed commitments while allowing paragraph reflow.
        text = " ".join(self.guide(name).split())
        for decision in decisions:
            with self.subTest(guide=name, decision=decision):
                self.assertTrue(decision in text, f"check decision in {name}")

    def table(self, text: str, header: str) -> list[tuple[str, str, str]]:
        """Read all three-column rows, even when a new slice changes ID format."""
        heading = f"| {header} |\n"
        self.assertEqual(text.count(heading), 1, header)
        lines = text.partition(heading)[2].partition("\n\n")[0].splitlines()
        self.assertEqual(lines[:1], ["| --- | --- | --- |"])
        rows = []
        for line in lines[1:]:
            cells = line.strip().strip("|").split("|")
            self.assertEqual(len(cells), 3, line)
            first, second, third = (cell.strip() for cell in cells)
            rows.append((first, second, third))
        return rows

    def test_delivery_snapshot(self) -> None:
        # Advance this record alongside the table when a slice lands.
        # This checks the recorded snapshot, never live GitHub state.
        roadmap = self.guide("roadmap.md")
        self.check_decisions(
            "roadmap.md",
            "**Delivery snapshot after PR #29 (31 December 2026).** Read the "
            "rows in delivery order. Confirmation leaves a project frozen. "
            "Only a separate activation can start its successor.",
        )
        merged = [
            ("M21A", 17),
            ("M21B", 19),
            ("M21B.1", 20),
            ("M21B.2a", 21),
            ("M21B.2b", 21),
            ("M21B.2c", 22),
            ("M21B.2d", 23),
        ]
        expected = [
            (part, f"[PR #{pr}]({REPO}/pull/{pr}) merged") for part, pr in merged
        ]
        expected.extend(
            [
                (
                    "M21B.2e",
                    f"Generation isolation merged in [PR #25]({REPO}/pull/25) "
                    f"and Krab reconciliation in [PR #26]({REPO}/pull/26). "
                    f"Activation merged in [PR #27]({REPO}/pull/27).",
                ),
                ("M21C", f"[PR #29]({REPO}/pull/29) merged"),
                ("M21D", "Implemented in this revision"),
            ]
        )
        rows = self.table(roadmap, "Slice | Delivery | What the decision establishes")
        self.assertEqual([(part, status) for part, status, _ in rows], expected)
        effects = {part: effect for part, _, effect in rows}
        self.assertEqual(
            effects["M21B.2d"],
            f"[Confirm the exact successor plan]({REPO}/blob/{CONFIRMATION}"
            "/docs/baseline-observations.md#review-and-confirm-a-successor-plan) "
            "with justification. The project stays frozen.",
        )
        self.assertEqual(
            effects["M21B.2e"],
            "[Archive and activate once](#m21b2e-recovery-cutover) with fresh "
            "checks at the point of action.",
        )
        self.assertIn("Keep completed work closed.", effects["M21D"])
        self.assertIn("An affected approval goes stale.", effects["M21C"])
        self.assertIn("A running worker keeps its pins", effects["M21C"])
        self.check_decisions(
            "baseline-observations.md",
            "Acknowledgement records receipt only.",
            "Returning from A to B to A requires a fresh selection.",
        )
        self.check_decisions(
            "workflow-decisions.md",
            f"Through [PR #29]({REPO}/pull/29), the CLI on main supports "
            "[observation and admission]"
            "(baseline-observations.md#decide-on-a-baseline), "
            "[paged comparisons]"
            "(baseline-observations.md#review-a-comparison-in-pages), "
            "[recovery freezes]"
            "(baseline-observations.md#freeze-starts-and-publication)"
            ", successor plan confirmation, a "
            "[Krab inventory]"
            "(baseline-observations.md#reconcile-the-shared-krab-project) "
            "and [explicit activation]"
            "(baseline-observations.md#activate-a-confirmed-successor).",
            "Compare [the candidate with its base]"
            "(baseline-observations.md#review-and-landing) separately from "
            "target drift.",
            f"| Confirm a successor plan ([M21B.2d]({REPO}/pull/23)) | The receipt "
            "preserves the evidence and justification. The project stays frozen. "
            "A newer confirmation supersedes the older proposal for activation. |",
            "Ask which generation can start work immediately after confirmation. "
            "The answer is **neither**. The original is frozen and the successor "
            "does not exist yet.",
        )

    def test_messaging_sequence(self) -> None:
        roadmap = self.guide("roadmap.md")
        later = roadmap.partition("## Post-M18 proof order\n")[2]
        summary = self.table(later, "Order | Slice | Why it comes here")
        # Pair each summary row with its reason for coming at this point.
        # A row number on its own cannot detect swapped prerequisites.
        schedule = [
            "M21 | Project baseline drift awareness | Makes external repository "
            "movement an explicit fact that can stale plans and candidates before "
            "the workspace renders them.",
            "M22 | Read-only project workspace | Proves one truthful human view "
            "of the existing ledger before adding browser mutations.",
            "M23 | Human developer actions | Adds identity-bound, versioned "
            "actions only after the read model is coherent.",
            "M24 | Agent parity and shared dogfood | Proves humans and agents "
            "use the same meanings and authority after both surfaces exist.",
            "M25 | Native coordination messaging | Prove bounded delivery, a human "
            "inbox and explicit migration of one route while another project "
            "keeps using Krab.",
            "M26+ | Provider breadth by demonstrated need | Add a provider when "
            "an actual workflow needs a capability the existing set cannot supply.",
        ]
        self.assertEqual(
            [part for part, _, _ in summary[:5]],
            ["M19A", "M19B", "M20", "M20.5", "H-CI"],
        )
        self.assertEqual([" | ".join(row) for row in summary[5:]], schedule)
        self.assertEqual(
            re.findall(r"^#{1,6} Milestone ([^:\n]+): (.+)$", later, re.M),
            [
                ("19", "enforced execution substrate"),
                ("20", "work readiness and human-approved plans"),
                ("20.5", "Python 3.13 runtime baseline"),
                ("21", "project baseline drift awareness"),
                ("22", "read-only project workspace and process map"),
                ("23", "human developer action surface"),
                ("24", "agent parity and shared-project dogfood"),
                ("25", "native coordination messaging"),
                ("26+", "provider breadth by demonstrated need"),
            ],
        )
        self.check_decisions(
            "roadmap.md",
            "Krab carries project messages through M24.",
            "**Planned after M24.**",
        )
        checkpoints = self.table(
            later, "Checkpoint | What to build | Evidence required before moving on"
        )
        self.assertEqual(
            [part for part, _, _ in checkpoints],
            ["M25A", "M25B", "M25C", "M25D"],
        )
        self.assertEqual(
            re.findall(r"^\| (M25[A-Z][.\w]*) \|", roadmap, re.M),
            [part for part, _, _ in checkpoints],
            "M25 checkpoints belong only in the messaging table",
        )
        self.assertEqual(
            re.findall(r"^\| M25D \| (.+) \|$", roadmap, re.M),
            [
                "Krab bridge and explicit route cutover | [Abandon a stalled drain]"
                "(native-coordination-messaging.md#move-one-route-from-krab) "
                "before fencing and resume on Krab. Then complete a cutover, "
                "reject a late abort and return to Krab under a fresh transport "
                "generation. Keep a second project live on Krab."
            ],
        )
        self.check_decisions(
            "native-coordination-messaging.md",
            "**Planned for [M25]",
            "Krab carries messages through M24 and remains a supported choice "
            "for existing routes after M25.",
            "[Seat quarantine]"
            "(roadmap.md#horizon-seat-quarantine-and-clean-replacement)"
            " and [latent communication research]"
            "(roadmap.md#research-before-extending-messaging) remain unscheduled. "
            "M25 authorizes neither an opaque payload nor a broker or translator "
            "to act on a participant's behalf.",
        )
        self.check_decisions(
            "product-thesis.md",
            "[Native messaging in M25](native-coordination-messaging.md) will let "
            "an operator move a work route to MGB after draining it.",
        )
        self.check_decisions("architecture.md", "[M25 design]")
        self.check_decisions("jira-provider.md", "[M26+ conformance candidate]")

    def test_unscheduled_proposals(self) -> None:
        self.check_decisions(
            "roadmap.md",
            "Any integration of latent communication needs a separate decision "
            "after the research is available.",
        )
        self.assertEqual(
            re.findall(
                r"^## (.+)\n\n\*\*Proposed and unscheduled\.\*\*",
                self.guide("roadmap.md"),
                re.M,
            ),
            [
                "Candidate milestone: independent human approval",
                "Candidate milestone: delegated authority and provenance",
                "Horizon: seat quarantine and clean replacement",
                "Research before extending messaging",
            ],
        )

    def test_recovery_and_transport_boundaries(self) -> None:
        # Compare the whole reviewed rule. A contradictory instruction can
        # leave every individually checked sentence intact.
        section = self.guide("roadmap.md").partition(
            "#### Work on the shared Krab project\n"
        )[2]
        rule, separator, proof = section.partition("\n#### Activation proof\n")
        self.assertTrue(separator, "missing Krab recovery rule or activation proof")
        self.assertEqual(
            " ".join(rule.split()),
            "[Recovery inventory and reconciliation]"
            "(baseline-observations.md#reconcile-the-shared-krab-project) "
            "cover local operation records and an explicit authenticated observation. "
            "A freeze is local and can be recorded offline. The separate activation "
            "step must require a positive, freshly rechecked inventory even when "
            "there are no local claims or operations. "
            "Bind MGB's use of each claim, submission, review and delivery to its "
            "original project generation and exact Krab identifiers. At freeze, "
            "inventory open operations. For a freeze recorded before MGB tracked "
            "Krab operations, build and review that inventory before activation. "
            "Missing local records cannot establish that Krab has no outstanding "
            "work. Block activation until the inventory is complete. "
            "Recheck at activation. Settle in-flight effects or block activation if "
            "their outcome is uncertain. Leave confirmed prior claims with the "
            "archive. If a legacy claim has no binding and its origin cannot be "
            "established, block activation for reconciliation. Never close or "
            "reassign another participant's work automatically. Require a fresh "
            "binding for successor work, even when the project and work reference "
            "match. Hold uncorrelated replies for reconciliation.",
        )
        self.assertEqual(
            " ".join(proof.partition("\n### ")[0].split()),
            "Interrupt activation before and after commit. Restart and retry "
            "the same request, then race two operators against one freeze. Verify "
            "one successor, one archive and one generation able to act. Change "
            "the tip, withdraw the grant or record a later decision before activation "
            "and verify the old request cannot take effect. Deliver an old result "
            "after cutover. Rehearse a legacy freeze with an unbound claim and verify "
            "the block. After reconciliation and cutover on the same Krab project, "
            "replay a prior claim review and a delayed reply. Only the archive can "
            "record them. Verify they cannot release a hold, answer a question or "
            "authorize work on the successor. Show the original record, the "
            "replacement's blocked actions and the same spending ceiling. A separate "
            "replay after abandonment must leave the original generation active.",
        )
        self.check_decisions(
            "roadmap.md",
            "A running worker keeps its pins",
            "Recheck the operator's current recovery grant, the generation and "
            "freeze, the replacement source, branch, commit and tree, the evidence "
            "gap and the reviewed inventory.",
            "Route late results back to their original generation.",
        )
        self.check_decisions(
            "native-coordination-messaging.md",
            "The [same Krab project](roadmap.md#work-on-the-shared-krab-project) "
            "can span the archived and successor project generations.",
            "A matching project or role alone never grants successor access.",
            "If activation won, reject the cancellation.",
        )

    def test_links_within_docs(self) -> None:
        # The mutation workspace includes docs/ but omits repository-level
        # files such as CONTRIBUTING.md and past attestations.
        for name in (
            "roadmap.md",
            "workflow-decisions.md",
            "native-coordination-messaging.md",
            "architecture.md",
            "product-thesis.md",
            "jira-provider.md",
        ):
            with self.subTest(guide=name):
                text = self.guide(name)
                for link in re.findall(r"\]\(([^)\s]+)\)", text):
                    if link.startswith(("https:", "http:", "mailto:", "../")):
                        continue
                    file, _, anchor = unquote(link).partition("#")
                    with self.subTest(link=link):
                        self.assertTrue(
                            (DOCS / (file or name)).is_file(), f"missing {link}"
                        )
                        if anchor and (not file or file.endswith(".md")):
                            self.assertIn(anchor, heading_ids(self.guide(file or name)))
