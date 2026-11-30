"""The weakening gate: the patch series judged against the project's TEST SURFACE (a fence,
core.weakening.surface) and the weakening rules (core.weakening.detect).

    python3.10 -I <core>/bin/aec core.weakening.run --gate weakening --target common --root R [--targets-dir D]

The gate contract: the preamble (core.frozen.gate_preamble) runs first - a failing one is
class env, exit 1. Then every patch of every component is read, in apply order. One artifact,
evidence/weakening__common.json, is written on EVERY exit, each with a payload.reason_code
from REASON_CODES (a pass too). After a freeze the fence is the FROZEN surface united with the
current one (core.weakening.surface.frozen_surface); before any freeze, the current one:

  * pass, class none, exit 0: surface_untouched - the series touches nothing in the test
    surface; or surface_change_approved - it touches it and a human approved exactly that
    change (payload.approved: by, at, surface_sha256);
  * fail, class port, exit 1, weakening_found: a weakening rule matches. The test stays as
    frozen; no route exists yet for a human to accept a change that matches a rule;
  * escalated, class hitl, exit 1, test_surface_touched: the series changes the test surface in
    a way no rule recognises. Stop: a human decides, on the diff (payload.surface_diff) and its
    hash (payload.surface_sha256), recorded as approve_test_surface_change;
  * escalated, class hitl, exit 1, no_test_surface: project.yaml declares no test surface;
  * fail, class harness, exit 2: the gate could not evaluate - reason_code harness_error,
    project_unreadable, gate_not_declared or bad_invocation.

Its payload carries the preamble's run block (payload.run: core_copy, budgets_hash,
target_profile_hash, targets_dir, interpreter, changed_since_freeze, scratch_of - contract
rule 6) and the patches read with their sha256. The patches are enumerated by core.tree, the
function the apply step uses. The last stdout line names the artifact.
"""
from __future__ import annotations

import hashlib
import sys
from pathlib import Path

MODULE = "core.weakening.run"
# Every artifact this gate writes carries one of these in payload.reason_code - a pass too.
# _artifact refuses any other: a free-text code would be a reason nobody can act on.
REASON_CODES = ("surface_untouched", "surface_change_approved", "weakening_found", "test_surface_touched",
                "no_test_surface", "harness_error", "project_unreadable", "gate_not_declared", "bad_invocation")
# What the artifact says on an internal failure: a fixed phrase. The exception text goes to a 0600
# log under work/logs (core.tree._keep_log), never into evidence.
FIXED_REASONS = {
    "harness_error": "the gate failed with an internal error",
    "project_unreadable": "project.yaml cannot be loaded",
    "gate_not_declared": "the weakening gate is not declared in project.yaml with scope common",
    "bad_invocation": "the gate was called with another gate id or target",
}
GATE = "weakening"
COMMON = "common"
ARTIFACT = f"{GATE}__{COMMON}"


class _ContextError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def _context(root: Path, gate: str, target: str, targets_dir: Path | None) -> dict:
    from core.pins import pins_hash
    from core.project import DEFAULT_TARGETS_DIR, load_project
    from core.tree import project_recipe_hash

    if gate != GATE:
        raise _ContextError("bad_invocation", f"{MODULE} evaluates {GATE}, not {gate!r}")
    if target != COMMON:
        raise _ContextError("bad_invocation", f"{GATE} is a common gate: its target is {COMMON!r}, not {target!r}")
    tdir = (DEFAULT_TARGETS_DIR if targets_dir is None else Path(targets_dir)).resolve()
    try:
        project = load_project(root, targets_dir=tdir)
    except Exception as exc:  # noqa: BLE001 - recorded, never a pass
        raise _ContextError("project_unreadable", f"the project does not load: {exc}") from None
    declared = {g.id: g.scope for g in project.gates()}
    if declared.get(GATE) != COMMON:
        raise _ContextError("gate_not_declared", f"gate {GATE!r} is not declared in project.yaml with scope "
                                                 f"common (declared: {declared.get(GATE)})")
    return {"root": root, "project": project, "targets_dir": str(tdir),
            "pins_hash": pins_hash(root), "recipe_hash": project_recipe_hash(project, root)}


def _checked(payload: dict) -> dict:
    code = payload.get("reason_code")
    if code not in REASON_CODES:
        raise ValueError(f"reason_code {code!r} is not in {MODULE}.REASON_CODES")
    return payload


def _logged(root: Path, code: str, detail: str) -> str:
    """The fixed phrase for `code`, naming the 0600 log that keeps `detail` (or saying none was kept)."""
    import os
    import time
    from core import tree
    # unique per failure: the second, then the nanoseconds and the process (core.tree._keep_log
    # replaces a file of the same name)
    name = f"weakening-{time.strftime('%Y%m%dT%H%M%S')}-{time.time_ns() % 10**9:09d}-{os.getpid()}-{code}.log"
    try:
        (Path(root) / tree.WORK_DIR).mkdir(exist_ok=True)
        tree._keep_log(Path(root) / tree.WORK_DIR, name, detail + "\n")
        where = f"detail in {tree.WORK_DIR}/{tree.LOG_DIR}/{name}"
    except OSError:
        where = "the detail could not be kept"
    return f"{FIXED_REASONS[code]}; {where}"


def _artifact(ctx: dict, *, cls: str, status: str, payload: dict, input_hashes=()) -> dict:
    from core.evidence.write import build_artifact
    _checked(payload)
    return build_artifact(gate=GATE, target=COMMON, block=GATE, cls=cls, status=status,
                          pins_hash=ctx["pins_hash"], recipe_hash=ctx["recipe_hash"],
                          input_hashes=list(input_hashes), payload=payload)


def patches(project, root: Path) -> list[Path]:
    """Every patch of every component, exactly as the apply step reads them: core.tree's own
    enumeration, component by component - what is judged is what is applied."""
    from core.tree import _ordered_patches
    out = []
    for component in project.components:
        out += _ordered_patches(root / component.patches)
    return out


NO_ROUTE = ("the test stays as frozen. No route exists yet for a human to accept a change that matches a "
            "weakening rule (the quarantine record is not built)")
STOP = ("stop: a human decides. The series changes the test surface in a way no rule recognises; nothing "
        "here is decided by changing the tests or the patches. A human reviews payload.surface_diff and, to "
        "accept it, records approve_test_surface_change answering \"approve sha256:{sha}\"")


def _evaluate(ctx: dict) -> tuple[int, dict]:
    from core import frozen
    from core.evidence.write import EVIDENCE_DIRNAME
    from core.loop.autonomy import DECISION_LOG
    from core.weakening import surface

    root = ctx["root"]
    try:
        run = frozen.gate_preamble(root, gate=GATE, target=COMMON, targets_dir=Path(ctx["targets_dir"]))
    except frozen.FrozenError as exc:
        return exc.exit_code, frozen.env_artifact(exc, target=COMMON, block=GATE, pins_hash=ctx["pins_hash"],
                                                  recipe_hash=ctx["recipe_hash"])
    common = {"run": run}
    try:
        current = list(getattr(ctx["project"], "test_surface", ()) or ())
        frozen_globs = surface.frozen_surface(root)
        globs = surface.fence(current, frozen_globs)
        common["test_surface"] = globs
        if frozen_globs is not None:
            common["frozen_surface"] = frozen_globs
        unusable = surface.surface_problems(globs)
        if unusable:
            return 1, _artifact(ctx, cls="hitl", status="escalated",
                                payload={**common, "reason_code": "no_test_surface", "problems": unusable})
        read, hashes, series = [], [], []
        for patch in patches(ctx["project"], root):
            data = patch.read_bytes()
            digest = hashlib.sha256(data).hexdigest()
            rel = patch.relative_to(root).as_posix()
            read.append({"path": rel, "sha256": digest})
            hashes.append(digest)
            series.append((rel, data.decode("utf-8", errors="surrogateescape")))
        judged = surface.judge(series, globs)
        payload = {**common, "patches": read, "findings": judged.findings, "touched": judged.touched}
        if judged.outcome == surface.WEAKENING_FOUND:
            payload.update(reason_code="weakening_found", surface_sha256=judged.surface_sha256,
                           problems=[f"{f['patch']}: [{f['rule']}] {f['file']} -- {f['detail']}"
                                     for f in judged.findings] + [NO_ROUTE])
            return 1, _artifact(ctx, cls="port", status="fail", payload=payload, input_hashes=hashes)
        if judged.outcome == surface.TEST_SURFACE_TOUCHED:
            payload.update(surface_sha256=judged.surface_sha256, surface_diff="\n".join(judged.hunks))
            approved = surface.approval(root / EVIDENCE_DIRNAME / DECISION_LOG, judged.surface_sha256)
            if approved is not None:
                payload.update(approved=approved, reason_code="surface_change_approved")
                return 0, _artifact(ctx, cls="none", status="pass", payload=payload, input_hashes=hashes)
            payload.update(reason_code="test_surface_touched",
                           problems=[f"{t['patch']}: {t['file']} is in the test surface" for t in judged.touched]
                           + [STOP.format(sha=judged.surface_sha256)])
            return 1, _artifact(ctx, cls="hitl", status="escalated", payload=payload, input_hashes=hashes)
        payload["reason_code"] = "surface_untouched"
        return 0, _artifact(ctx, cls="none", status="pass", payload=payload, input_hashes=hashes)
    except Exception as exc:  # noqa: BLE001 - an unexpected error still leaves its record
        return 2, _artifact(ctx, cls="harness", status="fail",
                            payload={**common, "reason_code": "harness_error",
                                     "reason": _logged(root, "harness_error", f"{type(exc).__name__}: {exc}")})


def _unbound_artifact(root: Path, code: str, reason: str) -> dict:
    """The record of a run that could not be tied to the project's hashes (it did not load)."""
    from core.evidence.write import build_artifact
    return build_artifact(gate=GATE, target=COMMON, block=GATE, cls="harness", status="fail",
                          pins_hash="unknown", recipe_hash="unknown", input_hashes=[],
                          payload=_checked({"reason_code": code, "reason": _logged(root, code, reason)}))


def gate(root: Path, gate_id: str, target: str, *, targets_dir: Path | None = None) -> tuple[int, Path | None]:
    """Run the weakening gate. Returns (exit code, artifact path or None). Every exit writes."""
    from core.evidence.write import write_evidence

    root = Path(root)
    try:
        ctx = _context(root, gate_id, target, targets_dir)
        code, art = _evaluate(ctx)
        targets = frozenset(ctx["project"].targets)
    except _ContextError as exc:
        code, art, targets = 2, _unbound_artifact(root, exc.code, str(exc)), frozenset()
    except Exception as exc:  # noqa: BLE001 - recorded, never a pass
        code, art, targets = 2, _unbound_artifact(root, "harness_error", f"{type(exc).__name__}: {exc}"), frozenset()
    try:
        path = write_evidence(art, ARTIFACT, root / "evidence", targets=targets)
    except Exception as exc:  # noqa: BLE001 - the record is lost: say so, never a verdict
        print(f"{MODULE}: the artifact could not be written ({type(exc).__name__}: {exc}); exit 2", file=sys.stderr)
        return 2, None
    if code != 0:
        payload = art.get("payload", {})
        print(f"{MODULE}: {payload.get('reason_code')}", file=sys.stderr)
        for problem in payload.get("problems", []) or [payload.get("reason", "")]:
            print(f"  {problem}", file=sys.stderr)
    return code, path


def main(argv: list[str]) -> int:
    # The common gate arguments every gate takes and records (core.frozen.gate_parser): this gate
    # touches no device and runs nothing long, so --gpu-approved, --cpu-only, --timeout and
    # --budget-deadline are recorded in payload.run and change nothing here.
    from core import frozen
    parser = frozen.gate_parser(f"python3.10 -I bin/aec {MODULE}", description="the weakening gate")
    try:
        args = frozen.parse_gate_args(parser, argv)
    except SystemExit as exc:
        return 2 if exc.code else 0
    code, path = gate(args.root, args.gate, args.target, targets_dir=args.targets_dir)
    if path is not None:
        print(path)
    return code


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
