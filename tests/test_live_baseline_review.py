"""A missing or broken independent check cannot establish a regression."""

from __future__ import annotations

import unittest

from magic_glass_box.executor import SandboxResult
from scripts import check_live_baseline_review as proof


class ProofTests(unittest.TestCase):
    def test_outcomes_require_the_specific_check_to_run_on_the_requested_image(self):
        image = "sha256:" + "3" * 64

        def classify(code, output, actual=image):
            return proof.classify(
                SandboxResult("id", "name", actual, code, output), image
            )

        self.assertEqual(classify(0, "Ran 1 test in 0.001s\n\nOK\n"), "passed")
        failure = (
            "FAIL: test_contract (test_contract.Contract.test_contract)\n"
            "AssertionError: 'v2' != 'v1'\nRan 1 test in 0.001s\n"
            "FAILED (failures=1)\n"
        )
        self.assertEqual(classify(1, failure), "changed_expectation")
        for code, text in [
            (1, "ImportError"),
            (0, "Ran 0 tests\nOK"),
            (1, failure.replace("AssertionError", "KeyError")),
            (0, ""),
            (127, failure),
            (0, failure),
        ]:
            with self.subTest(code=code, text=text):
                self.assertEqual(classify(code, text), "missing_or_incompatible")
        with self.assertRaises(RuntimeError):
            classify(0, "Ran 1 test in 0.001s\n\nOK\n", "sha256:" + "4" * 64)
