"""Reproduce: is the verdict the same after a replay from a clean state?

A replay (task A11; the remote verification pass, B4, runs it on a machine
the agent does not control) wipes work/, re-materialises every tree,
reinstalls from pins, re-runs every gate of the registry for the target and
renders a fresh verdict; this module holds the pure functions that answer
the one question, so the answer can be exercised on recorded pairs rather
than only on whatever today's machine produces.

WHAT IS COMPARED, AND WHAT DELIBERATELY IS NOT. The pins, the patch series
and the frozen reference determine the pipeline's DECISIONS, not its
numbers. So every decision field of verdict.v2 is compared, the cells one by
one (a difference names the gate/cell), and the lists order-insensitively:
verdict, recipe_hash, cells, failures, not_verified, unverified_targets,
rejected, skipped, quarantined, allowance, budgets, stale_against_freeze.
NOT compared: `measurements` (reported, never a bar; they vary run to run on
identical code, and a reproduce that compared them would fail every time and
then be switched off) and `evidence_dir` (the path differs on another host).

The recorded side comes from the committed state: committed_evidence(root,
rev) reads <root>/evidence/*.json as git holds them at `rev`, never the
files a replay just wrote. An artifact a replay should have regenerated but
whose timestamp is older than the replay's start is NOT regenerated and
never counted (split_regenerated); a timestamp that cannot be read is not
regenerated either.

Tree hashes are compared exactly: a tree is `pinned commit + ordered patch
series`, with no floating point anywhere, and a difference names the
component (tree_diff).

CLI:

    python3.10 -I CORE/bin/aec core.reproduce compare RECORDED.json FRESH.json
    python3.10 -I CORE/bin/aec core.reproduce replay [--root R] [--target T] [--targets-dir D] [--gpu-approved] [--cpu-only]
                                                     [--first-on-target]

exit 0 the verdicts agree, 1 they differ (each difference on stdout), 2 a
document is not a verdict.v2 or cannot be read. Measurements that differ are
printed in either case ("measurements differ", each cell with both values)
and never change the exit code.

THE COMPARISON ALONE PROVES NOTHING ABOUT WHO PRODUCED AN ARTIFACT. It says
whether two verdicts agree, not that the fresh one was rendered from
artifacts this replay wrote. replay() makes that binding (task A11b):

  * it generates a fresh nonce for EACH cell (secrets.token_hex(16)) and
    never reads one from the project; it hands it to that cell's gate
    process alone on an inherited pipe fd (AEC_RUN_NONCE_FD names the fd,
    not the nonce). The launcher reads the nonce and closes the fd before
    the gate's module runs; it is never in an environment, argv or a file,
    and build_artifact records it as payload.run_nonce. Each gate runs in a session of its own and everything it
    started is killed when it exits, so nothing outlives its cell; the replay
    is the subreaper of every orphan (Linux prctl), so a process that left
    the gate's session is found and ended too, before the next cell starts;
  * RESIDUAL, stated honestly: project code (an adapter) runs as the same
    user as the gate that started it. With the nonce out of every
    environment it cannot read it from /proc, and where ptrace is restricted
    (yama ptrace_scope >= 1) it cannot read its parent's memory -- but where
    ptrace is allowed, or by other same-uid means, it can still attack the
    gate process, and a cell it forged would be ANY cell its gate runs
    adapters for: reference (the frozen refs decide), provenance (the
    telemetry decides), delivery, the selftest. That is why the replay that
    COUNTS runs on a machine the agent does not control (the remote pass,
    task B4; the owner's decision that the result is the one from the
    remote Instinct card). A replay on the development host is a rehearsal;
  * an ignored file outside evidence/ and work/ is refused like a changed
    one (a planted .pyc steers a gate); the project root's own `.env`, a
    regular file, is the one exception (never another *.env, a directory or
    a link by that name);
  * work/ is wiped before the gates run (inside the project only, never
    through a link or a mount point), so nothing a development host left
    there feeds a gate; --keep-work keeps it, and the result says it is not
    a clean replay;
  * --root is resolved like everything else: a project nested inside
    another is refused, and a scratch copy is replayed only with --scratch,
    its verdicts marked scratch_of as core.verdict marks them;
  * it runs every required cell's gate of the ladder from the registry
    (core.loop.gates; the timing gate too, when the project declares it),
    each as its own process by the entry-point contract;
  * an artifact counts only when the gate run of THIS replay printed its
    path as its last stdout line, that path is the cell's own
    <root>/evidence/<gate>__<target>.json, and the artifact names the cell
    and carries the nonce. Anything else is "not regenerated", by name;
  * a gate the registry cannot run (no entry, no module yet) is "not
    replayable", by name. The frozen reference is not re-run: it is
    re-verified (core.verdict.check_freeze) for both verdicts;
  * an optional cell (required: false, the timing gate say) is run too, but
    what stops it is reported apart ("optional") and never decides;
  * the recorded verdict is rendered from the evidence committed at HEAD,
    so the project must be clean outside evidence/ and work/;
  * agreement is verdict_diff's; measurements are reported, never decide.

replay rewrites <root>/evidence/ (git keeps the recorded copy) and wipes
work/; each gate re-materialises what it needs from the recipe.

THE FIRST REPLAY ON A TARGET (--first-on-target, with --target T; row R1-R2).
No evidence for the Instinct can be committed from the development host, so
the first remote replay on it has nothing recorded to agree with: T's cells
are not verified in the recorded verdict and green in the fresh one, and a
plain replay never reproduces. This mode ESTABLISHES T instead: refused when
the committed evidence already holds any artifact for T (it was verified
before: the plain replay compares), it runs T's cells and the common ones as
any replay does, and passes when every required cell of T is green in the
fresh verdict and everything else -- every common cell, the recipe hash --
agrees with the recorded verdict (first_on_target_diff). The report says so
(`first_on_target`: the target, its fresh cells and the fresh origin). Its
evidence, fetched back by core.remote and committed, is what every later
replay compares with. Whether the cells were produced ON the target's card is
the verdict's origin (core.verdict exits 5 for anything but `target`): the
replay refuses a cell produced on another architecture, and reports the rest.

Exit of `replay`: 0 the verdict reproduced, every required cell regenerated
and replayable; 1 it did not (each difference, each cell not regenerated or
not replayable, on stdout); 2 it cannot run (not a project, a dirty tree); 20 it
stopped before a device gate for the human's GPU approval: a bounded series
(core.loop.gpu_series) or --gpu-approved, as in the controller. The verdict's
origin (r102) gives `compare` its exit 5, a working claim. `replay` does not
use it yet: a replay on a development host exits 0 like any other, and the
fresh verdict's headline says where it was produced.
"""
from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import subprocess
import sys
from pathlib import Path

import jsonschema

from core.paths import CORE_ROOT

SCHEMA_PATH = CORE_ROOT / "contracts" / "verdict.v2.json"
NOT_COMPARED = frozenset({"measurements", "evidence_dir", "autonomy"})  # autonomy: reported by the CLI, no decision
EVIDENCE_DIR = "evidence"
EXIT_WORKING_CLAIM = 5   # contracts/README.md "Exit codes of every core CLI": NOT success
# Sentinels the tree-hash collector uses when it has no real hash: reported
# as "cannot be compared", never as a changed input.
_UNKNOWN = frozenset({"no-marker", "unreadable-marker"})


class MalformedVerdictError(ValueError):
    """A document is not shaped like a verdict.v2: an input error, not a diff."""


class ReplayError(RuntimeError):
    """The replay cannot run: no project, or a tree that differs from what was committed."""


def _check(doc, label: str) -> dict:
    try:
        jsonschema.Draft7Validator(json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))).validate(doc)
    except jsonschema.ValidationError as exc:
        raise MalformedVerdictError(f"the {label} document is not a verdict.v2: {exc.message}") from None
    return doc


def _norm(value):
    if isinstance(value, list):
        return sorted(value, key=lambda v: json.dumps(v, sort_keys=True))
    if isinstance(value, dict):
        return {k: _norm(v) for k, v in value.items()}
    return value


def verdict_diff(recorded, fresh) -> list[str]:
    """Every decision difference between two verdict.v2 documents; empty
    means the replay reproduced. Raises MalformedVerdictError."""
    rec, new = _check(recorded, "recorded"), _check(fresh, "fresh")
    out: list[str] = []
    rc, nc = rec["cells"], new["cells"]
    for gate in sorted(set(rc) | set(nc)):
        cells = sorted(set(rc.get(gate, {})) | set(nc.get(gate, {})))
        for cell in cells:
            a, b = rc.get(gate, {}).get(cell), nc.get(gate, {}).get(cell)
            if a != b:
                out.append(f"cells {gate}/{cell}: recorded {a or 'absent'} != reproduced {b or 'absent'}")
    for field in sorted((set(rec) | set(new)) - NOT_COMPARED - {"cells"}):
        a, b = _norm(rec.get(field)), _norm(new.get(field))
        if a != b:
            out.append(f"{field}: recorded {json.dumps(a, sort_keys=True)} != reproduced "
                       f"{json.dumps(b, sort_keys=True)}")
    return out


def _names_target(value, target: str) -> bool:
    if isinstance(value, dict):
        return value.get("target") == target
    if isinstance(value, str):
        return (value == target or value.endswith("/" + target) or f"/{target}:" in value or f"/{target} " in value
                or f"__{target}." in value)
    return False


def _without_target(value, target: str):
    """`value` with every entry that names `target` removed, at every depth: a list element that is
    its cell (gate/target), its artifact file, or an object whose target it is; a mapping key that
    is the target itself."""
    if isinstance(value, list):
        return [_without_target(v, target) for v in value if not _names_target(v, target)]
    if isinstance(value, dict):
        return {k: _without_target(v, target) for k, v in value.items() if k != target}
    return value


def only_targets(verdict: dict, keep: set[str]) -> dict:
    """`verdict` with every entry of a target outside `keep` (and 'common') removed: what a replay
    narrowed to one target (--target) renders, so a whole-project verdict can be compared with it."""
    others = {t for cells in (verdict.get("cells") or {}).values() for t in cells} - set(keep) - {"common"}
    out = _without_target(verdict, "\0") if not others else verdict   # a copy either way
    for t in sorted(others):
        out = _without_target(out, t)
    if isinstance(out.get("anchors"), dict):   # prose that counts every target's cells; its lists stay
        out["anchors"] = {k: v for k, v in out["anchors"].items() if k != "changes"}
    return out


# Fresh-verdict lists in which an entry for the target being established is never acceptable.
FIRST_ON_TARGET_REFUSED = ("rejected", "skipped", "quarantined", "stale_against_freeze")


def first_on_target_diff(recorded, fresh, target: str) -> list[str]:
    """What a first replay on `target` must show (not schema-checked here: replay() checks both).

    Everything that does not depend on `target` is compared as verdict_diff compares it: the two
    verdicts with every entry naming the target removed (the target's cells, its failures and
    not_verified entries, ...), every field but the verdict line and the origin (which the target
    moves) and the fields never compared. And on the fresh side, absolutely: no artifact for the
    target rejected, skipped, quarantined or stale against the freeze, no cell of it whose budgets
    changed since the freeze, and none produced on another architecture than the declared one
    (origin.cells_off_target)."""
    rec, new = _without_target(recorded, target), _without_target(fresh, target)
    for doc in (rec, new):  # a prose summary that counts the target's cells; its lists are compared
        if isinstance(doc.get("anchors"), dict):
            doc["anchors"] = {k: v for k, v in doc["anchors"].items() if k != "changes"}
    out: list[str] = []
    rc, nc = rec.get("cells") or {}, new.get("cells") or {}
    for gate in sorted(set(rc) | set(nc)):
        for cell in sorted(set(rc.get(gate, {})) | set(nc.get(gate, {}))):
            a, b = rc.get(gate, {}).get(cell), nc.get(gate, {}).get(cell)
            if a != b:
                out.append(f"cells {gate}/{cell}: recorded {a or 'absent'} != reproduced {b or 'absent'}")
    for field in sorted((set(rec) | set(new)) - NOT_COMPARED - {"cells", "verdict", "origin"}):
        a, b = _norm(rec.get(field)), _norm(new.get(field))
        if a != b:
            out.append(f"{field}: recorded {json.dumps(a, sort_keys=True)} != reproduced "
                       f"{json.dumps(b, sort_keys=True)}")
    for field in FIRST_ON_TARGET_REFUSED:
        named = [v for v in (fresh.get(field) or []) if _names_target(v, target)]
        if named:
            out.append(f"first on target: {field} names {target}: {json.dumps(named, sort_keys=True)}")
    changed = [v for v in ((fresh.get("budgets") or {}).get("changed_since_freeze") or []) if _names_target(v, target)]
    if changed:
        out.append(f"first on target: budgets changed since the freeze for {json.dumps(changed)}")
    off = [v for v in ((fresh.get("origin") or {}).get("cells_off_target") or []) if _names_target(v, target)]
    if off:
        out.append(f"first on target: produced on another architecture than {target}'s: {json.dumps(off)}")
    return out


def measurement_diff(recorded, fresh) -> list[str]:
    """The re-measurement beside the recorded one: every gate/cell whose
    measurements differ, both values shown. Reported, never a decision: a
    replay is the independent re-measurement, and leaving it out silently
    would hide exactly what is to be seen. Raises MalformedVerdictError."""
    rec, new = _check(recorded, "recorded"), _check(fresh, "fresh")
    a, b = rec.get("measurements", {}), new.get("measurements", {})
    out = []
    for cell in sorted(set(a) | set(b)):
        if a.get(cell) != b.get(cell):
            out.append(f"{cell}: recorded {json.dumps(a.get(cell), sort_keys=True)} "
                       f"re-measured {json.dumps(b.get(cell), sort_keys=True)}")
    return out


def _parse_time(value) -> _dt.datetime | None:
    if not isinstance(value, str):
        return None
    try:
        t = _dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo is not None else None


def split_regenerated(artifacts: list[tuple[str, dict]], start: str, *, end: str | None = None,
                      committed: dict[str, dict] | None = None) -> tuple[list[tuple[str, dict]], list[str]]:
    """(regenerated, names NOT regenerated). An artifact counts only when its
    timestamp lies within the replay, at or after `start` and not after
    `end` (default: now); an older, a later or an unreadable one was not
    written by this replay and is never counted. A timestamp is the
    artifact's own claim, so with `committed` (name -> the committed
    artifact) an artifact identical to the committed one is not regenerated
    either, whatever it claims.

    This filter is NECESSARY, not SUFFICIENT: a committed artifact copied
    with only its timestamp changed passes it, and it cannot be told apart by
    content, because a deterministic gate replayed honestly writes exactly
    that. The binding that cannot be faked belongs to the replay itself
    (A11b): an artifact counts only when a gate invocation of THIS replay
    named its path (the gate contract prints it as the last line of stdout)
    and carries the replay's nonce."""
    begin = _parse_time(start)
    if begin is None:
        raise ValueError(f"the replay start {start!r} is not an RFC 3339 time with a zone")
    finish = _parse_time(end) if end is not None else _dt.datetime.now(_dt.timezone.utc)
    if finish is None:
        raise ValueError(f"the replay end {end!r} is not an RFC 3339 time with a zone")
    fresh, stale = [], []
    for name, art in artifacts:
        t = _parse_time(art.get("timestamp") if isinstance(art, dict) else None)
        same_as_committed = committed is not None and committed.get(name) == art
        if t is not None and begin <= t <= finish and not same_as_committed:
            fresh.append((name, art))
        else:
            stale.append(name)
    return fresh, stale


def committed_evidence(root: Path, rev: str = "HEAD") -> list[tuple[str, dict]]:
    """(file name, artifact) of every <root>/evidence/*.json as git holds it
    at `rev`: the committed state, never the working copy a replay writes.

    Names are read NUL-separated (git ls-tree -z), so no name is lost to
    git's quoting of non-ASCII bytes or newlines, and git runs through
    core.gitenv. An entry ending in .json that is not a regular blob (a
    symlink, a subtree, a gitlink) is refused, never skipped: a recorded
    artifact missing without a word would let the comparison say "same"."""
    from core import gitenv
    root = Path(root)
    listing = gitenv.run(root, "ls-tree", "-z", f"{rev}:{EVIDENCE_DIR}")
    if listing.returncode != 0:
        raise ValueError(f"no committed {EVIDENCE_DIR}/ at {rev} in {root}")
    out = []
    for entry in sorted(filter(None, listing.stdout.split("\0"))):
        meta, name = entry.split("\t", 1)
        mode, kind, _oid = meta.split()
        if not name.endswith(".json"):
            continue
        if kind != "blob" or mode not in ("100644", "100755"):
            raise ValueError(f"{EVIDENCE_DIR}/{name} at {rev} is a {kind} of mode {mode}, not a regular "
                             f"file; refused")
        data = gitenv.read_blob(root, rev, f"{EVIDENCE_DIR}/{name}")
        if data is None:
            raise ValueError(f"{EVIDENCE_DIR}/{name} cannot be read at {rev}")
        try:
            out.append((name, json.loads(data.decode("utf-8"))))
        except (UnicodeDecodeError, ValueError) as exc:
            raise ValueError(f"{EVIDENCE_DIR}/{name} at {rev} is not JSON ({exc})") from None
    return sorted(out, key=lambda item: item[0])


def tree_diff(recorded: dict[str, str], fresh: dict[str, str]) -> list[str]:
    """Per-component tree-hash differences, each naming the component, in
    both directions."""
    out: list[str] = []
    for name in sorted(set(recorded) | set(fresh)):
        a, b = recorded.get(name), fresh.get(name)
        if a is None:
            out.append(f"{name}: not in the recorded run, tree_hash {b}")
        elif b is None:
            out.append(f"{name}: recorded tree_hash {a}, absent from the replay")
        elif a in _UNKNOWN or b in _UNKNOWN:
            out.append(f"{name}: cannot be compared (recorded {a}, replay {b}): an incomplete "
                       f"baseline, not a changed input")
        elif a != b:
            out.append(f"{name}: tree_hash {a} -> {b}; a tree is the pinned commit plus the "
                       f"ordered patch series, so an input outside the pins and patches changed")
    return out


def _what(verdict: str | None, failures: int | None) -> str:
    if verdict is None:
        return ""
    return f": {verdict}" + (f" ({failures} failure(s))" if failures else "")


def summarise(verdict_problems: list[str], tree_problems: list[str],
              not_regenerated: list[str] = (), *, verdict: str | None = None,
              failures: int | None = None) -> tuple[str, str]:
    """('pass'|'fail', message). Artifacts not regenerated first, then tree
    differences (a changed tree explains a changed verdict), then the
    verdict."""
    if not_regenerated:
        return "fail", ("not regenerated by the replay, so not counted: " + ", ".join(not_regenerated))
    if tree_problems:
        return "fail", "the re-materialised trees differ from the recorded run: " + "; ".join(tree_problems)
    if verdict_problems:
        return "fail", ("the trees are identical but the verdict changed: something outside pins, "
                        "patches and the frozen reference influenced a decision: " + "; ".join(verdict_problems))
    return "pass", f"the verdict reproduced exactly, from identical trees{_what(verdict, failures)}"


# ------------------------------------------------------------------ replay

def _cells(project, target: str | None) -> list[tuple[str, str, str]]:
    """(gate, scope, target) of every required cell, in ladder order; `target` restricts per_target ones."""
    out = []
    for layer in project.layers:
        for gate in layer.gates:
            if not gate.required:
                continue
            if gate.scope == "common":
                out.append((gate.id, gate.scope, "common"))
            else:
                out += [(gate.id, gate.scope, t) for t in project.targets if target in (None, t)]
    return out


def _optional_cells(project, target: str | None) -> list[tuple[str, str, str]]:
    return [(g.id, g.scope, t) for layer in project.layers for g in layer.gates if not g.required
            for t in (["common"] if g.scope == "common" else [x for x in project.targets if target in (None, x)])]


def _dirty(root: Path) -> list[str]:
    """Everything outside evidence/ and work/ that is not HEAD's: changed, untracked, or IGNORED (an
    ignored file -- a planted .pyc, say -- can steer a gate as well as a tracked one). A credential
    file the project ignores is the one exception: it is data a gate may need, never committed.
    work/ and evidence/ are the run's own: git reports an ignored work/ as one entry even past the
    pathspec, so they are skipped by name. A working project's launcher runs leave nothing else:
    bin/aec writes no bytecode (and reads none) in the core it runs."""
    from core import gitenv
    proc = gitenv.run(root, "status", "--porcelain", "-z", "--untracked-files=all", "--ignored=matching",
                      "--", ".", f":(exclude){EVIDENCE_DIR}", ":(exclude)work")
    if proc.returncode != 0:
        raise ReplayError(f"git status failed in {root}: the recorded state cannot be known")
    out = []
    for entry in proc.stdout.split("\0"):
        if not entry:
            continue
        state, path = entry[:2], entry[3:]
        target = root / path
        if path.split("/", 1)[0] in ("work", EVIDENCE_DIR) and not (root / path.split("/", 1)[0]).is_symlink():
            continue  # the run's own directories (excluded above; an ignored directory entry slips past)
        if state == "!!" and path == ".env" and target.is_file() and not target.is_symlink():
            continue  # the project root's own .env, a regular file: nothing else by any such name
        out.append(path)
    return out


_PR_SET_CHILD_SUBREAPER = 36


def _become_subreaper() -> bool:
    """Make this process the reaper of every orphan below it (Linux prctl), so a process that leaves
    a gate's session is still ours to find and end. False where that cannot be had."""
    import ctypes
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        return libc.prctl(_PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0) == 0
    except (OSError, AttributeError):
        return False


def _children() -> list[int]:
    me, out = os.getpid(), []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:  # an entry that went mid-scan (failed or short read) is a process that is gone
            stat = (entry / "stat").read_bytes().decode("utf-8", "replace")  # comm is any bytes a process chose
            fields = stat[stat.rindex(")") + 2:].split()
            if int(fields[1]) == me:
                out.append(int(entry.name))
        except (OSError, ValueError, IndexError):
            continue
    return out


def _end_descendants(spared: set[int]) -> None:
    """Kill and reap every child of this process not in `spared`, until none is left: as each dies,
    its own children are re-parented here (we are their subreaper) and are killed in turn."""
    import signal
    import time
    for _ in range(200):
        left = [pid for pid in _children() if pid not in spared]
        if not left:
            return
        for pid in left:
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        for pid in left:
            try:
                os.waitpid(pid, 0)
            except ChildProcessError:
                pass
        time.sleep(0.01)
    raise ReplayError("a process a gate started could not be ended: the next cell would share the machine with it")


def _nonce_fd(nonce: str) -> int:
    """A readable fd that holds `nonce` and nothing else: the channel a gate is handed it on."""
    r, w = os.pipe()
    try:
        os.write(w, nonce.encode("ascii"))
    finally:
        os.close(w)
    return r


def _run_gate(argv, *, cwd, env, pass_fds=()):
    """One gate, in a session of its own; when it exits, everything it started is killed with it, so
    nothing a project adapter left running outlives the cell (and reads the next cell's nonce)."""
    import signal
    import tempfile
    # Output goes to files, not pipes: a left-over process holding a pipe would keep a reader
    # waiting until it chose to exit, and the group would be killed too late.
    reaping = _become_subreaper()
    spared = set(_children())
    with tempfile.TemporaryFile("w+") as out, tempfile.TemporaryFile("w+") as err:
        proc = subprocess.Popen(argv, cwd=cwd, env=env, stdout=out, stderr=err, text=True,
                                start_new_session=True, pass_fds=tuple(pass_fds))
        try:
            proc.wait()
        finally:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
            if reaping:
                _end_descendants(spared)
        out.seek(0)
        err.seek(0)
        return subprocess.CompletedProcess(argv, proc.returncode, out.read(), err.read())


def _bound(root: Path, gate: str, target: str, proc, nonce: str) -> tuple[dict | None, str]:
    """The artifact this gate run made, or None and why not."""
    lines = (proc.stdout or "").strip().splitlines()
    if not lines:
        return None, "the gate printed no artifact path"
    own = root / EVIDENCE_DIR / f"{gate}__{target}.json"
    printed = Path(lines[-1].strip())
    printed = Path(os.path.abspath(printed if printed.is_absolute() else root / printed))
    # The very path, as printed: no link anywhere on it, neither the file nor a directory above it.
    if printed != own or own.is_symlink() or (root / EVIDENCE_DIR).is_symlink():
        return None, f"the gate printed {lines[-1].strip()!r}, not this cell's {EVIDENCE_DIR}/{own.name}"
    try:
        doc = json.loads(own.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return None, f"{own.name} cannot be read ({type(exc).__name__})"
    if not isinstance(doc, dict) or doc.get("gate") != gate or doc.get("target") != target:
        return None, f"{own.name} does not name this cell"
    payload = doc.get("payload") if isinstance(doc.get("payload"), dict) else {}
    if payload.get("run_nonce") != nonce:
        return None, f"{own.name} does not carry this replay's nonce: not written by this replay"
    return doc, ""


def _wipe_work(root: Path) -> None:
    """Empty <root>/work: inside the project only, never through a link, never a mount point."""
    import shutil
    work = root / "work"
    if work.is_symlink():
        raise ReplayError(f"{work} is a link: the replay wipes the project's own work/ only, never through a link")
    if not work.exists():
        return
    if not work.is_dir() or os.path.ismount(work):
        raise ReplayError(f"{work} is not the project's own work/ directory (a file or a mount point): not wiped")
    for here, dirs, _files in os.walk(work):  # links are not followed: a link is removed, never entered
        for d in dirs:
            if os.path.ismount(os.path.join(here, d)):
                raise ReplayError(f"{os.path.join(here, d)} is a mount point inside work/: nothing is wiped")
    shutil.rmtree(work)


def replay(root, *, target: str | None = None, targets_dir: Path | None = None, gpu_approved: bool = False,
           cpu_only: bool = False, scratch: bool = False, keep_work: bool = False, resolve=None,
           run=_run_gate, first_on_target: bool = False,
           common_card: str | None = None) -> dict:
    """Re-run every required gate, render the fresh verdict, compare it with the committed one (module doc).

    `cpu_only` means what the controller's --cpu-only means: every gate started is handed
    --cpu-only, and a gate that cannot run CPU-only (core.loop.gates.runs_cpu_only: preflight, an
    adapter gate whose module does not apply cpu_only_env) is never started - its cell stays not
    verified, named in `not_run_cpu_only`. A CPU-only verdict so reproduces; a recorded green cell
    of such a gate is a difference. `first_on_target` establishes `target` (module doc)."""
    import dataclasses
    import secrets

    from core import verdict as V
    from core.evidence.write import NONCE_FD_ENV
    from core.loop import gates as G
    from core.project import load_project
    from core.tree import project_recipe_hash

    from core.paths import refuse_nested, scratch_of

    root = refuse_nested(Path(root).resolve())
    outer = scratch_of(root)
    if outer is not None and not scratch:
        raise ReplayError(f"{root} is a scratch copy under {outer}/work, and its replay is not that project's; "
                          f"pass --scratch to replay it as a scratch copy")
    project = load_project(root, targets_dir=targets_dir)
    if target is not None:
        if target not in project.targets:
            raise ReplayError(f"target {target!r} is not one of the project's ({', '.join(project.targets)})")
        project = dataclasses.replace(project, targets=(target,))
    dirty = _dirty(root)
    if dirty:
        raise ReplayError("the project differs from what was committed outside evidence/ and work/, so the "
                          "recorded verdict is not this tree's: " + ", ".join(sorted(dirty)))
    resolve = resolve or (lambda gate, scope: G.entry_point(gate, scope=scope))
    recipe = project_recipe_hash(project, root)
    allow, source = V.read_allowance(root)
    allow = frozenset(t for t in allow if t in project.targets)
    keep = set(project.targets) | {"common"}

    def render(artifacts: list[dict]) -> dict:
        problems = V.check_freeze(root)
        verified = V.verified_freeze_artifact(root, problems)
        return V.render_verdict([a for a in artifacts if a.get("target") in keep], project, recipe_hash=recipe,
                                allow_not_verified=allow, allowance_source=source,
                                freeze_problems=problems, verified_freeze=verified)

    committed = committed_evidence(root)
    if first_on_target:
        if target is None:
            raise ReplayError("--first-on-target establishes ONE named target: pass --target")
        named = sorted(n for n, d in committed if isinstance(d, dict) and d.get("target") == target)
        if named:
            raise ReplayError(f"the committed evidence already holds {len(named)} artifact(s) for {target} "
                              f"({', '.join(named[:5])}): {target} was verified before, and the plain replay "
                              f"is the one that compares")
    recorded = render([doc for _, doc in committed])
    if not keep_work:
        _wipe_work(root)  # nothing a development host left in work/ may feed a gate
    fresh_docs, ran = [], []
    lists = {"not_regenerated": [], "not_replayable": [], "optional": [], "not_run_cpu_only": []}
    required = _cells(project, target)
    # The GPU question, as the controller asks it (core.loop.gpu_series): on a shared machine
    # a device gate runs only under --gpu-approved or an approved series; otherwise replay
    # stops before it and hands the reserved question to the human (exit 20).
    # machine.shared from the scope the freeze recorded; a scope changed since the freeze refuses
    # every device gate by name, as the controller does (core.loop.gpu_series.device_policy).
    from core.loop import gpu_series as S
    shared, scope_refusal = S.device_policy(root)
    active: dict = {}
    for gate, scope, cell_target in required + _optional_cells(project, target):
        if gate == "reference_freeze":
            continue  # re-verified, never re-run: the freeze is the person's
        # An optional cell (the timing gate, say) never decides the verdict: what stops it is reported apart.
        where = lambda kind: lists[kind] if (gate, scope, cell_target) in required else lists["optional"]  # noqa: E731
        try:
            entry = resolve(gate, scope)
        except G.GatesError as exc:
            where("not_replayable").append([[gate, cell_target], f"not replayable: {exc}"])
            continue
        if cpu_only and not G.runs_cpu_only(gate):
            lists["not_run_cpu_only"].append([[gate, cell_target], f"not run: gate {gate} cannot run CPU-only "
                                                                    f"(it touches the device)"])
            continue
        approved = gpu_approved
        if scope_refusal and G.touches_device(gate, cpu_only=cpu_only):
            where("not_replayable").append([[gate, cell_target], f"refused, reason_code {scope_refusal}"])
            continue
        if shared and not gpu_approved and G.touches_device(gate, cpu_only=cpu_only):
            # A common cell is judged against the series of the card it runs on, as in the controller.
            card, unnamed = S.card_target(cell_target, project.targets, common_card)
            device_gates = [] if card is None else S.card_gates(
                ((g, t) for g, _, t in required + _optional_cells(project, target)), card,
                lambda g, _t: G.touches_device(g, cpu_only=cpu_only), targets=project.targets,
                common_card=common_card)
            why, note = (unnamed, "") if card is None else S.cover(
                root, target=card, gate_id=gate, device_gates=device_gates, recipe_hash=recipe,
                targets_dir=targets_dir, active=active)
            if why is not None:
                return {"gpu_question": {"action": "judgement", "gate": gate, "target": card or cell_target,
                                         "class": None,
                                         "artifact": None, "question": S.QUESTION}, "gpu_why": why,
                        "device_gates": device_gates, "ran": ran, "recorded": recorded, "fresh": None,
                        "clean_replay": not keep_work, "differences": [], "measurements": [],
                        "not_regenerated": [], "not_replayable": [], "optional": [], "cpu_only": cpu_only,
                        "not_run_cpu_only": lists["not_run_cpu_only"]}
            if note:
                print(f"reproduce replay: {note}", file=sys.stderr)
            approved = True
        env = {k: v for k, v in os.environ.items() if k != NONCE_FD_ENV}
        if scope == "common" and G.touches_device(gate, cpu_only=cpu_only):
            # As the controller: a common device gate runs confined to exactly its card, by UUID,
            # or not at all (core.loop.gpu_series.common_mask_env) - approved or not, since a
            # dedicated host (shared: false) asks no approval and has more than one card to land on.
            card, unnamed = S.card_target("common", project.targets, common_card)
            try:
                if card is None:
                    raise ValueError(unnamed)
                env = S.common_mask_env(S.common_card_uuid(active, card, targets_dir), env)
            except ValueError as exc:
                where("not_replayable").append([[gate, cell_target], f"refused: the common gate cannot be masked "
                                                                     f"to one card ({exc}); never run unmasked"])
                continue
        argv = G.child_argv(entry, cell_target, root, targets_dir=targets_dir, gpu_approved=approved,
                            cpu_only=cpu_only)
        nonce = secrets.token_hex(16)  # one per cell: a cell that learns its own forges no other
        fd = _nonce_fd(nonce)
        try:
            proc = run(argv, cwd=root, env={**env, NONCE_FD_ENV: str(fd)}, pass_fds=(fd,))
        finally:
            os.close(fd)
        ran.append([gate, cell_target])
        doc, why = _bound(root, gate, cell_target, proc, nonce)
        if doc is None:
            where("not_regenerated").append([[gate, cell_target], f"not regenerated: {why}"])
        else:
            fresh_docs.append(doc)
    # reference_freeze is re-verified, never re-run: its cell is the committed freeze artifact that
    # the re-verification (check_freeze) accepts, exactly what the verdict CLI and the controller read.
    # Without it the fresh verdict had no artifact for the cell and could never reproduce it green.
    freeze_doc = V.verified_freeze_artifact(root, V.check_freeze(root))
    if freeze_doc is not None:
        fresh_docs.append(freeze_doc)
    fresh = render(fresh_docs)
    if outer is not None:
        recorded["scratch_of"] = fresh["scratch_of"] = str(outer)
    extra = {}
    if first_on_target:
        _check(recorded, "recorded")
        _check(fresh, "fresh")
        own = sorted({g for g, _, t in required if t == target})
        cells = {g: (fresh.get("cells") or {}).get(g, {}).get(target, "absent") for g in own}
        differences = first_on_target_diff(recorded, fresh, target) + [
            f"first on target: {g}/{target} is {state}, not green" for g, state in sorted(cells.items())
            if state != "green"]
        extra["first_on_target"] = {"target": target, "cells": cells,
                                    "origin": (fresh.get("origin") or {}).get("kind")}
    else:
        differences = verdict_diff(recorded, fresh)
    return {**extra, "ran": ran, "recorded": recorded, "fresh": fresh, "clean_replay": not keep_work,
            "differences": differences, "measurements": measurement_diff(recorded, fresh),
            "not_regenerated": lists["not_regenerated"], "not_replayable": lists["not_replayable"],
            "optional": lists["optional"], "cpu_only": cpu_only, "not_run_cpu_only": lists["not_run_cpu_only"]}


def replay_exit(report: dict) -> int:
    """0 only when the verdict reproduced and every required cell was replayed and regenerated;
    20 when it stopped before a device gate for the human's GPU approval."""
    if report.get("gpu_question"):
        return 20
    return 1 if report["differences"] or report["not_regenerated"] or report["not_replayable"] else 0


def _replay_main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="python3.10 -I CORE/bin/aec core.reproduce replay",
                                 description="re-run every gate and compare the fresh verdict with the committed one")
    ap.add_argument("--root", type=Path, default=None)
    ap.add_argument("--target", default=None)
    ap.add_argument("--targets-dir", type=Path, default=None)
    ap.add_argument("--gpu-approved", action="store_true")
    ap.add_argument("--cpu-only", action="store_true",
                    help="as the controller's: every gate runs CPU-only, and one that cannot is not started "
                         "(its cell stays not verified)")
    ap.add_argument("--scratch", action="store_true",
                    help="replay a scratch copy under another project's work/; its verdicts say so")
    ap.add_argument("--keep-work", action="store_true",
                    help="do not wipe work/ first (debugging): the result is not a clean replay")
    ap.add_argument("--first-on-target", action="store_true",
                    help="establish --target, which no committed evidence names yet (the first remote pass)")
    ap.add_argument("--common-card", default=None,
                    help="as the controller's: the target whose card the common gates run on (several targets)")
    args = ap.parse_args(argv)
    from core.paths import ProjectNotFoundError, project_root
    from core.project import ProjectError
    try:
        root = args.root if args.root is not None else project_root()
        rep = replay(root, target=args.target, targets_dir=args.targets_dir, gpu_approved=args.gpu_approved,
                     cpu_only=args.cpu_only, scratch=args.scratch, keep_work=args.keep_work,
                     first_on_target=args.first_on_target, common_card=args.common_card)
    except (ReplayError, ProjectNotFoundError, ProjectError, OSError, ValueError) as exc:
        print(f"reproduce replay: CANNOT RUN -- {exc}", file=sys.stderr)
        return 2
    if "gpu_question" in rep:
        # As the controller: stop before the device gate, the reserved question to the human.
        from core.loop import gpu_series as S
        from core.paths import CORE_ROOT
        q = rep["gpu_question"]
        print(f"reproduce replay: {q['gate']}/{q['target']}: the GPU series stops -- {rep['gpu_why']}. "
              + S.ask_text(q["target"], rep["device_gates"], freeze=S.freeze_commit(root),
                           aec=str(Path(CORE_ROOT) / "bin" / "aec")), file=sys.stderr)
        print(json.dumps(q, sort_keys=True))
        return 20
    for line in rep["differences"]:
        print(line)
    for (gate, cell), why in rep["not_regenerated"] + rep["not_replayable"]:
        print(f"{gate}/{cell}: {why}")
    for (gate, cell), why in rep["not_run_cpu_only"]:
        print(f"CPU-only, not verified: {gate}/{cell}: {why}")
    for (gate, cell), why in rep["optional"]:
        print(f"optional, never a decision: {gate}/{cell}: {why}")
    if rep["measurements"]:
        print(f"measurements differ (reported, never a decision; {len(rep['measurements'])} cell(s)):")
        for line in rep["measurements"]:
            print(f"  {line}")
    code = replay_exit(rep)
    fresh = rep["fresh"]
    if fresh.get("scratch_of"):
        print(f"reproduce replay: scratch copy under {fresh['scratch_of']} - not that project's result",
              file=sys.stderr)
    if not rep["clean_replay"]:
        print("reproduce replay: NOT a clean replay (--keep-work: work/ was not wiped)", file=sys.stderr)
    if code:
        print(f"reproduce replay: did NOT reproduce ({len(rep['differences'])} difference(s), "
              f"{len(rep['not_regenerated'])} not regenerated, {len(rep['not_replayable'])} not replayable)",
              file=sys.stderr)
    elif rep.get("first_on_target"):
        fot = rep["first_on_target"]
        print(f"reproduce replay: target {fot['target']} ESTABLISHED (first on target): every required cell green "
              f"({', '.join(sorted(fot['cells']))}), the common cells and the recipe reproduced")
    else:
        print(f"reproduce replay: the verdict reproduced{_what(fresh['verdict'], len(fresh['failures']))}")
    return code


def main(argv: list[str]) -> int:
    if argv and argv[0] == "replay":
        return _replay_main(argv[1:])
    parser = argparse.ArgumentParser(prog="python3.10 -I CORE/bin/aec core.reproduce",
                                     description="compare a replay's verdict with the recorded one")
    sub = parser.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("compare")
    c.add_argument("recorded", type=Path)
    c.add_argument("fresh", type=Path)
    c.add_argument("--scratch", action="store_true",
                   help="the verdicts are of a scratch copy under another project's work/ (audit M8d); "
                        "without it such verdicts are refused, so their agreement is never read as the project's")
    args = parser.parse_args(argv)
    try:
        docs = [json.loads(p.read_text(encoding="utf-8")) for p in (args.recorded, args.fresh)]
        outers = sorted({str(d.get("scratch_of")) for d in docs if isinstance(d, dict) and d.get("scratch_of")})
        if outers and not args.scratch:
            print(f"reproduce: REFUSED -- a verdict of a scratch copy under {', '.join(outers)} is not that "
                  f"project's verdict; pass --scratch to compare scratch copies", file=sys.stderr)
            return 2
        if outers:
            print(f"reproduce: scratch copy under {', '.join(outers)} - not that project's result", file=sys.stderr)
        diff = verdict_diff(*docs)
        measured = measurement_diff(*docs)
    except (OSError, ValueError) as exc:
        print(f"reproduce: unreadable: {exc}", file=sys.stderr)
        return 2
    for line in diff:
        print(line)
    if measured:
        print(f"measurements differ (reported, never a decision; {len(measured)} cell(s)):")
        for line in measured:
            print(f"  {line}")
    if diff:
        print(f"reproduce: the verdict did NOT reproduce ({len(diff)} difference(s))", file=sys.stderr)
        return 1
    rec = docs[0]
    print(f"reproduce: the verdict reproduced{_what(rec['verdict'], len(rec['failures']))}")
    if rec["verdict"] in ("pass", "pass_partial"):
        kinds = sorted({(d.get("origin") or {}).get("kind", "unknown") for d in docs})
        if kinds != ["target"]:
            # owner's decision of 2026-11-18: a pass that reproduced off the declared target is
            # still a working claim (exit 5, NOT success), never the project's result
            print(f"reproduce: a working claim -- origin {', '.join(kinds)}, not the declared target; "
                  f"reproduce on the declared target", file=sys.stderr)
            return EXIT_WORKING_CLAIM
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
