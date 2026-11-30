"""Content-addressed block skipping.

A block is skipped when its input hash set matches the last artifact it
produced and that artifact is still a passing, valid evidence v2 artifact on
disk. The comparison is over the SET of input hashes: input order does not
matter, any added, removed or changed input invalidates the skip.

The pointer `last_valid_artifact[block]` lives in the project's state record
(default `<project_root()>/state/run.json`) and is updated only here, under an
exclusive lock (`state/run.lock`) when the default state file is used.

THE POINTER IS "LAST", NOT "LAST GOOD" (the field name predates the
distinction): every run is recorded, pass or fail, and each reader applies its
own filter. block_is_cached skips only on `pass`; a reader that refuses "done"
on a failing artifact needs the pointer to be able to name one.

The state record's full shape and its lock belong to core.state; this module
touches only `last_valid_artifact`, under core.state's lock -- one lock, not
two.

THE POINTER IS NOT TRUSTED (audit H4). The state file is writable by whoever
runs the pipeline, so a pointer could name any file: a hand-written,
schema-valid JSON with status pass would otherwise skip the block. A pointer
counts only when it resolves (symlinks and `..` followed) to a file inside
the project's evidence directory; anything else raises CacheError with exit
code 2. The artifact is then validated against the project's targets and
must carry the current pins_hash and recipe_hash, status pass and class none.
The evidence directory defaults to `<state file>/../../evidence`, which for
the default state file is `<project>/evidence`.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

from core.evidence.validate import InvalidArtifactError, validate_artifact
from core.evidence.write import EVIDENCE_DIRNAME, atomic_write_text
from core.state import state_lock, state_path


class CacheError(RuntimeError):
    """A state pointer the cache refuses to follow. `exit_code` is 2."""

    exit_code = 2


def _evidence_dir(state_file: Path, evidence_dir) -> Path:
    if evidence_dir is not None:
        return Path(evidence_dir)
    return state_file.parent.parent / EVIDENCE_DIRNAME


def _inside(path: Path, evidence_dir: Path) -> Path:
    """`path` resolved; CacheError unless it lies inside `evidence_dir`.

    The evidence directory itself must not be, or be reached through, a symlink
    (review of H4, as the verdict CLI refuses it): <project>/evidence pointing
    at /elsewhere would otherwise make /elsewhere count as inside.
    """
    given = Path(os.path.abspath(evidence_dir))
    if given.is_symlink() or given.resolve() != given:
        raise CacheError(f"the evidence directory {given} is, or is reached through, a symlink: refused")
    real = Path(path).resolve()
    root = given
    if real == root or root not in real.parents:
        raise CacheError(f"{path} is not inside the evidence directory {root}: "
                         f"the cache follows no pointer outside it")
    return real

def default_state_path() -> Path:
    return state_path()


def _load_state(path: Path) -> dict:
    if not path.exists():
        return {}
    with path.open(encoding="utf-8") as fh:
        return json.load(fh)


def _save_state(state: dict, path: Path) -> None:
    atomic_write_text(path, json.dumps(state, indent=2, sort_keys=True) + "\n")


def block_is_cached(block: str, input_hashes: list[str], *, targets, pins_hash: str, recipe_hash: str,
                    state_path: str | Path | None = None, evidence_dir: str | Path | None = None) -> bool:
    """True iff the last artifact of `block` is inside the evidence directory, is valid
    evidence v2 for `targets`, carries the current `pins_hash` and `recipe_hash`,
    passed with class none, and has exactly these inputs.

    Raises CacheError (exit code 2) when the recorded pointer leads outside the
    evidence directory. Every other reason not to skip returns False.
    """
    path = Path(state_path) if state_path is not None else default_state_path()
    evidence = _evidence_dir(path, evidence_dir)
    try:
        state = _load_state(path)
    except (OSError, ValueError):
        return False
    artifact_path = (state.get("last_valid_artifact") or {}).get(block)
    if not artifact_path:
        return False
    real = _inside(Path(artifact_path), evidence)
    try:
        artifact = json.loads(real.read_text(encoding="utf-8"))
        validate_artifact(artifact, targets=frozenset(targets))
    except (OSError, ValueError, InvalidArtifactError):
        return False
    if artifact.get("status") != "pass" or artifact.get("class") != "none":
        return False
    if artifact.get("pins_hash") != pins_hash or artifact.get("recipe_hash") != recipe_hash:
        return False
    return set(artifact.get("input_hashes", [])) == set(input_hashes)


def record_run(block: str, artifact_path: str, *, state_path: str | Path | None = None,
               aliases: tuple[str, ...] = (), evidence_dir: str | Path | None = None) -> None:
    """Point `last_valid_artifact[key]` at this run's artifact for `block` and each alias.

    `aliases` exist because the caching key and the state-machine key need not
    be the same string: a block that writes one artifact per variant caches per
    variant, while the state machine looks the block up by its own name.

    Raises CacheError (exit code 2) for a path outside the evidence directory.
    """
    keys = (block, *aliases)
    _inside(Path(artifact_path), _evidence_dir(
        Path(state_path) if state_path is not None else default_state_path(), evidence_dir))
    if state_path is None:
        path = default_state_path()
        with state_lock():
            state = _load_state(path)
            for key in keys:
                state.setdefault("last_valid_artifact", {})[key] = artifact_path
            _save_state(state, path)
        return
    path = Path(state_path)
    state = _load_state(path)
    for key in keys:
        state.setdefault("last_valid_artifact", {})[key] = artifact_path
    _save_state(state, path)
