"""Evidence writer: the single entry point every gate uses.

An evidence artifact is never hand-written. `build_artifact` assembles it and
fills what it can derive (core commit, timestamp); `write_evidence` validates
it and only then writes it, atomically: the JSON goes to a temp file in the
same directory, is flushed to disk, and is renamed over the target with
`os.replace`. A call that would produce an invalid artifact raises
InvalidArtifactError and leaves nothing behind -- no artifact, no temp file,
not even a newly created evidence directory.

The default evidence directory is `<project_root()>/evidence`. The core never
writes into its own tree: outside a project the default-directory write raises
ProjectNotFoundError.
"""
from __future__ import annotations

import datetime as _dt
import json
import os
import re
import stat
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from core.evidence.validate import (SCHEMA_PATH, SCHEMA_VERSION,  # noqa: F401  (re-exported)
                                    InvalidArtifactError, validate_artifact)
from core.paths import CORE_ROOT, project_root

EVIDENCE_DIRNAME = "evidence"
# The replay's nonce (core.reproduce.replay, task A11b). It reaches a gate process on an inherited
# file descriptor named by AEC_RUN_NONCE_FD; the launcher (bin/aec) reads it and CLOSES the fd
# before the gate's module runs, and drops the name from the environment, so the nonce lives only
# in this process's memory -- never in an environment (a child reads its parent's
# /proc/<ppid>/environ), never in argv, never in a file. build_artifact records it as
# payload.run_nonce.
NONCE_FD_ENV = "AEC_RUN_NONCE_FD"
_NONCE = re.compile(r"^[0-9a-f]{32}$")
_RUN_NONCE: str | None = None


def take_nonce_from_fd() -> str | None:
    """Read this gate's nonce from the fd AEC_RUN_NONCE_FD names, close it, forget the name.
    None outside a replay. A malformed nonce, or an fd that cannot be read, is a ValueError."""
    global _RUN_NONCE
    name = os.environ.pop(NONCE_FD_ENV, None)
    if name is None:
        return None
    try:
        fd = int(name)
        data = os.read(fd, 64)
    except (ValueError, OSError) as exc:
        raise ValueError(f"{NONCE_FD_ENV}={name!r} does not name a readable fd ({type(exc).__name__})") from None
    finally:
        try:
            os.close(int(name))
        except (ValueError, OSError):
            pass
    nonce = data.decode("ascii", "replace").strip()
    if not _NONCE.match(nonce):
        raise ValueError(f"the nonce on {NONCE_FD_ENV} is not 32 lowercase hex digits: a replay's nonce is never "
                         f"guessed at")
    _RUN_NONCE = nonce
    return nonce
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")


_COMMIT = re.compile(r"^[0-9a-f]{40}$")


def _pinned_commit(core_root: Path) -> str:
    """core.lock's commit for a pinned `<project>/.core/` that still matches it (audit L6).

    Only a directory named `.core` reads `<its parent>/core.lock`; the copy must
    be intact against the lock's manifest (init_project.verify_core_copy) and
    the commit must be 40 hex digits. Anything else: 'unknown'.
    """
    if core_root.name != ".core":
        return "unknown"
    from core import init_project  # late: init_project imports this package's neighbours
    project = core_root.parent
    try:
        lock = json.loads((project / init_project.LOCK_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "unknown"
    commit = lock.get("commit") if isinstance(lock, dict) else None
    if not isinstance(commit, str) or not _COMMIT.match(commit):
        return "unknown"
    if init_project.verify_core_copy(project):
        return "unknown"
    return commit


def core_code_sha(core_root: Path = CORE_ROOT) -> str:
    """The commit of the core that runs: its git HEAD when it is its own checkout,
    core.lock's commit when it is an intact pinned copy `<project>/.core/`,
    otherwise 'unknown'.

    A pinned copy is not a git checkout of its own; asking git there would
    answer with the PROJECT's HEAD, so the toplevel is compared with the core
    root first.
    """
    core_root = Path(core_root).resolve()
    try:
        top = subprocess.run(["git", "-C", str(core_root), "rev-parse", "--show-toplevel"],
                             capture_output=True, text=True, check=True).stdout.strip()
        if Path(top).resolve() == core_root:
            return subprocess.run(["git", "-C", str(core_root), "rev-parse", "HEAD"],
                                  capture_output=True, text=True, check=True).stdout.strip()
    except (subprocess.CalledProcessError, FileNotFoundError):
        pass
    return _pinned_commit(core_root)


def _utc_now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).replace(microsecond=0).isoformat()


def _with_interpreter(host_fingerprint: dict | None) -> dict:
    """The caller's fingerprint plus the interpreter that produced the artifact."""
    from core.launch import interpreter
    fingerprint = dict(host_fingerprint or {})
    fingerprint.setdefault("interpreter", interpreter())
    return fingerprint


# A GATE process: core.frozen.parse_gate_args sets _RUN_ARGS (the common gate arguments, as
# recorded) and _RUN_ROOT (the gate's project root); core.frozen.gate_preamble registers its
# common run block for that root (register_run_block). Every artifact built afterwards in the
# process gets payload.run = the preamble's block, with the arguments under payload.run.args --
# put there by the writer for EVERY gate, so no gate can forget it or build its own. A gate
# artifact that passes without the preamble's block is refused: the verdict reads a missing
# block as not verified, and no gate may claim a pass the preamble never vouched for.
_RUN_ARGS: dict | None = None
_RUN_ROOT: Path | None = None
_RUN_BLOCK: dict | None = None
PREAMBLE_NOT_REACHED = "not reached"


def register_run_block(root, block: dict) -> None:
    """The preamble's common block, for the gate's own project root only: a preamble run on
    another root (a selftest's scratch clone) is not this gate's."""
    global _RUN_BLOCK
    if _RUN_ROOT is None or Path(root).resolve() != _RUN_ROOT:
        return
    _RUN_BLOCK = dict(block)


TARGETS_DIR_KINDS = ("core", "project", "outside")


def stated_targets_dir(path, root) -> dict:
    """A profile directory as committed evidence states it -- comparable by equality, on any host:
    {"kind": "core", "path": None} for the core's own amd/targets; {"kind": "project", "path":
    <POSIX path relative to the project root>}; {"kind": "outside", "path": None} for anything else
    (which the freeze's rule refuses before a gate gets this far). Never an absolute machine path."""
    from core.project import DEFAULT_TARGETS_DIR
    real = Path(path).resolve()
    if real == DEFAULT_TARGETS_DIR.resolve():
        return {"kind": "core", "path": None}
    try:
        return {"kind": "project", "path": real.relative_to(Path(root).resolve()).as_posix() or "."}
    except (ValueError, TypeError):
        return {"kind": "outside", "path": None}


def _machine_paths() -> list[tuple[str, str]]:
    """(a path of this machine, how committed evidence states it), longest first: the gate's
    project root, the core root, the home directory -- each as given and resolved."""
    pairs = []
    for where, stated in ((_RUN_ROOT, "."), (CORE_ROOT, "<core>"), (Path.home(), "~")):
        if where is None:
            continue
        for form in {str(where), str(Path(where).resolve())}:
            if form and form != "/":
                pairs.append((form, stated))
    return sorted(pairs, key=lambda pair: -len(pair[0]))


def _unmachined(value, pairs):
    """`value` with every path of this machine stated portably (strings, recursively)."""
    if isinstance(value, str):
        for form, stated in pairs:
            value = value.replace(form, stated)
        return value
    if isinstance(value, dict):
        return {k: _unmachined(v, pairs) for k, v in value.items()}
    if isinstance(value, list):
        return [_unmachined(v, pairs) for v in value]
    return value


def _gate_run(payload: dict, status: str) -> dict:
    if _RUN_BLOCK is None and status == "pass":
        raise ValueError("a gate artifact cannot pass without the preamble's common run block "
                         "(core.frozen.gate_preamble was not run on this gate's root)")
    run = dict(_RUN_BLOCK) if _RUN_BLOCK is not None else {"preamble": PREAMBLE_NOT_REACHED}
    if isinstance(run.get("targets_dir"), str):
        run["targets_dir"] = stated_targets_dir(run["targets_dir"], _RUN_ROOT)
    run["args"] = dict(_RUN_ARGS)
    return {**payload, "run": run}


def build_artifact(*, gate: str, target: str, block: str, cls: str, status: str,
                   pins_hash: str, recipe_hash: str, input_hashes: list[str],
                   payload: dict, host_fingerprint: dict | None = None) -> dict:
    """Assemble an evidence v2 artifact. Validation is write_evidence's job.

    In a gate run by a replay, the nonce taken from its fd at launch (take_nonce_from_fd) is
    recorded as payload.run_nonce: that is how the replay knows the artifact is its own.
    """
    if _RUN_NONCE is not None:
        payload = {**payload, "run_nonce": _RUN_NONCE}
    if _RUN_ARGS is not None and isinstance(payload, dict):
        payload = _gate_run(payload, status)  # the writer's block replaces any a gate built itself
    artifact = {
        "schema_version": SCHEMA_VERSION,
        "gate": gate,
        "target": target,
        "block": block,
        "class": cls,
        "status": status,
        "pins_hash": pins_hash,
        "recipe_hash": recipe_hash,
        "input_hashes": list(input_hashes),
        "code_sha": core_code_sha(),
        "host_fingerprint": _with_interpreter(host_fingerprint),
        "timestamp": _utc_now_iso(),
        "payload": payload,
    }
    if _RUN_ARGS is not None:
        # Committed evidence travels between hosts and the replay compares across them: no field of
        # a gate's artifact -- the payload, the host fingerprint's interpreter and prefix, anything
        # -- keeps the project root, the core root or a home path, whatever wrote it.
        artifact = _unmachined(artifact, _machine_paths())
    return artifact


def atomic_write_text(path: Path, text: str) -> None:
    """Write `text` to `path` through a temp file in the same directory.

    The temp file is removed on any failure, the final rename included.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        # mkstemp creates 0600 and os.replace keeps it; the artifact is an
        # ordinary file and gets the mode an ordinary write would give it.
        umask = os.umask(0)
        os.umask(umask)
        os.fchmod(fd, 0o666 & ~umask)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


class EvidenceDirError(ValueError):
    """The project's evidence/ is a symlink, not a directory, or resolves outside the project root."""


_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)


def open_dir_nofollow(directory: Path, *, create: bool = False) -> int:
    """A descriptor on `directory` = <project root>/<name> (an evidence directory). The
    ancestors ABOVE the project root are resolved (a host may reach its projects through a
    linked /home); from there the project root and the directory are opened one component at
    a time with O_NOFOLLOW, so neither may be a symlink (EvidenceDirError otherwise; review of
    M8e: a linked project root must not lead into another project's evidence/). With
    `create`, a missing component is made relative to its parent's descriptor, never through
    a link. Writes are made relative to the returned descriptor, so the directory cannot be
    swapped for a link between the check and the write (audit M8e)."""
    directory = Path(os.path.abspath(directory))
    above = directory.parent.parent
    try:
        fd = os.open(above.resolve(), os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_CLOEXEC", 0))
    except OSError as exc:
        raise EvidenceDirError(f"{above} cannot be opened as a directory ({exc.strerror})") from None
    try:
        for part in directory.parts[len(above.parts):]:
            try:
                nfd = os.open(part, _DIR_FLAGS, dir_fd=fd)
            except FileNotFoundError:
                if not create:
                    raise
                try:
                    os.mkdir(part, 0o777, dir_fd=fd)
                except FileExistsError:
                    pass
                nfd = os.open(part, _DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = nfd
        return fd
    except OSError as exc:
        os.close(fd)
        raise EvidenceDirError(f"{directory} cannot be opened as a directory without following a link in "
                               f"any component ({exc.strerror}): evidence is written into a real directory "
                               f"only") from None


def _kind(mode: int) -> str:
    return ("a symlink" if stat.S_ISLNK(mode) else "a directory" if stat.S_ISDIR(mode)
            else "a FIFO" if stat.S_ISFIFO(mode) else "a socket" if stat.S_ISSOCK(mode)
            else "a device" if stat.S_ISCHR(mode) or stat.S_ISBLK(mode) else "not a regular file")


def _refuse_non_regular(dfd: int, directory: Path, name: str) -> None:
    """EvidenceDirError when <directory>/<name> exists and is not a regular file: a link, a
    FIFO or a directory planted inside evidence/ is tampering, never silently replaced."""
    try:
        st = os.stat(name, dir_fd=dfd, follow_symlinks=False)
    except FileNotFoundError:
        return
    if not stat.S_ISREG(st.st_mode):
        raise EvidenceDirError(f"{directory / name} is {_kind(st.st_mode)}: an entry other than a regular "
                               f"file inside evidence/ is tampering; it is not written over")


def confined_evidence_dir(root: Path, *, create: bool = False) -> Path:
    """THE resolver every evidence writer uses (audit M8d, M8e): <root>/evidence, refusing a
    symlink, a non-directory, or a path that resolves anywhere but <root resolved>/evidence --
    so a scratch project under another's work/ never writes into the outer evidence/. With
    `create`, a missing evidence/ is made (never through a link). The same-user limit: a
    process of the same user can still change files after the write; this stops a link, not
    an adversary with the user's rights."""
    real_root = Path(root).resolve()
    ev = real_root / EVIDENCE_DIRNAME
    if os.path.islink(Path(root) / EVIDENCE_DIRNAME):
        raise EvidenceDirError(f"{Path(root) / EVIDENCE_DIRNAME} is a symlink: evidence is written into the "
                               f"project's own evidence/ only")
    fd = open_dir_nofollow(ev, create=create)
    os.close(fd)
    if ev.resolve() != ev:
        raise EvidenceDirError(f"{ev} resolves to {ev.resolve()}, not the project's own evidence/")
    return ev


def atomic_write_in_dir(directory: Path, name: str, text: str) -> Path:
    """Write `text` to <directory>/<name> through a temp file, both made relative to an
    O_NOFOLLOW descriptor on `directory` (open_dir_nofollow). A symlink planted at `name` is
    replaced by the rename, never written through. The temp file is removed on any failure."""
    directory = Path(directory)
    dfd = open_dir_nofollow(directory, create=True)
    tmp = f".{name}.{os.getpid()}.{os.urandom(6).hex()}.tmp"
    try:
        _refuse_non_regular(dfd, directory, name)
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0),
                     0o666, dir_fd=dfd)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(text)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, name, src_dir_fd=dfd, dst_dir_fd=dfd)
        except BaseException:
            try:
                os.unlink(tmp, dir_fd=dfd)
            except FileNotFoundError:
                pass
            raise
    finally:
        os.close(dfd)
    return directory / name


def open_in_dir(directory: Path, name: str, flags: int, mode: int = 0o644) -> int:
    """Open <directory>/<name> relative to an O_NOFOLLOW descriptor on `directory`, never
    following a link at `name` either."""
    dfd = open_dir_nofollow(directory, create=bool(flags & os.O_CREAT))
    try:
        _refuse_non_regular(dfd, Path(directory), name)
        fd = os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0), mode, dir_fd=dfd)
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            os.close(fd)
            raise EvidenceDirError(f"{Path(directory) / name} is not a regular file")
        os.set_blocking(fd, True)
        return fd
    finally:
        os.close(dfd)


def write_evidence(artifact: dict, name: str, evidence_dir: Path | None = None, *,
                   targets: frozenset[str] | None = None, root: Path | None = None) -> Path:
    """Validate, then write `<evidence_dir>/<name>.json` atomically.

    Without `evidence_dir` the directory is confined_evidence_dir(`root`, or the project
    root); an explicit `evidence_dir` is opened without following a link too. Either way the
    write is made relative to that directory's descriptor (atomic_write_in_dir).

    `name` is a bare file name (".json" appended when absent): no directory
    part, no leading dot. `targets`, when given, are the project's target ids
    and are checked as in validate_artifact. Everything that can refuse the
    write -- the name, the schema, the targets, serialisation -- is checked
    before anything touches the disk.
    """
    if not isinstance(name, str) or not _NAME.match(name):
        raise InvalidArtifactError(f"evidence name {name!r} is not a bare file name "
                                   f"(letters, digits, '_', '.', '-'; no leading dot)")
    validate_artifact(artifact, targets=targets)
    try:
        text = json.dumps(artifact, indent=2, sort_keys=True) + "\n"
    except (TypeError, ValueError) as exc:
        raise InvalidArtifactError(f"artifact is not serialisable as JSON: {exc}") from exc

    if evidence_dir is not None:
        directory = Path(evidence_dir)
    else:
        directory = confined_evidence_dir(project_root() if root is None else root, create=True)
    return atomic_write_in_dir(directory, name if name.endswith(".json") else f"{name}.json", text)


def remove_evidence(name: str, evidence_dir: Path) -> bool:
    """Remove `<evidence_dir>/<name>.json` if present; True when one was removed.

    The one way an artifact leaves the evidence directory (a passing
    reference_freeze run clears a stale env artifact). unlink is atomic: the
    file is there, or it is gone. It is made relative to an O_NOFOLLOW descriptor on the
    directory (audit M8e), so a linked evidence/ never lets it remove a file elsewhere.
    """
    if not isinstance(name, str) or not _NAME.match(name):
        raise InvalidArtifactError(f"evidence name {name!r} is not a bare file name")
    fname = name if name.endswith(".json") else f"{name}.json"
    try:
        dfd = open_dir_nofollow(Path(evidence_dir))
    except EvidenceDirError:
        if not os.path.lexists(evidence_dir):
            return False
        raise
    try:
        os.unlink(fname, dir_fd=dfd)
    except FileNotFoundError:
        return False
    finally:
        os.close(dfd)
    return True
