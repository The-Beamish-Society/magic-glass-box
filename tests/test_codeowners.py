"""Protect the CI ownership policy without reimplementing GitHub's pattern matcher."""

import unittest
from pathlib import Path

CODEOWNERS = Path(__file__).resolve().parents[1] / ".github" / "CODEOWNERS"


class CodeOwnersTests(unittest.TestCase):
    def test_ci_paths_share_both_maintainers(self) -> None:
        # Check the whole rule list. A later match can override an earlier one.
        paths = []
        # Unusual line separators can hide a rule inside a comment.
        rules = CODEOWNERS.read_bytes().decode("utf-8").replace("\r\n", "\n")
        for line in rules.split("\n"):
            self.assertTrue(line.expandtabs().isprintable(), repr(line))
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            path, *owners = line.split()
            paths.append(path)
            with self.subTest(path=path):
                self.assertCountEqual(owners, ["@psyberone", "@thebeamishsociety"])

        self.assertCountEqual(
            paths,
            ["/.github/", "/tests/test_quality_gate.py", "/tests/test_ci_contract.py"],
        )
