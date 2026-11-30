"""Validate an evidence artifact against contracts/evidence.v2.json.

`validate_artifact(artifact, targets=...)` raises InvalidArtifactError naming
every problem. When `targets` (the project's target ids) is given, an artifact
whose `target` is neither one of them nor the literal "common" is invalid:
evidence about a target the project does not list is never counted.

An artifact of another schema version -- v1 in particular -- is rejected with
a message naming that version, before the field-by-field errors that would
otherwise bury the reason.

CLI:  python3.10 -I bin/aec core.evidence.validate FILE [--target ID ...]
      A relative FILE resolves from the project root, never from the core.
      Exit 0 valid, 1 invalid, 2 unreadable (missing file, not JSON, or no
      project to resolve a relative path from).
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any

import jsonschema

from core.messages import schema_problem
from core.paths import CORE_ROOT, ProjectNotFoundError, project_root

SCHEMA_PATH = CORE_ROOT / "contracts" / "evidence.v2.json"
SCHEMA_VERSION = "evidence.v2"
COMMON_TARGET = "common"


class InvalidArtifactError(ValueError):
    """The artifact does not satisfy evidence v2; the message says why."""


def load_schema() -> dict[str, Any]:
    with SCHEMA_PATH.open(encoding="utf-8") as fh:
        return json.load(fh)


_VERSION_TOKEN = re.compile(r"^[a-z][a-z0-9_]*\.v[0-9]+$")


def _shown_version(version) -> str:
    """A schema_version is named only when it looks like one (`evidence.v1`);
    any other value is not repeated: it may be anything at all."""
    return repr(version) if isinstance(version, str) and _VERSION_TOKEN.match(version) else "not a known version"


def validate_artifact(artifact: dict, *, targets: frozenset[str] | None = None) -> None:
    if not isinstance(artifact, dict):
        raise InvalidArtifactError(f"an artifact is a JSON object, not {type(artifact).__name__}")
    version = artifact.get("schema_version")
    if version != SCHEMA_VERSION:
        raise InvalidArtifactError(
            f"schema_version is {_shown_version(version)}, not {SCHEMA_VERSION!r}: "
            f"this validator accepts {SCHEMA_VERSION} artifacts only")

    validator = jsonschema.Draft7Validator(load_schema())
    errors = sorted(validator.iter_errors(artifact), key=lambda e: [str(p) for p in e.path])
    problems = [f"[{'/'.join(str(p) for p in e.path) or '<root>'}] {schema_problem(e)}" for e in errors]

    if targets is not None and isinstance(artifact.get("target"), str):
        allowed = frozenset(targets) | {COMMON_TARGET}
        if artifact["target"] not in allowed:
            problems.append(f"[target] is not a target of this project "
                            f"(allowed: {', '.join(sorted(allowed))})")
    if problems:
        raise InvalidArtifactError("; ".join(problems))


def resolve(path: Path) -> Path:
    """An absolute path as given; a relative one from the project root."""
    return path if path.is_absolute() else project_root() / path


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description="validate an evidence v2 artifact")
    ap.add_argument("file", type=Path)
    ap.add_argument("--target", action="append", dest="targets", default=None,
                    help="a target id of the project; repeat for each")
    args = ap.parse_args(argv)

    try:
        path = resolve(args.file)
        artifact = json.loads(path.read_text(encoding="utf-8"))
    except ProjectNotFoundError as exc:
        print(f"validate-evidence: cannot resolve {args.file}: {exc}", file=sys.stderr)
        return 2
    except (OSError, ValueError) as exc:
        print(f"validate-evidence: UNREADABLE -- {args.file}: {exc}", file=sys.stderr)
        return 2

    targets = frozenset(args.targets) if args.targets is not None else None
    try:
        validate_artifact(artifact, targets=targets)
    except InvalidArtifactError as exc:
        print(f"validate-evidence: INVALID -- {path}: {exc}", file=sys.stderr)
        return 1
    print(f"validate-evidence: OK -- {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
