"""The verdict: a pure reduction of evidence v2 artifacts to a gate x target matrix.

The same evidence directory must yield the same verdict on any host, forever.
`render_verdict` therefore decides cells from `gate`, `target`, `class`,
`status`, `recipe_hash` and the payload's run block of each artifact (plus
`payload.measurements`, reported and never a pass/fail bar). It ignores
`timestamp`, emits sorted lists, and calls nothing but the evidence
validator. The device facts the amd/ layer captured (`host_fingerprint`'s
gpus matched by its target uuids, and preflight's `payload.probe`) are read
for ONE thing, the origin (owner's decision of 2026-11-18): where the cells
were produced, compared with the declared target profile's arch. Origin never
changes a cell's state; it decides the CLI's exit code (0 only on the
declared target, 5 for a working claim) and a headline line.

Cells. Every gate of the project has one cell per target (`per_target`) or one
cell named "common" (`common`). A cell is
  green          a current artifact passed with class none (status pass), or
                 failed with class known_gap AND matches an
                 unexpired entry of the quarantine the caller passes (the
                 project's known-gaps record, a human decision; reported in
                 `quarantined`); `is_green` is the rule;
  red            any other current artifact: a failure of any other class,
                 void, escalated, class unclassified, a status nobody knows,
                 known_gap with no unexpired quarantine entry,
                 or a contradiction such as pass with a failure class:
                 there is no signal to pass on, and a red cell can never be
                 excused by allow_not_verified;
  not_verified   no current artifact: none exists, its recipe_hash is not
                 the current one (evidence over an older patch series decides
                 nothing), or it only reports status skipped (a skip has shown
                 nothing; the controller leaves a green cell alone instead of
                 writing a skip over it). Never rendered as green;
  not_applicable a gate that is not required and has no current artifact.
Two current artifacts for one cell: red if either is red. The choice is
`cell_artifact(artifacts, gate, target, recipe_hash)`, which the controller
imports too; it never reads a timestamp. (The gate contract keeps one file per
cell, `evidence/<gate>__<target>.json`, so a stale red cannot linger; the
verdict itself counts by content, not by file name.)

Which artifacts count. Each artifact is validated against evidence v2 WITH the
project's targets, so one naming a target the project does not list is
rejected. So is one for a gate the project does not declare, a per-target
gate's artifact with target "common", and a common gate's artifact with a real
target. Rejected artifacts are listed in `rejected` and never counted.

Staleness, and its one exception: `is_current(artifact, recipe_hash)`. The
reference_freeze artifact (gate reference_freeze, target common, core/frozen.py)
is written before any patch exists, so its recipe_hash is by construction the
pre-patch one; its validity is what frozen.assert_frozen establishes, not the
recipe. It alone is exempt. The controller's skip rule calls the same function.

Required cells: project.required_cells(), plus the common cells of
`reference_freeze` and `weakening` whatever project.yaml says -- the verdict
requires both artifacts (the frozen reference and the weakening detector are
rules that do not depend on the agent). A project that declares either gate
per_target is refused.

The freeze itself (audit I1): render_verdict takes `freeze_problems`, the
list core.frozen.assert_frozen returns for the project. Any problem makes the
reference_freeze cell red whatever artifact is on disk, so a project that was
never frozen, has no refs/, or is no git repository cannot pass. The CLI
always runs assert_frozen itself; an exception from it is a problem too. The
pure function leaves the check out only when a caller passes None, and the
output says whether it was made (`freeze.checked`).

Reference cells (audit H5): a `reference` cell is green only when its
artifact's payload names the refs/SHA256SUMS hash it judged against
(`sums_sha256`) and that equals the reference_freeze pass artifact's
payload.sums_sha256. A reference artifact without the field, with another
hash, or with no frozen hash to compare against, is not_verified with reason
"stale against the freeze", and listed in `stale_against_freeze`. A failed
reference stays red.

Budgets (audit H2): the verdict reports payload.budgets_hash of the
reference_freeze pass artifact (`at_freeze`) and of each cell's deciding
artifact (`seen`, by hash), lists cells whose artifact has no such field as
`not_recorded`, and lists cells under another hash than at freeze as
`changed_since_freeze`. That is a visible change, never red: a human may
change the budgets; it must only be impossible to change them unseen.

Anchors (audit I3, I8, H3): what the verdict's allowances and targets rest on
is anchored like the budgets. The freeze artifact records, at its payload top
level, scope_hash, target_profiles_hash, targets_dir, budgets_hash and
project_keys_hash. Each gate artifact records its facts in ONE place, the
common block payload.run (contract rule 6): core_copy, budgets_hash,
target_profile_hash, targets_dir, interpreter, changed_since_freeze and
scratch_of. Nothing is read from a gate artifact's payload top level; an
artifact without payload.run is listed as "written before the common block",
its facts read as not recorded, and its cell is not_verified outright
(NO_RUN_BLOCK; orchestrator's ruling): an artifact nobody can vouch for --
hand-written, or from before the preamble -- never counts toward a pass.

Binding rule (orchestrator's ruling): a change since the freeze to a
PROTECTED name (core.frozen.protected: scope_hash, target_profiles_hash,
targets_dir and the protected project.yaml keys) leaves the affected green
cells not_verified ("changed since freeze: <names>") until a new freeze --
never red, nothing failed, and no scope.yaml allowance covers it. Protected
changes come from the CLI's current core.frozen.changed_since_freeze and from
each cell's own payload.run.changed_since_freeze (the cell was produced while
it differed), and a cell whose target_profile_hash differs from the frozen
one is affected too. target_profiles_hash affects the per-target cells of the
targets whose profile changed (all per-target cells when that is not known);
the other protected names affect every required cell but reference_freeze.
Budgets and unprotected project.yaml keys stay visible facts in the headline.

Verdict: `fail` if any required cell is red; `pass` if every required cell is
green; `pass_partial` if every non-green required cell is not_verified on a
target named in allow_not_verified ("common" can never be named) AND at least
one target has every required cell green; otherwise `incomplete`. The
allowance is the human's answer in scope.yaml (verification.allow_not_verified);
the CLI reads it from there, never from its own arguments, and the output names
it with its source.

CLI:  python3.10 -I CORE/bin/aec core.verdict [PROJECT_ROOT] [--targets-dir DIR]
      PROJECT_ROOT defaults to the project core.paths resolves (AEC_PROJECT_ROOT
      or the cwd). Reads every *.json directly in <root>/evidence and nowhere
      else: the release gate cannot be pointed at a directory of someone's own
      artifacts (audit), and an evidence/ that is a symlink, or resolves outside
      the root, is refused. Prints the verdict as JSON on stdout, naming the
      directory it read (`evidence_dir`), and one summary line on stderr;
      pass_partial names the unverified targets. The allowance is
      read from <project>/scope.yaml with core.scope; no scope.yaml allows
      nothing. Exit 0 pass or pass_partial, 1 incomplete or fail, 2 unreadable
      (no project, no such directory, a file that is not JSON, a scope.yaml
      that cannot be read, an allowed target that is not a project target).
"""
from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from core.evidence.validate import InvalidArtifactError, validate_artifact
from core.frozen import changed_since_freeze, protected
from core.paths import ProjectNotFoundError, project_root, refuse_nested, scratch_of
from core.project import COMMON, ProjectError, load_project

SCHEMA_VERSION = "verdict.v2"
# Exit codes (contracts/README.md "Exit codes of every core CLI", AGENTS.md "Exit codes").
EXIT_OK, EXIT_NOT_OK, EXIT_UNREADABLE = 0, 1, 2
EXIT_WORKING_CLAIM = 5   # NOT success: a pass on a development host, or origin unknown
REFERENCE_FREEZE = "reference_freeze"
REFERENCE = "reference"
# The isolated delivery gate passes for real only inside its sandbox: a path-only pass is
# not_verified (the project and the core stayed readable to the delivery).
DELIVERY_ISOLATED = "delivery_isolated"
SANDBOXED = "sandboxed"
WEAKENING = "weakening"
MANDATORY_COMMON_GATES = (REFERENCE_FREEZE, WEAKENING)

GREEN, RED, NOT_VERIFIED, NOT_APPLICABLE = "green", "red", "not_verified", "not_applicable"


class VerdictError(ValueError):
    """The verdict cannot be rendered: the project or the arguments are malformed."""


def is_current(artifact: dict, recipe_hash: str) -> bool:
    """Whether `artifact` is evidence about the current recipe.

    True iff its recipe_hash equals `recipe_hash`, or it is the reference_freeze
    artifact (gate reference_freeze AND target common), which predates every
    patch by design. No other artifact is exempt.
    """
    if artifact.get("gate") == REFERENCE_FREEZE and artifact.get("target") == COMMON:
        return True
    return artifact.get("recipe_hash") == recipe_hash


@dataclass(frozen=True)
class QuarantineEntry:
    """One cell whose known_gap failure a human has accepted, until `expires` (inclusive).

    The caller reads these from the project's known-gaps record (Task A6); the
    verdict never reads a file or the clock itself.
    """
    gate: str
    target: str
    expires: _dt.date


def _quarantined(artifact: dict, quarantine, today) -> bool:
    if not quarantine:
        return False
    if today is None:
        raise VerdictError("a quarantine was given without today's date: expiry cannot be decided")
    return any(e.gate == artifact.get("gate") and e.target == artifact.get("target") and today <= e.expires
               for e in quarantine)


def is_green(artifact: dict, *, quarantine=(), today: _dt.date | None = None) -> bool:
    """Whether one artifact, taken alone, passes by its status and class. NOT a cell's
    status: cell_status (which builds on this) is the one rule the verdict and the loop
    driver share; it also asks for the run block and the freeze.

    Green is exactly: status pass with class none; or status fail with
    class known_gap when its cell matches an unexpired entry of `quarantine`
    (expiry judged against `today`, which the caller passes). Everything else is
    not green: a known_gap label without such an entry (an agent can write any
    label; quarantining is the human's), status skipped of any class (a skip
    shows nothing; in a cell the verdict renders it not_verified), a
    contradiction such as pass with a failure class.

    The quarantine matches by cell (gate, target), not by the individual
    failure: any known_gap failure of a quarantined cell is covered until the
    entry expires. A finer match (an id of the accepted failure) needs the
    known-gaps record of Task A6 to name one.
    """
    status, cls = artifact.get("status"), artifact.get("class")
    if status == "pass":
        return cls == "none"
    return status == "fail" and cls == "known_gap" and _quarantined(artifact, quarantine, today)


def _state(artifact: dict, quarantine=(), today=None) -> str:
    return GREEN if is_green(artifact, quarantine=quarantine, today=today) else RED


STALE_AGAINST_FREEZE = "stale against the freeze"
# A CPU-only run (--cpu-only) is not evidence about the target, and nothing in it is wrong (the
# orchestrator's ruling on the toy walk's wall 8): provenance's void cpu_only_run, and a green a gate
# reached CPU-only, are not verified - never red, never green. A CPU-only failure stays red.
CPU_ONLY_RUN = "CPU-only run: the device cells are not verified"
CPU_ONLY_PROVENANCE_CODE = "cpu_only_run"


def cpu_only_cell(artifact: dict) -> bool:
    """Whether the artifact is a CPU-only run's word about a device cell: provenance void with
    reason_code cpu_only_run, or a pass whose payload says cpu_only."""
    payload = artifact.get("payload") if isinstance(artifact.get("payload"), dict) else {}
    if artifact.get("status") == "void" and payload.get("reason_code") == CPU_ONLY_PROVENANCE_CODE:
        return True
    return artifact.get("status") == "pass" and payload.get("cpu_only") is True
PATH_ONLY = "path-only: the delivery passed without the sandbox, the project stayed readable"
# Cell currency (r205): a cell counts only under the core and the freeze it was produced under.
# A re-pin (core.lock) or a re-freeze leaves every device and common cell made before it not
# verified - never red - so the controller runs those gates again. reference_freeze/common is
# the freeze itself and is exempt.
STALE_CORE = "produced under another core than the pinned one (core.lock): run the gate again"
STALE_FREEZE = "produced under another freeze than the current one: run the gate again"
NO_CORE_LOCK = "core.lock unreadable"   # pinned_core's answer when no commit can be read: matches no cell
_HEX40 = frozenset("0123456789abcdef")


def _commit_ok(value) -> bool:
    return isinstance(value, str) and len(value) == 40 and set(value) <= _HEX40


def pinned_core(root: Path) -> str:
    """The commit the project pins its core at: core.lock's "commit", 40 lower-case hex digits.
    Anything else (no lock, unreadable, another shape) is NO_CORE_LOCK, which no artifact's
    code_sha equals, so no cell is current (fail closed)."""
    from core import init_project
    try:
        lock = json.loads((Path(root) / init_project.LOCK_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return NO_CORE_LOCK
    commit = lock.get("commit") if isinstance(lock, dict) else None
    return commit if _commit_ok(commit) else NO_CORE_LOCK


@dataclass(frozen=True)
class FreezeContext:
    """What a cell's status is judged against beyond its own artifact: the verified freeze's
    sums and target profiles, and which protected names differ from the freeze now (the CLI
    computes it with core.frozen.changed_since_freeze). Built by freeze_context()."""
    frozen_sums: str | None = None
    frozen_profiles: tuple = ()          # ((target, "sha256:..."), ...)
    now_protected: tuple = ()            # protected names that differ now
    changed_targets: frozenset = frozenset()   # targets whose profile differs now
    project_is_scratch: bool = False     # the judged project is a scratch copy (core.paths.scratch_of)
    # Cell currency (r205). current_core None: the caller judges no currency (the pure API's
    # default); the verdict CLI and the loop always pass pinned_core(root).
    current_core: str | None = None      # the pinned core's commit, or NO_CORE_LOCK
    freeze_id: str | None = None         # core.frozen.freeze_identity of the current freeze


def freeze_context(freeze_artifact: dict | None, *, targets=(), changed_since_freeze=None,
                   current_anchors: dict | None = None, project_is_scratch: bool = False,
                   current_core: str | None = None) -> FreezeContext:
    from core.frozen import freeze_identity
    freeze_id = freeze_identity(freeze_artifact) if freeze_artifact else None
    freeze_artifact = freeze_artifact or {}
    payload = freeze_artifact.get("payload") if isinstance(freeze_artifact.get("payload"), dict) else {}
    profiles = payload.get("target_profiles_hash") if isinstance(payload.get("target_profiles_hash"), dict) else {}
    now_protected = tuple(sorted({n for n in (changed_since_freeze or []) if protected(n)}))
    now_profiles = (current_anchors or {}).get("target_profiles_hash") or {}
    changed = {t for t in targets if t in profiles and t in now_profiles and now_profiles[t] != profiles[t]}
    if "target_profiles_hash" in now_protected and not changed:
        changed = set(targets)     # changed, but which profile is not known: all of them
    return FreezeContext(frozen_sums=_payload_str(freeze_artifact, "sums_sha256"),
                         frozen_profiles=tuple(sorted(profiles.items())),
                         now_protected=now_protected, changed_targets=frozenset(changed),
                         project_is_scratch=bool(project_is_scratch),
                         current_core=current_core, freeze_id=freeze_id)


def loop_context(root: Path, project, targets_dir: Path | None = None) -> FreezeContext:
    """The FreezeContext the loop controller judges a cell with, from the same facts the verdict
    CLI reads: the freeze artifact on disk, the protected names changed since the freeze, the
    current target profiles, and whether the project is a scratch copy. A freeze that cannot be
    read gives a context with no frozen sums (a reference cell is then never green)."""
    root = Path(root)
    try:
        freeze_art = json.loads((root / "evidence" / f"{REFERENCE_FREEZE}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        freeze_art = None
    try:
        changed = changed_since_freeze(root, targets_dir=targets_dir)
    except Exception:  # noqa: BLE001 - unreadable: fail closed, everything protected counts as changed
        changed = ["scope_hash", "targets_dir", "target_profiles_hash"]
    return freeze_context(freeze_art if isinstance(freeze_art, dict) else None, targets=tuple(project.targets),
                          changed_since_freeze=changed,
                          current_anchors=current_anchors(root, project, targets_dir),
                          project_is_scratch=scratch_of(root) is not None,
                          current_core=pinned_core(root))


def cell_status(artifact: dict | None, gate: str, target: str, *, quarantine=(),
                today: _dt.date | None = None, context: FreezeContext | None = None
                ) -> tuple[str, str | None, list[str]]:
    """THE status of cell (gate, target) decided by `artifact` (cell_artifact's choice):
    (state, reason, protected names). One rule for the verdict and the loop driver (A7),
    which derives stop_green from state == GREEN.

    state is RED or GREEN by is_green, then a GREEN turns NOT_VERIFIED (never red) when:
    the artifact has no payload.run (NO_RUN_BLOCK); a protected name differs from the freeze,
    now or when the artifact was written, or its target profile is not the frozen one
    ("changed since freeze: <names>"); a reference cell judged against other refs than the
    frozen ones (STALE_AGAINST_FREEZE); a delivery passed path-only (PATH_ONLY). No artifact
    is NOT_VERIFIED, reason None (the caller names "no artifact" / "stale" / "skipped").
    Without a `context` nothing is known of the freeze: a reference cell cannot be green.
    An escalated artifact whose reason_code is test_surface_touched (the weakening gate's fence:
    the patch series changed the test surface) is NOT_VERIFIED, TEST_SURFACE_CHANGED - a human
    decides; never red, and never green before the human's approval exists.
    """
    if artifact is None:
        return NOT_VERIFIED, None, []
    payload = artifact.get("payload")
    if artifact.get("status") == "escalated" and isinstance(payload, dict) \
            and payload.get("reason_code") == "test_surface_touched":
        return NOT_VERIFIED, TEST_SURFACE_CHANGED, []
    ctx = context or FreezeContext()
    if cpu_only_cell(artifact):
        return NOT_VERIFIED, CPU_ONLY_RUN, []
    state = _state(artifact, quarantine, today)
    if state != GREEN:
        return state, None, []
    if (gate, target) == (REFERENCE_FREEZE, COMMON):
        return GREEN, None, []
    run = _run(artifact)
    if run is None:
        return NOT_VERIFIED, NO_RUN_BLOCK, []
    if run["scratch_of"] is not None and not ctx.project_is_scratch:
        # synthetic passes are legal in a scratch copy: its artifacts are worthless anywhere else
        return NOT_VERIFIED, SCRATCH_ARTIFACT, []
    if ctx.current_core is not None:
        code = artifact.get("code_sha")
        if not _commit_ok(code) or code != ctx.current_core:
            return NOT_VERIFIED, STALE_CORE, []
        if ctx.freeze_id is None or _str(run.get("freeze_id")) != ctx.freeze_id:
            return NOT_VERIFIED, STALE_FREEZE, []
    names = {n for n in ctx.now_protected
             if n != "target_profiles_hash" or (target != COMMON and target in ctx.changed_targets)}
    cell_changed = run.get("changed_since_freeze")
    if isinstance(cell_changed, list):
        names.update(n for n in cell_changed if isinstance(n, str) and protected(n)
                     and (n != "target_profiles_hash" or target != COMMON))
    tp = _str(run.get("target_profile_hash"))
    if target != COMMON and tp is not None and dict(ctx.frozen_profiles).get(target) not in (None, tp):
        names.add("target_profiles_hash")
    if names:
        return NOT_VERIFIED, "changed since freeze: " + ", ".join(sorted(names)), sorted(names)
    if gate == REFERENCE and (ctx.frozen_sums is None or _payload_str(artifact, "sums_sha256") != ctx.frozen_sums):
        return NOT_VERIFIED, STALE_AGAINST_FREEZE, []
    if gate == DELIVERY_ISOLATED and _payload_str(artifact, "isolation") != SANDBOXED:
        return NOT_VERIFIED, PATH_ONLY, []
    return GREEN, None, []


def _stable_key(artifact: dict) -> tuple[str, str, str]:
    return (str(artifact.get("status")), str(artifact.get("class")),
            json.dumps(artifact, sort_keys=True, default=str))


def cell_artifact(artifacts: list[dict], gate: str, target: str, recipe_hash: str, *,
                  quarantine=(), today: _dt.date | None = None) -> dict | None:
    """The one artifact that decides cell (gate, target), or None.

    Among the artifacts for that cell that are `is_current` and not `skipped`
    (a skip is no evidence): a red one if any,
    otherwise a green one. Ties are broken by a stable order (status, class,
    then the artifact's canonical JSON), never by timestamp or input order, so
    the verdict and the controller pick the same artifact on any host. The
    caller passes artifacts already validated (render_verdict does).
    """
    current = sorted((a for a in artifacts
                      if a.get("gate") == gate and a.get("target") == target and is_current(a, recipe_hash)
                      and a.get("status") != "skipped"),
                     key=_stable_key)
    for wanted in (RED, GREEN):
        for a in current:
            if _state(a, quarantine, today) == wanted:
                return a
    return None


def _scopes(project) -> dict[str, tuple[str, bool]]:
    """gate id -> (scope, required), the mandatory common gates included."""
    scopes = {g.id: (g.scope, g.required) for g in project.gates()}
    for gate in MANDATORY_COMMON_GATES:
        if gate in scopes and scopes[gate][0] != COMMON:
            raise VerdictError(f"gate {gate!r} is declared {scopes[gate][0]}; it is a common gate "
                               f"(its artifact carries target {COMMON!r})")
        scopes[gate] = (COMMON, True)
    return scopes


def render_verdict(artifacts: list[dict], project, *, recipe_hash: str,
                   allow_not_verified: frozenset[str] = frozenset(),
                   quarantine=(), today: _dt.date | None = None,
                   allowance_source: str = "argument",
                   freeze_problems: list[str] | None = None,
                   verified_freeze: dict | None = None,
                   current_anchors: dict | None = None,
                   changed_since_freeze: list[str] | None = None,
                   project_is_scratch: bool = False,
                   declared_arch: dict | None = None, declared_role: dict | None = None,
                   current_core: str | None = None) -> dict[str, Any]:
    """Reduce evidence artifacts to the verdict matrix. Pure, deterministic, sorted.

    `quarantine` (QuarantineEntry items, default none) and `today` decide which
    known_gap failures are green; without an entry such a failure is red.
    """
    if quarantine and today is None:
        raise VerdictError("a quarantine was given without today's date: expiry cannot be decided")
    targets = tuple(project.targets)
    allow = frozenset(allow_not_verified)
    bad = sorted(t for t in allow if t == COMMON or t not in targets)
    if bad:
        raise VerdictError(f"allow_not_verified names {bad}: only targets of the project "
                           f"({', '.join(targets)}) can be allowed, never {COMMON!r}")
    scopes = _scopes(project)

    rejected: list[str] = []
    by_cell: dict[tuple[str, str], list[dict]] = {}
    for art in artifacts:
        gate = art.get("gate") if isinstance(art, dict) else None
        target = art.get("target") if isinstance(art, dict) else None
        where = f"{gate!r}/{target!r}"
        try:
            validate_artifact(art, targets=frozenset(targets))
        except InvalidArtifactError as exc:
            rejected.append(f"{where}: {exc}")
            continue
        if gate not in scopes:
            rejected.append(f"{where}: gate {gate!r} is not a gate of this project")
            continue
        scope = scopes[gate][0]
        if scope == COMMON and target != COMMON:
            rejected.append(f"{where}: {gate!r} is a common gate; its artifact's target is {COMMON!r}")
            continue
        if scope != COMMON and target == COMMON:
            rejected.append(f"{where}: {gate!r} is a per-target gate; {COMMON!r} is not a target")
            continue
        by_cell.setdefault((gate, target), []).append(art)

    cells: dict[str, dict[str, str]] = {}
    failures: list[dict] = []
    not_verified: list[dict] = []
    skipped: list[str] = []
    quarantined: list[str] = []
    measurements: dict[str, Any] = {}
    if verified_freeze is not None:
        # Only the freeze artifact assert_frozen verified may supply the frozen
        # hashes; any other passing reference_freeze artifact is rejected.
        kept = []
        for a in by_cell.get((REFERENCE_FREEZE, COMMON), []):
            if a.get("status") == "pass" and a != verified_freeze:
                rejected.append(f"'{REFERENCE_FREEZE}'/'{COMMON}': a passing artifact other than the verified "
                                f"evidence/reference_freeze.json is not counted")
            else:
                kept.append(a)
        by_cell[(REFERENCE_FREEZE, COMMON)] = kept
        freeze_passes = [verified_freeze]
    else:
        freeze_passes = sorted((a for a in by_cell.get((REFERENCE_FREEZE, COMMON), [])
                                if a.get("status") == "pass"), key=_stable_key)
    at_freeze = _budgets_hash(freeze_passes[0]) if freeze_passes else None
    frozen_sums = _payload_str(freeze_passes[0], "sums_sha256") if freeze_passes else None
    stale_ref: list[str] = []
    freeze_art = freeze_passes[0] if freeze_passes else {}
    core_copy_seen: dict[str, list[str]] = {}
    core_copy_unrecorded: list[str] = []
    profile_differs: list[str] = []
    before_block: list[str] = []
    scratch_cells: dict[str, list[str]] = {}
    bound: dict[str, list[str]] = {}       # cell -> the protected names that leave it not_verified
    ctx = freeze_context(freeze_art, targets=targets, changed_since_freeze=changed_since_freeze,
                         current_anchors=current_anchors, project_is_scratch=project_is_scratch,
                         current_core=current_core)
    frozen_profiles = dict(ctx.frozen_profiles)
    reasons: dict[str, str] = {}
    approved_changes: list[dict] = []
    origin_cells: dict[str, dict] = {}
    green_target_cells: list[str] = []
    budgets_seen: dict[str, list[str]] = {}
    budgets_unrecorded: list[str] = []
    budgets_changed: list[str] = []
    red_required = False
    blocking_targets: set[str] = set()   # not_verified required cells, by target
    uncovered = False                    # a not_verified required cell allow cannot cover

    for gate in sorted(scopes):
        scope, required = scopes[gate]
        for target in ((COMMON,) if scope == COMMON else targets):
            name = f"{gate}/{target}"
            arts = by_cell.get((gate, target), [])
            chosen = cell_artifact(arts, gate, target, recipe_hash, quarantine=quarantine, today=today)
            if chosen is not None:
                state, why, names = cell_status(chosen, gate, target, quarantine=quarantine, today=today,
                                                context=ctx)
                if why is not None:
                    reasons[name] = why
                if why == STALE_AGAINST_FREEZE:
                    stale_ref.append(name)
                if names:
                    bound[name] = names
                if (gate, target) != (REFERENCE_FREEZE, COMMON):
                    run = _run(chosen)
                    if run is None:
                        before_block.append(name)
                        run = {}
                    cc = _str(run.get("core_copy"))
                    if cc is None:
                        core_copy_unrecorded.append(name)
                    else:
                        core_copy_seen.setdefault(cc, []).append(name)
                    if _str(run.get("scratch_of")):
                        scratch_cells.setdefault(run["scratch_of"], []).append(name)
                    tp = _str(run.get("target_profile_hash"))
                    if target != COMMON and tp is not None and frozen_profiles.get(target) not in (None, tp):
                        profile_differs.append(name)
                    bh = _str(run.get("budgets_hash"))
                    if bh is None:
                        budgets_unrecorded.append(name)
                    else:
                        budgets_seen.setdefault(bh, []).append(name)
                        if at_freeze is not None and bh != at_freeze:
                            budgets_changed.append(name)
                if target != COMMON:
                    seen = observed_device(chosen)
                    if seen is not None:
                        origin_cells[name] = seen
                    if state == GREEN and required:
                        green_target_cells.append(name)
                payload = chosen.get("payload")
                if isinstance(payload, dict) and isinstance(payload.get("measurements"), dict):
                    measurements[name] = payload["measurements"]
                if state == GREEN and chosen.get("status") == "fail":
                    quarantined.append(name)
                approved = payload.get("approved") if isinstance(payload, dict) else None
                if state == GREEN and isinstance(approved, dict):
                    by, at, sha = (_str(approved.get(k)) for k in ("by", "at", "surface_sha256"))
                    approved_changes.append({"cell": name, "by": by or "?", "at": at or "?",
                                             "surface_sha256": sha or "?",
                                             "line": f"test surface changed, approved by {by or '?'} on "
                                                     f"{at or '?'} (sha256:{sha or '?'})"})
            else:
                state = NOT_VERIFIED if required else NOT_APPLICABLE
                if any(a.get("status") == "skipped" and is_current(a, recipe_hash) for a in arts):
                    skipped.append(name)
            if (gate, target) == (REFERENCE_FREEZE, COMMON) and freeze_problems:
                state = RED
                chosen = {"status": "frozen check failed", "class": "env"}
            cells.setdefault(gate, {})[target] = state
            if not required:
                continue
            if state == RED:
                red_required = True
                failures.append({"gate": gate, "target": target,
                                 "status": chosen.get("status"), "class": chosen.get("class")})
            elif state == NOT_VERIFIED:
                if name in reasons:
                    reason = reasons[name]
                    if reason in (NO_RUN_BLOCK, SCRATCH_ARTIFACT, TEST_SURFACE_CHANGED, STALE_CORE,
                                  STALE_FREEZE) or name in bound:
                        uncovered = True    # nobody can vouch for it / it changed what is verified
                elif name in skipped:
                    reason = "skipped"
                else:
                    reason = "stale recipe_hash" if arts else "no artifact"
                not_verified.append({"gate": gate, "target": target, "reason": reason})
                if target == COMMON or target not in allow:
                    uncovered = True
                if target != COMMON:
                    blocking_targets.add(target)

    fully_verified = [t for t in targets
                      if all(cells[g][t] == GREEN for g, (scope, req) in scopes.items()
                             if req and scope != COMMON)]
    if red_required:
        verdict = "fail"
    elif not not_verified:
        verdict = "pass"
    elif not uncovered and fully_verified:
        verdict = "pass_partial"
    else:
        verdict = "incomplete"

    failures.sort(key=lambda f: (f["gate"], f["target"], str(f["status"]), str(f["class"])))
    return {
        "schema_version": SCHEMA_VERSION,
        "verdict": verdict,
        "recipe_hash": recipe_hash,
        "cells": cells,
        "failures": failures,
        "not_verified": not_verified,
        "unverified_targets": sorted(blocking_targets),
        "rejected": sorted(rejected),
        "skipped": sorted(skipped),
        "quarantined": sorted(quarantined),
        "approved_surface_changes": sorted(approved_changes, key=lambda a: a["cell"]),
        "measurements": measurements,
        "allowance": {"targets": sorted(allow), "source": allowance_source},
        "stale_against_freeze": sorted(stale_ref),
        "freeze": {"checked": freeze_problems is not None, "problems": list(freeze_problems or []),
                   **({"lineage": freeze_lineage(verified_freeze)} if verified_freeze is not None else {})},
        "anchors": _anchors(freeze_art, current_anchors, targets, core_copy_seen, core_copy_unrecorded,
                            profile_differs, before_block, scratch_cells, bound,
                            changed_since_freeze),
        "origin": _counted_origin(_origin(targets, declared_arch, origin_cells, green_target_cells, declared_role),
                                  fully_verified),
        "budgets": {"at_freeze": at_freeze if at_freeze is not None else "not recorded",
                    "seen": {h: sorted(c) for h, c in sorted(budgets_seen.items())},
                    "not_recorded": sorted(budgets_unrecorded),
                    "changed_since_freeze": sorted(budgets_changed)},
    }


OLD_FREEZE_TARGETS_DIR = ("the freeze recorded targets_dir as a path of the machine it was made on (a freeze "
                          "made before targets_dir was recorded as kind and path): it compares only at that path "
                          "on that machine, so a clone elsewhere reads targets_dir as changed and its cells not "
                          "verified; a new freeze records it portably, and re-freezing is the person's decision")
OLD_FREEZE_TARGETS_DIR_AT = "a machine path (an old freeze)"


def _anchors(freeze_art: dict, now: dict | None, targets, core_copy_seen, core_copy_unrecorded,
             profile_differs, before_block, scratch_cells, bound, changed) -> dict:
    payload = freeze_art.get("payload") if isinstance(freeze_art.get("payload"), dict) else {}
    fz_scope = _str(payload.get("scope_hash"))
    fz_profiles = payload.get("target_profiles_hash") if isinstance(payload.get("target_profiles_hash"), dict) else {}
    old_freeze = isinstance(payload.get("targets_dir"), str) and bool(payload.get("targets_dir"))
    fz_dir = OLD_FREEZE_TARGETS_DIR_AT if old_freeze else _dir_text(payload.get("targets_dir"))
    now = now or {}
    now_profiles = now.get("target_profiles_hash") or {}
    core_own = now.get("core_own") or {}
    computed = changed is not None
    changed = sorted(set(changed or []))
    prot = [n for n in changed if protected(n)]
    visible = [n for n in changed if not protected(n)]
    lines: list[str] = []
    if prot:
        lines.append("changed since freeze, so the affected cells are not verified until a new freeze: "
                     + ", ".join(prot))
    if visible:
        lines.append("changed since freeze (a visible fact): " + ", ".join(visible))
    if old_freeze:
        lines.append(OLD_FREEZE_TARGETS_DIR)
    profiles = {}
    for t in targets:
        profiles[t] = {"at_freeze": fz_profiles.get(t, "not recorded"),
                       "now": now_profiles.get(t, "not computed"),
                       "core_own": core_own.get(t)}
        if core_own.get(t) is False:
            lines.append(f"target profile {t} is not the core's own")
    if before_block:
        lines.append(f"{len(before_block)} cell(s) written before the common block: their facts are not recorded")
    for outer, cells in sorted(scratch_cells.items()):
        lines.append(f"{len(cells)} cell(s) written in a scratch copy under {outer}/work")
    return {
        "scope": {"at_freeze": fz_scope or "not recorded", "now": _str(now.get("scope_hash")) or "not computed"},
        "target_profiles": profiles,
        "targets_dir": {"at_freeze": fz_dir or "not recorded",
                        "now": _dir_text(now.get("targets_dir")) or "not computed"},
        "changed_since_freeze": {"computed": computed, "protected": prot, "visible": visible},
        "cells_not_verified_by_change": {k: v for k, v in sorted(bound.items())},
        "changes": lines,
        "cells_profile_differs_from_freeze": sorted(profile_differs),
        "core_copy": {k: sorted(v) for k, v in sorted(core_copy_seen.items())},
        "core_copy_not_recorded": sorted(core_copy_unrecorded),
        "written_before_common_block": sorted(before_block),
        "scratch_cells": {k: sorted(v) for k, v in sorted(scratch_cells.items())},
    }


def current_anchors(root: Path, project, targets_dir: Path | None) -> dict:
    """The current scope hash, targets dir and target profile hashes, for render_verdict."""
    import hashlib
    from core.project import DEFAULT_TARGETS_DIR

    def h(path: Path) -> str | None:
        try:
            return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()
        except OSError:
            return None
    tdir = (DEFAULT_TARGETS_DIR if targets_dir is None else Path(targets_dir)).resolve()
    core_dir = DEFAULT_TARGETS_DIR.resolve()
    profiles, own = {}, {}
    for t in project.targets:
        profiles[t] = h(tdir / f"{t}.yaml")
        own[t] = tdir == core_dir and profiles[t] is not None and profiles[t] == h(core_dir / f"{t}.yaml")
    return {"scope_hash": h(Path(root) / "scope.yaml"), "targets_dir": targets_dir_form(tdir, root),
            "target_profiles_hash": {t: v for t, v in profiles.items() if v is not None}, "core_own": own}


def _payload_str(artifact: dict, key: str) -> str | None:
    payload = artifact.get("payload")
    value = payload.get(key) if isinstance(payload, dict) else None
    return value if isinstance(value, str) and value else None


def _budgets_hash(artifact: dict) -> str | None:
    """The FREEZE artifact's budgets_hash (payload top level, as the freeze writes it)."""
    return _payload_str(artifact, "budgets_hash")


SCRATCH_ARTIFACT = "produced in a scratch copy of this project"
NO_RUN_BLOCK = ("no run block: the artifact does not record under which core, budgets, profile and "
                "freeze state it was produced")
TEST_SURFACE_CHANGED = "test surface changed: a human decides"


# The facts every run block records (contracts/evidence.v2.json, payload.run): a block that
# lacks one, or holds it in another shape, is no run block (review of r82: {} must not pass).
RUN_FACTS = ("core_copy", "budgets_hash", "target_profile_hash", "targets_dir", "interpreter",
             "changed_since_freeze", "scratch_of")


TARGETS_DIR_KINDS = ("core", "project", "outside")


def targets_dir_ok(value) -> bool:
    """The orchestrator's ruling: no machine path in committed evidence. targets_dir is
    {"kind": "core" | "project" | "outside", "path": a relative POSIX path for kind project,
    else null}."""
    if not isinstance(value, dict) or set(value) != {"kind", "path"} or value["kind"] not in TARGETS_DIR_KINDS:
        return False
    path = value["path"]
    if value["kind"] != "project":
        return path is None
    return (isinstance(path, str) and bool(path) and not path.startswith("/") and "\\" not in path
            and ".." not in path.split("/") and "" not in path.split("/"))


def targets_dir_form(tdir: Path, root: Path) -> dict:
    """{kind, path} of a targets directory, as the gates and the freeze record it."""
    from core.project import DEFAULT_TARGETS_DIR
    tdir, root = Path(tdir).resolve(), Path(root).resolve()
    if tdir == DEFAULT_TARGETS_DIR.resolve():
        return {"kind": "core", "path": None}
    if root in tdir.parents:
        return {"kind": "project", "path": tdir.relative_to(root).as_posix()}
    return {"kind": "outside", "path": None}


def _dir_text(value) -> str | None:
    if targets_dir_ok(value):
        return value["kind"] + (f":{value['path']}" if value["path"] else "")
    return None


def _run_ok(run: dict) -> bool:
    def opt_str(v):
        return v is None or (isinstance(v, str) and bool(v))
    return (all(k in run for k in RUN_FACTS)
            and isinstance(run["core_copy"], str) and bool(run["core_copy"])
            and targets_dir_ok(run["targets_dir"])
            and isinstance(run["interpreter"], str) and bool(run["interpreter"])
            and isinstance(run["changed_since_freeze"], list)
            and all(isinstance(n, str) for n in run["changed_since_freeze"])
            and opt_str(run["budgets_hash"]) and opt_str(run["target_profile_hash"]) and opt_str(run["scratch_of"]))


SAME_USER_LIMIT = ("origin is read from the device facts the amd/ layer captured into the artifacts; a "
                   "process of the same user could write other facts, so origin stops a mistaken claim, "
                   "not a forged one")
_GFX = re.compile(r"^(gfx[0-9a-f]+)")


def _arch(value) -> str | None:
    m = _GFX.match(value) if isinstance(value, str) else None
    return m.group(1) if m else None


def observed_device(artifact: dict) -> dict | None:
    """The device a gate artifact was produced on, from captured device facts only:
    preflight's payload.probe (HIP gcnArchName, device_name) first, else host_fingerprint's
    gpus whose uuid is among host_fingerprint.target.uuids (one arch). Never project.yaml and
    never payload.selection.arch (that is the declared value). None when nothing ties it."""
    payload = artifact.get("payload") if isinstance(artifact.get("payload"), dict) else {}
    # the probe is preflight's measurement: another gate's payload.probe is not a device fact
    probe = payload.get("probe") if artifact.get("gate") == "preflight" else None
    if isinstance(probe, dict) and _arch(probe.get("arch")):
        return {"arch": _arch(probe["arch"]), "device": _str(probe.get("device_name")) or "unknown",
                "source": "preflight probe"}
    hf = artifact.get("host_fingerprint") if isinstance(artifact.get("host_fingerprint"), dict) else {}
    tgt = hf.get("target") if isinstance(hf.get("target"), dict) else {}
    uuids = tgt.get("uuids") if isinstance(tgt.get("uuids"), list) else []
    gpus = hf.get("gpus") if isinstance(hf.get("gpus"), list) else []
    used = [g for g in gpus if isinstance(g, dict) and g.get("uuid") in uuids and _arch(g.get("arch"))]
    archs = {_arch(g["arch"]) for g in used}
    if len(archs) != 1:
        return None
    names = sorted({_str(g.get("marketing_name")) or "unknown" for g in used})
    return {"arch": archs.pop(), "device": ", ".join(names), "source": "host_fingerprint"}


# Target roles (the owner's rule: only the AMD Instinct result counts; the orchestrator's rulings on
# main session 12's finding and on r160's return). A target profile says `role: development |
# acceptance`; only an explicit acceptance counts, a missing or unknown role is development. Exit 0
# needs an acceptance target among the FULLY verified targets, on its declared arch; anything less
# is a working claim (exit 5), however well it matches.
ROLES = ("development", "acceptance")
DEFAULT_ROLE = "acceptance"
DEVELOPMENT_TARGET = "development target: a working claim, not the result that counts"
NO_ACCEPTANCE_TARGET = ("no acceptance target: every target of this project is a development target, so nothing "
                        "it produces is the result that counts")


def _origin(targets, declared, cells: dict, green_target_cells: list, roles: dict | None = None) -> dict:
    declared = {t: a for t, a in (declared or {}).items() if isinstance(a, str) and _arch(a) == a}
    # Fail closed: only a role the caller did not give is acceptance; one given but not a known role
    # (a typo, a forged value) is development - a working claim, never exit 0 by a misspelling.
    roles = {t: _role((roles or {}).get(t)) for t in targets}
    observed: dict[str, set] = {}
    devices: dict[str, set] = {}
    off: list[str] = []
    for name, seen in cells.items():
        t = name.split("/", 1)[1]
        observed.setdefault(t, set()).add(seen["arch"])
        devices.setdefault(t, set()).add(seen["device"])
        if t in declared and seen["arch"] != declared[t]:
            off.append(name)
    unobserved = sorted(n for n in green_target_cells if n not in cells)
    if off:
        kind = "development"
    elif green_target_cells and not unobserved and all(
            n.split("/", 1)[1] in declared for n in green_target_cells):
        kind = "target"
    else:
        kind = "unknown"
    produced_on = {n.split("/", 1)[1] for n in green_target_cells}
    if kind == "target" and produced_on and all(roles.get(t) == "development" for t in produced_on):
        kind = "development_target"
    return {"kind": kind, "roles": roles,
            "declared": {t: declared.get(t, "not declared") for t in targets},
            "observed": {t: sorted(v) for t, v in sorted(observed.items())},
            "devices": {t: sorted(v) for t, v in sorted(devices.items())},
            "cells_off_target": sorted(off),
            "cells_unobserved": unobserved,
            "limit": SAME_USER_LIMIT}


def origin_headline(origin: dict) -> str:
    """The headline line for the origin (owner's decision of 2026-11-18), with the target roles."""
    roles = origin.get("roles") or {}
    tail = f" - {NO_ACCEPTANCE_TARGET}" if roles and DEFAULT_ROLE not in roles.values() else ""
    return _origin_line(origin, roles) + tail


def _origin_line(origin: dict, roles: dict) -> str:
    decl = ", ".join(f"{t} {a}" for t, a in sorted(origin["declared"].items()))
    devs = sorted(t for t, r in roles.items() if r == "development")
    if origin["kind"] in ("target", "development_target"):
        seen = "; ".join(f"{', '.join(origin['observed'][t])}, {', '.join(origin['devices'][t])}"
                         for t in sorted(origin["observed"]))
        if origin["kind"] == "development_target":
            return f"produced on the declared target ({seen}) - {DEVELOPMENT_TARGET}"
        if devs:
            return f"produced on the declared target ({seen}); {', '.join(devs)}: {DEVELOPMENT_TARGET}"
        return f"produced on the declared target ({seen})"
    if origin["kind"] == "development":
        seen = ", ".join(sorted({a for v in origin["observed"].values() for a in v}))
        return (f"produced on a development host ({seen}) - a working claim; the declared target is {decl}, "
                f"reproduce there")
    return (f"origin unknown: no captured device fact ties the cells to the declared target ({decl}) - a "
            f"working claim; reproduce on the declared target")


def _role(value) -> str:
    return value if value in ROLES else "development"


def declared_roles(project, targets_dir: Path | None) -> dict:
    """{target: role} from the target profiles (core.project.target_roles): only an explicit
    `role: acceptance` is acceptance, and never for an arch the core marks development."""
    from core.project import DEFAULT_TARGETS_DIR, target_roles
    return target_roles(project.targets, DEFAULT_TARGETS_DIR if targets_dir is None else Path(targets_dir))[0]


def _counted_origin(origin: dict, fully_verified) -> dict:
    """A pass on the declared target counts only with an acceptance target among the FULLY verified
    targets (r160's return): a development target fully green beside an acceptance target allowed
    unverified is a working claim, whatever allow_not_verified says."""
    roles = origin.get("roles") or {}
    if origin["kind"] == "target" and not any(roles.get(t) == "acceptance" for t in fully_verified):
        origin = dict(origin, kind="development_target")
    return origin


def exit_code(result: dict) -> int:
    """The verdict CLI's exit code: 0 only for a pass on the declared target of an acceptance target."""
    if result["verdict"] not in ("pass", "pass_partial"):
        return EXIT_NOT_OK
    if result.get("scratch_of"):
        return EXIT_WORKING_CLAIM   # a scratch copy's pass is never the project's, even on the target
    return EXIT_OK if result["origin"]["kind"] == "target" else EXIT_WORKING_CLAIM


def declared_arches(project, targets_dir: Path | None) -> dict:
    """{target: arch} from the target profiles (<targets_dir>/<id>.yaml, key `arch`)."""
    import yaml
    from core.project import DEFAULT_TARGETS_DIR
    tdir = DEFAULT_TARGETS_DIR if targets_dir is None else Path(targets_dir)
    out = {}
    for t in project.targets:
        try:
            doc = yaml.safe_load((tdir / f"{t}.yaml").read_text(encoding="utf-8")) or {}
        except (OSError, yaml.YAMLError):
            continue
        if isinstance(doc, dict) and isinstance(doc.get("arch"), str) and _arch(doc["arch"]) == doc["arch"]:
            out[t] = doc["arch"]
    return out


def _run(artifact: dict) -> dict | None:
    """A gate artifact's common block payload.run, or None: written before the block existed,
    or a block that does not record every fact of RUN_FACTS in its shape (never read as clean)."""
    payload = artifact.get("payload")
    run = payload.get("run") if isinstance(payload, dict) else None
    return run if isinstance(run, dict) and _run_ok(run) else None


def _str(value) -> str | None:
    return value if isinstance(value, str) and value else None


class UnreadableEvidenceError(OSError):
    """The evidence directory or one of its files cannot be read as JSON."""


def load_evidence(evidence_dir: Path) -> list[dict]:
    """Every *.json directly in `evidence_dir`, in name order. Raises UnreadableEvidenceError.

    A *.json that is a symlink, or not a regular file, is refused (audit I10):
    a link could make any file on the host count as evidence.
    """
    if not evidence_dir.is_dir():
        raise UnreadableEvidenceError(f"{evidence_dir} is not a directory")
    out = []
    for path in sorted(evidence_dir.glob("*.json")):
        if path.is_symlink() or not path.is_file():
            raise UnreadableEvidenceError(f"{path.name}: not a regular file (a symlink or another kind): refused")
        try:
            out.append(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError) as exc:
            raise UnreadableEvidenceError(f"{path.name}: not readable JSON ({exc})") from None
    return out


def read_allowance(root: Path) -> tuple[frozenset[str], str]:
    """verification.allow_not_verified of <root>/scope.yaml, and where it came from.

    No scope.yaml: nothing is allowed. An answer that is not a list of strings
    raises VerdictError; core.scope raises ScopeError for an unreadable file.
    """
    from core.scope import SCOPE_FILE, load
    if not (root / SCOPE_FILE).is_file():
        return frozenset(), f"none: the project has no {SCOPE_FILE}"
    doc = load(root)
    value = ((doc or {}).get("verification") or {}).get("allow_not_verified")
    if value is None:
        value = []
    if not isinstance(value, list) or not all(isinstance(t, str) for t in value):
        raise VerdictError(f"{SCOPE_FILE}: verification.allow_not_verified is not a list of target ids")
    return frozenset(value), f"{SCOPE_FILE} verification.allow_not_verified"


def verified_freeze_artifact(root: Path, problems: list[str]) -> dict | None:
    """The committed evidence/reference_freeze.json when assert_frozen found no problem, else None."""
    if problems:
        return None
    from core import frozen
    try:
        return json.loads(frozen.artifact_path(root).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def freeze_lineage(freeze_artifact: dict | None) -> dict | None:
    """Which freeze the verified artifact is: {"generation": 1} for the first; for a re-freeze the
    person decided, its generation, the refs_commit it supersedes, who decided it, when, and why
    (as core.frozen.freeze_links verified it). None without an artifact."""
    if not isinstance(freeze_artifact, dict):
        return None
    payload = freeze_artifact.get("payload") if isinstance(freeze_artifact.get("payload"), dict) else {}
    sup = payload.get("supersedes")
    if not isinstance(sup, dict):
        return {"generation": 1}
    decision = sup.get("decision") if isinstance(sup.get("decision"), dict) else {}
    return {"generation": sup.get("generation"), "supersedes": sup.get("refs_commit"),
            "decided_by": decision.get("decided_by"), "at": decision.get("at"), "reason": decision.get("rationale")}


def check_freeze(root: Path) -> list[str]:
    """core.frozen.assert_frozen over the project; an exception is a problem, never a pass."""
    from core import frozen
    try:
        return list(frozen.assert_frozen(root))
    except Exception as exc:  # noqa: BLE001 - any failure to establish the freeze is a problem
        return [f"the freeze could not be checked: {type(exc).__name__}: {exc}"]


def project_evidence_dir(root: Path) -> Path:
    """<root>/evidence, resolved. UnreadableEvidenceError if it is missing, is a
    symlink, or resolves outside the project root."""
    from core.evidence.write import EVIDENCE_DIRNAME
    ev = Path(root) / EVIDENCE_DIRNAME
    if ev.is_symlink():
        raise UnreadableEvidenceError(f"{ev} is a symlink: the verdict reads the project's own evidence only")
    if not ev.is_dir():
        raise UnreadableEvidenceError(f"{ev} is not a directory")
    real, real_root = ev.resolve(), Path(root).resolve()
    if real.parent != real_root:
        raise UnreadableEvidenceError(f"{ev} resolves to {real}, outside the project root {real_root}")
    return real


def autonomy_report(root: Path, evidence_dir: Path, recipe_hash: str) -> dict:
    """The modes behind the evidence: how many controller runs over THIS recipe used each mode
    (evidence/autonomy_runs.jsonl, written by core.loop.controller), and the human's switch now
    (core.autonomy). Reported, never a cell: the reserved questions are the human's in either mode."""
    from core import autonomy as switch
    runs: dict[str, int] = {}
    log = evidence_dir / "autonomy_runs.jsonl"
    # Fails closed: a log that cannot be read whole is UNREADABLE (VerdictError, exit 2), never a crash.
    if log.is_symlink():
        raise VerdictError(f"{log} is a link; the record of the controller's modes is read only as a plain file")
    if log.is_file():
        try:
            lines = log.read_text(encoding="utf-8").splitlines()
        except UnicodeDecodeError as exc:
            raise VerdictError(f"{log} is not UTF-8 text (byte {exc.start}); the controller's modes cannot "
                               f"be read") from None
        except OSError as exc:
            raise VerdictError(f"{log} cannot be read ({exc.strerror})") from None
        for n, text in enumerate(lines, 1):
            if not text.strip():
                continue
            try:
                entry = json.loads(text)
            except json.JSONDecodeError:
                raise VerdictError(f"{log}:{n} is not JSON; the controller's modes cannot be read") from None
            if not isinstance(entry, dict):
                raise VerdictError(f"{log}:{n} is not a JSON object; the controller's modes cannot be read")
            if entry.get("recipe_hash") == recipe_hash and entry.get("mode") in switch.MODES:
                runs[entry["mode"]] = runs.get(entry["mode"], 0) + 1
    try:
        now = switch.describe(switch.current(root))
    except switch.SwitchError as exc:
        now = f"refused -- {exc}"
    return {"runs": runs, "switch": now, "llm_spend": switch.llm_spend_text(root)}


def verdict_out(evidence_dir: Path, requested: Path | None) -> tuple[Path, str | None]:
    """Where the CLI writes the verdict JSON, or why it refuses (review of r130, follow-up 7).

    Only a `.json` file directly inside `<evidence>/verdict/`. Anywhere else in the
    project, the agent's choice of path could overwrite `.git/hooks`, `refs/SHA256SUMS`
    or `.core`. A link at the directory or the file is refused too: it could point
    anywhere."""
    allowed = Path(os.path.normpath(os.path.abspath(evidence_dir / "verdict")))
    out = allowed / "verdict.json" if requested is None else Path(requested)
    out = Path(os.path.normpath(os.path.abspath(out)))
    if out.parent != allowed or out.suffix != ".json":
        return out, f"--out {out} is not a .json file directly in {allowed}, the one place the verdict is written"
    for p in (evidence_dir, allowed, out):
        if p.is_symlink():
            return out, f"--out {out}: {p} is a link; the verdict is written only to a plain file in {allowed}"
    if out.exists() and not out.is_file():
        return out, f"--out {out} exists and is not a regular file"
    return out, None


def main(argv: list[str]) -> int:
    from core.scope import ScopeError
    from core.tree import MaterialiseError, project_recipe_hash

    ap = argparse.ArgumentParser(prog="python3.10 -I CORE/bin/aec core.verdict",
                                 description="render the gate x target verdict over <project>/evidence")
    ap.add_argument("root", nargs="?", type=Path, default=None,
                    help="project root (default: resolved by core.paths, AEC_PROJECT_ROOT or the cwd)")
    ap.add_argument("--scratch", action="store_true",
                    help="render the verdict of a scratch copy under another project's work/ (audit M8d); "
                         "without it a scratch project's verdict exits 2")
    ap.add_argument("--targets-dir", type=Path, default=None,
                    help="target profile directory (default: the core's amd/targets/)")
    ap.add_argument("--out", type=Path, default=None,
                    help="also write the verdict JSON here: a .json file directly in evidence/verdict/, nowhere "
                         "else (default: evidence/verdict/verdict.json, so it can be committed; never read back "
                         "as an artifact)")
    args = ap.parse_args(argv)

    try:
        root = project_root() if args.root is None else refuse_nested(Path(args.root).resolve())
        outer = scratch_of(Path(root))
        if outer is not None and not args.scratch:
            print(f"verdict: REFUSED -- {root} is a scratch copy under {outer}/work, and its verdict is not "
                  f"that project's; pass --scratch to render it", file=sys.stderr)
            return 2
        project = load_project(root, targets_dir=args.targets_dir)
        current = project_recipe_hash(project, root)
        allow, source = read_allowance(Path(root))
        ev = project_evidence_dir(Path(root))
        artifacts = load_evidence(ev)
        freeze_problems = check_freeze(Path(root))
        verified = verified_freeze_artifact(Path(root), freeze_problems)
        if not freeze_problems and verified is None:
            # Fail closed: a freeze that checked out but cannot be re-read is a problem.
            freeze_problems = ["the verified evidence/reference_freeze.json could not be read back"]
        result = render_verdict(artifacts, project, recipe_hash=current,
                                allow_not_verified=allow, allowance_source=source,
                                freeze_problems=freeze_problems,
                                verified_freeze=verified,
                                current_anchors=current_anchors(Path(root), project, args.targets_dir),
                                changed_since_freeze=changed_since_freeze(Path(root), targets_dir=args.targets_dir),
                                project_is_scratch=outer is not None,
                                current_core=pinned_core(Path(root)),
                                declared_arch=declared_arches(project, args.targets_dir),
                                declared_role=declared_roles(project, args.targets_dir))
        result["evidence_dir"] = str(ev)
        result["scratch_of"] = str(outer) if outer is not None else None
        result["autonomy"] = autonomy_report(Path(root), Path(ev), result["recipe_hash"])
    except (ProjectNotFoundError, ProjectError, MaterialiseError, ScopeError,
            UnreadableEvidenceError, VerdictError) as exc:
        print(f"verdict: UNREADABLE -- {exc}", file=sys.stderr)
        return 2

    text = json.dumps(result, indent=2, sort_keys=True)
    out, refused = verdict_out(Path(result["evidence_dir"]), args.out)
    if refused:
        print(f"verdict: {refused}; nothing written", file=sys.stderr)
        return 2
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(text + "\n", encoding="utf-8")
    print(text)
    line = f"verdict: {result['verdict']} over {result['evidence_dir']} (written to {out})"
    line = f"verdict: {origin_headline(result['origin'])}\n" + line
    auto = result.get("autonomy") or {}
    runs = ", ".join(f"{m} {n}" for m, n in sorted((auto.get("runs") or {}).items())) or "none recorded"
    line += (f"\nverdict: autonomy of the controller runs over this recipe: {runs}; the switch now: "
             f"{auto.get('switch')}; {auto.get('llm_spend')}")
    if result.get("scratch_of"):
        # the stronger warning first: a scratch copy is not that project's verdict at all
        line = (f"verdict: scratch copy under {result['scratch_of']}/work - not that project's verdict\n"
                + line)
    if result["verdict"] == "pass_partial":
        line += f" -- not verified on: {', '.join(result['unverified_targets'])}"
    elif result["verdict"] == "incomplete":
        line += f" -- {len(result['not_verified'])} required cell(s) not verified"
        if any(nv.get("reason") == CPU_ONLY_RUN for nv in result["not_verified"]):
            line += f"\nverdict: {CPU_ONLY_RUN} (a CPU-only run is not evidence about the target)"
    elif result["verdict"] == "fail":
        line += " -- red: " + ", ".join(f"{f['gate']}/{f['target']}" for f in result["failures"])
    try:
        from core import scope as _scope
        proposed = _scope.provisional(Path(result.get("evidence_dir", ".")).parent)
    except Exception:  # noqa: BLE001 - a scope that cannot be read is said by its own check
        proposed = []
    if proposed:
        line += (f"\n  provisional scope: {len(proposed)} answer(s) proposed, not confirmed by the person -- "
                 f"{', '.join(proposed)}")
    for problem in result["freeze"]["problems"]:
        line += f"\n  freeze: {problem}"
    lineage = result["freeze"].get("lineage") or {}
    if isinstance(lineage.get("generation"), int) and lineage["generation"] > 1:
        line += (f"\n  freeze: re-freeze {lineage['generation']}, superseding freeze {lineage['generation'] - 1} "
                 f"({lineage.get('supersedes')}), decided by {lineage.get('decided_by')} at {lineage.get('at')}: "
                 f"{lineage.get('reason')}")
    if result["rejected"]:
        line += f"; {len(result['rejected'])} artifact(s) rejected"
    for change in result["anchors"]["changes"]:
        line += f"; {change}"
    if result["budgets"]["changed_since_freeze"]:
        line += (f"; budgets changed since freeze in {len(result['budgets']['changed_since_freeze'])} cell(s): "
                 + ", ".join(result["budgets"]["changed_since_freeze"]))
    print(line, file=sys.stderr)
    return exit_code(result)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
