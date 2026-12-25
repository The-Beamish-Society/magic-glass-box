"""Build offline, install only the wheel, then exercise the public commands."""

from __future__ import annotations

import contextlib
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import tomllib
import venv
from collections.abc import Iterable
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def check_commands(bin_dir: Path, commands: Iterable[str]) -> None:
    """Use each installed launcher, including the optional connector's offline help."""
    for name in commands:
        result = subprocess.run(  # noqa: S603 - installed scripts from project metadata
            [bin_dir / name, "--help"],
            cwd=bin_dir.parent,
            env={"PATH": os.defpath, "PYTHONNOUSERSITE": "1"},
            stdout=subprocess.PIPE,
            text=True,
            timeout=30,
            check=True,
        )
        if not result.stdout.startswith(f"usage: {name} "):
            raise RuntimeError(f"{name} did not print its own help")


def stage_source(destination: Path) -> None:
    """Keep local edits, but never reuse setuptools output from an earlier build."""
    destination.mkdir()
    for name in ("pyproject.toml", "README.md", "LICENSE"):
        shutil.copyfile(ROOT / name, destination / name)
    for name in ("src", "schemas"):
        shutil.copytree(
            ROOT / name,
            destination / name,
            ignore=shutil.ignore_patterns("*.egg-info", "__pycache__", "*.pyc"),
        )


def run_build(args: list[str | Path], *, cwd: Path, timeout: int) -> None:
    """Own pip and its backend until the build finishes or times out."""
    with subprocess.Popen(  # noqa: S603 - current interpreter and staged local project
        args,
        cwd=cwd,
        start_new_session=True,
        env={**os.environ, "TMPDIR": str(cwd)},
    ) as build:
        try:
            status = build.wait(timeout=timeout)
        except (subprocess.TimeoutExpired, KeyboardInterrupt):
            # Signal the private group before the context manager reaps pip.
            # The backend may outlive pip or ignore a graceful shutdown.
            with contextlib.suppress(ProcessLookupError):
                os.killpg(build.pid, signal.SIGKILL)
            raise
        if status:
            raise subprocess.CalledProcessError(status, args)


def main() -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    pip = [sys.executable, "-I", "-m", "pip", "--disable-pip-version-check"]
    with tempfile.TemporaryDirectory() as temp:
        work = Path(temp).resolve()
        source = work / "source"
        stage_source(source)
        run_build(
            [
                *pip,
                "wheel",
                "--no-index",
                "--no-build-isolation",
                "--no-deps",
                "--wheel-dir",
                work,
                source,
            ],
            cwd=work,
            timeout=120,
        )
        (wheel,) = work.glob("*.whl")
        prefix = work / "clean"
        venv.EnvBuilder(with_pip=False).create(prefix)
        bin_dir = prefix / "bin"
        python = bin_dir / "python"
        subprocess.run(  # noqa: S603 - install the one local wheel into a fresh venv
            [*pip, "--python", python, "install", "--no-index", "--no-deps", wheel],
            cwd=work,
            timeout=60,
            check=True,
        )
        subprocess.run(  # noqa: S603 - isolated interpreter with no development packages
            [
                python,
                "-I",
                "-c",
                "import magic_glass_box, sys; from pathlib import Path; "
                "Path(magic_glass_box.__file__).resolve()"
                ".relative_to(Path(sys.prefix).resolve())",
            ],
            cwd=work,
            timeout=30,
            check=True,
        )
        check_commands(bin_dir, project["scripts"])
        print(f"Installed {wheel.name} and checked {len(project['scripts'])} commands.")


if __name__ == "__main__":
    main()
