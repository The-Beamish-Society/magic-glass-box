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

    def test_fixture_rejects_a_mutable_image_before_any_execution(self):
        import io
        from contextlib import redirect_stderr
        from unittest.mock import patch

        for image in ("python:latest", "sha256:" + "z" * 64):
            with (
                self.subTest(image=image),
                patch("sys.argv", ["proof", "--image-id", image]),
                patch.object(proof, "exercise") as exercise,
                redirect_stderr(io.StringIO()),
            ):
                exercise.side_effect = AssertionError("mutable image reached executor")
                with self.assertRaises(SystemExit) as stopped:
                    proof.main()
                self.assertEqual(stopped.exception.code, 2)
                exercise.assert_not_called()
