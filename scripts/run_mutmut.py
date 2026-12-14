#!/usr/bin/env python3
"""Run Mutmut with PyJWT's crypto module graph pinned in the parent process."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from collections import Counter
from collections.abc import Sequence
from pathlib import Path

MUTMUT_ONLY_ENV = "MGB_MUTMUT_ONLY"
SCOPED_EXPORT_COMMAND = "export-scoped-cicd-stats"
SCOPED_RESUME_COMMAND = "resume-scoped-run"
CAMPAIGN_INPUTS_RECORD = Path("mutants") / "mgb-campaign-inputs.json"
# Bytecode caches and Finder metadata appear on their own and no test reads them.
_NOT_CAMPAIGN_INPUTS = ("__pycache__", ".DS_Store")
_CHANGED_INPUTS_NAMED = 5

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


def _unchecked_selected_mutants(mutant_names: Sequence[str]) -> tuple[list[str], int]:
    from mutmut.__main__ import collect_source_file_mutation_data

    mutants, _source_data = collect_source_file_mutation_data(
        mutant_names=list(mutant_names)
    )
    # Mutmut stores null for a generated mutant until a run records its exit code.
    unchecked = [name for _data, name, exit_code in mutants if exit_code is None]
    return unchecked, len(mutants)


def _campaign_input_digests() -> dict[str, str]:
    """SHA-256 of every file Mutmut copies into the campaign.

    Mutmut mutates the files under its source paths and runs the tests against
    its also-copy paths, so together they are everything a recorded result
    depends on inside the project.
    """
    from mutmut.configuration import config

    digests: dict[str, str] = {}
    for root in (*config().source_paths, *config().also_copy):
        root = Path(root)
        if root.is_dir():
            files = sorted(item for item in root.rglob("*") if item.is_file())
        elif root.is_file():
            files = [root]
        else:
            continue
        for file in files:
            if any(part in _NOT_CAMPAIGN_INPUTS for part in file.parts):
                continue
            digests[file.as_posix()] = hashlib.sha256(file.read_bytes()).hexdigest()
    return digests


def _record_campaign_inputs() -> None:
    CAMPAIGN_INPUTS_RECORD.parent.mkdir(parents=True, exist_ok=True)
    temporary = CAMPAIGN_INPUTS_RECORD.with_name(CAMPAIGN_INPUTS_RECORD.name + ".tmp")
    temporary.write_text(
        json.dumps({"files": _campaign_input_digests()}, indent=2, sort_keys=True)
        + "\n",
        encoding="utf-8",
    )
    temporary.replace(CAMPAIGN_INPUTS_RECORD)


def _recorded_campaign_inputs() -> dict[str, str] | None:
    try:
        record = json.loads(CAMPAIGN_INPUTS_RECORD.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    files = record.get("files") if isinstance(record, dict) else None
    return files if isinstance(files, dict) else None


def _require_unchanged_campaign_inputs(when: str) -> None:
    """Refuse results that were recorded for other files than those on disk.

    Mutmut keeps a recorded result until the mutated function itself changes,
    so a changed test, helper or caller would otherwise leave results standing
    that the files on disk no longer earn.
    """
    recorded = _recorded_campaign_inputs()
    if recorded is None:
        problem = "This campaign has no usable record of the files it began with."
    else:
        current = _campaign_input_digests()
        changed = sorted(
            name
            for name in recorded.keys() | current.keys()
            if recorded.get(name) != current.get(name)
        )
        if not changed:
            return
        named = ", ".join(changed[:_CHANGED_INPUTS_NAMED])
        if len(changed) > _CHANGED_INPUTS_NAMED:
            named += f" and {len(changed) - _CHANGED_INPUTS_NAMED} more"
        problem = f"Campaign inputs changed {when}: {named}"
    print(
        f"{problem}\n"
        "The recorded results do not describe the files on disk; "
        "start a clean campaign.",
        file=sys.stderr,
    )
    raise SystemExit(1)


def _resume_scoped_run(arguments: Sequence[str]) -> None:
    parser = argparse.ArgumentParser(
        prog=f"run_mutmut.py {SCOPED_RESUME_COMMAND}",
        description="run the selected mutants that have no recorded result",
    )
    parser.add_argument("--max-children", type=int, required=True)
    parser.add_argument("mutant_names", nargs="+")
    options = parser.parse_args(arguments)

    try:
        unchecked, selected = _unchecked_selected_mutants(options.mutant_names)
    except AssertionError:
        # Mutmut asserts that a selection matches at least one generated mutant.
        unchecked, selected = [], 0
    if selected:
        _require_unchanged_campaign_inputs("since the campaign began")
    if selected and not unchecked:
        print(f"All {selected} selected mutants already have a result; nothing to run.")
        return
    if selected:
        # Mutmut reruns every mutant that is named, so name only the unchecked ones.
        print(
            "Resuming the selected campaign: "
            f"{len(unchecked)} of {selected} mutants have no result yet."
        )
        run_names = unchecked
    else:
        print(
            "No generated mutants match the selection; "
            "starting an ordinary selected run."
        )
        _record_campaign_inputs()
        run_names = options.mutant_names

    from mutmut.__main__ import cli

    # Mutmut also returns normally when it is interrupted, so keep control here
    # and decide the exit status from the results it recorded.
    cli.main(
        args=["run", "--max-children", str(options.max_children), *run_names],
        standalone_mode=False,
    )
    _require_unchanged_campaign_inputs("while the campaign ran")
    unchecked, selected = _unchecked_selected_mutants(options.mutant_names)
    if unchecked:
        print(
            f"{len(unchecked)} of {selected} selected mutants still have no result; "
            "the campaign is incomplete.",
            file=sys.stderr,
        )
        raise SystemExit(1)


def main(argv: Sequence[str] | None = None) -> None:
    arguments = list(sys.argv[1:] if argv is None else argv)
    _pin_pyjwt_crypto()
    _apply_only_mutate_scope()
    if arguments and arguments[0] == SCOPED_EXPORT_COMMAND:
        _export_scoped_cicd_stats(arguments[1:])
        return
    if arguments and arguments[0] == SCOPED_RESUME_COMMAND:
        _resume_scoped_run(arguments[1:])
        return
    from mutmut.__main__ import cli

    cli()


if __name__ == "__main__":
    main()
