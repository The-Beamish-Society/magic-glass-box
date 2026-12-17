"""Exercise the CLI's actual pipe, selector and cleanup paths without Docker."""

import base64
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from magic_glass_box import executor
from magic_glass_box.executor import DockerCLI, ExecutionError
from magic_glass_box.gateway import encode_gateway_request_delivery


def child(code):
    # The child stands in for the CLI, with no project or site imports.
    return ("-I", "-S", "-c", "import sys\n" + code)


class DockerStreamTests(unittest.TestCase):
    def setUp(self):
        self.cli = DockerCLI(binary=Path(sys.executable))
        self.container = "a" * 64

    def test_export_timeout_stops_child_and_preserves_workspace(self):
        cli = DockerCLI(binary=Path(sys.executable), run_timeout=0.1)
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory)
            existing = workspace / "existing"
            existing.write_bytes(b"original")
            with (
                patch.object(
                    cli,
                    "_storage_exec_prefix",
                    return_value=child("import time\ntime.sleep(2)"),
                ),
                patch.object(cli, "_stop_process", wraps=cli._stop_process) as stop,
                self.assertRaisesRegex(ExecutionError, "timed out"),
            ):
                cli.export_worker_storage(
                    self.container,
                    workspace,
                    SimpleNamespace(workspace_bytes=4096, workspace_inodes=2),
                )
            stop.assert_called_once()
            self.assertIsNotNone(stop.call_args.args[0].poll())
            self.assertEqual(existing.read_bytes(), b"original")

    def test_cleanup_distinguishes_an_exited_child_from_a_live_one(self):
        process = Mock(pid=1234)
        with patch.object(executor.os, "killpg", side_effect=PermissionError):
            # The leader can still be unreaped at the instant killpg fails.
            process.poll.return_value = None
            process.wait.return_value = 0
            self.cli._stop_process(process)
            process.wait.assert_called_once_with(timeout=1)
            process.wait.side_effect = subprocess.TimeoutExpired("docker", 1)
            with self.assertRaises(PermissionError):
                self.cli._stop_process(process)

    def test_capture_counts_both_streams_and_rejects_ambiguous_input(self):
        command = child("sys.stderr.write('err')\nsys.stdout.write(sys.stdin.read())")
        self.assertEqual(
            self.cli._run(command, input_text="test", max_output_bytes=7), "test"
        )
        with self.assertRaisesRegex(ExecutionError, "size limit"):
            self.cli._run(command, input_text="test", max_output_bytes=6)
        with self.assertRaisesRegex(ExecutionError, "ambiguous"):
            self.cli._run(command, input_text="test", input_file=io.BytesIO())
        with self.assertRaisesRegex(ExecutionError, "timeout is unavailable"):
            self.cli._run(command, use_command_timeout=False)
        with self.assertRaisesRegex(ExecutionError, "timed out"):
            self.cli._run(
                child("import time\ntime.sleep(2)"),
                timeout=0.1,
                use_command_timeout=False,
            )

    def test_export_stream_separates_binary_data_and_diagnostics(self):
        archive = io.BytesIO()
        args = child(
            "sys.stderr.write('note')\nsys.stdout.buffer.write(b'\\xff\\x00ab')"
        )
        self.cli._run_to_file(args, archive, max_output_bytes=4)
        self.assertEqual(archive.getvalue(), b"\xff\x00ab")
        for code, reason in (
            ("sys.stdout.write('12345')", "size limit"),
            ("sys.stderr.write('12345')", "size limit"),
            ("sys.exit('bad')", "bad"),
        ):
            with (
                self.subTest(code=code),
                patch.object(executor, "MAX_DOCKER_OUTPUT_BYTES", 4),
                self.assertRaisesRegex(ExecutionError, reason),
            ):
                self.cli._run_to_file(child(code), io.BytesIO(), max_output_bytes=4)

    def test_injected_runner_cannot_bypass_binary_limits_or_status(self):
        runner = Mock()
        cli = DockerCLI(binary=Path(sys.executable), runner=runner)
        archive = io.BytesIO()
        runner.return_value = subprocess.CompletedProcess([], 0, b"data", b"")
        cli._run_to_file(("export",), archive, max_output_bytes=4)
        self.assertEqual(archive.getvalue(), b"data")
        for out, err, status, reason in (
            ("text", b"", 0, "binary"),
            (b"12345", b"", 0, "size limit"),
            (b"", b"12345", 0, "size limit"),
            (b"data", b"oops", 1, "oops"),
        ):
            runner.return_value = subprocess.CompletedProcess([], status, out, err)
            with (
                self.subTest(reason=reason),
                patch.object(executor, "MAX_DOCKER_OUTPUT_BYTES", 4),
                self.assertRaisesRegex(ExecutionError, reason),
            ):
                cli._run_to_file(("export",), archive, max_output_bytes=4)
            self.assertEqual(archive.getvalue(), b"data")
        with self.assertRaisesRegex(ExecutionError, "injected"):
            cli.relay_gateway_requests(self.container, Path.cwd(), threading.Event())

    def test_storage_status_is_an_exact_byte_sized_exit_code(self):
        with patch.object(self.cli, "_run") as run:
            for code in (0, 255):
                run.return_value = json.dumps({"exit_code": code})
                self.assertEqual(self.cli.wait_worker_storage(self.container), code)
            for value in (
                [],
                {"exit_code": 0, "extra": True},
                {"exit_code": False},
                {"exit_code": 256},
            ):
                run.return_value = json.dumps(value)
                with (
                    self.subTest(value=value),
                    self.assertRaisesRegex(ExecutionError, "status"),
                ):
                    self.cli.wait_worker_storage(self.container)
            with self.assertRaisesRegex(ExecutionError, "identifier"):
                self.cli.wait_worker_storage("short")


class MailboxRelayTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.mailbox = self.root / "gateway"
        self.mailbox.mkdir(mode=0o700)
        for name in executor.GATEWAY_FILE_NAMES:
            (self.mailbox / name).touch(mode=0o600)
        self.request = self.mailbox / executor.GATEWAY_REQUEST_NAME
        self.ready = self.mailbox / executor.GATEWAY_REQUEST_READY_NAME
        self.cli = DockerCLI(binary=Path(sys.executable))
        self.stop = threading.Event()

    def relay(self, code):
        with patch.object(self.cli, "_storage_exec_prefix", return_value=child(code)):
            self.cli.relay_gateway_requests("a" * 64, self.mailbox, self.stop)

    def test_relay_commits_complete_frames_in_order_and_keeps_stderr_separate(self):
        frames = [
            base64.b64encode(encode_gateway_request_delivery(body, marker)) + b"\n"
            for body, marker in ((b"first", b"1"), (b"\x00\xff", b"2"))
        ]
        with patch.object(
            self.cli,
            "_publish_gateway_request",
            wraps=self.cli._publish_gateway_request,
        ) as publish:
            self.relay(
                f"sys.stderr.write('log')\nsys.stdout.buffer.write({b''.join(frames)!r})"
            )
        self.assertEqual(
            [call.args[1:] for call in publish.call_args_list],
            [(b"first", b"1"), (b"\x00\xff", b"2")],
        )
        self.assertEqual(self.request.read_bytes(), b"\x00\xff")
        self.assertEqual(self.ready.read_bytes(), b"2")

    def test_torn_empty_and_oversized_frames_never_publish_a_marker(self):
        for output, reason in (
            (b"\n", "invalid"),
            (b"!\n", "invalid"),
            (b"AA==\n", "invalid"),
            (b"abc", "truncated"),
            (b"a" * 13, "size limit"),
            (b"a" * 13 + b"\n", "invalid"),
        ):
            with (
                self.subTest(output=output),
                patch.object(executor, "MAX_GATEWAY_REQUEST_DELIVERY_BYTES", 9),
                self.assertRaisesRegex(ExecutionError, reason),
            ):
                self.relay(f"sys.stdout.buffer.write({output!r})")
            self.assertEqual(self.ready.read_bytes(), b"")
            self.assertEqual(self.request.read_bytes(), b"")

    def test_relay_timeout_and_bad_frame_reap_the_child_before_raising(self):
        for action, reason in (
            ("os.close(1); os.close(2)", "timed out"),
            (r"os.write(1, b'!\n')", "frame is invalid"),
        ):
            # Keep a real child alive beyond the error. Check before Popen's
            # context manager reaps it, including when cleanup is mutated away.
            code = f"import os, time\n{action}\ntime.sleep(3)"
            with (
                self.subTest(reason=reason),
                subprocess.Popen(  # noqa: S603 - isolated interpreter, fixed code
                    [sys.executable, *child(code)],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    start_new_session=True,
                ) as process,
                patch.object(executor.subprocess, "Popen", return_value=process),
            ):
                with self.assertRaisesRegex(ExecutionError, reason):
                    self.cli.relay_gateway_requests("a" * 64, self.mailbox, self.stop)
                self.assertIsNotNone(process.returncode)

    def test_stop_and_daemon_failure_are_distinct(self):
        with self.assertRaisesRegex(ExecutionError, "relay failed: offline"):
            self.relay("sys.exit('offline')")
        with (
            patch.object(executor, "MAX_DOCKER_OUTPUT_BYTES", 2),
            self.assertRaisesRegex(ExecutionError, "size limit"),
        ):
            self.relay("sys.stderr.write('err')")
        self.stop.set()
        with patch.object(
            self.cli, "_stop_process", wraps=self.cli._stop_process
        ) as stop:
            self.relay("import time\ntime.sleep(2)")
        stop.assert_called_once()
        self.assertIsNotNone(stop.call_args.args[0].poll())

    def test_gateway_cannot_alias_workspace_or_share_mailbox_files(self):
        outside = self.root / "worker"

        owner = os.getuid()

        def check(path=self.mailbox, uid=owner, workspace=outside):
            return executor._gateway_directory(path, uid=uid, workspace=workspace)

        self.assertEqual(check(), self.mailbox)
        with self.assertRaisesRegex(ExecutionError, "owned"):
            check(uid=os.getuid() + 1)
        with self.assertRaisesRegex(ExecutionError, "outside"):
            check(workspace=self.root)
        invalid = self.root / "bad,mount"
        invalid.mkdir(mode=0o700)
        with self.assertRaisesRegex(ExecutionError, "comma"):
            check(path=invalid)
        link = self.root / "link"
        link.hardlink_to(self.request)
        with self.assertRaisesRegex(ExecutionError, "hard-linked"):
            check()
        self.request.unlink()
        self.request.symlink_to(link)
        with self.assertRaisesRegex(ExecutionError, "regular"):
            check()
