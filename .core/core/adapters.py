"""Run a project's adapters, read their documents, and decide -- in the core.

An enablement project declares four adapter executables in project.yaml
(`Project.adapters`, each an argv list). The core runs one with its arguments
plus `--out FILE`, then reads exactly one JSON document from FILE and checks it
against its contract under contracts/ (`test_run.v1`, `reference_compare.v1`,
`provenance_report.v1`). The `build` contract writes no document: exit 0 is
its whole answer.

Nothing an adapter does can become a pass by accident. The run is wrapped the
way a job wrapper must be:

  * the argv runs directly, never through a shell;
  * a stale document at FILE is removed before the run, so a file left by an
    earlier run is never read as this run's result;
  * every run has a finite timeout (DEFAULT_TIMEOUT unless the caller passes
    one), so a hung adapter ends as an AdapterError;
  * an adapter that cannot be executed, times out, dies by a signal, exits
    non-zero (2 is the contract's "could not run"), or exits 0 having written
    nothing, an empty file, non-JSON (NaN and Infinity included), or a
    document that breaks its contract, raises AdapterError -- the exit 2 path
    of every gate. Its payload keeps the adapter's own stderr, from the end;
  * failure_artifact() turns any AdapterError into one schema-valid evidence
    artifact (class harness, status fail), so a failed run is recorded, never
    lost.

The adapter reports; the core decides (judge()):

  * test_run.v1 is green iff at least one test executed, at least one passed,
    and none failed, errored or failed in any repeat (flaky);
  * reference_compare.v1 is green iff the metrics list is non-empty, every
    metric says ok, and the core's own recomputation agrees for each:
    |measured - reference| <= tolerance (abs) or <= tolerance * |reference|
    (rel). A metric claiming ok outside tolerance is red;
  * provenance_report.v1 is only validated here; the provenance gate decides.

CLI:

    python3.10 -I bin/aec core.adapters judge SCHEMA FILE

Exit 0 GREEN (or VALID for a provenance report), 1 RED, 2 INVALID or usage.
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import os
import math
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import jsonschema

from core.messages import schema_problem

from core.paths import CORE_ROOT, project_root

CONTRACTS_DIR = CORE_ROOT / "contracts"
TEST_RUN = "test_run.v1"
REFERENCE_COMPARE = "reference_compare.v1"
PROVENANCE_REPORT = "provenance_report.v1"
SCHEMAS = (TEST_RUN, REFERENCE_COMPARE, PROVENANCE_REPORT)
EXIT_COULD_NOT_RUN = 2

# The adapter's stderr is kept from the END: that is where the traceback and
# the last error line are.
STDERR_TAIL = 4000

# A run given no timeout still ends: a hung adapter must never block a gate for
# ever. Two hours covers a repeated full suite; a gate that needs longer passes
# its own `timeout`. Read at call time, so the value can be changed in one place.
DEFAULT_TIMEOUT = 2 * 60 * 60


class AdapterError(RuntimeError):
    """An adapter produced no usable document. Every gate maps it to exit 2.

    `payload` is JSON-serialisable and is what failure_artifact() records.
    """

    def __init__(self, message: str, **payload: Any):
        super().__init__(message)
        self.payload = {"reason": message, **payload}


@dataclass(frozen=True)
class Judgement:
    green: bool
    problems: tuple[str, ...] = field(default_factory=tuple)


def _tail(text: str, limit: int = STDERR_TAIL) -> str:
    text = (text or "").strip()
    return text if len(text) <= limit else "...[truncated]...\n" + text[-limit:]


def _reject_constant(name: str):
    raise ValueError(f"{name} is not a JSON number")


def loads(text: str) -> Any:
    """Strict JSON: NaN, Infinity and -Infinity are refused, not read as numbers."""
    return json.loads(text, parse_constant=_reject_constant)


def load_schema(schema: str) -> dict:
    if schema not in SCHEMAS:
        raise AdapterError(f"unknown contract {schema!r}; known: {', '.join(SCHEMAS)}")
    return json.loads((CONTRACTS_DIR / f"{schema}.json").read_text())


def _path(parts) -> str:
    out = ""
    for p in parts:
        out += f"[{p}]" if isinstance(p, int) else (f".{p}" if out else str(p))
    return out or "(document)"


def _duplicates(values) -> list:
    seen, dup = set(), []
    for v in values:
        if v in seen and v not in dup:
            dup.append(v)
        seen.add(v)
    return dup


def validate_document(schema: str, doc: Any) -> None:
    """Raise AdapterError unless `doc` honours contract `schema`, shape and sense."""
    validator = jsonschema.Draft7Validator(load_schema(schema))
    errors = sorted(validator.iter_errors(doc), key=lambda e: [str(p) for p in e.absolute_path])
    if errors:
        shown = "; ".join(f"{_path(e.absolute_path)}: {schema_problem(e)}" for e in errors[:5])
        more = f" (+{len(errors) - 5} more)" if len(errors) > 5 else ""
        raise AdapterError(f"document breaks {schema}: {shown}{more}", contract=schema)

    problems: list[str] = []
    if schema == TEST_RUN:
        tests = doc["tests"]
        ran = sum(1 for t in tests if t["outcome"] in ("passed", "failed", "error"))
        if doc["executed"] != ran:
            problems.append(f"executed is {doc['executed']} but {ran} listed test(s) ran")
        for dup in _duplicates(t["id"] for t in tests):
            problems.append(f"test id {dup!r} appears more than once")
        for t in tests:
            if t["repeats_failed"] > doc["repeats"]:
                problems.append(f"test {t['id']!r}: repeats_failed {t['repeats_failed']} "
                                f"exceeds repeats {doc['repeats']}")
    elif schema == REFERENCE_COMPARE:
        for dup in _duplicates(m["name"] for m in doc["metrics"]):
            problems.append(f"metric {dup!r} appears more than once")
        for m in doc["metrics"]:
            for key in ("measured", "reference", "tolerance"):
                if not math.isfinite(m[key]):
                    problems.append(f"metric {m['name']!r}: {key} is not finite")
    elif schema == PROVENANCE_REPORT:
        for dup in _duplicates(m["name"] for m in doc["markers"]):
            problems.append(f"marker {dup!r} appears more than once")
    if problems:
        raise AdapterError(f"document breaks {schema}: " + "; ".join(problems), contract=schema)


def within_tolerance(metric: dict) -> bool:
    """The core's own recomputation; the adapter's `ok` plays no part."""
    deviation = abs(metric["measured"] - metric["reference"])
    bound = metric["tolerance"] if metric["kind"] == "abs" else metric["tolerance"] * abs(metric["reference"])
    return deviation <= bound


def judge(schema: str, doc: Any) -> Judgement:
    """Validate, then decide. Raises AdapterError on an invalid document.

    For provenance_report.v1 the document is only validated (green=True means
    "valid"); the provenance gate makes the decision.
    """
    validate_document(schema, doc)
    problems: list[str] = []
    if schema == TEST_RUN:
        tests = doc["tests"]
        if doc["executed"] == 0:
            problems.append("no test executed")
        if not any(t["outcome"] == "passed" for t in tests):
            problems.append("no test passed")
        for t in tests:
            if t["outcome"] in ("failed", "error"):
                problems.append(f"{t['id']}: {t['outcome']}")
            elif t["repeats_failed"] > 0:
                problems.append(f"{t['id']}: failed in {t['repeats_failed']} of {doc['repeats']} repeats")
    elif schema == REFERENCE_COMPARE:
        if not doc["metrics"]:
            problems.append("no metrics: nothing was compared")
        for m in doc["metrics"]:
            inside = within_tolerance(m)
            if not m["ok"]:
                problems.append(f"{m['name']}: the adapter reports not ok")
            if not inside:
                problems.append(f"{m['name']}: measured {m['measured']!r} vs reference {m['reference']!r} "
                                f"is outside {m['kind']} tolerance {m['tolerance']!r} "
                                f"(core recomputation{'; the adapter claimed ok' if m['ok'] else ''})")
    return Judgement(green=not problems, problems=tuple(problems))


# Process groups this process started for wrapped runs, still running: a gate
# that is itself told to stop (SIGTERM) forwards it to them (stop_own_groups),
# so a timeout of the caller reaches the wrapper and, through it, the command.
OWN_GROUPS: set[int] = set()


def stop_own_groups(grace: float = 10.0) -> None:
    """TERM every group this process started for a wrapped run, wait, then KILL what is left."""
    import os
    import signal
    import time
    for pgid in list(OWN_GROUPS):
        try:
            os.killpg(pgid, signal.SIGTERM)
        except ProcessLookupError:
            OWN_GROUPS.discard(pgid)
    deadline = time.monotonic() + grace
    while OWN_GROUPS and time.monotonic() < deadline:
        for pgid in list(OWN_GROUPS):
            try:  # the leader is our child: reap it, or its zombie keeps the group "alive"
                os.waitpid(pgid, os.WNOHANG)
            except ChildProcessError:
                pass
            try:
                os.killpg(pgid, 0)
            except ProcessLookupError:
                OWN_GROUPS.discard(pgid)
        time.sleep(0.05)
    for pgid in list(OWN_GROUPS):
        try:
            os.killpg(pgid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        OWN_GROUPS.discard(pgid)


def become_subreaper() -> bool:
    """PR_SET_CHILD_SUBREAPER: a descendant whose parent dies is reparented to this process, not
    to init, so stop_descendants still finds it by parentage. False where it cannot be set."""
    try:
        import ctypes
        libc = ctypes.CDLL(None, use_errno=True)
        return libc.prctl(36, 1, 0, 0, 0) == 0   # PR_SET_CHILD_SUBREAPER
    except (OSError, AttributeError):
        return False


def descendants() -> dict[int, str]:
    """{pid: name} of every live descendant of this process, by parentage (/proc): a process that
    left its group, or its session, is still found while its ancestry leads here."""
    import os
    parent, names = {}, {}
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:  # an entry that went mid-scan (failed or short read) is a process that is gone
            stat = (entry / "stat").read_bytes().decode("utf-8", "replace")  # comm is any bytes a process chose
            name = stat[stat.index("(") + 1:stat.rindex(")")]
            fields = stat[stat.rindex(")") + 2:].split()
            if fields[0] == "Z":
                continue
            ppid = int(fields[1])
        except (OSError, ValueError, IndexError):
            continue
        parent[int(entry.name)], names[int(entry.name)] = ppid, name
    me, out, frontier = os.getpid(), {}, [os.getpid()]
    while frontier:
        pid = frontier.pop()
        for child, ppid in parent.items():
            if ppid == pid and child not in out and child != me:
                out[child] = names[child]
                frontier.append(child)
    return out


def stop_descendants(grace: float = 10.0) -> list[dict]:
    """TERM every descendant of this process, wait up to `grace`, then KILL what is left; reaps
    what is ours. Returns [{pid, name}] of every descendant found, for the artifact."""
    import os
    import signal
    import time
    found = descendants()
    for pid in found:
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
    deadline = time.monotonic() + grace
    while time.monotonic() < deadline:
        try:
            while os.waitpid(-1, os.WNOHANG)[0]:
                pass
        except ChildProcessError:
            pass
        if not set(found) & set(descendants()):
            break
        time.sleep(0.05)
    for pid in set(found) & set(descendants()):
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    try:
        while os.waitpid(-1, os.WNOHANG)[0]:
            pass
    except ChildProcessError:
        pass
    return [{"pid": pid, "name": name} for pid, name in sorted(found.items())]


def _run(argv: list[str], *, cwd, timeout: float, env, own_group: bool) -> subprocess.CompletedProcess:
    """subprocess.run, but a wrapped run gets its own process group and the whole group is
    killed on timeout -- a wrapper (a GPU sampler) that made itself a group leader would
    otherwise outlive the kill of its parent."""
    if not own_group:
        return subprocess.run(argv, cwd=cwd, capture_output=True, text=True, timeout=timeout, env=env)
    import os
    import signal
    proc = subprocess.Popen(argv, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env,
                            start_new_session=True)
    OWN_GROUPS.add(proc.pid)
    try:
        out, err = proc.communicate(timeout=timeout)
        OWN_GROUPS.discard(proc.pid)
    except subprocess.TimeoutExpired as exc:
        # TERM the group this call started (never anything found by name), give
        # the wrapper time to forward it and mark its telemetry, then KILL.
        for sig, wait in ((signal.SIGTERM, 10), (signal.SIGKILL, 10)):
            try:
                os.killpg(proc.pid, sig)
            except ProcessLookupError:
                break
            try:
                proc.communicate(timeout=wait)
                break
            except subprocess.TimeoutExpired:
                continue
        OWN_GROUPS.discard(proc.pid)
        raise subprocess.TimeoutExpired(argv, timeout, stderr=exc.stderr) from None
    return subprocess.CompletedProcess(argv, proc.returncode, out, err)


_TREE = re.compile(r"\{tree:([^{}]*)\}")


def substitute_trees(argv: list[str], trees: dict[str, str] | None, *, adapter: str) -> list[str]:
    """Replace each whole element `{tree:<component>}` with that component's materialised tree."""
    out = []
    for element in argv:
        found = _TREE.search(element)
        if found is None:
            out.append(element)
            continue
        if found.group(0) != element:
            raise AdapterError(f"adapter {adapter!r}: a {{tree:...}} placeholder must be a whole argv element",
                               adapter=adapter, placeholder=True)
        name = found.group(1)
        if trees is None:
            raise AdapterError(f"adapter {adapter!r} asks for a tree, and this caller materialised none",
                               adapter=adapter, placeholder=True)
        if name not in trees:
            raise AdapterError(f"adapter {adapter!r}: {{tree:...}} names a component the project does not have",
                               adapter=adapter, placeholder=True)
        out.append(trees[name])
    return out


_PYTHON_NAME = re.compile(r"^python(\d+(\.\d+)*)?$")


def fresh_pycache() -> Path:
    """A fresh, private (0700) directory for one adapter run's bytecode, OUTSIDE the project: never
    under work/, which the agent writes and which outlives a run, so nothing can be planted in it
    ahead of the run (a symlinked work/runs/ is never followed either). The caller removes it when
    the run ends. The same-user limit stands, as everywhere."""
    import tempfile
    return Path(tempfile.mkdtemp(prefix="aec-pycache-"))


def isolate_bytecode(argv: list[str], env: dict, cache: Path, *, at: int = 0) -> tuple[list[str], dict]:
    """(argv, env) for an adapter process that neither reads nor writes the project's bytecode: the
    cache goes to `cache` (PYTHONPYCACHEPREFIX, PYTHONDONTWRITEBYTECODE, and -B -X pycache_prefix
    after a python interpreter at argv[at]). For every caller that starts an adapter itself."""
    return (_no_project_bytecode(argv, at, cache),
            {**env, "PYTHONDONTWRITEBYTECODE": "1", "PYTHONPYCACHEPREFIX": str(cache)})


def _no_project_bytecode(argv: list[str], at: int, cache: Path) -> list[str]:
    """argv with -B -X pycache_prefix=CACHE right after the adapter's interpreter, when the adapter
    (the element at `at`, after any wrapper) is a python, or `env python...`: the environment alone
    is ignored under -I. Any other launcher (a shell shim, pypy) gets the environment only; the
    run's own check (_bytecode_left) catches what it leaves."""
    if at < len(argv) and Path(argv[at]).name == "env" and at + 1 < len(argv) \
            and _PYTHON_NAME.match(Path(argv[at + 1]).name):
        at += 1
    if at < len(argv) and _PYTHON_NAME.match(Path(argv[at]).name):
        return [*argv[:at + 1], "-B", "-X", f"pycache_prefix={cache}", *argv[at + 1:]]
    return argv


def _bytecode_left(root: Path) -> list[str]:
    """Bytecode under the project's adapters/ or selftest/ (core.frozen.bytecode_in_frozen_dirs)."""
    from core import frozen
    try:
        return frozen.bytecode_in_frozen_dirs(Path(root))
    except OSError as exc:
        return [f"adapters/ and selftest/ cannot be read for bytecode: {exc.strerror or type(exc).__name__}"]


def run(project, name: str, args: list[str], *, out: Path | None, schema: str | None,
        root: Path | None = None, timeout: float | None = None, env: dict | None = None,
        command: list[str] | None = None, wrapper: list[str] | None = None, own_group: bool = False,
        trees: dict[str, str] | None = None, failed_ok: bool = False) -> dict:
    """Run adapter `name` of `project` with `args` (+ `--out OUT` when given).

    `trees` ({component: path}, core.loop.trees) is what the whole-element
    placeholder `{tree:<component>}` in the adapter's declared argv becomes. A
    placeholder naming a component not in `trees`, one embedded in a longer
    element, or any placeholder when no trees were given is refused: the core
    substitutes it from data the project cannot steer, or not at all.

    `wrapper`, when given, is an argv prefix the adapter runs under (a target's
    run_wrapper, already substituted): the wrapper's exit code is the
    adapter's, by the wrapper's own contract.

    With `out` and `schema`, return the validated document the adapter wrote
    to `out`. With neither (the build contract), return {"returncode": 0}.
    `failed_ok`: exit 1 returns {"returncode": 1, "stdout", "stderr"}, both
    streams whole, instead of raising -- for the build contract (the build ran
    and failed, for the build pack to classify) and for the reference
    adapter's `run` and the test runner (the TARGET COMPUTATION STARTED AND FAILED: a crash, an
    abort, a runtime error -- the port's result, never "could not run"). A
    document at `out` is then not read: what a failed run left is not its
    result.
    The adapter runs with cwd = the project root (`root`, default
    core.paths.project_root()) and is stopped after `timeout` seconds
    (default DEFAULT_TIMEOUT). Raises AdapterError otherwise.

    `env` replaces the inherited environment when given, and `command`
    replaces the adapter's declared argv (the delivery's isolated run calls
    the same adapter through another interpreter, from another directory).

    The caller's obligation: run() raises, it writes no evidence. A gate that
    calls it must catch AdapterError, record failure_artifact(error, ...)
    through core.evidence.write_evidence, and exit 2 -- that is how one valid
    artifact always comes out of an adapter run, the failed ones included.
    """
    if name not in project.adapters:
        raise AdapterError(f"the project declares no adapter {name!r}", adapter=name)
    if (out is None) != (schema is None):
        raise AdapterError("out and schema go together: a document contract needs both, "
                           "the build contract neither", adapter=name)
    if schema is not None:
        load_schema(schema)
    root = project_root() if root is None else Path(root)
    timeout = DEFAULT_TIMEOUT if timeout is None else timeout
    declared = project.adapters[name] if command is None else command
    argv = [*(wrapper or []), *substitute_trees(list(declared), trees, adapter=name), *args]
    if out is not None:
        out = Path(out)
        if out.is_dir():
            raise AdapterError(f"--out {out} is a directory", adapter=name)
        out.unlink(missing_ok=True)  # a stale document is never this run's result
        argv += ["--out", str(out)]
    ctx = {"adapter": name, "argv": argv}
    # The replay's nonce binds an artifact to the gate that wrote it; the project's own code, which an
    # agent writes, never sees it: the launcher took and closed its fd, and its name goes nowhere.
    from core.evidence.write import NONCE_FD_ENV
    env = {k: v for k, v in (os.environ if env is None else env).items() if k != NONCE_FD_ENV}
    # No bytecode of the project is ever read or written by an adapter run (r157's return): Python
    # imports a cached .pyc whose header matches its source's mtime and size, so a planted one would
    # replace a frozen adapter unseen. The cache goes to a fresh directory of this run, by the
    # environment and, for a python adapter, by -B -X pycache_prefix (which hold under -I too).
    cache = fresh_pycache()
    argv, env = isolate_bytecode(argv, env, cache, at=len(wrapper or []))
    ctx["argv"] = argv
    # Fail closed, no baseline (a security review of dcd556a): a cache present before the run could take
    # new entries unseen, so bytecode under adapters/ or selftest/ refuses the launch outright.
    present = _bytecode_left(root)
    if present:
        shutil.rmtree(cache, ignore_errors=True)
        raise AdapterError(f"adapter {name!r} not started: the project holds bytecode, which an adapter could "
                           f"import: " + "; ".join(present[:5]), cls="env", reason_code="untracked_in_frozen_dir",
                           **ctx)

    try:
        proc = _run(argv, cwd=root, timeout=timeout, env=env, own_group=bool(wrapper) or own_group)
    except OSError as exc:
        # strerror only: str(OSError) names the path it failed on, and a path
        # (or an argument) can be a value.
        raise AdapterError(f"adapter {name!r} could not be executed ({exc.strerror or type(exc).__name__})",
                           **ctx) from None
    except subprocess.TimeoutExpired as exc:
        stderr = exc.stderr.decode(errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
        raise AdapterError(f"adapter {name!r} timed out after {timeout}s",
                           stderr=_tail(stderr), timed_out=True, **ctx) from None
    finally:
        shutil.rmtree(cache, ignore_errors=True)

    ctx.update(returncode=proc.returncode, stderr=_tail(proc.stderr))
    appeared = _bytecode_left(root)
    if appeared:
        # A launcher the core's flags do not reach (env, a shell shim, pypy) wrote bytecode into the
        # project: the run is void, class env, and the next preamble refuses it too (r157's review).
        raise AdapterError(f"adapter {name!r} left bytecode in the project, so its run is void: "
                           + "; ".join(appeared[:5]), cls="env", reason_code="untracked_in_frozen_dir",
                           **ctx)
    if proc.returncode < 0:
        raise AdapterError(f"adapter {name!r} was killed by signal {-proc.returncode}",
                           signal=-proc.returncode, **ctx)
    if proc.returncode == EXIT_COULD_NOT_RUN:
        raise AdapterError(f"adapter {name!r} could not run (exit 2)", **ctx)
    if proc.returncode == 1 and failed_ok:
        if out is not None:
            out.unlink(missing_ok=True)  # a document a failed run left is never read as its result
        return {"returncode": 1, "stdout": proc.stdout or "", "stderr": proc.stderr or ""}
    if proc.returncode != 0:
        raise AdapterError(f"adapter {name!r} exited {proc.returncode}; the contract allows 0 or 2"
                           + (" (1 for a run that started and failed)" if failed_ok else ""), **ctx)
    if out is None:
        return {"returncode": 0}

    if not out.is_file():
        raise AdapterError(f"adapter {name!r} exited 0 but wrote no document at {out}", **ctx)
    text = out.read_text(encoding="utf-8", errors="replace")
    if not text.strip():
        raise AdapterError(f"adapter {name!r} exited 0 but its document {out} is empty", **ctx)
    try:
        doc = loads(text)
    except ValueError as exc:
        raise AdapterError(f"adapter {name!r} wrote a document that is not JSON: {exc}", **ctx) from None
    try:
        validate_document(schema, doc)
    except AdapterError as exc:
        raise AdapterError(f"adapter {name!r}: {exc}", **ctx) from None
    return doc


def keep_output(root, name: str, data: str) -> str:
    """Keep a tool's raw output in the project's 0600 work/logs/<name>.log and return where.

    It never goes into tracked evidence: evidence/ is committed and shipped, and
    an adapter's stderr, its argv or an exception's text can hold a secret. With
    no project (the core used on its own) nothing is kept, and the reason says so.
    """
    from core import tree

    # Every answer is relative to the project or a constant: an absolute path, or
    # a reason that quotes one, names the directories above the project.
    target = tree._log_target(Path(root) / "work" / "adapters")
    if isinstance(target, str):
        return "not kept: no project work/ directory to keep it in"
    work, _ = target
    try:
        kept = tree._keep_log(work, f"{name}.log", data or "")
    except OSError as exc:
        return f"not kept: {exc.strerror or type(exc).__name__}"
    try:
        return str(Path(kept).resolve().relative_to(Path(root).resolve()))
    except ValueError:
        return "kept outside the project's work/logs"


def failure_artifact(error: AdapterError, *, gate: str, target: str, block: str,
                     pins_hash: str, recipe_hash: str, input_hashes: list[str] | None = None,
                     root=None) -> dict:
    """One evidence v2 artifact recording `error`: class harness, status fail.

    The payload carries the reason, the adapter, the return code and the signal
    -- never the adapter's output or its argv: the stderr is kept in a 0600 log
    under the project's work/logs (keep_output) and the artifact names that log.
    Validated before it is returned; write it with core.evidence.write_evidence.
    """
    from core.evidence.validate import validate_artifact
    from core.evidence.write import build_artifact

    p = error.payload
    payload = {k: p[k] for k in ("reason", "adapter", "returncode", "signal", "reason_code") if k in p}
    cls = p.get("cls") if p.get("cls") in ("harness", "env") else "harness"
    if p.get("stderr"):
        if root is None:
            try:
                root = project_root()
            except Exception:  # noqa: BLE001 -- no project: nothing is kept
                root = None
        payload["output"] = (keep_output(root, f"{gate}__{target}.{p.get('adapter') or 'adapter'}", p["stderr"])
                             if root is not None else "not kept: there is no enablement project")
    artifact = build_artifact(gate=gate, target=target, block=block, cls=cls, status="fail",
                              pins_hash=pins_hash, recipe_hash=recipe_hash,
                              input_hashes=list(input_hashes or []), payload=payload)
    validate_artifact(artifact)
    return artifact


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="python3.10 -I bin/aec core.adapters",
                                     description="judge an adapter's document as the core does")
    sub = parser.add_subparsers(dest="command", required=True)
    j = sub.add_parser("judge", help="exit 0 green, 1 red, 2 invalid")
    j.add_argument("schema", choices=SCHEMAS)
    j.add_argument("file", type=Path)
    args = parser.parse_args(argv)

    try:
        doc = loads(args.file.read_text(encoding="utf-8"))
        verdict = judge(args.schema, doc)
    except (OSError, ValueError, AdapterError) as exc:
        print(f"core.adapters: INVALID -- {args.file}: {exc}", file=sys.stderr)
        return 2
    if args.schema == PROVENANCE_REPORT:
        print(f"core.adapters: VALID -- {args.file} honours {args.schema}; "
              f"the provenance gate decides")
        return 0
    if verdict.green:
        print(f"core.adapters: GREEN -- {args.file}")
        return 0
    print(f"core.adapters: RED -- {args.file}", file=sys.stderr)
    for p in verdict.problems:
        print(f"  {p}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
