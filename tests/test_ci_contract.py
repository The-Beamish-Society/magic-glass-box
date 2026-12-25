"""Exercise the commands that GitHub hands to the shared check workflow."""

from __future__ import annotations

import fcntl
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import tomllib
import unittest
import venv
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]


class CheckCommandsTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.make = shutil.which("make")
        self.assertIsNotNone(self.make)
        shutil.copyfile(ROOT / "Makefile", self.root / "Makefile")
        self.python = self.root / "fake python"
        self.python.write_text(
            """#!/bin/sh
case "$1" in
  -c) echo "$VERSION"; exit 0 ;;
esac
printf '%s\\n' "$*" >> calls
if [ "$*" = "$FAIL" ]; then exit 17; fi
"""
        )
        self.python.chmod(0o700)

    def invoke(self, target, version="3.13", failure="", ci=True, *, flags=()):
        (self.root / "calls").write_text("")
        result = subprocess.run(  # noqa: S603 - project Makefile with a recording interpreter
            [self.make, *flags, target, f"PYTHON={self.python}"],
            env={
                "PATH": os.environ["PATH"],
                "VERSION": version,
                "FAIL": failure,
                "GITHUB_ACTIONS": "true" if ci else "",
            },
            cwd=self.root,
            check=False,
            capture_output=True,
            text=True,
            timeout=15,
        )
        return result.returncode, (self.root / "calls").read_text().splitlines()

    def test_ci_can_probe_test_before_setup_without_starting_python(self):
        # GNU Make can run recursive recipes even under -q. The shared workflow
        # expects status 1 before setup, when even a Python version check is too early.
        self.python.write_text("#!/bin/sh\necho called >> calls\nexit 1\n")
        self.assertEqual(self.invoke("test", flags=("-rq",)), (1, []))

    def test_ci_measures_the_complete_suite_once_and_rejects_the_wrong_python(self):
        covered = [
            "-m coverage erase",
            "-m coverage run -m unittest discover -s tests",
            "-m coverage report",
        ]
        ordinary = ["-m unittest discover -s tests -v"]
        self.assertEqual(self.invoke("test"), (0, covered))
        self.assertEqual(self.invoke("test", "3.15"), (0, ordinary))
        self.assertEqual(self.invoke("test", ci=False), (0, ordinary))
        code, calls = self.invoke("test", "3.12")
        self.assertNotEqual(code, 0)
        self.assertEqual(calls, [])

    def test_coverage_report_requires_branches_and_at_least_85_percent(self):
        config = tomllib.loads((ROOT / "pyproject.toml").read_text())["tool"][
            "coverage"
        ]
        self.assertIs(config["run"].get("branch", False), True)
        self.assertGreaterEqual(config["report"].get("fail_under", 0), 85)

    def test_make_propagates_every_failed_check(self):
        for target, version, failure in (
            ("lint", "3.15", "-m ruff format --check ."),
            ("lint", "3.15", "-m ruff check ."),
            ("test", "3.13", "-m coverage run -m unittest discover -s tests"),
            ("test", "3.13", "-m coverage report"),
            ("test", "3.15", "-m unittest discover -s tests -v"),
            ("package", "3.15", "-I scripts/check_wheel.py"),
        ):
            with self.subTest(failure=failure):
                code, calls = self.invoke(target, version, failure)
                self.assertNotEqual(code, 0)
                self.assertEqual(calls[-1:], [failure])


class WheelProcessTests(unittest.TestCase):
    def test_timeout_stops_the_backend_and_contains_its_temporary_files(self):
        from scripts.check_wheel import run_build

        # Like pip, the driver waits for a separate backend. The backend holds
        # a lock until it exits, even if its parent disappears.
        driver = """
import subprocess, sys
subprocess.run([sys.executable, "-I", "-c", sys.argv[1]], check=True)
"""
        backend = """
import fcntl, signal, tempfile, time
from pathlib import Path
signal.signal(signal.SIGTERM, signal.SIG_IGN)
with open("backend.lock", "w") as lock:
    fcntl.flock(lock, fcntl.LOCK_EX)
    Path("ready").write_text(tempfile.gettempdir())
    deadline = time.monotonic() + 10
    while Path("ready").exists() and time.monotonic() < deadline:
        time.sleep(0.02)
"""
        with tempfile.TemporaryDirectory() as temp:
            work = Path(temp).resolve()
            with self.assertRaises(subprocess.TimeoutExpired):
                run_build(
                    [sys.executable, "-I", "-c", driver, backend], cwd=work, timeout=2
                )

            ready = work / "ready"
            self.assertTrue(ready.exists(), "backend did not start before timeout")
            with (work / "backend.lock").open() as lock:
                deadline = time.monotonic() + 2
                while True:
                    try:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        if time.monotonic() >= deadline:
                            self.fail("build backend survived the timeout")
                        time.sleep(0.02)
            self.assertEqual(Path(ready.read_text()).resolve(), work)


class WheelContractTests(unittest.TestCase):
    def test_all_declared_commands_are_exercised(self):
        from scripts.check_wheel import check_commands

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            commands = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"][
                "scripts"
            ]
            self.assertEqual(len(commands), 8)
            for name in commands:
                exe = root / name
                exe.write_text(
                    "#!/bin/sh\n"
                    'test "$1" = --help || exit 1\n'
                    'test -z "$PYTHONPATH" || exit 2\n'
                    'test "$PWD" -ef "$(dirname "$0")/.." || exit 3\n'
                    'echo "usage: ${0##*/} [-h]"\n'
                )
                exe.chmod(0o700)
            check_commands(root, commands)
            exe = root / sorted(commands)[-1]
            for body in (
                'echo "usage: ${0##*/} [-h]"; exit 1',
                "echo unrelated",
                "echo 'usage: wrong-command [-h]'",
            ):
                with (
                    self.subTest(body=body),
                    self.assertRaises((RuntimeError, subprocess.CalledProcessError)),
                ):
                    exe.write_text("#!/bin/sh\n" + body + "\n")
                    check_commands(root, [exe.name])
            exe.unlink()
            with self.assertRaises(FileNotFoundError):
                check_commands(root, [exe.name])

    def test_help_has_a_deadline_and_does_not_inherit_the_host_environment(self):
        from scripts import check_wheel

        with (
            mock.patch.object(
                check_wheel.subprocess,
                "run",
                side_effect=subprocess.TimeoutExpired("example", 30),
            ) as run,
            self.assertRaises(subprocess.TimeoutExpired),
        ):
            check_wheel.check_commands(ROOT, ["example"])
        self.assertEqual(run.call_args.kwargs["timeout"], 30)
        self.assertEqual(
            run.call_args.kwargs["env"], {"PATH": os.defpath, "PYTHONNOUSERSITE": "1"}
        )

    def test_build_propagates_exit_status_and_stops_its_group_on_interruption(self):
        from scripts.check_wheel import run_build

        args = ["pip", "wheel"]
        for outcome in (
            0,
            17,
            -signal.SIGKILL,
            subprocess.TimeoutExpired(args, 120),
            KeyboardInterrupt(),
        ):
            with (
                self.subTest(outcome=outcome),
                mock.patch.dict(
                    os.environ, {"TMPDIR": "/old", "LANG": "C"}, clear=True
                ),
                mock.patch("subprocess.Popen") as spawn,
                mock.patch("os.killpg") as kill,
            ):
                process = spawn.return_value.__enter__.return_value
                process.wait.side_effect = [outcome]
                if isinstance(outcome, (subprocess.TimeoutExpired, KeyboardInterrupt)):
                    if isinstance(outcome, subprocess.TimeoutExpired):
                        # A group that already exited must not mask the timeout.
                        kill.side_effect = ProcessLookupError
                    with self.assertRaises(type(outcome)) as raised:
                        run_build(args, cwd=ROOT, timeout=120)
                    self.assertIs(raised.exception, outcome)
                    kill.assert_called_once_with(process.pid, signal.SIGKILL)
                elif outcome:
                    with self.assertRaises(subprocess.CalledProcessError) as failed:
                        run_build(args, cwd=ROOT, timeout=120)
                    self.assertEqual(failed.exception.returncode, outcome)
                    self.assertEqual(failed.exception.cmd, args)
                    kill.assert_not_called()
                else:
                    run_build(args, cwd=ROOT, timeout=120)
                    kill.assert_not_called()
                spawn.assert_called_once_with(
                    args,
                    cwd=ROOT,
                    start_new_session=True,
                    env={**os.environ, "TMPDIR": str(ROOT)},
                )
                process.wait.assert_called_once_with(timeout=120)

    def test_build_uses_current_sources_and_leaves_old_outputs_alone(self):
        from scripts import check_wheel

        with tempfile.TemporaryDirectory() as temp:
            checkout = Path(temp)
            inputs = {
                "pyproject.toml": (ROOT / "pyproject.toml").read_bytes(),
                "README.md": b"readme",
                "LICENSE": b"license",
                "src/magic_glass_box/current.py": b"# uncommitted change",
                "schemas/current.json": b"{}",
            }
            stale = {
                "build/lib/magic_glass_box/deleted.py": b"# removed module",
                "src/magic_glass_box.egg-info/SOURCES.txt": b"deleted.py",
                "src/magic_glass_box/__pycache__/old.cache": b"old cache",
                "src/magic_glass_box/deleted.pyc": b"old bytecode",
            }
            for name, body in (inputs | stale).items():
                path = checkout / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(body)

            def files(root):
                return {
                    str(p.relative_to(root)): p.read_bytes()
                    for p in root.rglob("*")
                    if p.is_file()
                }

            def inspect_build(args, *, cwd, **kwargs):
                source = args[-1]
                self.assertEqual(files(source), inputs)
                self.assertTrue(source.is_relative_to(cwd))
                raise subprocess.CalledProcessError(1, args)

            with (
                mock.patch.object(check_wheel, "ROOT", checkout),
                mock.patch.object(check_wheel, "run_build", side_effect=inspect_build),
                self.assertRaises(subprocess.CalledProcessError),
            ):
                check_wheel.main()
            self.assertEqual(files(checkout), inputs | stale)

    def test_build_and_install_are_offline_and_failures_stop_the_smoke(self):
        for fail_at in ("build", "install", "import"):
            for error in (subprocess.CalledProcessError, subprocess.TimeoutExpired):
                with self.subTest(fail_at=fail_at, error=error):
                    self.check_stages(fail_at, error)

    def test_import_probe_requires_the_resolved_module_inside_the_venv(self):
        probe = self.check_stages(None)
        with tempfile.TemporaryDirectory() as temp:
            work = Path(temp).resolve()
            prefix = work / "clean"
            venv.EnvBuilder(with_pip=False, symlinks=True).create(prefix)
            (site,) = (prefix / "lib").glob("python*/site-packages")
            package = site / "magic_glass_box"
            package.mkdir()
            module = package / "__init__.py"
            module.touch()

            def run_probe():
                return subprocess.run(  # noqa: S603 - exercise the actual isolated probe
                    [prefix / "bin/python", *probe],
                    cwd=work,
                    capture_output=True,
                    text=True,
                    timeout=10,
                    check=False,
                )

            inside = run_probe()
            self.assertEqual(inside.returncode, 0, inside.stderr)
            outside = work / "outside.py"
            module.rename(outside)
            module.symlink_to(outside)
            escaped = run_probe()
            self.assertNotEqual(escaped.returncode, 0)
            self.assertIn("ValueError", escaped.stderr)

    def check_stages(self, fail_at, error=None):
        from scripts import check_wheel

        pip = [sys.executable, "-I", "-m", "pip", "--disable-pip-version-check"]
        with (
            tempfile.TemporaryDirectory() as checkout,
            mock.patch.object(check_wheel, "ROOT", Path(checkout)),
            mock.patch("builtins.print"),
            mock.patch.object(check_wheel, "stage_source") as stage_source,
            mock.patch.object(check_wheel, "run_build") as build,
            mock.patch.object(check_wheel.venv, "EnvBuilder") as builder,
            mock.patch.object(check_wheel, "check_commands") as commands,
            mock.patch.object(check_wheel.subprocess, "run") as run,
        ):
            shutil.copyfile(
                ROOT / "pyproject.toml", check_wheel.ROOT / "pyproject.toml"
            )
            dist = check_wheel.ROOT / "dist"
            dist.mkdir()
            (dist / "stale.whl").touch()
            calls = []

            def record(args, *, cwd, check=None, timeout=None):
                self.assertNotEqual(cwd, check_wheel.ROOT)
                stage = ["build", "install", "import"][len(calls)]
                if stage != "build":
                    self.assertTrue(check)
                self.assertEqual(
                    timeout, {"build": 120, "install": 60, "import": 30}[stage]
                )
                calls.append(stage)
                wheel = cwd / "example.whl"
                interpreter = cwd / "clean/bin/python"
                if stage == "build":
                    stage_source.assert_called_once_with(cwd / "source")
                    self.assertEqual(
                        args,
                        [
                            *pip,
                            "wheel",
                            "--no-index",
                            "--no-build-isolation",
                            "--no-deps",
                            "--wheel-dir",
                            cwd,
                            cwd / "source",
                        ],
                    )
                    wheel.touch()
                elif stage == "install":
                    builder.assert_called_once_with(with_pip=False)
                    builder.return_value.create.assert_called_once_with(cwd / "clean")
                    self.assertEqual(
                        args,
                        [
                            *pip,
                            "--python",
                            interpreter,
                            "install",
                            "--no-index",
                            "--no-deps",
                            wheel,
                        ],
                    )
                else:
                    self.assertEqual(args[:3], [interpreter, "-I", "-c"])
                    self.assertEqual(len(args), 4)
                if stage == fail_at:
                    if error is subprocess.TimeoutExpired:
                        raise subprocess.TimeoutExpired(args, timeout)
                    raise subprocess.CalledProcessError(1, args)

            build.side_effect = record
            run.side_effect = record
            if fail_at:
                with self.assertRaises(error):
                    check_wheel.main()
                self.assertEqual(calls[-1], fail_at)
                commands.assert_not_called()
            else:
                check_wheel.main()
                self.assertEqual(calls, ["build", "install", "import"])
                commands.assert_called_once_with(
                    run.call_args.kwargs["cwd"] / "clean/bin",
                    tomllib.loads((ROOT / "pyproject.toml").read_text())["project"][
                        "scripts"
                    ],
                )
                return run.call_args.args[0][1:]
