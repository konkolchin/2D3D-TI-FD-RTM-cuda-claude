"""The mechanics every AMD gate entry point shares (B3a's provenance gate,
B3b's preflight), per the gate entry-point contract main session 5 wrote for
A7:

    python3.10 -m <module> --gate ID --target T --root ROOT [--targets-dir DIR]

(--targets-dir is passed only when the controller itself was given one; the
project and the target profile are then read from that directory.)

entry(root, gate_id, target_id, evaluate, ...) does, in order:

  1. resolve what every artifact needs (the project, the target profile,
     pins_hash from core.pins.pins_hash, recipe_hash from
     core.tree.project_recipe_hash). When nothing can be tied to the project
     -- no pins.yaml, an invalid project.yaml, a target it does not list, a
     gate it does not declare -- it is exit 2 with NOTHING written, said on
     stderr: the controller then writes the harness artifact itself;
  2. run the A6a preamble, core.frozen.gate_preamble(root, gate=ID), before
     anything is evaluated. A broken freeze is one artifact by
     frozen.env_artifact, class env, exit 1;
  3. evaluate(ctx) -> (exit code, artifact). Whatever it raises still leaves
     its record: core.adapters.AdapterError becomes adapters.failure_artifact
     (class harness, exit 2), anything else a harness artifact, exit 2;
  4. write the one artifact with ONE call, to the cell's one fixed file
     evidence/<gate>__<target>.json (overwritten by each run, so an old red
     artifact never outlives a fixed environment). A failure of that write is
     (2, None), said on stderr, never a verdict.

`preamble`, `write` are injection points for the checks; their defaults are
core.frozen.gate_preamble and core.evidence.write_evidence.
"""
from __future__ import annotations

import sys
from pathlib import Path


def default_preamble():
    from core import frozen
    return frozen.gate_preamble


def context(root, gate_id: str, target_id: str, targets_dir=None) -> dict:
    """What every artifact of this run needs. Raises when nothing can be tied
    to the project."""
    from amd.targets import load_target
    from core.pins import pins_hash
    from core.project import load_project
    from core.tree import project_recipe_hash

    root = Path(root)
    project = load_project(root, targets_dir=targets_dir)
    if target_id not in project.targets:
        raise ValueError(f"target {target_id!r} is not listed in {root / 'project.yaml'} "
                         f"(targets: {', '.join(project.targets)})")
    if gate_id not in {g.id for g in project.gates()}:
        raise ValueError(f"gate {gate_id!r} is not declared in {root / 'project.yaml'}")
    return {"root": root, "project": project, "target": load_target(target_id, targets_dir=targets_dir), "gate": gate_id,
            "target_id": target_id, "targets_dir": targets_dir, "pins_hash": pins_hash(root),
            "recipe_hash": project_recipe_hash(project, root)}


def artifact(ctx: dict, *, cls: str, status: str, payload: dict, input_hashes=(),
             host_fingerprint: dict | None = None) -> dict:
    from core.evidence.write import build_artifact
    return build_artifact(gate=ctx["gate"], target=ctx["target_id"], block=ctx["gate"], cls=cls,
                          status=status, pins_hash=ctx["pins_hash"], recipe_hash=ctx["recipe_hash"],
                          input_hashes=list(input_hashes), payload=payload,
                          host_fingerprint=host_fingerprint)


class GateDeadline(BaseException):  # never caught by an evaluate's own `except Exception`
    """The gate's own deadline fired (raised from the SIGALRM handler)."""


# Set by main() from --timeout / --budget-deadline; armed for the evaluation only.
_DEADLINE: dict = {}


def _arm(seconds: float, reason_code: str) -> None:
    import signal

    def fire(signum, frame):  # noqa: ARG001
        raise GateDeadline(reason_code)
    signal.signal(signal.SIGALRM, fire)
    signal.setitimer(signal.ITIMER_REAL, seconds)


def _disarm() -> None:
    import signal
    signal.setitimer(signal.ITIMER_REAL, 0)
    signal.signal(signal.SIGALRM, signal.SIG_DFL)


def _evaluate(ctx: dict, evaluate, preamble) -> tuple:
    """The preamble and the evaluation, under the gate's own deadline when main() set one: at
    nested(--timeout) the device process groups this process started are stopped (TERM, then
    KILL) and the artifact says gate_timeout, or budget_exhausted under --budget-deadline."""
    from core import adapters
    if _DEADLINE:
        _arm(_DEADLINE["seconds"], _DEADLINE["reason_code"])
    try:
        return _evaluate_inner(ctx, evaluate, preamble)
    except GateDeadline as exc:
        _disarm()
        adapters.stop_own_groups()
        stopped = adapters.stop_descendants()  # by parentage: a process that left its group too
        code = str(exc)
        return 2, artifact(ctx, cls="harness", status="fail",
                           payload={"reason_code": code, "stopped": stopped,
                                    "reason": f"the gate's own deadline ({_DEADLINE['seconds']:.1f} s, one margin "
                                              f"inside --timeout) fired; its device processes were stopped"})
    finally:
        _disarm()


def _evaluate_inner(ctx: dict, evaluate, preamble) -> tuple:
    from core import adapters, frozen

    try:
        # The preamble sees the target and the profiles this gate reads (its run block names
        # them); a stand-in preamble that takes neither is called as before.
        import inspect
        params = inspect.signature(preamble).parameters
        extra = {k: v for k, v in (("target", ctx["target_id"]), ("targets_dir", ctx.get("targets_dir")))
                 if k in params}
        preamble(ctx["root"], gate=ctx["gate"], **extra)
    except frozen.FrozenError as exc:
        return exc.exit_code, frozen.env_artifact(exc, target=ctx["target_id"], block=ctx["gate"],
                                                  pins_hash=ctx["pins_hash"],
                                                  recipe_hash=ctx["recipe_hash"])
    try:
        return evaluate(ctx)
    except adapters.AdapterError as exc:
        return 2, adapters.failure_artifact(exc, gate=ctx["gate"], target=ctx["target_id"],
                                            block=ctx["gate"], pins_hash=ctx["pins_hash"],
                                            recipe_hash=ctx["recipe_hash"])
    except Exception as exc:  # noqa: BLE001 - an unexpected error still leaves its record
        return 2, artifact(ctx, cls="harness", status="fail",
                           payload={"reason": f"the gate failed: {type(exc).__name__}: {exc}"})


def entry(root, gate_id: str, target_id: str, evaluate, *, module: str,
          preamble=None, write=None, targets_dir=None) -> tuple:
    """Run one gate. Returns (exit code, artifact path or None)."""
    from core.evidence.write import write_evidence

    preamble = preamble or default_preamble()
    write = write or write_evidence
    try:
        ctx = context(root, gate_id, target_id, targets_dir)
    except Exception as exc:  # noqa: BLE001 - no artifact can be tied to the project
        print(f"{module}: cannot evaluate, nothing written: {type(exc).__name__}: {exc}",
              file=sys.stderr)
        return 2, None
    code, art = _evaluate(ctx, evaluate, preamble)
    try:
        path = write(art, f"{gate_id}__{target_id}", ctx["root"] / "evidence",
                     targets=frozenset(ctx["project"].targets))
    except Exception as exc:  # noqa: BLE001 - the record is lost: say so, never a verdict
        print(f"{module}: the artifact could not be written ({type(exc).__name__}: {exc}); "
              f"exit 2, nothing claimed", file=sys.stderr)
        return 2, None
    return code, path


# The refusals the shared entry itself gives (beside each gate's own REASON_CODES).
REASON_CODES = ("cpu_only_device_gate",)


def _refuse_cpu_only(ctx: dict) -> tuple:
    """--cpu-only reached a gate that exists to touch the device: refused by name, before the gate
    evaluates anything (so before anything can open the card)."""
    return 2, artifact(ctx, cls="harness", status="fail", payload={
        "reason": f"{ctx['gate']} touches the device by design and was asked for a CPU-only run: refused, "
                  f"nothing opened",
        "reason_code": "cpu_only_device_gate"})


def main(argv, gate, module: str, touches_device: bool = False) -> int:
    """The CLI every gate module shares; `gate(root, gate_id, target_id)`.
    A gate that touches the device also takes --gpu-approved (the human's yes,
    passed by the controller), handed to it as gpu_approved=True."""
    from core import frozen

    # The common gate arguments, taken and recorded by every gate (core.frozen.gate_parser).
    parser = frozen.gate_parser(f"python3.10 -m {module}")
    try:
        args = frozen.parse_gate_args(parser, argv)
    except SystemExit as e:
        return 2 if e.code else 0
    if touches_device and args.cpu_only:
        code, path = entry(args.root, args.gate, args.target, _refuse_cpu_only, module=module,
                           targets_dir=args.targets_dir)
        if path is not None:
            print(path)
        return code
    extra = {"gpu_approved": args.gpu_approved} if touches_device else {}
    # The limits are honoured, not only recorded: the gate stops one margin inside --timeout
    # (core's nested(), so the controller's own deadline fires after it), and a TERM from the
    # caller stops the device groups this process started before it exits.
    import signal
    from core import adapters
    from core.loop.adapter_gate import nested

    def on_term(signum, frame):  # noqa: ARG001
        adapters.stop_own_groups()
        adapters.stop_descendants()
        raise SystemExit(128 + signum)
    # Orphans of a device tool are reparented here, not to init, so a process that left the
    # tool's group (its own session) is still found and stopped by parentage.
    adapters.become_subreaper()
    signal.signal(signal.SIGTERM, on_term)
    _DEADLINE.clear()
    if args.timeout:
        _DEADLINE.update(seconds=nested(float(args.timeout)),
                         reason_code="budget_exhausted" if args.budget_deadline else "gate_timeout")
    try:
        code, path = gate(args.root, args.gate, args.target, targets_dir=args.targets_dir, **extra)
    finally:
        _DEADLINE.clear()
    if path is not None:
        print(path)
    return code
