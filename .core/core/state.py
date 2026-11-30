"""State machine with budget enforcement.

`<project root>/state/run.json` is the pipeline's single mutable control
record. It is only ever touched through this module (and core.cache, which
uses the lock defined here), under one exclusive lockfile,
`<project root>/state/run.lock`. State is purely logical -- no timestamps -- so
a reset is byte-reproducible.

Subcommands (python3.10 -I bin/aec core.state ...):
  show                          print the current state as JSON (read-only)
  advance <block>               set current_block (only that key changes)
  record-budget <unit> [...]    add to a work unit's consumption; enforce caps
  record-rework <class> [...]   append a routing decision to the rework queue
  reset                         rewrite the initial state

A mutating command that cannot take the lock at once exits 4 rather than
blocking.

Budgets are keyed by WORK UNIT: a free string the project chooses (a kernel, a
test family, a component). Caps live in `<project root>/budgets.yaml`:

    per_work_unit:
      default:   {max_iterations: 5, max_wall_clock_s: 3600}
      <unit>:    {max_iterations: 8}          # overrides default per key

If a unit's consumption exceeds a cap, record-budget writes an evidence v2
escalation artifact (class hitl, status escalated) and exits 3. Consumption is
recorded first, so it is persisted even when the cap is hit.

Work units are DECLARED: one per cell of project.yaml's ladder, `<gate>.<target>`
(`<gate>.common` for a common gate). An undeclared unit -- in record-budget or
as a key of budgets.yaml -- is exit 2, so a fresh name is not a fresh budget;
and `per_project` caps the total over all units, whatever the split.

The state file is the agent's to write, so it cannot be its own witness. Every
record-budget first appends its amounts to `<project>/evidence/budget_ledger.jsonl`
(append-only, flushed before the state is saved), and record-budget and reset
refuse (exit 2, naming both numbers) when run.json is missing while the ledger
records consumption, or shows less than the ledger for any unit and field.
Because run.json must EQUAL the ledger, lowering consumption takes editing
both files. What this does NOT stop: an agent that rewrites the ledger and the
state together. Still to come, by the orchestrator's ruling: recomputing the
minimum consumption from the records every gate run leaves -- its evidence
artifacts and (with task A12) the append-only event log -- so that a third
witness must be rewritten too. Beyond that, the anchor is outside this module:
the committed history of evidence/ and the handoff, which prints the
consumption and the budgets history for the human.

Exit codes: 0 ok, 2 usage or no project, 3 budget exhausted, 4 lock held.
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import stat
import sys
from contextlib import contextmanager
from pathlib import Path

import yaml

from core import rework
from core.messages import shown_key, yaml_problem
from core.evidence.write import (EVIDENCE_DIRNAME, EvidenceDirError, atomic_write_text, build_artifact,
                                 confined_evidence_dir, open_in_dir, write_evidence)
from core.paths import ProjectNotFoundError, project_root

STATE_SCHEMA_VERSION = "state.v2"
STATE_DIRNAME = "state"
STATE_FILE = "run.json"
LOCK_FILE = "run.lock"
LEDGER_FILE = "budget_ledger.jsonl"
BUDGETS_FILE = "budgets.yaml"
BUDGET_EXIT_CODE = 3
LOCK_EXIT_CODE = 4
BUDGET_FIELDS = ("iterations", "wall_clock_s", "patch_count", "diff_lines")
CAP_KEYS = {"iterations": "max_iterations", "wall_clock_s": "max_wall_clock_s",
            "patch_count": "max_patch_count", "diff_lines": "max_diff_lines"}
_UNIT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")


def state_path() -> Path:
    return project_root() / STATE_DIRNAME / STATE_FILE


def lock_path() -> Path:
    return project_root() / STATE_DIRNAME / LOCK_FILE


def budgets_path() -> Path:
    return project_root() / BUDGETS_FILE


def initial_state() -> dict:
    return {
        "schema_version": STATE_SCHEMA_VERSION,
        "current_layer": None,
        "current_block": None,
        "work_unit_iterations": {},
        "budget_consumption": {},
        "last_valid_artifact": {},
        # Work items a classified failure routed somewhere. The rework bus
        # decides WHERE; this records THAT it was decided, so a routing that
        # never happened is distinguishable from one that had nothing to do.
        "rework_queue": [],
    }


def load_state(path: Path | None = None) -> dict:
    path = path or state_path()
    if not path.exists():
        return initial_state()
    with path.open(encoding="utf-8") as fh:
        return json.load(fh)


def save_state(state: dict, path: Path | None = None) -> None:
    atomic_write_text(path or state_path(), json.dumps(state, indent=2, sort_keys=True) + "\n")


@contextmanager
def state_lock(path: Path | None = None):
    """THE lock around a state mutation: exclusive, non-blocking, exit 4 if held."""
    path = path or lock_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w") as fd:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("state: lock held by another invocation -- refusing", file=sys.stderr)
            raise SystemExit(LOCK_EXIT_CODE)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)


# --- budgets ----------------------------------------------------------------


class BudgetsError(ValueError):
    """budgets.yaml is absent, unreadable or malformed. Never read as "no caps": exit 2."""


class LedgerError(ValueError):
    """The budget ledger is unreadable, or the state shows less than it records: exit 2."""


def budgets_hash(root: Path | None = None) -> str:
    """"sha256:<hex>" over the bytes of budgets.yaml -- the budgets a decision was made under.

    The human may change budgets.yaml (raising a cap is theirs to decide);
    the hash makes every change visible wherever it is recorded.

    THE ANCHOR READS THE FILE. The freeze, every gate artifact and the verdict
    take the hash from here (or from load_budgets_snapshot), from budgets.yaml
    itself. Nothing outside this module may take `budgets_hash` or
    `budgets_history` from state/run.json as truth: the agent can rewrite that
    file, so it is a convenience for a reader, never a witness.
    """
    path = budgets_path() if root is None else Path(root) / BUDGETS_FILE
    try:
        return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError as exc:
        raise BudgetsError(f"{path}: cannot be read ({exc.strerror})") from None


def _cap_problems(where: str, caps) -> list[str]:
    if not isinstance(caps, dict):
        return [f"{where} must be a mapping of caps"]
    out = []
    for key, value in caps.items():
        if key not in CAP_KEYS.values():
            out.append(f"{where}.{shown_key(key)}: unknown cap (known: {', '.join(CAP_KEYS.values())})")
        elif isinstance(value, bool) or not isinstance(value, int) or value < 0:
            out.append(f"{where}.{key}: must be a non-negative integer")
    return out


def load_budgets() -> dict:
    """budgets.yaml, validated: per_work_unit.default must cap max_iterations.

    Absent, unreadable, not YAML, or without a finite default iteration cap is
    a BudgetsError -- never "unlimited". Top-level keys other than
    per_work_unit (push, for the pre-push hook) are left to their readers.
    """
    return load_budgets_snapshot()[0]


def load_budgets_snapshot() -> tuple[dict, str]:
    """(budgets, budgets_hash) from ONE read of budgets.yaml: the hash recorded
    is the hash of exactly the bytes whose caps were enforced."""
    path = budgets_path()
    try:
        data = path.read_bytes()
        doc = yaml.safe_load(data.decode("utf-8"))
    except UnicodeDecodeError as exc:
        raise BudgetsError(f"{path}: not UTF-8 (at byte {exc.start})") from None
    except OSError as exc:
        raise BudgetsError(f"{path}: cannot be read ({exc.strerror}); budgets are written at "
                           f"onboarding and a loop never runs without them") from None
    except yaml.YAMLError as exc:
        raise BudgetsError(f"{path}: {yaml_problem(exc)}") from None
    per = doc.get("per_work_unit") if isinstance(doc, dict) else None
    if not isinstance(per, dict) or not isinstance(per.get("default"), dict):
        raise BudgetsError(f"{path}: per_work_unit.default is required (a mapping of caps)")
    total = doc.get("per_project")
    if not isinstance(total, dict):
        raise BudgetsError(f"{path}: per_project is required -- a total across all work units, so "
                           f"splitting the work over more units buys nothing")
    problems = [p for unit, caps in per.items() for p in _cap_problems(f"per_work_unit.{shown_key(unit)}", caps)]
    problems += _cap_problems("per_project", total)
    if "max_iterations" not in per["default"]:
        problems.append("per_work_unit.default.max_iterations is required: every unit needs a finite cap")
    if "max_iterations" not in total:
        problems.append("per_project.max_iterations is required: the run needs a finite total")
    if problems:
        raise BudgetsError(f"{path}: " + "; ".join(problems))
    return doc, "sha256:" + hashlib.sha256(data).hexdigest()


def declared_units(root: Path | None = None, targets_dir: Path | None = None) -> frozenset[str]:
    """The work units a project may spend on: one per cell of its ladder.

    `<gate>.<target>` for a per-target gate and each target, `<gate>.common`
    for a common gate -- read from project.yaml (the cells the controller
    runs), never from a second list that could drift from it. A name outside
    this set is refused: a fresh name must not be a fresh budget.
    """
    from core.project import COMMON, load_project

    project = load_project(project_root() if root is None else root, targets_dir=targets_dir)
    return frozenset(f"{g.id}.{t}" for g in project.gates()
                     for t in ((COMMON,) if g.scope == COMMON else project.targets))


def ledger_path() -> Path:
    return confined_evidence_dir(project_root(), create=True) / LEDGER_FILE


def ledger_consumption(path: Path | None = None) -> dict[str, dict[str, int]]:
    """Consumption per unit, summed from the append-only ledger. A bad line is a LedgerError."""
    path = ledger_path() if path is None else path
    out: dict[str, dict[str, int]] = {}
    if not os.path.lexists(path):
        return out
    for n, line in enumerate(_read_ledger(path).splitlines(), 1):
        try:
            entry = json.loads(line)
            unit, amounts = entry["unit"], entry["amounts"]
            if not isinstance(unit, str) or not isinstance(amounts, dict):
                raise ValueError("unit and amounts")
            for field in BUDGET_FIELDS:
                v = amounts.get(field, 0)
                if isinstance(v, bool) or not isinstance(v, int) or v < 0:
                    raise ValueError(f"{field}={v!r}")
                out.setdefault(unit, {f: 0 for f in BUDGET_FIELDS})[field] += v
        except (ValueError, KeyError, TypeError) as exc:
            raise LedgerError(f"{path}:{n}: not a ledger entry ({exc}); a ledger is never skipped") from None
    return out


def _ledger_fd(path: Path, flags: int) -> int:
    """Open the ledger without following a link; anything but a regular file is a LedgerError."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        st = None
    if st is not None and not stat.S_ISREG(st.st_mode):
        raise LedgerError(f"{path}: the budget ledger is not a regular file (a link or a device is never "
                          f"read or appended to)")
    try:
        return open_in_dir(path.parent, path.name, flags, 0o644)
    except EvidenceDirError as exc:
        raise LedgerError(f"{path}: {exc}") from None
    except OSError as exc:
        raise LedgerError(f"{path}: the budget ledger cannot be opened ({exc.strerror})") from None


def _read_ledger(path: Path) -> str:
    fd = _ledger_fd(path, os.O_RDONLY)
    with os.fdopen(fd, "r", encoding="utf-8") as fh:
        try:
            return fh.read()
        except (OSError, UnicodeDecodeError) as exc:
            raise LedgerError(f"{path}: the budget ledger cannot be read ({exc})") from None


def witness_problems(state: dict, ledger: dict[str, dict[str, int]], state_exists: bool,
                     units: frozenset[str] = frozenset()) -> list[str]:
    """Where run.json disagrees with the ledger (run.json is the agent's to write).

    Refused: run.json absent while the ledger records consumption; any unit or
    field where run.json and the ledger differ, in either direction; and any unit in run.json that is
    not declared or that the ledger does not know, or any count that is not a
    non-negative integer -- a mirror carries nothing its witness does not.
    """
    if ledger and not state_exists:
        return [f"state/run.json is absent while the budget ledger records consumption for "
                f"{', '.join(sorted(ledger))}"]
    out = []
    recorded = state.get("budget_consumption", {})
    if not isinstance(recorded, dict):
        return ["run.json budget_consumption is not a mapping"]
    for unit, amounts in sorted(recorded.items()):
        if units and unit not in units:
            out.append(f"{unit}: run.json carries an undeclared work unit")
        elif unit not in ledger and any(v for v in (amounts or {}).values()):
            out.append(f"{unit}: run.json carries consumption the ledger does not record")
        for field, v in (amounts or {}).items() if isinstance(amounts, dict) else []:
            if isinstance(v, bool) or not isinstance(v, int) or v < 0:
                out.append(f"{unit}.{field}: run.json shows {v!r}, not a non-negative integer")
    for unit, amounts in sorted(ledger.items()):
        for field, recorded_total in amounts.items():
            have = (recorded.get(unit) or {}).get(field, 0)
            # EQUAL, not "at least": run.json is the ledger's mirror, so editing
            # either file alone (lowering the ledger, or run.json) is refused.
            if isinstance(have, bool) or not isinstance(have, int) or have != recorded_total:
                out.append(f"{unit}.{field}: run.json shows {have!r}, the ledger records {recorded_total}")
    return out


def unit_caps(budgets: dict, unit: str) -> dict:
    """Caps for a work unit: the `default` entry, overridden key by key by the unit's own."""
    per = budgets.get("per_work_unit", {}) if isinstance(budgets, dict) else {}
    caps = dict(per.get("default", {}) or {})
    caps.update(per.get(unit, {}) or {})
    return caps


def _write_escalation(unit: str, dimension: str, used: int, cap: int, enforced: str) -> Path:
    artifact = build_artifact(
        gate="budget", target="common", block=f"budget_{unit}", cls="hitl", status="escalated",
        # A budget escalation is about the loop, not about a pinned tree: there
        # is no pins or recipe hash it was produced under.
        pins_hash="none", recipe_hash="none", input_hashes=[],
        payload={"reason": "budget exhausted", "work_unit": unit, "dimension": dimension,
                 "used": used, "cap": cap, "budgets_hash": enforced})
    # Its own name each time: an earlier escalation stays on record.
    evidence = confined_evidence_dir(project_root(), create=True)
    n = 1 + len(list(evidence.glob(f"escalation_{unit}_{dimension}_*.json")))
    return write_evidence(artifact, f"escalation_{unit}_{dimension}_{n:04d}", evidence)


# --- commands ---------------------------------------------------------------


def cmd_show(_args) -> int:
    print(json.dumps(load_state(), indent=2, sort_keys=True))
    return 0


def cmd_advance(args) -> int:
    with state_lock():
        state = load_state()
        state["current_block"] = args.block
        save_state(state)
    return 0


def _has_consumption(state: dict) -> bool:
    return any(any(v for v in (used or {}).values()) for used in state.get("budget_consumption", {}).values())


def cmd_reset(_args) -> int:
    with state_lock():
        current = load_state()
        try:
            recorded = ledger_consumption()
        except LedgerError as exc:
            print(f"state: reset refused -- {exc}", file=sys.stderr)
            return 2
        if _has_consumption(current) or _has_consumption({"budget_consumption": recorded}):
            print("state: reset refused -- budget consumption exists, and wiping it is a reserved decision "
                  "(it would raise every budget at once). A human raises a cap in budgets.yaml, where the "
                  "change is visible; consumption is never reset by the loop.", file=sys.stderr)
            return 2
        save_state(initial_state())
    return 0


def cmd_record_budget(args) -> int:
    if not _UNIT.match(args.unit):
        print(f"state: work unit {args.unit!r} is not a safe name "
              f"(letters, digits, '_', '.', '-'; no leading dot)", file=sys.stderr)
        return 2
    try:
        budgets, enforced = load_budgets_snapshot()
        units = declared_units(targets_dir=args.targets_dir)
    except BudgetsError as exc:
        print(f"state: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001 -- no project, no declared units: nothing to spend on
        print(f"state: the project's work units cannot be read: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    undeclared = sorted(u for u in budgets["per_work_unit"] if u != "default" and u not in units)
    if undeclared:
        print(f"state: budgets.yaml caps undeclared work units {undeclared}; declared: {sorted(units)}",
              file=sys.stderr)
        return 2
    if args.unit not in units:
        print(f"state: work unit {args.unit!r} is not declared -- a unit is a cell of project.yaml's "
              f"ladder ({', '.join(sorted(units))})", file=sys.stderr)
        return 2
    caps = unit_caps(budgets, args.unit)
    total_caps = budgets["per_project"]
    with state_lock():
        state_exists = state_path().exists()
        state = load_state()
        try:
            problems = witness_problems(state, ledger_consumption(), state_exists, units)
        except LedgerError as exc:
            problems = [str(exc)]
        if problems:
            print("state: refused -- the state does not agree with the budget ledger:", file=sys.stderr)
            for p in problems:
                print(f"  {p}", file=sys.stderr)
            return 2
        amounts = {f: getattr(args, f) for f in BUDGET_FIELDS}
        try:
            _append_ledger(args.unit, amounts, enforced)
        except LedgerError as exc:
            print(f"state: refused -- {exc}", file=sys.stderr)
            return 2
        # ENFORCEMENT READS THE LEDGER; run.json is rewritten as its mirror (the
        # witness has already refused any difference between the two).
        ledger = ledger_consumption()
        history = state.setdefault("budgets_history", [])
        if not history or history[-1]["budgets_hash"] != enforced:
            history.append({"budgets_hash": enforced, "first_used_for": args.unit})
        state["budgets_hash"] = enforced
        state["budget_consumption"] = {u: dict(v) for u, v in ledger.items()}
        consumed = state["budget_consumption"][args.unit]
        if args.iterations:
            its = state.setdefault("work_unit_iterations", {})
            its[args.unit] = its.get(args.unit, 0) + args.iterations
        save_state(state)

    for field, cap_key in CAP_KEYS.items():
        cap = caps.get(cap_key)
        if cap is not None and consumed[field] > cap:
            print(f"state: budget exhausted for {args.unit}: {field}={consumed[field]} > "
                  f"{cap_key}={cap}", file=sys.stderr)
            _write_escalation(args.unit, field, consumed[field], cap, enforced)
            return BUDGET_EXIT_CODE
    for field, cap_key in CAP_KEYS.items():
        cap = total_caps.get(cap_key)
        spent = sum(u.get(field, 0) for u in ledger.values())
        if cap is not None and spent > cap:
            print(f"state: project budget exhausted: {field}={spent} over all units > "
                  f"per_project.{cap_key}={cap}", file=sys.stderr)
            _write_escalation("project", field, spent, cap, enforced)
            return BUDGET_EXIT_CODE
    return 0


def _append_ledger(unit: str, amounts: dict, enforced: str) -> None:
    """One line per record-budget, appended and flushed before the state is saved."""
    path = ledger_path()
    line = json.dumps({"unit": unit, "amounts": amounts, "budgets_hash": enforced}, sort_keys=True)
    fd = _ledger_fd(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT)
    try:
        os.write(fd, (line + "\n").encode("utf-8"))
        os.fsync(fd)
    except OSError as exc:
        raise LedgerError(f"{path}: the budget ledger cannot be appended to ({exc.strerror})") from None
    finally:
        os.close(fd)


def cmd_record_rework(args) -> int:
    """Append a routing decision. The bus decides; this records.

    Entries are appended, never replaced: a block that fails twice produced two
    work items, and the second is the one that says the first fix did not take.
    """
    try:
        record = rework.route(args.cls, args.artifact or None)
    except ValueError as exc:
        print(f"state: {exc}", file=sys.stderr)
        return 2
    record["block"] = args.block
    with state_lock():
        state = load_state()
        state.setdefault("rework_queue", []).append(record)
        save_state(state)
    print(rework.format_log(record))
    return 0


def _amount(text: str) -> int:
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r} is not an integer") from None
    if value < 0:
        raise argparse.ArgumentTypeError(f"{value} is negative: consumption is never credited back")
    return value


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="pipeline state machine")
    sub = ap.add_subparsers(dest="command", required=True)
    sub.add_parser("show").set_defaults(func=cmd_show)
    adv = sub.add_parser("advance")
    adv.add_argument("block")
    adv.set_defaults(func=cmd_advance)
    sub.add_parser("reset").set_defaults(func=cmd_reset)
    rw = sub.add_parser("record-rework", help="append a routing decision to the rework queue")
    rw.add_argument("cls", metavar="class")
    rw.add_argument("--artifact", default="")
    rw.add_argument("--block", default="")
    rw.set_defaults(func=cmd_record_rework)
    rb = sub.add_parser("record-budget")
    rb.add_argument("unit", metavar="work-unit")
    # Amounts are non-negative integers: a negative one would credit a budget back.
    rb.add_argument("--iterations", type=_amount, default=0)
    rb.add_argument("--wall-clock-s", type=_amount, default=0, dest="wall_clock_s")
    rb.add_argument("--patch-count", type=_amount, default=0, dest="patch_count")
    rb.add_argument("--diff-lines", type=_amount, default=0, dest="diff_lines")
    rb.add_argument("--targets-dir", type=Path, default=None,
                    help="target profile directory (default: the core's), as core.project takes it")
    rb.set_defaults(func=cmd_record_budget)
    return ap


def main(argv: list[str]) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except ProjectNotFoundError as exc:
        print(f"state: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
