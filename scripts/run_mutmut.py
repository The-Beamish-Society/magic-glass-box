#!/usr/bin/env python3
"""Run Mutmut with PyJWT's crypto module graph pinned in the parent process."""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections import Counter
from collections.abc import Sequence
from pathlib import Path

MUTMUT_ONLY_ENV = "MGB_MUTMUT_ONLY"
SCOPED_EXPORT_COMMAND = "export-scoped-cicd-stats"

_STATUS_BY_EXIT_CODE = {
    0: "survived",
    1: "killed",
    2: "check_was_interrupted_by_user",
    3: "killed",
    5: "no_tests",
    24: "timeout",
    33: "no_tests",
    34: "skipped",
    35: "suspicious",
    36: "timeout",
    37: "caught_by_type_check",
    152: "timeout",
    255: "timeout",
    -24: "timeout",
    -11: "segfault",
    -9: "segfault",
    None: "not_checked",
}
_OUTCOME_FIELDS = (
    "check_was_interrupted_by_user",
    "caught_by_type_check",
    "killed",
    "no_tests",
    "not_checked",
    "segfault",
    "skipped",
    "suspicious",
    "survived",
    "timeout",
)


def _pin_pyjwt_crypto() -> None:
    # Mutmut snapshots sys.modules, runs its covered-line pass, then unloads
    # everything imported by that pass before collecting test associations.
    # Re-importing cryptography's extension-backed class graph in the same
    # interpreter leaves PyJWT with incompatible HashAlgorithm identities.
    # Importing PyJWT first makes that graph part of Mutmut's baseline snapshot.
    import jwt

    _ = (jwt.PyJWK, jwt.PyJWT)


def _apply_only_mutate_scope() -> None:
    raw_scope = os.environ.get(MUTMUT_ONLY_ENV)
    if raw_scope is None:
        return
    paths = [item for item in raw_scope.split(os.pathsep) if item]
    if not paths:
        raise RuntimeError(f"{MUTMUT_ONLY_ENV} must name at least one Python file")
    for path in paths:
        candidate = Path(path)
        if (
            candidate.is_absolute()
            or ".." in candidate.parts
            or candidate.suffix != ".py"
            or not candidate.is_file()
        ):
            raise RuntimeError(
                f"{MUTMUT_ONLY_ENV} contains an invalid project-local Python file: "
                f"{path}"
            )
    from mutmut.configuration import config

    config().only_mutate = paths


def _summarize_mutant_exit_codes(exit_codes: Sequence[int | None]) -> dict[str, int]:
    counts = Counter(
        _STATUS_BY_EXIT_CODE.get(exit_code, "suspicious") for exit_code in exit_codes
    )
    result = {field: counts[field] for field in _OUTCOME_FIELDS}
    result["total"] = len(exit_codes)
    return result


def _export_scoped_cicd_stats(arguments: Sequence[str]) -> None:
    parser = argparse.ArgumentParser(
        prog=f"run_mutmut.py {SCOPED_EXPORT_COMMAND}",
        description="export outcomes for an exact Mutmut target selection",
    )
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("mutant_names", nargs="+")
    options = parser.parse_args(arguments)

    from mutmut.__main__ import collect_source_file_mutation_data

    mutants, _source_data = collect_source_file_mutation_data(
        mutant_names=options.mutant_names
    )
    payload = _summarize_mutant_exit_codes(
        [exit_code for _data, _name, exit_code in mutants]
    )
    options.output.parent.mkdir(parents=True, exist_ok=True)
    temporary = options.output.with_name(options.output.name + ".tmp")
    temporary.write_text(
        json.dumps(payload, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    temporary.replace(options.output)
    print(f"Saved {payload['total']} selected mutant outcomes to {options.output}")


def main(argv: Sequence[str] | None = None) -> None:
    arguments = list(sys.argv[1:] if argv is None else argv)
    _pin_pyjwt_crypto()
    _apply_only_mutate_scope()
    if arguments and arguments[0] == SCOPED_EXPORT_COMMAND:
        _export_scoped_cicd_stats(arguments[1:])
        return
    from mutmut.__main__ import cli

    cli()


if __name__ == "__main__":
    main()
