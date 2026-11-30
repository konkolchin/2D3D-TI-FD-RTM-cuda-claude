"""Run a project's ladder, resumably: one invocation owns the orchestration.

    python3.10 -I <core>/bin/aec core.loop.controller [--root ROOT] [--targets-dir DIR]
                                     [--autonomous | --hitl] [--gpu-approved] [--timeout S]

The mode: --autonomous or --hitl names it for this run only. With neither, the human's switch
decides (core.autonomy: .aec/autonomy.yaml, matching its decision-log line; hitl when none is
set). A switch whose file and log disagree refuses the run (exit 2), naming why. Every run states
its mode on stderr and appends it to evidence/autonomy_runs.jsonl, which core.verdict reports.

What a complete run contains is read from project.yaml (Project.gates(), in
ladder order) and nowhere else; how to evaluate a gate is read from
contracts/gates.yaml. Evidence is the checkpoint: a cell whose artifact is
green and current (core.verdict) is skipped, everything else is run, and a
restart resumes at the first unfinished cell. The controller never invents a
patch: `request_patch` exits with a handoff for an agent, after which the same
command resumes.

Order: gates in ladder order; a common gate is one cell, a per-target gate one
cell per target. The ladder stops at the first required cell that is not
green -- a later gate is not reachable while an earlier one is red. A
non-required cell is run and recorded; its result never stops the ladder.

Per cell, the budget comes FIRST (core.loop.driver): the work unit is
`<gate>.<target>`, its caps come from budgets.yaml and its consumption from
core.state. Then the gate runs as a subprocess, by the entry-point contract
(contracts/README.md): started through the core's launcher
(core.loop.gates.child_argv -> core.launch.argv: <interpreter> -I <core>/bin/aec),
with the project passed by --root and AEC_PROJECT_ROOT, never by the import
path, and a finite timeout that kills the gate's process group.

Before the first gate that touches the GPU (gates.yaml touches_device, read
against the target's run_wrapper), on a machine scope.yaml calls shared -- or
does not say, which is read as shared -- the controller stops with a
judgement, question use_gpu_on_shared_host (core.loop.gpu_series: the human
approves a bounded series of passes; it covers the device gates of a pass
until it ends), unless it was started with
--gpu-approved; it passes that flag on to the gates, which record it. The agent
can pass the flag itself: this is a stop and a record, not an enforcement.
The controller reads the ONE artifact the gate names; a missing or invalid
artifact, an exit code outside 0/1/2 or one that contradicts the artifact,
and a timeout all become a harness artifact the controller writes to the
cell's file -- never a pass.

Exit codes:
   0  every required cell is green
   1  not done: a gate failed and no patch can help (env, harness,
      unclassified), or a gate the core has not built yet stays not verified
      (every other cell ran; the unbuilt gate is named)
   2  the project cannot run: invalid, scope incomplete, a gate the registry
      does not know, or core.state refused to record a budget
   3  a budget is exhausted -- never 20
   4  the state lock is held by another invocation: nothing more ran
  20  a handoff: ONE JSON object on stdout,
      {"action": "request_patch" | "judgement", "gate", "target", "class",
       "artifact", "question", "detail"}
      `detail` is null, or for a request_patch whose artifact names the first
      error lines of a red build (the build gate's payload.first_errors):
      {"reason", "first_errors"} -- the compile error the patch must answer
A run wrapper's own failure (125) never reaches this list: the adapter gate
records it as class env, so it is exit 1.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

from core import state
from core.evidence.validate import InvalidArtifactError, validate_artifact
from core.evidence.write import EVIDENCE_DIRNAME, build_artifact, write_evidence
from core.loop import autonomy, driver, gates
from core.paths import project_root
from core.project import COMMON, load_project
from core.tree import project_recipe_hash
from core.verdict import REFERENCE_FREEZE, cell_artifact

EXIT_GREEN, EXIT_BLOCKED, EXIT_CONFIG, EXIT_BUDGET, EXIT_HANDOFF = 0, 1, 2, 3, 20
EXIT_LOCKED = state.LOCK_EXIT_CODE  # 4: another invocation holds the state lock
DEFAULT_TIMEOUT = 3600
KILL_GRACE_S = 10
GPU_QUESTION = "may the GPU be used now"
# The questions a judgement handoff asks, by class. Only delegable questions
# can be put to an AI verifier; autonomy.route decides who answers.
QUESTIONS = {"flaky": "flaky_disposition", "hitl": "retry_worthwhile", "known_gap": "quarantine_failure"}
# The weakening gate's fence (core.weakening.surface): a test-surface change is the reserved
# question below, whatever its class's own question would be.
SURFACE_QUESTION = "approve_test_surface_change"


def surface_touched(artifact: dict | None) -> bool:
    payload = (artifact or {}).get("payload")
    return (bool(artifact) and artifact.get("status") == "escalated" and isinstance(payload, dict)
            and payload.get("reason_code") == "test_surface_touched")


# A flaky result is never retried into green for free: its judgement spends an
# iteration like any failed one.
SPENDS_ITERATION = frozenset({"request_patch", "flaky", "known_gap", "hitl"})


def cell_files(root: Path, gate: str, target: str) -> list[Path]:
    """The file(s) that hold a cell's artifact: one per cell, two for reference_freeze."""
    ev = Path(root) / EVIDENCE_DIRNAME
    if gate == REFERENCE_FREEZE:
        return [ev / f"{REFERENCE_FREEZE}.json", ev / f"{REFERENCE_FREEZE}-env.json"]
    return [ev / f"{gate}__{target}.json"]


def _read(path: Path) -> dict | None:
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
        validate_artifact(doc)
    except (OSError, ValueError, InvalidArtifactError):
        return None
    doc["_path"] = str(path)
    return doc


def current_artifact(root: Path, gate: str, target: str, recipe_hash: str) -> dict | None:
    """The artifact that decides the cell now, chosen by the verdict's own rule."""
    found = [a for a in (_read(p) for p in cell_files(root, gate, target)) if a is not None]
    chosen = cell_artifact(found, gate, target, recipe_hash)
    if chosen is not None and "_path" not in chosen:
        chosen = next((a for a in found if {k: v for k, v in a.items() if k != "_path"} == chosen), chosen)
    return chosen


# The controller's own harness artifacts carry a payload.reason_code from this
# closed list (contracts/README.md, "The controller's reason codes"); _harness
# refuses any other, so the selftest and a reader can match on codes.
HARNESS_CODES = {
    "gate_timeout": "a deadline with budget left fired -- the adapter's inside the gate, or the gate's "
                    "own, or the controller's backstop: one reason whichever level noticed",
    "budget_exhausted": "the gate's deadline was the project's remaining wall-clock budget, and it ran out",
    "gate_crashed": "the gate exited outside the contract's 0, 1 or 2 (a crash, a signal)",
    "gate_no_artifact": "the gate exited within the contract but named no valid evidence v2 artifact",
    "artifact_wrong_cell": "the artifact the gate named is for another gate or target",
    "exit_contradicts_artifact": "the gate's exit code contradicts its artifact's status or class",
    "common_gate_unmasked": "a common device gate could not be confined to exactly one card (no card "
                            "named, no UUID read, no target layer): it is never run unmasked",
}


def refusal(returncode: int, artifact: dict | None, gate: str, target: str) -> tuple[str, str] | None:
    """(reason_code, why) the controller cannot take this run's artifact at its word, or None."""
    if artifact is None:
        if returncode not in (0, 1, 2):
            return "gate_crashed", f"the gate exited {returncode} and named no valid evidence v2 artifact"
        return "gate_no_artifact", "the gate named no valid evidence v2 artifact on its last stdout line"
    if (artifact.get("gate"), artifact.get("target")) != (gate, target):
        return "artifact_wrong_cell", (f"the artifact is for {artifact.get('gate')}/{artifact.get('target')}, "
                                       f"the gate was called for {gate}/{target}")
    if returncode not in (0, 1, 2):
        return "gate_crashed", f"the gate exited {returncode}; the contract allows 0, 1 or 2"
    passed = artifact.get("status") == "pass"
    if (returncode == 0) != passed:
        return "exit_contradicts_artifact", f"exit {returncode} contradicts status {artifact.get('status')!r}"
    if returncode == 2 and artifact.get("class") != "harness":
        return "exit_contradicts_artifact", \
            f"exit 2 (could not evaluate) contradicts class {artifact.get('class')!r}"
    return None


def reconcile(returncode: int, artifact: dict | None, gate: str, target: str) -> str | None:
    """Why the controller cannot take this run's artifact at its word, or None when it can."""
    found = refusal(returncode, artifact, gate, target)
    return found[1] if found else None


PATCH_DETAIL_LINES = 8


def patch_detail(artifact: dict | None) -> dict | None:
    """What a patch request shows beside the artifact: the first error lines a red build recorded
    (core.loop.adapter_gate, gate build), already shown with the trees' paths by name. None when
    the artifact carries none: the artifact itself is then what the agent reads."""
    payload = (artifact or {}).get("payload") or {}
    errors = payload.get("first_errors")
    if not isinstance(errors, list) or not errors:
        return None
    return {"reason": str(payload.get("reason", "")), "first_errors": [str(e) for e in errors[:PATCH_DETAIL_LINES]]}


class _Unrecorded(Exception):
    """core.state did not record the budget (4: the lock is held; else refused): the loop stops."""

    def __init__(self, unit: str, rc: int):
        super().__init__(unit, rc)
        self.unit, self.rc = unit, rc


class Controller:
    def __init__(self, root: Path, targets_dir: Path | None, autonomous: bool, timeout: float,
                 gpu_approved: bool = False, shared: bool = True, cpu_only: bool = False,
                 scope_refusal: str | None = None, common_card: str | None = None):
        self.root, self.targets_dir = Path(root), targets_dir
        self.common_card = common_card  # the target whose card the common gates run on (gpu_series.card_target)
        self.autonomous, self.timeout = autonomous, timeout
        self.gpu_approved, self.shared, self.cpu_only = gpu_approved, shared, cpu_only
        self.scope_refusal = scope_refusal  # set: no device gate runs, whatever the flags
        self.series: dict[str, tuple] = {}  # target -> (approval, pass number) of this pass
        self.project = load_project(self.root, targets_dir=targets_dir)
        self.recipe_hash = project_recipe_hash(self.project, self.root)
        from core.verdict import loop_context
        self.context = loop_context(self.root, self.project, targets_dir)

    # -- one gate run -----------------------------------------------------
    def _harness(self, gate: str, target: str, reason: str, detail: dict) -> dict:
        if detail.get("reason_code") not in HARNESS_CODES:
            raise ValueError(f"controller: reason_code {detail.get('reason_code')!r} is not in HARNESS_CODES; "
                             "declare it there and in contracts/README.md first")
        from core import pins
        try:
            pinned = pins.pins_hash(self.root)
        except FileNotFoundError:
            pinned = "none"
        artifact = build_artifact(gate=gate, target=target, block=gate, cls="harness", status="fail",
                                  pins_hash=pinned, recipe_hash=self.recipe_hash, input_hashes=[],
                                  payload={"reason": reason, "written_by": "controller", **detail})
        name = cell_files(self.root, gate, target)[-1].stem
        artifact["_path"] = str(write_evidence(artifact, name, self.root / EVIDENCE_DIRNAME))
        return artifact

    def _run_facts(self, entry, target: str, argv: list[str], returncode, err: str | None) -> dict:
        """What a harness artifact may say about a gate run: the module, how many
        arguments, the return code, and where its output is kept -- never the argv
        itself nor the output (a value can be in either; evidence is shipped)."""
        from core import adapters
        return {"module": entry.module, "arguments": len(argv), "returncode": returncode,
                "output": adapters.keep_output(self.root, f"{entry.gate}__{target}.gate", err or "")}

    def common_mask(self, gate_id: str) -> tuple[dict | None, str | None]:
        """(the environment confining a common device gate to its card, None) or (None, why it
        cannot be confined). The card is the one the common gates run on (gpu_series.card_target);
        its UUID is the approved series' device, else the card's own as the target layer reads it
        (under --gpu-approved, or on a dedicated host where no approval is asked)."""
        from core.loop import gpu_series as S
        card, unnamed = S.card_target(COMMON, self.project.targets, self.common_card)
        if card is None:
            return None, f"the common gate cannot be masked to a card: {unnamed}"
        uuid = S.common_card_uuid(self.series, card, self.targets_dir)
        env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
        try:
            return S.common_mask_env(uuid, env), None
        except ValueError as exc:
            return None, f"{exc} (card {card}); it is never run unmasked"

    def run_gate(self, entry: gates.EntryPoint, target: str, *, mask: dict | None = None) -> dict:
        # Through the launcher (python -I <core>/bin/aec), never -m: the project
        # root is the cwd and the agent writes it. The project is passed by
        # --root and AEC_PROJECT_ROOT, never by the import path.
        # Timeouts nest strictly: the gate's deadline is one margin inside the
        # controller's (and the adapter's one margin inside the gate's). Every
        # gate takes the common arguments, whether or not it acts on them.
        from core.loop.adapter_gate import nested
        argv = gates.child_argv(entry, target, self.root, targets_dir=self.targets_dir,
                                gpu_approved=self.gpu_approved, cpu_only=self.cpu_only,
                                timeout=nested(self.gate_timeout(entry.gate, target)),
                                budget_deadline=self.budget_bound(entry.gate, target))
        env = dict(mask) if mask is not None else {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
        env.pop("PYTHONPATH", None)
        env.update(AEC_PROJECT_ROOT=str(self.root))
        proc = subprocess.Popen(argv, cwd=self.root, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, start_new_session=True)
        try:
            out, err = proc.communicate(timeout=self.gate_timeout(entry.gate, target))
        except subprocess.TimeoutExpired:
            # TERM first: the gate forwards it to the run wrapper's group, and the
            # wrapper to its command's (each in a group of its own); then KILL.
            os.killpg(proc.pid, signal.SIGTERM)
            try:
                proc.wait(timeout=KILL_GRACE_S + 5)
            except subprocess.TimeoutExpired:
                pass
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            try:  # a descendant that left the group can hold the pipes: do not wait for it
                _, err = proc.communicate(timeout=KILL_GRACE_S)
            except subprocess.TimeoutExpired:
                err = ""
                for pipe in (proc.stdout, proc.stderr):
                    pipe.close()
            return self._harness(entry.gate, target, f"the gate timed out after {self.timeout}s",
                                 {**self._run_facts(entry, target, argv, None, err),
                                  "reason_code": "budget_exhausted" if self.budget_bound(entry.gate, target)
                                  else "gate_timeout"})
        lines = out.strip().splitlines()
        path = Path(lines[-1]) if lines else None
        artifact = _read(path) if path is not None and path.is_file() else None
        found = refusal(proc.returncode, artifact, entry.gate, target)
        if found:
            code, problem = found
            return self._harness(entry.gate, target, problem,
                                 {**self._run_facts(entry, target, argv, proc.returncode, err),
                                  "reason_code": code})
        return artifact

    # -- the ladder ---------------------------------------------------------
    def budget(self, unit: str) -> tuple[dict, dict]:
        """This unit's consumption and caps -- read from the ledger, core.state's witness."""
        # A fresh unit's counts are explicit zeros: decide() reads an absent count as "no budget".
        consumed = {f: 0 for f in state.BUDGET_FIELDS}
        consumed.update(state.ledger_consumption().get(unit, {}))
        return consumed, state.unit_caps(state.load_budgets(), unit)

    def total(self) -> tuple[dict, dict]:
        """The project-wide consumption over all units, and per_project's caps."""
        ledger = state.ledger_consumption()
        spent = {f: sum(u.get(f, 0) for u in ledger.values()) for f in state.BUDGET_FIELDS}
        return spent, state.load_budgets()["per_project"]

    def record(self, unit: str, **amounts: int) -> int:
        """core.state record-budget for `unit`; its exit code (3: a cap is exhausted)."""
        args = ["record-budget", unit]
        for k, v in amounts.items():
            args += [f"--{k.replace('_', '-')}", str(v)]
        if self.targets_dir is not None:
            args += ["--targets-dir", str(self.targets_dir)]
        with open(os.devnull, "w") as quiet:
            saved, sys.stderr = sys.stderr, quiet
            try:
                rc = state.main(args)
            except SystemExit as exc:  # state_lock refuses by SystemExit(4)
                rc = exc.code if isinstance(exc.code, int) else 1
            finally:
                sys.stderr = saved
        if rc not in (0, state.BUDGET_EXIT_CODE):
            raise _Unrecorded(unit, rc)
        return rc

    def budget_bound(self, gate_id: str, target: str) -> bool:
        """Whether this gate run's deadline is the project's remaining wall-clock budget
        (rather than --timeout): then running out of time IS the budget running out."""
        consumed, caps = self.budget(f"{gate_id}.{target}")
        cap = caps.get("max_wall_clock_s")
        return cap is not None and float(cap - consumed.get("wall_clock_s", 0)) <= self.timeout

    def gate_timeout(self, gate_id: str, target: str) -> float:
        """This gate run's deadline, from the project's budgets: what is left of the unit's
        max_wall_clock_s, bounded by --timeout; --timeout alone when no wall clock is capped."""
        consumed, caps = self.budget(f"{gate_id}.{target}")
        cap = caps.get("max_wall_clock_s")
        if cap is None:
            return self.timeout
        return max(1.0, min(self.timeout, float(cap - consumed.get("wall_clock_s", 0))))

    def touches_device(self, gate_id: str, target: str) -> bool:
        # `adapter` gates run the project's code and count as touching the device,
        # under --cpu-only too unless the gate's module APPLIES it (runs_cpu_only);
        # `always` gates (preflight) touch it regardless.
        if self.cpu_only and gates.runs_cpu_only(gate_id):
            return False
        return gates.touches_device(gate_id)

    def cells(self):
        for gate in self.project.gates():
            for target in ((COMMON,) if gate.scope == COMMON else self.project.targets):
                yield gate, target

    def _ladder(self) -> int:
        # A gate the registry knows but the core has not built is not a refusal:
        # every other cell runs, and that one stays not verified, named (exit 1).
        not_built = dict(gates.unbuilt(self.project))
        cpu_only_stopped: list[str] = []  # cells a CPU-only run leaves not verified, by request
        for gate, target in self.cells():
            if gate.id in not_built:
                continue
            if self.cpu_only and not gates.runs_cpu_only(gate.id):
                # A gate that would touch the card under --cpu-only -- preflight always,
                # or an adapter gate whose module does not apply cpu_only_env -- is never
                # started under --cpu-only: not verified, named, never retried, and never
                # run on a shared card without the human's yes.
                not_built.setdefault(gate.id, f"gate {gate.id}: CPU-only run by request: not started, it cannot "
                                              "run CPU-only (it touches the device, or does not apply "
                                              "cpu_only_env); run without --cpu-only, with the human's GPU "
                                              "approval, to verify it")
                continue
            have = current_artifact(self.root, gate.id, target, self.recipe_hash)
            if have is not None and gate.id != REFERENCE_FREEZE and driver.is_green(have, context=self.context):
                continue
            unit = f"{gate.id}.{target}"
            first = driver.decide(None, *self.budget(unit))
            if first["action"] != "stop_budget":
                first = driver.decide(None, *self.total())
            if first["action"] == "stop_budget":
                return self.stop_budget(gate.id, target, first)
            if self.scope_refusal and self.touches_device(gate.id, target):
                # The scope that says whether the card may be used is not the frozen one: no
                # device gate runs -- not under --gpu-approved, not under a series -- refused by name.
                not_built[f"{gate.id}.{target}"] = (f"gate {gate.id}/{target}: refused, reason_code "
                                                    f"{self.scope_refusal}")
                continue
            if self.shared and not self.gpu_approved and self.touches_device(gate.id, target):
                # The human approves a bounded SERIES of passes, once (core.loop.gpu_series);
                # without a valid one, or with a foreign process on the card, ask again.
                stop = self.series_covers(gate.id, target)
                if stop is not None:
                    return stop
                self.gpu_approved = True  # this one gate, under the series
            entry = gates.entry_point(gate.id, scope=gate.scope)
            device = self.touches_device(gate.id, target)
            mask = None
            if device and gate.scope == COMMON:
                # A common gate has no target wrapper to confine it: the core masks its whole process
                # tree to exactly its card, by UUID - or does not run it. Approved or not: on a
                # dedicated host (scope shared: false) no approval is asked, and an unmasked common
                # gate on a two-card host would run - and be timed - on whichever card it found.
                mask, refused = self.common_mask(gate.id)
                if refused:
                    self.gpu_approved = False
                    self._harness(gate.id, target, refused, {"reason_code": "common_gate_unmasked"})
                    print(f"controller: {gate.id}/{target}: refused, reason_code common_gate_unmasked -- "
                          f"{refused}", file=sys.stderr)
                    return EXIT_BLOCKED
            started = time.monotonic()
            budget_bound = self.budget_bound(gate.id, target)
            ran = self.run_gate(entry, target, mask=mask)
            if device:
                # One approval is for one GPU gate: the next one asks again.
                self.gpu_approved = False
            # Whole seconds, rounded UP: a budget is never under-counted in the
            # agent's favour (a 0.9 s run spends 1 s, not 0).
            spent = self.record(unit, wall_clock_s=math.ceil(time.monotonic() - started))
            # One reason, one code, whichever timer noticed: a run ended because the
            # wall-clock budget ran out is a budget stop (exit 3), never harness.
            # Whichever timer fired -- the controller's, the gate's or the adapter's --
            # a deadline derived from the budget reports budget_exhausted.
            if budget_bound and (ran or {}).get("payload", {}).get("reason_code") == "budget_exhausted":
                # The budget is recorded as spent IN FULL, whatever the clock read.
                used, caps = self.budget(unit)
                left = caps.get("max_wall_clock_s", 0) - used.get("wall_clock_s", 0)
                if left > 0:
                    self.record(unit, wall_clock_s=left)
                return self.stop_budget(gate.id, target, {"reason": "budget exhausted: the wall-clock budget ran out "
                                                                    "during the gate run"})
            if spent == state.BUDGET_EXIT_CODE:
                return self.stop_budget(gate.id, target, {"reason": "the gate run spent the budget"})
            artifact = current_artifact(self.root, gate.id, target, self.recipe_hash)
            try:
                decision = driver.decide(artifact, *self.budget(unit), context=self.context)
            except driver.UndecidableError as exc:
                print(f"controller: {gate.id}/{target}: undecidable -- {exc}", file=sys.stderr)
                return EXIT_BLOCKED
            action = decision["action"]
            if action == "stop_green" or not gate.required:
                continue
            if action == "stop_cpu_only":
                # Not evidence about the target, and nothing wrong: the next cell runs (the ruling on wall 8).
                cpu_only_stopped.append(f"{gate.id}/{target}: {decision['reason']}")
                continue
            if action == "stop_budget":
                return self.stop_budget(gate.id, target, decision)
            if action == "request_patch" or (action == "escalate" and decision.get("class") in SPENDS_ITERATION):
                if self.record(unit, iterations=1) == state.BUDGET_EXIT_CODE:
                    return self.stop_budget(gate.id, target, {"reason": "this iteration exhausts the budget"})
            if action == "request_patch":
                return self.handoff("request_patch", decision, None, detail=patch_detail(artifact))
            if action == "escalate" and surface_touched(artifact):
                # The weakening gate's fence: the patch series changed the test surface. Only a
                # human approves that, for this exact change - never the hitl retry question.
                payload = artifact.get("payload") or {}
                print(f"controller: {gate.id}/{target}: stop -- the patch series changes the test surface; "
                      f"a human decides. To accept exactly this change, record {SURFACE_QUESTION} answering "
                      f"\"approve sha256:{payload.get('surface_sha256')}\". The diff:", file=sys.stderr)
                print(str(payload.get("surface_diff", "")), file=sys.stderr)
                try:
                    return self.handoff("judgement", decision, SURFACE_QUESTION)
                except autonomy.ReservedDecisionError as exc:
                    print(f"controller: {gate.id}/{target}: {exc}", file=sys.stderr)
                    return EXIT_BLOCKED
            if action == "escalate" and decision.get("class") in QUESTIONS:
                try:
                    return self.handoff("judgement", decision, QUESTIONS[decision["class"]])
                except autonomy.ReservedDecisionError as exc:
                    print(f"controller: {gate.id}/{target}: {exc}", file=sys.stderr)
                    return EXIT_BLOCKED
            print(f"controller: {gate.id}/{target}: {action} -- {decision.get('reason')}", file=sys.stderr)
            return EXIT_BLOCKED
        if not_built or cpu_only_stopped:
            if self.cpu_only:
                from core.verdict import CPU_ONLY_RUN
                print(f"controller: {CPU_ONLY_RUN} (the run was CPU-only by request; nothing in it is wrong)",
                      file=sys.stderr)
            for why in [*not_built.values(), *cpu_only_stopped]:
                print(f"controller: not verified -- {why}", file=sys.stderr)
            return EXIT_BLOCKED
        return EXIT_GREEN

    def series_covers(self, gate_id: str, target: str) -> int | None:
        """None when the approved series covers this device gate now; else the stop (exit 20, or 1
        in autonomous mode: the question is reserved)."""
        from core.loop import gpu_series as S
        from core.paths import CORE_ROOT
        # A common cell runs on a real card and is judged against that card's series (one series per
        # card covers its passes, the common gates included); "common" itself names no card.
        card, unnamed = S.card_target(target, self.project.targets, self.common_card)
        if card is None:
            print(f"controller: {gate_id}/{target}: the GPU series cannot be judged -- {unnamed}", file=sys.stderr)
            return EXIT_BLOCKED
        device_gates = S.card_gates(((g.id, t) for g, t in self.cells()), card, self.touches_device,
                                    targets=self.project.targets, common_card=self.common_card)
        freeze = S.freeze_commit(self.root)

        def ask(why: str) -> int:
            print(f"controller: {gate_id}/{target}: the GPU series stops -- {why}. "
                  + S.ask_text(card, device_gates, freeze=freeze, aec=str(Path(CORE_ROOT) / "bin" / "aec")),
                  file=sys.stderr)
            try:
                return self.handoff("judgement", {"gate": gate_id, "target": target, "class": None,
                                                  "artifact": None}, S.QUESTION)
            except autonomy.ReservedDecisionError as exc:
                print(f"controller: {gate_id}/{target}: {exc}", file=sys.stderr)
                return EXIT_BLOCKED

        why, note = S.cover(self.root, target=card, gate_id=gate_id, device_gates=device_gates,
                            recipe_hash=self.recipe_hash, targets_dir=self.targets_dir, active=self.series)
        if why is not None:
            return ask(why)
        if note:
            print(f"controller: {note}", file=sys.stderr)
        return None

    def handoff(self, action: str, decision: dict, question: str | None, *, route: bool = True,
                detail: dict | None = None) -> int:
        if question is not None and route:
            autonomy.route(question, self.autonomous)  # a reserved question raises here, before any output
        print(json.dumps({"action": action, "gate": decision.get("gate"), "target": decision.get("target"),
                          "class": decision.get("class"), "artifact": decision.get("artifact"),
                          "question": question, "detail": detail}, sort_keys=True))
        return EXIT_HANDOFF

    def run(self) -> int:
        """The ladder; a budget that cannot be recorded stops it -- never run unaccounted."""
        try:
            return self._ladder()
        except _Unrecorded as exc:
            if exc.rc == state.LOCK_EXIT_CODE:
                print(f"controller: {exc.unit}: the state lock is held by another invocation; nothing more "
                      "runs until it is released", file=sys.stderr)
                return EXIT_LOCKED
            print(f"controller: {exc.unit}: core.state refused to record the budget (exit {exc.rc})",
                  file=sys.stderr)
            return EXIT_CONFIG

    @staticmethod
    def stop_budget(gate: str, target: str, decision: dict) -> int:
        print(f"controller: {gate}/{target}: {decision['reason']}. {decision.get('detail', '')}", file=sys.stderr)
        return EXIT_BUDGET


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="core.loop.controller",
                                     description="run the project's ladder, resumably")
    parser.add_argument("--root", type=Path, default=None)
    parser.add_argument("--targets-dir", type=Path, default=None)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--autonomous", action="store_true",
                      help="this run only: the agent answers the delegable judgements (default: the human's "
                           "switch, core.autonomy)")
    mode.add_argument("--hitl", action="store_true", help="this run only: every judgement goes to the human")
    parser.add_argument("--gpu-approved", action="store_true",
                        help="the human has just said yes to using the GPU (recorded by every gate)")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT)
    parser.add_argument("--cpu-only", action="store_true",
                        help="run every gate CPU-only (under cpu_only_env, no run wrapper); an `adapter` gate "
                             "then does not touch the device, so the shared-GPU stop does not ask for it")
    parser.add_argument("--common-card", default=None,
                        help="the target whose card the common gates (selftest) run on; needed on a shared host "
                             "only when the project declares several targets. That target's GPU series lists them")
    args = parser.parse_args(argv)
    try:
        root = Path(args.root) if args.root else project_root()
        os.environ["AEC_PROJECT_ROOT"] = str(root)
        project = load_project(root, targets_dir=args.targets_dir)
        problems = gates.problems(project, include_unbuilt=False)
        from core import scope
        missing = scope.missing(root)
        state.load_budgets()  # BudgetsError: no budgets, no loop -- exit 2, never a traceback
    except Exception as exc:  # noqa: BLE001 -- the project cannot run at all
        print(f"controller: {type(exc).__name__}: {exc}", file=sys.stderr)
        from core.project import ProjectError
        if isinstance(exc, ProjectError):
            # On a project just made by core.init_project, project.yaml is the template's: its
            # components and targets are unset until intake and adapt fill them (README, step 6).
            print("controller: the controller runs only on a project past onboarding, intake and adapt: "
                  "scope answered, project.yaml filled in, the reference frozen. On a project still being "
                  "set up this refusal is expected; follow the playbooks first", file=sys.stderr)
        return EXIT_CONFIG
    if missing:
        print("controller: the scope is incomplete -- unanswered: " + ", ".join(missing), file=sys.stderr)
        return EXIT_CONFIG
    if problems:
        print("controller: the ladder cannot run:", file=sys.stderr)
        for p in problems:
            print(f"  {p}", file=sys.stderr)
        return EXIT_CONFIG
    # machine.shared from the scope the freeze recorded, never from a live edit of it; a scope
    # changed since the freeze refuses every device gate by name (core.loop.gpu_series.device_policy).
    from core.loop import gpu_series
    shared, scope_refusal = gpu_series.device_policy(root)
    # The mode: a flag names it for this run only; otherwise the human's switch (core.autonomy), which
    # refuses, naming why, when its file and the decision log disagree.
    from core import autonomy as switch
    try:
        mode = resolve_mode(root, autonomous=args.autonomous, hitl=args.hitl)
    except switch.SwitchError as exc:
        print(f"controller: the autonomy switch is refused -- {exc}", file=sys.stderr)
        return EXIT_CONFIG
    print(f"controller: autonomy {switch.describe(mode)}; {switch.llm_spend_text(root)}", file=sys.stderr)
    controller = Controller(root, args.targets_dir, mode["mode"] == "auto", args.timeout,
                            gpu_approved=args.gpu_approved, shared=shared, cpu_only=args.cpu_only,
                            scope_refusal=scope_refusal, common_card=args.common_card)
    try:
        record_mode(root, mode, controller.recipe_hash)
    except OSError as exc:
        print(f"controller: the run's autonomy mode cannot be recorded ({exc}); nothing runs unrecorded",
              file=sys.stderr)
        return EXIT_CONFIG
    return controller.run()


MODE_LOG = "autonomy_runs.jsonl"


def resolve_mode(root: Path, *, autonomous: bool = False, hitl: bool = False) -> dict:
    """The run's mode: a flag for this run only, else the human's switch (raises SwitchError, named)."""
    from core import autonomy as switch
    if autonomous and hitl:
        raise switch.SwitchError("--autonomous and --hitl name opposite modes")
    if autonomous or hitl:
        return {"mode": "auto" if autonomous else "hitl", "source": "--autonomous" if autonomous else "--hitl",
                "decided_by": None, "at": None}
    return switch.current(root)


def record_mode(root: Path, mode: dict, recipe_hash: str) -> None:
    """One line per controller run in evidence/autonomy_runs.jsonl: the mode it used and where the
    mode came from, over which recipe. The verdict reads it to state the modes behind its evidence."""
    from datetime import datetime, timezone
    from core.evidence.write import confined_evidence_dir, open_in_dir
    ev = confined_evidence_dir(Path(root), create=True)
    entry = {"at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(), "mode": mode["mode"],
             "source": mode["source"], "decided_by": mode.get("decided_by"), "recipe_hash": recipe_hash}
    fd = open_in_dir(ev, MODE_LOG, os.O_WRONLY | os.O_APPEND | os.O_CREAT)
    with os.fdopen(fd, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, sort_keys=True) + "\n")


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
