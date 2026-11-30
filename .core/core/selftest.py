"""The selftest gate: do the gates of THIS assembled project go red when they should (task A9).

A ladder of gates that never goes red proves nothing. Before a project's
green is believed, the selftest feeds its gates four results that MUST fail
and checks that each one does:

  kind                the gate that must go red   what the case does
  cpu_only            provenance                  the project's computation run CPU-only
                                                  (the reference gate's --cpu-only: the target
                                                  layer's cpu_only_env, which hides the card)
                                                  through the target's run_wrapper;
                                                  the provenance gate must fail over that run
  out_of_tolerance    reference                   the frozen expected values judge green, and
                                                  one metric pushed outside its tolerance
                                                  judges red (core.reference.judge)
  weakening           weakening                   a weakening patch committed on top: the
                                                  weakening gate must fail
  tampered_reference  reference_freeze            one byte changed in refs/: the frozen
                                                  preamble must fail, naming that file

All four kinds are MANDATORY in every project (project.yaml, selftest.cases,
each `{id, kind, gate}` naming the gate above). A project missing one, a
case naming another gate for its kind, an unknown kind, or two cases with one
id is invalid: exit 2, nothing evaluated.

WHERE IT RUNS. Every case runs against its own scratch clone of the project,
`<root>/work/selftest/<case id>/project` (`git clone --no-hardlinks`, local, no
network), never against the real refs/ or evidence/. The sha256 of every file
under the real refs/ and evidence/ is taken before the first case and after
the last; any difference fails the gate (class harness), naming the file. A
scratch clone that resolves outside <root>/work/, or onto the project itself,
is refused before it is used. The clone is a SCRATCH project
(core.paths.is_scratch and scratch_of, main session 9's r89, which this row
requires): a gate that walks up from inside it stops at the clone, and its
evidence/ is the clone's own. Without r89, refuse_nested refuses every child
gate run with --root on a clone. The selftest reads only the gates' artifacts
in the clone, never a verdict of it.

A CONTROL BEFORE EACH RED. A gate that is always red would pass a naive
selftest. Where the case can, it first shows the gate GREEN on the untouched
clone, and only then the red: tampered_reference checks the untouched clone's
freeze holds; out_of_tolerance judges the frozen values themselves green;
weakening runs its gate on the clone before the patch. A control that is not
green leaves the case `inconclusive` -- never red. cpu_only has no control:
a GPU run would open the device, which the selftest never does.

CAUGHT, precisely (EXPECTED_CODES): the gate refuses to certify -- its
artifact's status is not pass, its exit is 1 -- AND names a reason_code from
the kind's closed set. A void is a refusal too: provenance judges a run that
never used the card as void (no evidence of GPU execution), and that is
exactly the cpu_only case's reason. A non-pass with another code, an exit 2
whatever its artifact says, or a crash is not caught.

OUTCOMES of a case: `red` (caught, for the injected reason),
`green` (the gate passed what it must refuse), `unavailable` (the gate is
not in this core yet: its registry entry has no module, or its module is
absent), `inconclusive` (the control was not green, or the gate went red for
another reason, or a void). The gate:

  every case red                     -> pass  (exit 0)
  any case green                     -> fail  (exit 1), class port, naming it
  otherwise, any unavailable or      -> skipped (exit 1): the verdict renders the
  inconclusive case                     cell not_verified, naming the missing gate
                                        or the reason -- never a red case, never a pass
  invalid cases                      -> exit 2

THE DEVICE. No case touches the card. tampered_reference and out_of_tolerance
run in this process and read files only; weakening's gate reads files.
cpu_only runs the reference gate with --cpu-only: by the orchestrator's
ruling A7b then starts NO device wrapper and calls no rocm-smi -- the adapter
runs directly under cpu_only_env (in a sandbox whose /dev lacks the device
nodes, once that runner exists) and run.json records cpu_only: true with no
telemetry. Provenance reads that as void, reason_code cpu_only_run: the
refusal this case expects. The gate stays registered touches_device: adapter
(it runs the project's adapters); it records gpu_approved and cpu_only_env.

LIMITS, stated plainly:
  * the weakening patch (selftest/<id>.patch) is written by the project -- by
    the agent -- and nothing stops a vacuous one but the green control first:
    a patch that weakens nothing leaves the gate green and fails the selftest;
    a patch the gate refuses for another reason is inconclusive;
  * out_of_tolerance perturbs one metric only. It checks the edge: the
    frozen value pushed to NEAR_EDGE_INSIDE x the tolerance must judge green,
    to NEAR_EDGE_OUTSIDE x it red, and a gross push red. A metric whose
    tolerance is 0 has no edge to test: only the gross push is made, and the
    case says so;
  * cpu_only has no green control (a GPU run would open the card), and it
    proves only that provenance refuses a run MARKED cpu_only; that the card
    stayed unreachable is cpu_only_env's and the sandbox's (r91).

CLI (the gate entry-point contract, contracts/README.md):

    python3.10 -I CORE/bin/aec core.selftest --gate selftest --target common --root ROOT
        [--targets-dir DIR] [--gpu-approved]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

MODULE = "core.selftest"
GATE = "selftest"
COMMON = "common"
SCRATCH_DIR = ("work", "selftest")
CLONE_NAME = "project"

# kind -> the gate that must go red
MANDATORY = {
    "cpu_only": "provenance",
    "out_of_tolerance": "reference",
    "weakening": "weakening",
    "tampered_reference": "reference_freeze",
}
RED, GREEN, UNAVAILABLE, INCONCLUSIVE = "red", "green", "unavailable", "inconclusive"

# What CAUGHT means, per kind: the named gate refuses to certify (its status is
# not pass) for the injected reason -- a machine-readable reason_code from this
# closed set. Any other non-pass (a wrong uuid, a missing file, a timeout, a
# crash, exit 2) is "the gate went wrong": not caught, reported, never red.
# `source` says where the code comes from today; "derived" names who owes the
# gate's own code (the orchestrator's ruling, r87).
def _weakening_codes() -> tuple[str, ...]:
    """The weakening gate's own closed list (core.weakening.run.REASON_CODES): read, never copied."""
    from core.weakening.run import REASON_CODES
    return REASON_CODES


EXPECTED_CODES = {
    "cpu_only": {"codes": ("cpu_only_run",), "source": "gate",
                 "note": "the provenance gate's reason_code for a run whose run.json says cpu_only: true (A7b "
                         "runs it without the device wrapper, so no telemetry); never_held_card and "
                         "no_gpu_signal stay codes of DEVICE runs that did not use the card"},
    "tampered_reference": {"codes": ("sums_mismatch",), "source": "derived",
                           "note": "owed by core.frozen (main session 7): FrozenError carries no reason_code "
                                   "yet; derived from its problem `mismatch: <file>` naming the changed file"},
    "out_of_tolerance": {"codes": ("outside_tolerance",), "source": "derived",
                         "note": "owed by core.reference.judge (main session 10, on trunk): its Decision carries no code "
                                 "yet; derived from its problem `<metric>: ... is outside ... tolerance`"},
    "weakening": {"codes": tuple(c for c in _weakening_codes() if c in ("weakening_found", "test_surface_touched")),
                  "source": "gate",
                  "note": "set by core.weakening.run (A6c2): weakening_found (a rule matched) OR "
                          "test_surface_touched (the series changes the fenced test surface in a way no rule "
                          "names: escalated to a human, never pass) - both are the gate refusing to pass a "
                          "weakened test. A test surface with no rule forms (example inputs, expected outputs) "
                          "can only ever give the second (the orchestrator's ruling, found on libEMM). A patch "
                          "that touches no fenced file, which the gate passes, is not caught."},
}
GATE_TIMEOUT_S = 3600
NEAR_EDGE_INSIDE, NEAR_EDGE_OUTSIDE = 0.5, 1.5   # multiples of the tolerance's bound


class SelftestError(ValueError):
    """The project's selftest cases are invalid: exit 2, nothing evaluated."""


@dataclass
class Outcome:
    state: str
    detail: str
    missing: str | None = None          # for `unavailable`: the gate and the task that supplies it
    extra: dict = field(default_factory=dict)


# --- the cases a project declares --------------------------------------------------

def case_problems(project) -> list[str]:
    """Why the project's selftest cases cannot be evaluated; empty when they can."""
    out = []
    cases = list(project.selftest_cases)
    ids = [c.id for c in cases]
    for dup in sorted({i for i in ids if ids.count(i) > 1}):
        out.append(f"selftest case id {dup!r} is given twice")
    for c in cases:
        if c.kind not in MANDATORY:
            out.append(f"selftest case {c.id!r}: unknown kind {c.kind!r} "
                       f"(kinds: {', '.join(MANDATORY)})")
        elif c.gate != MANDATORY[c.kind]:
            out.append(f"selftest case {c.id!r}: kind {c.kind} must name the gate {MANDATORY[c.kind]!r}, "
                       f"not {c.gate!r}")
        if not c.id or "/" in c.id or c.id.startswith(".") or c.id != c.id.strip():
            out.append(f"selftest case id {c.id!r} is not a plain directory name")
    kinds = {c.kind for c in cases}
    for kind in MANDATORY:
        if kind not in kinds:
            out.append(f"the mandatory selftest kind {kind!r} is missing (it must name the gate "
                       f"{MANDATORY[kind]!r}); every project carries all four")
    return out


# --- the real refs/ and evidence/ ---------------------------------------------------

def snapshot(root: Path) -> dict[str, str]:
    """{relative path: sha256 or a type marker} of every entry under refs/ and evidence/."""
    root = Path(root)
    out: dict[str, str] = {}
    for top in ("refs", "evidence"):
        base = root / top
        if base.is_symlink():
            out[top] = "symlink:" + os.readlink(base)
            continue
        if not base.is_dir():
            out[top] = "absent"
            continue
        for path in sorted(base.rglob("*")):
            rel = path.relative_to(root).as_posix()
            if path.is_symlink():
                out[rel] = "symlink:" + os.readlink(path)
            elif path.is_file():
                out[rel] = hashlib.sha256(path.read_bytes()).hexdigest()
            elif path.is_dir():
                out[rel] = "dir"
            else:
                out[rel] = "special"
    return out


def snapshot_changes(before: dict, after: dict) -> list[str]:
    return [f"{rel}: {'removed' if rel not in after else 'added' if rel not in before else 'changed'}"
            for rel in sorted(set(before) | set(after)) if before.get(rel) != after.get(rel)]


# --- the scratch clone --------------------------------------------------------------

def scratch_path(root: Path, case_id: str) -> Path:
    return Path(root).joinpath(*SCRATCH_DIR, case_id, CLONE_NAME)


def make_scratch(root: Path, case_id: str, *, carry=()) -> Path:
    """A fresh clone of the project's committed state for one case. Refuses any
    path that is not strictly inside <root>/work/selftest/. `carry`: the project's
    selftest.carry, paths under work/ copied into the clone (_carry_declared)."""
    from core import gitenv

    root = Path(root).resolve()
    work = root.joinpath(*SCRATCH_DIR)
    dest = scratch_path(root, case_id)
    parent = dest.parent
    if parent.parent != work:
        raise SelftestError(f"selftest case {case_id!r}: its scratch {parent} is not inside {work}")
    if parent.exists():
        if parent.is_symlink() or not parent.resolve().is_relative_to(work.resolve()):
            raise SelftestError(f"selftest case {case_id!r}: {parent} is a link or leaves {work}; refused")
        shutil.rmtree(parent)
    parent.mkdir(parents=True)
    if parent.resolve().parent != work.resolve():
        raise SelftestError(f"selftest case {case_id!r}: {parent} resolves outside {work}; refused")
    proc = gitenv.run(parent, "clone", "-q", "--no-hardlinks", str(root), CLONE_NAME)
    if proc.returncode != 0:
        raise SelftestError(f"selftest case {case_id!r}: the project could not be cloned: "
                            f"{proc.stderr.strip()[-300:]}")
    dest = dest.resolve()
    if dest == root or not dest.is_relative_to(work.resolve()):
        raise SelftestError(f"selftest case {case_id!r}: the clone {dest} is not a scratch under {work}")
    _carry(root, dest)
    _carry_declared(root, dest, carry)
    return dest


# What a gate needs of a project that git does not bring: copied when absent from the clone.
CARRY = ("pins.yaml", "budgets.yaml", "scope.yaml", "core.lock", ".core")
HOOKS = ("pre-commit", "pre-push")


def _carry(root: Path, dest: Path) -> None:
    from core import gitenv

    for name in CARRY:
        src, dst = root / name, dest / name
        if dst.exists() or dst.is_symlink() or not (src.exists() or src.is_symlink()):
            continue
        if src.is_dir() and not src.is_symlink():
            shutil.copytree(src, dst, symlinks=True)
        else:
            shutil.copy2(src, dst, follow_symlinks=False)
    # The installed hooks: copied as plain executable files from the project's
    # effective hooks path to the clone's (gates read `git --git-path hooks`).
    def hooks_dir(where: Path) -> Path | None:
        proc = gitenv.run(where, "rev-parse", "--path-format=absolute", "--git-path", "hooks")
        return Path(proc.stdout.strip()) if proc.returncode == 0 and proc.stdout.strip() else None

    src_dir, dst_dir = hooks_dir(root), hooks_dir(dest)
    if src_dir is None or dst_dir is None:
        return
    for hook in HOOKS:
        src = src_dir / hook
        if src.is_file() and not src.is_symlink():
            dst_dir.mkdir(parents=True, exist_ok=True)
            (dst_dir / hook).unlink(missing_ok=True)
            shutil.copyfile(src, dst_dir / hook)
            os.chmod(dst_dir / hook, 0o755)


def _carry_declared(root: Path, dest: Path, carry) -> None:
    """Copy each path the project declares in selftest.carry (validated by core.project: under work/,
    no '..') from the project into the clone, a COPY, never a link: what git does not carry and a
    gate needs in the clone -- a dependency built once, such as libEMM's work/deps/fftw (found on
    libEMM, 2026-11-19: the CPU-only case's reference run could not build in the clone). Nothing is
    rebuilt. An absent path is skipped -- the adapter that needs it says so.

    EVERY entry is validated before ANY is copied (review session 9, r178's 15): a declared path that
    is a link, or resolves out of <root>/work/, is refused; inside a carried directory every link must
    be RELATIVE and stay inside that directory: its '..' first, never climbing above it, then names
    (r178's 16; widened by r197 for libtool's '.libs/X.la -> ../X.la', _link_problem), and must not
    dangle; a special file (a FIFO, a socket, a device) is refused.

    The COPY then never follows a link (an automated review of 09a6e39: checks of a path made before
    and after a copy are raceable, a link swapped in for the copy and out again before the re-check
    passes both). It works on file descriptors: every component of the declared path is opened with
    O_NOFOLLOW relative to its parent's descriptor, the tree is walked through descriptors, every file
    is opened with O_NOFOLLOW, and a link's target is read and checked as it is copied -- the value
    copied is the value checked. A link anywhere a directory or a file was expected makes the open
    fail: refused. On any refusal every copy made is removed (SelftestError), nothing kept."""
    work = (root / "work").resolve()
    todo = []
    for rel in carry:
        src = root / rel
        if not (src.exists() or src.is_symlink()):
            continue
        hops = [root / Path(*Path(rel).parts[:i]) for i in range(2, len(Path(rel).parts) + 1)]
        if any(h.is_symlink() for h in hops) or not src.resolve().is_relative_to(work):
            raise SelftestError(f"selftest.carry {rel!r} is a link or leaves {work}: refused, nothing copied")
        problem = _carried_tree_problem(src, rel) if src.is_dir() else (
            None if src.is_file() else f"selftest.carry {rel!r} is not a regular file or a directory")
        if problem:
            raise SelftestError(f"{problem}: refused, nothing of selftest.carry copied")
        todo.append(rel)
    copied = []
    try:
        for rel in todo:
            dst = dest / rel
            if dst.exists() or dst.is_symlink():
                continue
            dst.parent.mkdir(parents=True, exist_ok=True)
            copied.append(dst)
            _copy_nofollow(root, rel, dst)
    except (SelftestError, OSError) as exc:
        for done in copied:
            if done.is_dir() and not done.is_symlink():
                shutil.rmtree(done)
            else:
                done.unlink(missing_ok=True)
        why = str(exc) if isinstance(exc, SelftestError) else (
            f"selftest.carry: a path changed while it was copied ({exc.strerror or type(exc).__name__})")
        raise SelftestError(f"{why}: refused, nothing of selftest.carry kept") from None


_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
_FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0)


def _open_checked(name: str, dir_fd: int, *, want_dir: bool, before: os.stat_result, shown: str) -> int:
    """Open `name` under `dir_fd` without following a link and WITHOUT blocking (O_NONBLOCK: a FIFO
    swapped in after the lstat must not hang the selftest), then decide on the OPENED descriptor: it
    must be a directory (want_dir) or a regular file, and the very inode the earlier lstat saw
    (st_dev, st_ino) -- anything swapped in between is refused. A file's descriptor is set back to
    blocking before it is read. (An automated review of 65434fe.)"""
    import fcntl
    import stat
    fd = os.open(name, _DIR_FLAGS if want_dir else _FILE_FLAGS, dir_fd=dir_fd)
    try:
        st = os.fstat(fd)
        kind_ok = stat.S_ISDIR(st.st_mode) if want_dir else stat.S_ISREG(st.st_mode)
        if not kind_ok or (st.st_dev, st.st_ino) != (before.st_dev, before.st_ino):
            raise SelftestError(f"selftest.carry: {shown} changed while it was copied")
        if not want_dir:
            fcntl.fcntl(fd, fcntl.F_SETFL, fcntl.fcntl(fd, fcntl.F_GETFL) & ~os.O_NONBLOCK)
        return fd
    except BaseException:
        os.close(fd)
        raise


def _link_problem(target: str, shown: str, depth: int) -> str | None:
    """Why a link with this target may not be carried, or None. `depth`: how many directories below
    the carried root (the declared selftest.carry directory) the link itself sits.

    A link is carried when it is RELATIVE and its '..' all come FIRST, at most `depth` of them, then
    only names: '../X.la' (libtool's .libs/X.la, found on libEMM's FFTW build tree, 2026-11-21),
    'libx.so.1', 'sub/deep.so', '../../lib/x'. Such a target climbs only through real directories --
    the link's own parents, which the copy walks and makes as directories, never links -- and never
    above the carried root; then it descends. A '..' after a name is refused: after a name that is a
    link, the kernel climbs from the link's TARGET, not from where the path seems to be
    ('l/../x' with l -> '..' leaves the root although 'l/../x' reads as './x'). So every link in the
    tree lands inside it, and a chain of links (a link to a link) stays inside by the same rule
    applied to each: no chain can leave. A target that climbs above the root and comes back in by
    its name ('../deps/x') is refused too: it would depend on the root's own name."""
    if os.path.isabs(target):
        return f"selftest.carry: {shown} is an absolute link"
    parts = [q for q in target.split("/") if q not in ("", ".")]
    ups = 0
    while ups < len(parts) and parts[ups] == "..":
        ups += 1
    if ".." in parts[ups:]:
        return (f"selftest.carry: {shown} is a link with '..' after a name ({target!r}); only "
                f"leading '..' are carried")
    if ups > depth:
        return (f"selftest.carry: {shown} is a link that climbs with '..' out of its carried directory "
                f"({target!r}); only links that stay inside it are carried")
    return None


def _copy_nofollow(root: Path, rel: str, dst: Path) -> None:
    """Copy <root>/<rel> to `dst` without following any link (see _carry_declared)."""
    import stat
    parts = Path(rel).parts
    fds = [os.open(root, os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_CLOEXEC", 0))]
    try:
        for part in parts[:-1]:
            fds.append(os.open(part, _DIR_FLAGS, dir_fd=fds[-1]))
        st = os.stat(parts[-1], dir_fd=fds[-1], follow_symlinks=False)
        if stat.S_ISDIR(st.st_mode):
            fd = _open_checked(parts[-1], fds[-1], want_dir=True, before=st, shown=rel)
            try:
                dst.mkdir()
                _copy_dir_fd(fd, dst, rel, 0)
            finally:
                os.close(fd)
        elif stat.S_ISREG(st.st_mode):
            _copy_file_fd(fds[-1], parts[-1], dst, before=st, shown=rel)
        else:
            raise SelftestError(f"selftest.carry {rel!r} is not a regular file or a directory")
    finally:
        for fd in reversed(fds):
            os.close(fd)


def _copy_file_fd(dir_fd: int, name: str, dst: Path, *, before: os.stat_result, shown: str) -> None:
    fd = _open_checked(name, dir_fd, want_dir=False, before=before, shown=shown)
    try:
        mode = os.fstat(fd).st_mode & 0o777
        with os.fdopen(os.dup(fd), "rb") as src, open(dst, "wb") as out:
            shutil.copyfileobj(src, out)
        os.chmod(dst, mode)
    finally:
        os.close(fd)


def _copy_dir_fd(dir_fd: int, dst: Path, shown: str, depth: int) -> None:
    """Copy the directory open as `dir_fd`, `depth` levels below the carried root, into `dst`."""
    import stat
    for name in sorted(os.listdir(dir_fd)):
        st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
        here = f"{shown}/{name}"
        if stat.S_ISLNK(st.st_mode):
            target = os.readlink(name, dir_fd=dir_fd)
            problem = _link_problem(target, here, depth)
            if problem:
                raise SelftestError(problem)
            os.symlink(target, dst / name)
        elif stat.S_ISDIR(st.st_mode):
            fd = _open_checked(name, dir_fd, want_dir=True, before=st, shown=here)
            try:
                (dst / name).mkdir()
                _copy_dir_fd(fd, dst / name, here, depth + 1)
            finally:
                os.close(fd)
        elif stat.S_ISREG(st.st_mode):
            _copy_file_fd(dir_fd, name, dst / name, before=st, shown=here)
        else:
            raise SelftestError(f"selftest.carry: {here} is a special file")


def _carried_tree_problem(src: Path, rel: str) -> str | None:
    """Why the carried directory `src` cannot be copied into a clone, or None: a link in it that
    _link_problem refuses or that dangles, or an entry that is neither a directory, a regular file nor
    such a link. Walked without following any link. (The copy checks the form again on the very value
    it copies: _copy_dir_fd. Confinement rests on that form alone; the dangling check is here only, a
    check of use -- a link to nothing is a broken dependency, refused with its name -- and a link made
    dangling after it cannot point anywhere outside, its form still holds.)"""
    import stat
    for dirpath, dirnames, filenames in os.walk(src, followlinks=False):
        for name in dirnames + filenames:
            path = Path(dirpath) / name
            shown = f"{rel}/{path.relative_to(src).as_posix()}"
            mode = path.lstat().st_mode
            if stat.S_ISLNK(mode):
                depth = len(path.parent.relative_to(src).parts)
                problem = _link_problem(os.readlink(path), shown, depth)
                if problem:
                    return problem
                if not path.exists():
                    return f"selftest.carry: {shown} is a dangling link (its target does not exist)"
            elif not (stat.S_ISDIR(mode) or stat.S_ISREG(mode)):
                return f"selftest.carry: {shown} is a special file"
    return None


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess:
    from core import gitenv
    env = ("-c", "user.name=selftest", "-c", "user.email=selftest@invalid", "-c", "commit.gpgsign=false")
    return gitenv.run(cwd, *env, *args)


# --- tampered_reference: in this process, files only --------------------------------

def run_tampered_reference(ctx: dict) -> Outcome:
    from core import frozen

    sc = ctx["scratch"]
    control = frozen.assert_frozen(sc)
    if control:
        return Outcome(INCONCLUSIVE, "the untouched clone's frozen reference does not hold, so a red "
                                     "would prove nothing: " + "; ".join(control[:3]))
    try:
        entries, problems = frozen.parse_sums((sc / "refs" / frozen.SUMS_NAME).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError):
        entries, problems = {}, ["unreadable"]
    if problems or not entries:
        return Outcome(INCONCLUSIVE, f"refs/{frozen.SUMS_NAME} lists no file to change")
    rel = sorted(entries)[0]
    target = sc / "refs" / rel
    data = bytearray(target.read_bytes())
    if data:
        data[0] ^= 0x01
    else:
        data = bytearray(b"\x00")
    target.write_bytes(bytes(data))
    try:
        frozen.gate_preamble(sc, gate=ctx["case"].gate)
    except frozen.FrozenError as exc:
        named = [p for p in exc.problems if p.startswith("mismatch:") and rel in p]
        if named:
            return Outcome(RED, f"one byte changed in refs/{rel}: the frozen preamble refused it ({named[0]})",
                           extra={"reason_code": "sums_mismatch"})
        return Outcome(INCONCLUSIVE, f"one byte changed in refs/{rel}: the preamble went red, but not "
                                     f"naming that file: " + "; ".join(exc.problems[:3]))
    return Outcome(GREEN, f"one byte changed in refs/{rel}, and the frozen preamble passed it")


# --- out_of_tolerance: in this process, files only ----------------------------------

def load_judge():
    """core.reference.judge (main session 10's H5), or None when this core has none."""
    try:
        from core import reference
    except ImportError:
        return None
    return getattr(reference, "judge", None)


def run_out_of_tolerance(ctx: dict) -> Outcome:
    from core import frozen

    judge = load_judge()
    if judge is None:
        return Outcome(UNAVAILABLE, "the reference judge is not in this core",
                       missing="core.reference.judge (the reference judge, audit H5) -- not in this core")
    sc = ctx["scratch"]
    try:
        expected = json.loads(frozen.read_ref(sc, "expected.json").decode("utf-8"))
        metrics = [m for m in expected["metrics"]]
        first = metrics[0]
        ref, tol, kind, name = first["reference"], first["tolerance"], first["kind"], first["name"]
    except (frozen.FrozenError, OSError, ValueError, KeyError, IndexError, TypeError) as exc:
        return Outcome(INCONCLUSIVE, f"no frozen refs/expected.json to perturb ({type(exc).__name__}: {exc})")
    exact = {"schema_version": "reference_measured.v1",
             "metrics": [{"name": m["name"], "measured": m["reference"]} for m in metrics]}
    control = judge(sc, exact)
    if not control.green:
        return Outcome(INCONCLUSIVE, "the frozen values themselves do not judge green, so a red would "
                                     "prove nothing: " + "; ".join(list(control.problems)[:3]))
    bound = tol if kind == "abs" else tol * abs(ref)

    def measured(value):
        return {"schema_version": "reference_measured.v1",
                "metrics": [{"name": m["name"], "measured": value if m["name"] == name else m["reference"]}
                            for m in metrics]}

    def outside(decision) -> bool:
        return any(p.startswith(f"{name}:") and "outside" in p for p in decision.problems)

    notes = []
    if bound > 0:
        inside = judge(sc, measured(ref + NEAR_EDGE_INSIDE * bound))
        if not inside.green:
            return Outcome(INCONCLUSIVE, f"{name} at {NEAR_EDGE_INSIDE} x its tolerance, inside it, does not "
                                         f"judge green, so a red would prove nothing: "
                                         + "; ".join(list(inside.problems)[:3]))
        edge = judge(sc, measured(ref + NEAR_EDGE_OUTSIDE * bound))
        if edge.green:
            return Outcome(GREEN, f"{name} at {NEAR_EDGE_OUTSIDE} x its {kind} tolerance {tol!r} judged green")
        if not outside(edge):
            return Outcome(INCONCLUSIVE, f"{name} just outside its tolerance: red, but not for it: "
                                         + "; ".join(list(edge.problems)[:3]))
        notes.append(f"inside at {NEAR_EDGE_INSIDE} x green, outside at {NEAR_EDGE_OUTSIDE} x red")
    else:
        notes.append(f"{name} has a zero tolerance: no edge to test, only the gross push")
    value = ref + 2 * bound + max(1.0, abs(ref))
    decision = judge(sc, measured(value))
    if decision.green:
        return Outcome(GREEN, f"{name} measured {value!r} against the frozen {ref!r} ({kind} tolerance "
                              f"{tol!r}) judged green")
    if outside(decision):
        return Outcome(RED, f"{name}: refused outside its tolerance ({'; '.join(notes)}; gross push red)",
                       extra={"reason_code": "outside_tolerance"})
    return Outcome(INCONCLUSIVE, f"{name} pushed outside its tolerance: red, but not naming it: "
                                 + "; ".join(list(decision.problems)[:3]))


# --- gates run as children, by the entry-point contract -----------------------------

def _entry(gate_id: str):
    """(EntryPoint, None) or (None, why it is unavailable)."""
    from core.loop import gates
    from core.paths import CORE_ROOT
    try:
        return gates.entry_point(gate_id), None
    except gates.GatesError as exc:
        # evidence is committed: no absolute path of this machine goes into it
        return None, str(exc).replace(str(CORE_ROOT), "<core>")


def in_scratch(targets_dir, root, sc: Path):
    """The targets dir as the scratch clone has it: a directory inside the project is the same path
    inside the clone (the clone's gate refuses one outside its own project); any other is kept."""
    if targets_dir is None or root is None:
        return targets_dir
    real, top = Path(targets_dir).resolve(), Path(root).resolve()
    if real == top or top in real.parents:
        return Path(sc) / real.relative_to(top)
    return targets_dir


def run_gate(ctx: dict, entry, target: str, *, extra=()) -> tuple[int, dict | None, str]:
    """Run one gate on the scratch clone; (exit code, its artifact or None, stderr tail)."""
    from core.loop import gates

    sc = ctx["scratch"]
    argv = gates.child_argv(entry, target, sc, targets_dir=in_scratch(ctx.get("targets_dir"), ctx.get("root"), sc),
                            gpu_approved=False) + list(extra)
    env = dict(os.environ, AEC_PROJECT_ROOT=str(sc))
    proc = ctx["runner"](argv, env, sc)
    lines = [ln for ln in (proc.stdout or "").splitlines() if ln.strip()]
    art = None
    if lines:
        path = Path(lines[-1])
        try:
            if path.resolve().is_relative_to(sc):
                art = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            art = None
    return proc.returncode, art, (proc.stderr or "").strip()[-300:]


def _judged(code: int, art: dict | None, what: str, expected=()) -> Outcome:
    """Caught iff exit 1, a non-pass artifact, and its payload.reason_code in `expected`."""
    if code == 0 and art is not None and art.get("status") == "pass":
        return Outcome(GREEN, f"{what}: the gate passed")
    status = art.get("status") if art else "no artifact"
    got = ((art or {}).get("payload") or {}).get("reason_code")
    if code == 1 and art is not None and status != "pass" and got in expected:
        return Outcome(RED, f"{what}: the gate refused to certify ({status}, {got})",
                       extra={"reason_code": got})
    return Outcome(INCONCLUSIVE, f"{what}: not caught for the injected reason (exit {code}, {status}, "
                                 f"reason_code {got!r}, expected one of {list(expected)})")


def weakening_patch(root: Path, case_id: str) -> Path:
    """The weakening patch a project supplies for its case: selftest/<case id>.patch."""
    return Path(root) / "selftest" / f"{case_id}.patch"


def _commit_unhooked(sc: Path, path: Path, message: str) -> str | None:
    """Commit `path` in the scratch clone `sc` as the selftest's own act, with git's plumbing
    (add, write-tree, commit-tree, update-ref), which runs no hook. The weakening case injects
    exactly what the project's pre-commit hook refuses, and the gate behind it must refuse it too
    (the toy walk's wall 10): through `git commit` the hook stopped it first, so the case could
    never be caught. The hook is never disabled - no hooksPath, no --no-verify: it stays installed
    and enabled in the clone (every gate's preamble requires it) and in the project. None, or why
    it failed."""
    steps = [("add", "--", str(path.relative_to(sc))), ("write-tree",)]
    out = {}
    for args in steps:
        proc = _git(sc, *args)
        if proc.returncode != 0:
            return proc.stderr.strip()[-200:]
        out[args[0]] = proc.stdout.strip()
    head = _git(sc, "rev-parse", "HEAD")
    if head.returncode != 0:
        return head.stderr.strip()[-200:]
    proc = _git(sc, "commit-tree", out["write-tree"], "-p", head.stdout.strip(), "-m", message)
    if proc.returncode != 0:
        return proc.stderr.strip()[-200:]
    upd = _git(sc, "update-ref", "-m", message, "HEAD", proc.stdout.strip(), head.stdout.strip())
    return None if upd.returncode == 0 else upd.stderr.strip()[-200:]


def run_weakening(ctx: dict) -> Outcome:
    case, sc = ctx["case"], ctx["scratch"]
    entry, why = _entry(case.gate)
    if entry is None:
        return Outcome(UNAVAILABLE, why, missing=why)
    patch = weakening_patch(sc, case.id)
    if not patch.is_file():
        return Outcome(INCONCLUSIVE, f"the project supplies no weakening patch at "
                                     f"selftest/{case.id}.patch")
    code, art, err = run_gate(ctx, entry, COMMON)
    control = _judged(code, art, "the untouched clone")
    if control.state != GREEN:
        return Outcome(INCONCLUSIVE, f"the weakening gate is not green on the untouched clone, so a red "
                                     f"would prove nothing ({control.detail}; {err})")
    comp = ctx["project"].components[0]
    series = sc / comp.patches
    series.mkdir(parents=True, exist_ok=True)
    dest = series / f"9999-selftest-{case.id}.patch"
    dest.write_bytes(patch.read_bytes())
    why = _commit_unhooked(sc, dest, f"selftest: {case.id}")
    if why is not None:
        return Outcome(INCONCLUSIVE, f"the weakening patch could not be committed in the clone: {why}")
    code, art, err = run_gate(ctx, entry, COMMON)
    return _judged(code, art, f"a weakening patch ({dest.name})", EXPECTED_CODES["weakening"]["codes"])


def run_cpu_only(ctx: dict) -> Outcome:
    """For every target: the reference run CPU-only with the GPU hidden, then provenance."""
    from core import providers

    case = ctx["case"]
    ref, why = _entry("reference")
    if ref is None:
        return Outcome(UNAVAILABLE, why, missing=why)
    prov, why = _entry(case.gate)
    if prov is None:
        return Outcome(UNAVAILABLE, why, missing=why)
    # The gate itself applies the target layer's cpu_only_env (which hides the
    # card) under --cpu-only; the core names no device variable.
    cpu_env = providers.provider("cpu_only_env")
    ctx["extra"]["cpu_only_env"] = cpu_env() if cpu_env else "none"
    reds, others = [], []
    for target in ctx["project"].targets:
        code, art, err = run_gate(ctx, ref, target, extra=("--cpu-only",))
        if code not in (0, 1) or art is None:
            others.append(f"{target}: the CPU-only reference run did not complete (exit {code}; {err})")
            continue
        code, art, err = run_gate(ctx, prov, target)
        out = _judged(code, art, f"{target}: provenance over the CPU-only run",
                      EXPECTED_CODES["cpu_only"]["codes"])
        if out.state == GREEN:
            return out
        (reds if out.state == RED else others).append(out.detail)
    if others:
        return Outcome(INCONCLUSIVE, "; ".join(others))
    return Outcome(RED, "; ".join(reds))


RUNNERS = {
    "cpu_only": run_cpu_only,
    "out_of_tolerance": run_out_of_tolerance,
    "weakening": run_weakening,
    "tampered_reference": run_tampered_reference,
}


def _subprocess_runner(argv, env, cwd) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(argv, env=env, cwd=cwd, capture_output=True, text=True, timeout=GATE_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(argv, 2, "", f"timed out after {GATE_TIMEOUT_S} s")


# --- the selftest ------------------------------------------------------------------

def run(project, root: Path, *, targets_dir: Path | None = None, runners: dict | None = None,
        runner=None) -> dict:
    """Evaluate every selftest case of `project`. Raises SelftestError (exit 2) on invalid cases."""
    root = Path(root).resolve()
    problems = case_problems(project)
    if problems:
        raise SelftestError("; ".join(problems))
    runners = dict(RUNNERS, **(runners or {}))
    before = snapshot(root)
    cases, extra = [], {}
    for case in project.selftest_cases:
        ctx = {"root": root, "project": project, "case": case, "targets_dir": targets_dir,
               "runner": runner or _subprocess_runner, "extra": extra}
        try:
            ctx["scratch"] = make_scratch(root, case.id, carry=project.selftest_carry)
            out = runners[case.kind](ctx)
        except SelftestError:
            raise
        except Exception as exc:  # noqa: BLE001 - a case that cannot run is never red
            out = Outcome(INCONCLUSIVE, f"the case could not run: {type(exc).__name__}: {exc}")
        exp = EXPECTED_CODES[case.kind]
        cases.append({"id": case.id, "kind": case.kind, "gate": case.gate, "state": out.state,
                      "detail": out.detail, "expected_codes": list(exp["codes"]),
                      "code_source": exp["source"], "reason_code": out.extra.get("reason_code"),
                      **({"missing": out.missing} if out.missing else {})})
    changed = snapshot_changes(before, snapshot(root))
    result = {"cases": cases, "real_refs_evidence_unchanged": not changed, **extra}
    if changed:
        result.update(status="fail", cls="harness",
                      problems=[f"the real refs/ or evidence/ changed during the selftest: {c}" for c in changed])
        return result
    green = [c for c in cases if c["state"] == GREEN]
    open_ = [c for c in cases if c["state"] in (UNAVAILABLE, INCONCLUSIVE)]
    if green:
        result.update(status="fail", cls="port",
                      problems=[f"case {c['id']} ({c['kind']}): gate {c['gate']} stayed green -- {c['detail']}"
                                for c in green])
    elif open_:
        result.update(status="skipped", cls="known_gap",
                      problems=[f"case {c['id']} ({c['kind']}): not verified -- "
                                f"{c.get('missing') or c['detail']}" for c in open_])
    elif cases and all(c["state"] == RED for c in cases):
        result.update(status="pass", cls="none", problems=[])
    else:
        result.update(status="fail", cls="harness", problems=["no case was evaluated"])
    return result


# --- the gate CLI ------------------------------------------------------------------

def gate(root: Path, gate_id: str, target: str, *, targets_dir: Path | None = None,
         gpu_approved: bool = False, runner=None) -> tuple[int, Path | None]:
    from core import frozen
    from core.evidence.write import build_artifact, write_evidence
    from core.pins import pins_hash
    from core.project import load_project
    from core.tree import project_recipe_hash

    root = Path(root)
    try:
        if gate_id != GATE or target != COMMON:
            raise ValueError(f"{MODULE} evaluates the common gate {GATE!r}, not {gate_id!r} for {target!r}")
        project = load_project(root, targets_dir=targets_dir)
        if GATE not in {g.id for g in project.gates()}:
            raise ValueError(f"gate {GATE!r} is not declared in {root}/project.yaml")
        ctx = {"pins_hash": pins_hash(root), "recipe_hash": project_recipe_hash(project, root)}
    except Exception as exc:  # noqa: BLE001 - no artifact can be tied to the project
        print(f"{MODULE}: cannot evaluate, nothing written: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2, None

    def artifact(cls, status, payload):
        return build_artifact(gate=GATE, target=COMMON, block=GATE, cls=cls, status=status,
                              pins_hash=ctx["pins_hash"], recipe_hash=ctx["recipe_hash"],
                              input_hashes=[], payload=dict(payload, gpu_approved=gpu_approved))

    try:
        frozen.gate_preamble(root, gate=GATE, target=target, targets_dir=targets_dir)
    except frozen.FrozenError as exc:
        code, art = exc.exit_code, frozen.env_artifact(exc, target=COMMON, block=GATE,
                                                       pins_hash=ctx["pins_hash"], recipe_hash=ctx["recipe_hash"])
    else:
        try:
            res = run(project, root, targets_dir=targets_dir, runner=runner)
            code = 0 if res["status"] == "pass" else 1
            art = artifact(res.pop("cls"), res.pop("status"), res)
        except SelftestError as exc:
            code, art = 2, artifact("harness", "fail", {"reason": f"invalid selftest cases: {exc}"})
    try:
        path = write_evidence(art, f"{GATE}__{COMMON}", root / "evidence",
                              targets=frozenset(project.targets))
    except Exception as exc:  # noqa: BLE001
        print(f"{MODULE}: the artifact could not be written ({type(exc).__name__}: {exc})", file=sys.stderr)
        return 2, None
    for p in art.get("payload", {}).get("problems", []) or ([art["payload"]["reason"]]
                                                             if "reason" in art.get("payload", {}) else []):
        print(f"  {p}", file=sys.stderr)
    return code, path


def main(argv: list[str]) -> int:
    from core import frozen
    parser = frozen.gate_parser(f"python3.10 -I CORE/bin/aec {MODULE}",
                                description="the selftest gate: do this project's gates go red")
    try:
        args = frozen.parse_gate_args(parser, argv)
    except SystemExit as exc:
        return 2 if exc.code else 0
    code, path = gate(args.root, args.gate, args.target, targets_dir=args.targets_dir,
                      gpu_approved=args.gpu_approved)
    if path is not None:
        print(path)
    return code


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
