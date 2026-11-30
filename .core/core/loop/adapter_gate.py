"""The core's generic gates, `build`, `tests` and `reference`: run a project adapter, judge it, record it.

    python3.10 -I <core>/bin/aec core.loop.adapter_gate --gate build|tests|reference --target T --root ROOT
                                                    [--targets-dir DIR] [--gpu-approved]

Follows the gate entry-point contract in contracts/README.md:

  * the first statement is the frozen-reference preamble; a broken freeze is
    class env, exit 1, and no adapter runs;
  * each gate runs in its own run directory, work/runs/<T>/<gate>/, under the
    target profile's optional `run_wrapper` (an argv prefix, substituted by
    core.loop.gates.substitute_wrapper: whole elements only, no shell). A run
    under a wrapper touches the GPU: without --gpu-approved the gate refuses to
    start it (class harness, "no GPU approval").
    The old run.json and telemetry.json are removed first; run.json
    {target, recipe_hash, pins_hash, started, ended} is written after an
    exit-0 run only, so provenance can tell this run from a stale one, with
    telemetry_sha256 of the wrapper's telemetry.json when there is one;
  * build   -> build build --prefix <dir>/prefix --target T, ALWAYS in the build jail
               (core.loop.build_jail: no device node, no /sys, /proc/bus hidden, no network,
               the CPU-only masks, an allow-listed environment) and never under the profile's
               run_wrapper, so it needs no GPU approval; no usable jail -> the adapter does not
               run (harness, reason_code build_jail_unavailable). Exit 0 built; 1 the build ran
               and failed: both output streams, whole, are classified by the BUILD pack (a
               compile error in the ported code is port -> a patch request; a missing tool or
               device library is env; unmatched is unclassified), the first error lines go into
               payload.first_errors with the trees' paths shown as {tree:<component>}, the raw
               output into a 0600 log under work/; 2 could not run (harness). A green build
               whose outputs (the prefix, new files in the trees) carry device code for another
               architecture than the target profile's `arch` is port, build-wrong-offload-arch;
    tests   -> test_runner --target T --out <dir>/test_run.json, judged by
               core.adapters; a red run is classified by the pack its
               runner_kind names (unclassified when no rule matches); exit 1, the
               program under test started and failed before a test was judged
               (a crash), is class port, reason run-failed, with first_errors, as
               for `reference` below;
    reference -> reference run --target T --out <dir>/measured.json (the
               target computation, under the wrapper), a reference_measured.v1
               document: MEASURED values only (a document that carries a
               reference or a tolerance is refused, class harness). The
               decision is the core's: core.reference.judge reads the frozen
               expectations from refs/ itself, through frozen.read_ref, never
               from the adapter (audit H5); every frozen metric must be
               measured and every measurement frozen. Out of tolerance is
               class port; Decision.fields (refs_commit, sums_sha256, per
               metric) go into the payload. What remains the adapter's word is
               the MEASURED value itself: the selftest's out_of_tolerance case,
               the provenance gate and the remote verification pass stand
               against a fabricated one;
  * a wrapped run that exits 125 is the wrapper's own failure (it could not
    run, or its telemetry is void): class env, never port and never a pass;
  * ONE artifact per run, in evidence/<gate>__<target>.json (overwritten), its
    path the last line of stdout; exit 0 pass / 1 not pass / 2 could not
    evaluate (an adapter breaking its contract is class harness).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import signal
import sys
from datetime import datetime, timezone
from pathlib import Path

import jsonschema
import yaml

from core import adapters, frozen, pins, reference, state
from core.loop import gates
from core.classify.run import NO_PACK, classify_build, classify_test_run, first_errors, load_rules, pack_for
from core.evidence.write import EVIDENCE_DIRNAME, atomic_write_text, build_artifact, write_evidence
from core.paths import CORE_ROOT
from core.project import DEFAULT_TARGETS_DIR, ProjectError, load_project
from core.loop import trees
from core.tree import project_recipe_hash

GATES = ("build", "tests", "reference")
BUILD_LOG_MAX = 8 << 20  # what the build pack reads of a build's output: its head and tail
FIRST_ERRORS = 8
WRAPPER_FAILED = 125  # a run wrapper's own failure (contracts/README.md, B3c)
TARGET_SCHEMA = CORE_ROOT / "contracts" / "target.schema.json"
RUNS_DIR = Path("work") / "runs"


def target_profile(targets_dir: Path, target: str) -> dict:
    """The target profile, validated against contracts/target.schema.json (read as data)."""
    path = Path(targets_dir) / f"{target}.yaml"
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    schema = json.loads(TARGET_SCHEMA.read_text(encoding="utf-8"))
    errors = sorted(jsonschema.Draft7Validator(schema).iter_errors(doc), key=lambda e: list(e.path))
    if errors:
        raise adapters.AdapterError(f"target profile {path} breaks target.schema.json: "
                                    + "; ".join(e.message for e in errors), profile=str(path))
    return doc


def _now() -> str:
    # Full precision, one clock read: run.json's started..ended must hold the run's own sampler
    # window (milliseconds), which the provenance gate checks strictly; an `ended` truncated to the
    # second falls before the run's last sample and voids the run's own telemetry.
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


class _Cell:
    """Everything one run of one gate on one target needs, and its one artifact."""

    def __init__(self, gate: str, target: str, root: Path, targets_dir: Path | None, gpu_approved: bool = False,
                 cpu_only: bool = False):
        self.gate, self.target, self.root = gate, target, Path(root)
        self.targets_dir = DEFAULT_TARGETS_DIR if targets_dir is None else Path(targets_dir)
        self.gpu_approved = gpu_approved
        self.cpu_only = cpu_only
        self.cpu_only_env: dict | str | None = None  # recorded only for a CPU-only run
        self.core_copy = "not reported"
        self.run_block: dict | None = None
        self.profile_hash = None
        self.run_dir = self.root / RUNS_DIR / target / gate
        self.pins_hash = "none"
        self.recipe_hash = "none"
        self.trees = None  # core.loop.trees.Trees, once materialised
        self.profile: dict | None = None  # the target profile, once read

    def records(self) -> dict:
        """What every artifact's payload records (contracts/README.md, rule 6)."""
        try:
            budgets = state.budgets_hash(self.root)
        except state.BudgetsError:
            budgets = None  # null, never a string that could pass for a hash
        run = self.run_block or {"budgets_hash": budgets, "core_copy": self.core_copy,
                                 "interpreter": sys.executable, "targets_dir": str(Path(self.targets_dir).resolve()),
                                 "target_profile_hash": self.profile_hash}
        # The common block lives in payload.run (contracts/README.md rule 6); what
        # the preamble does not report yet (changed_since_freeze, scratch_of) is
        # left out, never invented: the verdict reads its absence as not verified.
        out = {"run": run, "gpu_approved": self.gpu_approved}
        if self.trees is not None:
            # Beside payload.run, never inside it: the evidence writer replaces
            # payload.run with the preamble's common block for every gate.
            out["trees"] = self.trees.record()
        if self.gpu_approved:
            out["gpu_approval_covers"] = f"{self.gate}/{self.target}"  # one approval, one invocation
        if self.cpu_only:
            out["cpu_only"] = True
            out["cpu_only_env"] = self.cpu_only_env if self.cpu_only_env else "none"
            out["device_hidden_by"] = "environment only"  # no device sandbox yet
        return out

    def adapter_env(self) -> dict | None:
        """The adapter's environment: for a CPU-only run, cpu_only_env applied LAST, so it cannot be unset."""
        if not self.cpu_only:
            return None
        from core.providers import provider
        make = provider("cpu_only_env")
        extra = dict(make()) if make is not None else {}
        self.cpu_only_env = extra or "none"
        return {**os.environ, **extra}

    def write(self, artifact: dict) -> int:
        # payload.run is the evidence writer's (core.evidence.write, the preamble's block for every
        # gate): this gate adds its own records beside it, never a run block of its own.
        own = {k: v for k, v in self.records().items() if k != "run"}
        artifact["payload"] = {**artifact.get("payload", {}), **own}
        path = write_evidence(artifact, f"{self.gate}__{self.target}", self.root / EVIDENCE_DIRNAME)
        print(path)
        return 0 if artifact["status"] == "pass" else (2 if artifact["class"] == "harness" else 1)

    def artifact(self, cls: str, status: str, payload: dict) -> dict:
        return build_artifact(gate=self.gate, target=self.target, block=self.gate, cls=cls, status=status,
                              pins_hash=self.pins_hash, recipe_hash=self.recipe_hash, input_hashes=[],
                              payload={"run_dir": str(self.run_dir.relative_to(self.root)), **payload})

    def wrapper(self, profile: dict) -> list[str] | None:
        wrapper = profile.get("run_wrapper")
        if not wrapper:
            return None
        return gates.substitute_wrapper(list(wrapper), python=sys.executable, target=self.target,
                                        telemetry=str(self.run_dir / "telemetry.json"))

    def prepare_run_dir(self) -> None:
        self.run_dir.mkdir(parents=True, exist_ok=True)
        for stale in ("run.json", "telemetry.json"):
            (self.run_dir / stale).unlink(missing_ok=True)

    def record_run(self, started: str) -> None:
        doc = {"target": self.target, "recipe_hash": self.recipe_hash, "pins_hash": self.pins_hash,
               "started": started, "ended": _now()}
        if self.trees is not None:
            doc["trees"] = self.trees.record()
        if self.cpu_only:
            doc["cpu_only"] = True  # no telemetry: provenance reads this run as void (cpu_only_run)
        telemetry = self.run_dir / "telemetry.json"
        if telemetry.is_file():  # hashed after the wrapped run, before any other adapter runs
            doc["telemetry_sha256"] = "sha256:" + hashlib.sha256(telemetry.read_bytes()).hexdigest()
        atomic_write_text(self.run_dir / "run.json", json.dumps(doc, indent=2, sort_keys=True) + "\n")


def _tests(cell: _Cell, project, wrapper: list[str] | None) -> dict:
    out = cell.run_dir / "test_run.json"
    out.unlink(missing_ok=True)
    started = _now()
    doc = adapters.run(project, "test_runner", ["--target", cell.target], out=out, schema=adapters.TEST_RUN,
                       root=cell.root, wrapper=wrapper, env=cell.adapter_env(), timeout=cell.adapter_timeout,
                       trees=cell.trees.paths(), failed_ok=True)
    cell.record_run(started)
    if "schema_version" not in doc and doc.get("returncode") == 1:
        # The test runner's exit 1: the program under test STARTED and failed (a crash, an abort, a
        # runtime error) before any test could be judged -- the same contract as the reference
        # adapter's `run`, so the same record: class port, run-failed, so the controller asks for a
        # patch. Before this, a crash of the port stopped the ladder at `tests` as harness (exit 2),
        # and `reference`, which reports it as port, was never reached (libEMM, 2026-11-20).
        out.unlink(missing_ok=True)
        return _run_failed(cell, doc, f"test_runner__{cell.target}.run")
    verdict = adapters.judge(adapters.TEST_RUN, doc)
    summary = {"executed": doc["executed"], "problems": list(verdict.problems)}
    if verdict.green:
        return cell.artifact("none", "pass", summary)
    extra = {}
    if doc["runner_kind"] == NO_PACK:
        # Named, not an accident: the project said no pack fits its runner, so no
        # red test can be classified -- every red run is the human's to judge.
        cls, reason = "unclassified", "runner_kind none: no rule pack fits this runner; a human judges every red run"
        extra["reason_code"] = "no_rule_pack"
    else:
        try:
            cls, reason = classify_test_run(doc, load_rules(pack_for("test", doc["runner_kind"])))
        except (OSError, ValueError, KeyError):
            cls, reason = "unclassified", "the rule pack for this runner_kind could not be loaded"
    if cls in ("pass", "none"):  # a red judgement the classifier calls clean is a contradiction
        cls, reason = "unclassified", "the classifier found no failure in a red run"
    return cell.artifact(cls, "fail", {**summary, "reason": reason, **extra})


def _link_below(top: Path, path: Path) -> str | None:
    """The first component of `path` below `top` (top included) that is a symbolic link, as a path
    relative to top's parent, or None. A missing component ends the walk: nothing below it exists."""
    top, path = Path(top), Path(path)
    rel = path.relative_to(top)
    current = top
    for part in ("", *rel.parts):
        current = current / part if part else current
        try:
            if current.is_symlink():
                return str(current.relative_to(top.parent))
        except OSError:
            return str(current.relative_to(top.parent))
        if not current.exists():
            return None
    return None


def _build(cell: _Cell, project, wrapper: list[str] | None) -> dict:
    """The build gate (see the module docstring). `wrapper` is never used: a build runs in the jail."""
    from core.loop import build_jail
    try:
        jail = build_jail.make(cell.root, cell.run_dir)
    except build_jail.BuildJailError as exc:
        return cell.artifact("harness", "fail", {
            "reason": f"the build adapter is never run outside the build jail: {exc}",
            "reason_code": "build_jail_unavailable"})
    prefix = cell.run_dir / "prefix"
    linked = _link_below(cell.root / "work", cell.run_dir)  # again, just before the removal below
    if linked is not None:
        # work/ is the agent's to write: the core removes nothing through a link it may have planted.
        jail.close()
        return cell.artifact("harness", "fail", {
            "reason": f"{linked} is a link; the build gate removes and scans nothing through one",
            "reason_code": "run_dir_link"})
    if prefix.is_symlink():  # the prefix itself: removed as a link, never followed
        prefix.unlink()
    elif prefix.exists():
        shutil.rmtree(prefix, ignore_errors=True)
    before = {name: dict(snap) for name, snap in cell.trees.snapshots.items()}
    # work/ is the one place the jail lets the build write: every file it creates or changes there is
    # an output the witness reads, wherever the build put it (a prefix renamed away included).
    before["\0work"], _ = build_jail.walk_files(Path(cell.root) / "work")
    try:
        result = adapters.run(project, "build", ["build", "--prefix", str(prefix), "--target", cell.target],
                              out=None, schema=None, root=cell.root, wrapper=jail.argv or None, env=jail.env,
                              timeout=cell.adapter_timeout, trees=cell.trees.paths(), failed_ok=True)
        if result["returncode"] != 1:
            return _built(cell, jail, prefix, before, names_of(cell))
    finally:
        jail.close()
    names = names_of(cell)
    if result["returncode"] == 1:
        output = (result.get("stdout") or "") + ("\n" if result.get("stdout") else "") + (result.get("stderr") or "")
        kept = adapters.keep_output(cell.root, f"build__{cell.target}.build", output)
        if len(output) > BUILD_LOG_MAX:
            half = BUILD_LOG_MAX // 2
            output = output[:half] + "\n...[cut]...\n" + output[-half:]
        cls, reason = classify_build(1, output)
        if cls in ("pass", "none"):  # a failed build the pack calls clean is a contradiction
            cls, reason = "unclassified", ""
        return cell.artifact(cls, "fail", {
            "reason": reason or "no build rule describes this failure; a human judges it",
            "build_exit": 1, "first_errors": first_errors(output, limit=FIRST_ERRORS, names=names),
            "output": kept, "isolation": _isolation(jail)})
    raise AssertionError("unreachable: a build that did not exit 1 is judged by _built")


def _isolation(jail) -> dict:
    return {"jail": "core.loop.build_jail" if jail.argv else "none (in-process stand-in)",
            "hidden": list(jail.hidden)}


def _last_lines(output: str, names: dict, limit: int = 3) -> list[str]:
    """The last `limit` (3) non-empty lines of `output`: what a failed run says when no line of it says
    `error` (an abort, a signal message). Shaped exactly as first_errors shapes its lines -- the host's
    paths shown by name, redacted, each cut to ERROR_LINE_MAX -- since they go into tracked evidence;
    the whole output stays in the 0600 log the artifact's `output` names."""
    from core import redact
    from core.classify.run import ERROR_LINE_MAX
    out = []
    for ln in [ln for ln in str(output or "").splitlines() if ln.strip()][-limit:]:
        ln = redact.text(_replace_names(ln, names)).strip()
        out.append(ln if len(ln) <= ERROR_LINE_MAX else ln[:ERROR_LINE_MAX - 3] + "...")
    return out


def _run_failed(cell: _Cell, result: dict, log_name: str) -> dict:
    """The artifact of a run adapter's exit 1 (reference `run`, test_runner): class env, reason
    run-env, when core.run_env names an environment cause; else class port, reason run-failed.
    Either way the first error lines (or the last lines, when none says error) with the host's
    paths shown by name; the whole output kept in the 0600 log under work/ that `output` names."""
    output = (result.get("stdout") or "") + ("\n" if result.get("stdout") else "") + (result.get("stderr") or "")
    kept = adapters.keep_output(cell.root, log_name, output)
    names = names_of(cell)
    errors = first_errors(output, limit=FIRST_ERRORS, names=names) or _last_lines(output, names)
    # Unless the ENVIRONMENT made it fail (core.run_env): no device, the card lost, an
    # out-of-memory while another process held the card, another holder, escaped processes -
    # read from the output and from the sampler's telemetry of this run. Then class env: the
    # loop stops for the human, and no patch is asked for what no patch fixes.
    from core import run_env
    try:
        telemetry = json.loads((cell.run_dir / "telemetry.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        telemetry = None
    foreign, escaped = run_env.telemetry_seen(telemetry)
    cause = run_env.env_cause(output, foreign=foreign, escaped=escaped)
    if cause is not None:
        return cell.artifact("env", "fail", {"reason": "run-env", "adapter_exit": 1,
                                             "env_cause": _last_lines(cause, names, limit=1)[0],
                                             "first_errors": errors, "output": kept})
    return cell.artifact("port", "fail", {"reason": "run-failed", "adapter_exit": 1,
                                          "first_errors": errors, "output": kept})


def _replace_names(text: str, names: dict) -> str:
    for full, name in sorted(names.items(), key=lambda kv: len(kv[0]), reverse=True):
        text = text.replace(full, name)
    return text


def names_of(cell: _Cell) -> dict:
    """The absolute paths a line may name, and how it shows them instead."""
    names = {rec["path_abs"]: "{tree:%s}" % name for name, rec in cell.trees.records.items()}
    names[str(Path(cell.root).resolve())] = "<project>"
    names[os.path.expanduser("~")] = "~"
    return names


def _shown(path: Path, names: dict) -> str:
    text = str(path)
    for full, name in sorted(names.items(), key=lambda kv: len(kv[0]), reverse=True):
        text = text.replace(full, name)
    return text


def _built(cell: _Cell, jail, prefix: Path, before: dict, names: dict) -> dict:
    """A build that exited 0: its outputs are the witness of the architecture it built for
    (core.loop.build_jail.offload_archs, compressed bundles listed in the jail). Read while the
    jail is open; unreadable is never green."""
    from core.loop import build_jail
    from core.loop.trees import snapshot
    arch = str((cell.profile or {}).get("arch", ""))
    # The witness reads where the build wrote, under work/ -- the agent's to write. Every place it
    # reads (the prefix, each tree's top) must be reached from work/ through no link at all, or it
    # could be pointed at a clean directory after the build: run_dir_link, never a scan of it. No
    # adapter process is left to race these checks: the jail's pid namespace ended with the build
    # (bwrap --unshare-pid), and os.walk/rglob below follow no link inside what they walk.
    work = Path(cell.root) / "work"
    tops = [Path(rec["path_abs"]) for rec in cell.trees.records.values()]
    for place in (prefix, *tops):
        linked = _link_below(work, place)
        absent_prefix = place == prefix and not os.path.lexists(place)   # a build that installs nothing
        if linked is not None or not (place.is_dir() or absent_prefix):
            return cell.artifact("harness", "fail", {
                "reason": f"{linked or place.name} is a link or is gone after the build; the gate reads no output "
                          f"through one",
                "reason_code": "run_dir_link", "build_exit": 0, "isolation": _isolation(jail)})
    # What the build delivers is read whatever its age: everything under the prefix and the trees'
    # tops, plus whatever else under work/ the build created or changed (content hashes, .git/
    # included); a link is resolved and its target read while it stays inside work/ (a link that
    # leaves work/, dangles or loops fails closed). Bounded; what could not be read fails closed.
    budget = build_jail.WalkBudget()
    files, escapes, unwalked = build_jail.deliverables(work, [p for p in (prefix, *tops) if p.is_dir()],
                                                       before.get("\0work", {}), budget)
    if budget.exceeded:
        return cell.artifact("harness", "fail", {
            "reason": "build-offload-unbounded", "reason_code": "build_offload_unbounded", "build_exit": 0,
            "first_errors": [f"the outputs under work/ pass the witness walk's bounds ({build_jail.WITNESS_MAX_FILES} "
                             f"files, {build_jail.WITNESS_MAX_BYTES} bytes): never green unread"],
            "isolation": _isolation(jail)})
    if escapes:
        return cell.artifact("harness", "fail", {
            "reason": "an output is a link that leaves work/, dangles or loops; the gate reads no output through one",
            "reason_code": "run_dir_link", "build_exit": 0,
            "first_errors": [_shown(Path(e), names) for e in escapes[:8]], "isolation": _isolation(jail)})
    if unwalked:
        return cell.artifact("port", "fail", {
            "reason": "build-offload-unreadable", "build_exit": 0,
            "first_errors": [f"cannot read work/{rel} after the build: the gate is never green on outputs it "
                             f"cannot see" for rel in unwalked[:8]],
            "isolation": _isolation(jail)})
    for name, rec in cell.trees.records.items():
        top = Path(rec["path_abs"])
        made = cell.trees.snapshots.get(name, {})
        files |= {top / rel for rel, digest in snapshot(top).items()
                  if digest.startswith("sha256:") and made.get(rel) != digest}
    scanned = sorted(files)
    found, unreadable = build_jail.offload_archs(jail, scanned)
    archs = sorted(found)
    isolation = _isolation(jail)
    if unreadable:
        return cell.artifact("port", "fail", {
            "reason": "build-offload-unreadable", "build_exit": 0, "offload_archs": archs,
            "first_errors": [f"cannot read the offload architectures of {_shown(p, names)}: the gate is never "
                             f"green on device code it cannot place" for p in unreadable[:8]],
            "isolation": isolation})
    foreign = [a for a in archs if a != arch]
    if foreign:
        return cell.artifact("port", "fail", {
            "reason": "build-wrong-offload-arch", "build_exit": 0, "offload_archs": archs,
            "first_errors": [f"the build made device code for {', '.join(foreign)}; target {cell.target} is "
                             f"{arch}: pass --offload-arch={arch} (the target profile's arch)"],
            "isolation": isolation})
    return cell.artifact("none", "pass", {"build_exit": 0, "offload_archs": archs, "isolation": isolation})


def _reference(cell: _Cell, project, wrapper: list[str] | None) -> dict:
    measured_path = cell.run_dir / "measured.json"
    measured_path.unlink(missing_ok=True)
    started = _now()
    result = adapters.run(project, "reference", ["run", "--target", cell.target, "--out", str(measured_path)],
                          out=None, schema=None, root=cell.root, wrapper=wrapper, env=cell.adapter_env(),
                          timeout=cell.adapter_timeout, trees=cell.trees.paths(), failed_ok=True)
    if result.get("returncode") == 1:
        # The adapter's exit 1: the target computation STARTED and failed (a crash, an abort, a
        # runtime error). That is the port's result -- class port, so the controller asks for a
        # patch -- never "could not run" (exit 2, harness). The run happened: run.json is written,
        # so provenance can judge the card's use of it. Its error lines, the host's paths shown by
        # name, are the request's evidence; the whole output is kept under work/.
        measured_path.unlink(missing_ok=True)
        cell.record_run(started)
        return _run_failed(cell, result, f"reference__{cell.target}.run")
    if not measured_path.is_file():
        raise adapters.AdapterError("reference run exited 0 but wrote no measured document",
                                    adapter="reference", out=str(measured_path))
    cell.record_run(started)
    try:
        measured = adapters.loads(measured_path.read_text(encoding="utf-8", errors="replace"))
    except ValueError as exc:
        raise adapters.AdapterError(f"reference run wrote a document that is not JSON: {exc}",
                                    adapter="reference") from None
    shape = reference._schema_problems(measured, reference.MEASURED)
    if shape:
        raise adapters.AdapterError("reference run wrote a document that is not reference_measured.v1 "
                                    "(measured values only; a reference or tolerance is never the adapter's): "
                                    + "; ".join(shape), adapter="reference")
    decision = reference.judge(cell.root, measured)
    payload = {**decision.fields, "problems": list(decision.problems)}
    if decision.green:
        return cell.artifact("none", "pass", payload)
    if "metrics" not in decision.fields:  # the frozen expectations themselves could not be read
        return cell.artifact("env", "fail", {**payload, "reason": "frozen expectations unreadable"})
    return cell.artifact("port", "fail", {**payload, "reason": "out-of-tolerance"})


NESTED_FLOOR_S, NESTED_CAP_S, NESTED_FRACTION = 5.0, 30.0, 0.10


def nested(timeout: float) -> float:
    """The timeout one level in, so an inner deadline always fires well before the outer one.

    The margin is 10 % of the outer deadline, at least 5 s and at most 30 s: the
    inner level needs that long to stop its child and write its own artifact on
    a loaded machine. An outer deadline too short for a 5 s margin is halved
    instead, so the inner deadline is never more than half of it
    (contracts/README.md, "Nested deadlines")."""
    margin = min(NESTED_CAP_S, max(NESTED_FLOOR_S, timeout * NESTED_FRACTION))
    return max(timeout - margin, timeout / 2)


def run_gate(gate: str, target: str, root: Path, targets_dir: Path | None = None,
             gpu_approved: bool = False, cpu_only: bool = False, timeout: float | None = None,
             budget_deadline: bool = False) -> int:
    cell = _Cell(gate, target, root, targets_dir, gpu_approved, cpu_only)
    cell.adapter_timeout = nested(timeout) if timeout else None
    cell.budget_deadline = budget_deadline
    cell.pins_hash = pins.pins_hash(cell.root)  # PinsMissingError: no evidence without pins (exit 2)
    try:
        project = load_project(cell.root, targets_dir=cell.targets_dir)
        cell.recipe_hash = project_recipe_hash(project, cell.root)
    except Exception as exc:  # noqa: BLE001 -- the project itself is in doubt: harness
        # Only the offending field names (a ProjectError's text also names the
        # file's path) or the exception's type; the full text goes to the 0600 log.
        why = ("fields " + ", ".join(f for f, _ in getattr(exc, "problems", []) or [])
               if isinstance(exc, ProjectError) and getattr(exc, "problems", None) else type(exc).__name__)
        return cell.write(cell.artifact("harness", "fail", {
            "reason": f"project unreadable: {why}",
            "output": adapters.keep_output(cell.root, f"{gate}__{target}.project", repr(exc))}))
    try:
        # The preamble must see the target and the profile directory this gate
        # reads (contracts/README.md rule 2); passed once it accepts them (A6c1).
        import inspect
        params = inspect.signature(frozen.gate_preamble).parameters
        extra = {k: v for k, v in (("target", target), ("targets_dir", cell.targets_dir)) if k in params}
        copy_state = frozen.gate_preamble(cell.root, gate=gate, **extra)
        if isinstance(copy_state, dict):  # A6c1's common block
            cell.run_block = dict(copy_state)
        elif copy_state:
            cell.core_copy = str(copy_state)
    except frozen.FrozenError as exc:
        artifact = frozen.env_artifact(exc, target=target, block=gate, pins_hash=cell.pins_hash,
                                       recipe_hash=cell.recipe_hash)
        return cell.write(artifact)
    wrapper = None  # bound before anything can raise: the except below reads it
    try:
        profile = target_profile(cell.targets_dir, target)
        cell.profile_hash = "sha256:" + hashlib.sha256(
            (cell.targets_dir / f"{target}.yaml").read_bytes()).hexdigest()
        cell.profile = profile
        wrapper = cell.wrapper(profile)
        if gate == "build":
            # The build never runs under the device wrapper and asks no approval: it runs in the
            # build jail, where no device node exists (core.loop.build_jail).
            wrapper = None
        if cell.cpu_only:
            # A CPU-only run needs no device telemetry, and the device wrapper both
            # sets the card's mask and queries the shared card: it is not started
            # at all. Nothing touches the device, so no approval is needed.
            wrapper = None
        if wrapper and not cell.gpu_approved:
            return cell.write(cell.artifact("harness", "fail", {
                "reason": "no GPU approval: this run touches the GPU (the target carries a run_wrapper) "
                          "and the gate was not called with --gpu-approved"}))
        linked = _link_below(cell.root / "work", cell.run_dir)
        if linked is not None:
            # work/ is the agent's to write: no gate writes, removes or reads through a link there.
            return cell.write(cell.artifact("harness", "fail", {
                "reason": f"{linked} is a link; the gate writes, removes and reads nothing through one",
                "reason_code": "run_dir_link"}))
        cell.prepare_run_dir()
        # The tree the recipe names, built by the core every time (core.loop.trees):
        # the adapters get it through {tree:<component>}, never find it themselves.
        try:
            cell.trees = trees.prepare(project, cell.root)
        except trees.TreeError as exc:
            return cell.write(cell.artifact("harness", "fail", {"reason": str(exc),
                                                               "reason_code": "tree_not_materialised"}))
        artifact = {"build": _build, "tests": _tests, "reference": _reference}[gate](cell, project, wrapper)
    except adapters.AdapterError as exc:
        artifact = adapters.failure_artifact(exc, gate=gate, target=target, block=gate,
                                             pins_hash=cell.pins_hash, recipe_hash=cell.recipe_hash,
                                             root=cell.root)
        if exc.payload.get("timed_out"):
            # This gate's deadline came from the project's wall-clock budget: the
            # budget ran out, which the controller stops on (exit 3).
            # One name per reason, whichever level noticed: the controller's closed
            # list (HARNESS_CODES) is the authority, and its backstop records the same.
            artifact["payload"]["reason_code"] = "budget_exhausted" if cell.budget_deadline else "gate_timeout"
        if wrapper and exc.payload.get("returncode") == WRAPPER_FAILED:
            # The wrapper's own failure (B3c): the environment, never the port.
            artifact["class"] = "env"
            artifact["payload"]["reason"] = (f"the run wrapper exited {WRAPPER_FAILED}: it could not run, or its "
                                             f"telemetry is void -- {exc}")
    if cell.trees is not None:
        # Build outputs are new files and allowed; a source the recipe produced that
        # changed or went away means the run judged something the series does not
        # contain: void (harness, never port). The next run materialises afresh.
        modified = cell.trees.modified()
        if modified:
            artifact = cell.artifact("harness", "fail", {
                "reason": "an adapter changed the materialised sources; the run is void",
                "reason_code": "tree_modified", "modified": modified[:50], "modified_count": len(modified)})
    return cell.write(artifact)


def main(argv: list[str]) -> int:
    # The common gate arguments (core.frozen.gate_parser): --timeout is this gate's own deadline
    # (the controller's, one level in; the adapter's is shorter); --cpu-only runs the adapter
    # under the stack's cpu_only_env (the GPU unused).
    parser = frozen.gate_parser("core.loop.adapter_gate", description="the core's generic adapter-backed gates")
    args = frozen.parse_gate_args(parser, argv)
    if args.gate not in GATES:
        parser.error(f"argument --gate: invalid choice: {args.gate!r} (choose from {', '.join(GATES)})")

    def on_term(signum, frame):
        # Told to stop (the controller's timeout): pass it down to the wrapper's
        # group -- the wrapper passes it to its command's -- then leave.
        adapters.stop_own_groups()
        raise SystemExit(128 + signum)

    signal.signal(signal.SIGTERM, on_term)
    try:
        return run_gate(args.gate, args.target, args.root, args.targets_dir, args.gpu_approved, args.cpu_only,
                        args.timeout, args.budget_deadline)
    except Exception as exc:  # noqa: BLE001 -- no artifact could be written: say so, exit 2
        print(f"core.loop.adapter_gate: {args.gate}/{args.target}: no artifact written: "
              f"{type(exc).__name__}: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
