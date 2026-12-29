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

    def test_delivery_snapshot(self) -> None:
        # Advance this record alongside the table when a slice lands.
        # This checks the recorded snapshot, never live GitHub state.
        roadmap = self.guide("roadmap.md")
        self.assertTrue(
            "Delivery snapshot after PR #22" in roadmap, "missing delivery snapshot"
        )
        merged = [
            ("M21A", 17),
            ("M21B", 19),
            ("M21B.1", 20),
            ("M21B.2a", 21),
            ("M21B.2b", 21),
            ("M21B.2c", 22),
        ]
        expected = [
            (part, f"[PR #{pr}]({REPO}/pull/{pr}) merged") for part, pr in merged
        ]
        expected.extend(
            [
                ("M21B.2d", f"[PR #23]({REPO}/pull/23) in review"),
                ("M21B.2e", "Next after M21B.2d"),
                ("M21C", "Planned after M21B.2e"),
                ("M21D", "Planned after M21C"),
            ]
        )
        rows = re.findall(r"^\| (M21[A-D][.\w]*) \| ([^|]+) \|", roadmap, re.M)
        self.assertEqual(rows, expected)
        self.assertEqual(
            re.findall(r"^\| M21B\.2d .*?\]\(([^)]+/blob/[^)]+)\)", roadmap, re.M),
            [
                f"{REPO}/blob/{CONFIRMATION}/docs/baseline-observations.md"
                "#review-and-confirm-a-successor-plan"
            ],
        )

    def test_messaging_sequence(self) -> None:
        roadmap = self.guide("roadmap.md")
        summary = roadmap.partition("## Post-M18 proof order")[2].split("\n## ")[0]
        order = ["21", "22", "23", "24", "25", "26+"]
        self.assertEqual(re.findall(r"^\| M(2[1-6]\+?) \|", summary, re.M), order)
        self.assertEqual(
            re.findall(r"^## Milestone (2[1-6]\+?):", roadmap, re.M), order
        )
        self.check_decisions(
            "roadmap.md",
            "| M25 | Native coordination messaging |",
            "| M26+ | Provider breadth by demonstrated need |",
            "Krab carries project messages through M24.",
            "**Planned after M24.**",
        )
        self.assertEqual(
            re.findall(r"^\| (M25[A-Z]) \|", roadmap, re.M),
            ["M25A", "M25B", "M25C", "M25D"],
        )
        self.check_decisions(
            "native-coordination-messaging.md",
            "**Planned for [M25]",
            "Krab carries messages through M24",
            "remain unscheduled.",
        )
        self.check_decisions("product-thesis.md", "[Native messaging in M25]")
        self.check_decisions("architecture.md", "[M25 design]")
        self.check_decisions("jira-provider.md", "[M26+ conformance candidate]")

    def test_unscheduled_proposals(self) -> None:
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
        self.check_decisions(
            "roadmap.md",
            "A running worker keeps its pins",
            "Route late results back to their original generation.",
            "Require a fresh binding for successor work",
            "Block activation until the inventory is complete.",
            "replay a prior claim review and a delayed reply",
        )
        self.check_decisions(
            "native-coordination-messaging.md",
            "the archived and successor project generations",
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
