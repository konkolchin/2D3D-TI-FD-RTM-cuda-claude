"""The porting loop's next action, decided deterministically.

WHERE THE LINE RUNS, and it is the whole design:

    deterministic (here)   whether to run a gate, ask for a patch, stop or escalate
    stochastic (an agent)  what a patch contains

No model is in the decision path. Given the same artifact and the same budget,
decide() returns the same action every time, and nothing an agent writes can
talk it into another iteration, a wider tolerance or one more patch past a cap.
An agent asked "should I keep going?" after twenty failed attempts will find a
reason to; the budget is not advice, and it is not evaluated by the party that
wants to continue.

decide(artifact, consumed, caps) -> {"action": ..., ...}

  BUDGET FIRST, ALWAYS. Checked before the artifact is looked at: a budget
  consulted after deciding to continue is a report, not a limit.

    stop_budget    a cap is met or exceeded (used >= cap) -- whatever the artifact
    run_gate       no artifact for the cell yet
    stop_green     the cell is green by core.verdict.cell_status -- the verdict's own
                   rule (pass with class none, or a quarantined failure: fail
                   with class known_gap under an unexpired entry); a skip is no
                   evidence and the gate runs (run_gate)
    request_patch  a failure of class port: hand the agent the artifact
    fix_env        class env, whatever the status short of pass (a gate the
                   environment could not run is skipped, class env): the
                   environment's owner fixes it
    escalate       harness, flaky, hitl, unclassified, or a known_gap failure no
                   unexpired quarantine entry covers: not the agent's to fix

  `env` NEVER BECOMES request_patch: an environment failure answered with a
  source patch produces a change that cannot fix it and an identical failure
  next iteration, one file heavier.

  Anything else -- an unknown class or status, a pass naming a failure class, a
  port result that is not a failure -- raises UndecidableError. A driver that
  defaults to "iterate" when it does not understand the state burns a budget
  discovering it still does not understand.

`consumed` is keyed by the budget dimensions of core.state (iterations,
wall_clock_s, patch_count, diff_lines), `caps` by their max_ names. No budget
is not "unlimited": no caps, no max_iterations, or a cap whose count is not
recorded stops the loop for a human (a fresh unit's counts are explicit
zeros); a count with no cap constrains nothing. decide() is pure: no clock, no
filesystem, and its arguments are never changed.
"""
from __future__ import annotations

from typing import Any

from core.state import CAP_KEYS
from core.verdict import (CPU_ONLY_RUN, GREEN, NO_RUN_BLOCK, NOT_VERIFIED, SCRATCH_ARTIFACT, FreezeContext,
                          cell_status)


def is_green(artifact: dict, *, quarantine=(), today=None, context: FreezeContext | None = None) -> bool:
    """The loop's green: core.verdict.cell_status's, the one rule the verdict renders (the
    orchestrator's ruling): an artifact the verdict would not count is never skipped as green."""
    state, _, _ = cell_status(artifact, artifact.get("gate"), artifact.get("target"),
                              quarantine=quarantine, today=today, context=context)
    return state == GREEN

ACTIONS = ("run_gate", "request_patch", "fix_env", "stop_green", "stop_budget", "escalate", "stop_changed",
           "stop_cpu_only")
GREEN_STATUSES = frozenset({"pass", "skipped"})
NOT_GREEN_STATUSES = frozenset({"fail", "void", "escalated"})
# known_gap reaches here only when no unexpired quarantine entry covers it:
# whether to quarantine is a human's decision (autonomy.RESERVED).
ESCALATE_CLASSES = frozenset({"harness", "flaky", "hitl", "unclassified", "known_gap"})


class UndecidableError(RuntimeError):
    """The loop cannot decide what to do next, and must not guess."""


def budget_problems(consumed: dict[str, Any], caps: dict[str, Any]) -> list[str]:
    """Why the budget leaves no room, as reasons. Empty means room.

    A budget must be explicitly present to be spent; "unlimited" does not exist
    as a value: no caps, no max_iterations, or a cap whose count is not
    recorded stops the loop (naming what is missing), as does a cap met or
    exceeded (`max_x: used >= cap`). A count with no cap of its own (the
    optional dimensions) constrains nothing.
    """
    if not caps:
        return ["no budget recorded: no caps at all"]
    out = []
    if caps.get("max_iterations") is None:
        out.append("no budget recorded for max_iterations")
    for used_key, cap_key in CAP_KEYS.items():
        cap, used = caps.get(cap_key), consumed.get(used_key)
        if cap is None:
            continue
        if used is None:
            out.append(f"no count recorded for {used_key} (capped by {cap_key})")
        elif used >= cap:
            out.append(f"{cap_key}: {used} >= {cap}")
    return out


def _cell(artifact: dict[str, Any] | None) -> dict[str, Any]:
    if artifact is None:
        return {}
    return {"gate": artifact.get("gate"), "target": artifact.get("target"),
            "class": artifact.get("class"), "artifact": artifact.get("_path")}


def decide(artifact: dict[str, Any] | None, consumed: dict[str, Any],
           caps: dict[str, Any], *, quarantine=(), today=None,
           context: FreezeContext | None = None) -> dict[str, Any]:
    """The next action for one cell. Pure: same inputs, same decision.

    `quarantine` (core.verdict.QuarantineEntry items) and `today` go to
    core.verdict.is_green unchanged: a known_gap failure is green only while
    an unexpired entry covers its cell; otherwise it escalates to a human.
    """
    exhausted = budget_problems(consumed, caps)
    if exhausted:
        return {"action": "stop_budget", **_cell(artifact),
                "reason": f"budget exhausted: {'; '.join(exhausted)}",
                "detail": "a human decides; a budget is never raised to escape a loop"}

    if artifact is None:
        return {"action": "run_gate", "reason": "no artifact for this cell yet"}

    status, cls = artifact.get("status"), artifact.get("class")
    cell = _cell(artifact)
    # ONE status rule for the loop and the verdict: core.verdict.cell_status.
    state, why, names = cell_status(artifact, artifact.get("gate"), artifact.get("target"),
                                    quarantine=quarantine, today=today, context=context)
    if state == GREEN:
        return {"action": "stop_green", **cell, "reason": f"the gate is {status} (class {cls})"}
    if state == NOT_VERIFIED and why is not None:
        if why in (NO_RUN_BLOCK, SCRATCH_ARTIFACT):
            # nobody can vouch for this artifact (written before the run block, or in a scratch
            # copy): the gate runs again and writes one that counts
            return {"action": "run_gate", **cell, "reason": why}
        if why == CPU_ONLY_RUN:
            return {"action": "stop_cpu_only", **cell, "reason": f"{why}: the run was CPU-only by request",
                    "detail": "not evidence about the target, and nothing in it is wrong; run without "
                              "--cpu-only, with the human's GPU approval, to verify it"}
        if names:
            return {"action": "stop_changed", **cell, "reason": why,
                    "detail": "what defines the verification changed since the freeze: a new freeze is the "
                              "human's decision, not a rerun"}
        return {"action": "escalate", **cell, "class": None, "reason": why}
    if status == "pass":
        raise UndecidableError(f"a pass artifact names class {cls!r}: a pass cannot carry a failure class")
    if status == "skipped" and cls == "none":
        # A skip is no evidence (core.verdict.cell_artifact ignores it): the cell
        # is as if it had no artifact, and the gate runs.
        return {"action": "run_gate", **cell, "reason": "a skipped gate is no evidence; it runs"}
    if status not in NOT_GREEN_STATUSES | GREEN_STATUSES:
        raise UndecidableError(f"unknown status {status!r} (class {cls!r}); the driver will not guess")

    # From here the cell is red: fail, void, escalated, or skipped for a reason
    # its class names (a gate the environment could not run is skipped, env).
    if cls == "env":
        return {"action": "fix_env", **cell,
                "reason": f"class env ({status}): the environment's owner fixes it, never a source patch"}
    if cls == "port":
        if status != "fail":
            raise UndecidableError(f"a port result with status {status!r} is not a failure a patch can answer")
        return {"action": "request_patch", **cell,
                "reason": "the gate failed with class port",
                "detail": "hand the agent this artifact; it may write only patches/ and may not weaken a test"}
    if cls in ESCALATE_CLASSES:
        return {"action": "escalate", **cell, "reason": f"class {cls} ({status}) is not the agent's to fix"}
    raise UndecidableError(f"unknown class {cls!r} (status {status!r}); the driver will not guess")
