"""Build offline, install only the wheel, then exercise the public commands."""

from __future__ import annotations

import os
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


def main() -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    pip = [sys.executable, "-I", "-m", "pip", "--disable-pip-version-check"]
    with tempfile.TemporaryDirectory() as temp:
        work = Path(temp).resolve()
        subprocess.run(  # noqa: S603 - current interpreter and local project
            [
                *pip,
                "wheel",
                "--no-index",
                "--no-build-isolation",
                "--no-deps",
                "--wheel-dir",
                work,
                ROOT,
            ],
            cwd=work,
            timeout=120,
            check=True,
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
