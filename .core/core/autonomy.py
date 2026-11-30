"""The human's autonomy switch: auto or hitl, for every controller run that names no mode of its own.

The owner's decision (2026-11-19): a switch the human flips with ONE command. Under the old rule
the switch was the per-invocation `--autonomous` flag, and scope.yaml's `autonomy.mode` was a
record only. scope.yaml is frozen, so flipping it would refuse every device gate until a
re-freeze (scope_changed_since_freeze).

    python3.10 -I CORE/bin/aec core.autonomy set --mode auto|hitl --decided-by NAME [--root R]
    python3.10 -I CORE/bin/aec core.autonomy show [--root R]

Where it lives. `set` does two things, and the switch holds only when both agree:
  * it records a decision-log line (core.loop.autonomy.record, question set_autonomy_mode). That
    question is RESERVED, so the agent's own name in any spelling ("ai", "AI", " ai", nobody) is
    refused, and nothing is written;
  * it writes <root>/.aec/autonomy.yaml, a project file that is NOT frozen and not under
    evidence/: mode, decided_by, at.

`current(root)` is what the controller reads when its command line names no mode:
  * no file and no decision line: the default, hitl;
  * the file and the LAST set_autonomy_mode line agree, by a human: that mode;
  * anything else is refused, naming why. That covers a file with no line, a line with no file,
    a disagreement, a malformed file, a link, and a line decided by the agent. So a hand edit of
    the file (the agent-side path) does not flip the switch.

What `auto` changes: the controller answers only the DELEGABLE judgements (core.loop.autonomy)
itself. Every RESERVED question stays the human's, unchanged: the GPU on a shared host,
quarantine, budgets, the reference, tolerances, scope, the test surface, the pinned core, and
this switch. An approved GPU series still covers its passes.

The same-user limit, said plainly as for every decision log in the core: a process of the same
user can append a line that names a human and write the matching file. This makes a flip
deliberate and visible, in the log and in git. It does not enforce who flipped it.

Exit: 0 done or shown; 2 refused or unreadable (the reason on stderr).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

from core.loop import autonomy as A

QUESTION = "set_autonomy_mode"
MODES = ("auto", "hitl")
DEFAULT = "hitl"
SWITCH_DIR = ".aec"
SWITCH_FILE = "autonomy.yaml"
SCHEMA = "autonomy.v1"
AUTO_HOURS = 24        # a signed auto lapses: a deleted later hitl brings auto back for this long at most
MAX_AUTO_HOURS = 24 * 14


class SwitchError(ValueError):
    """The switch cannot be read or set: the reason names what is wrong."""


def is_agent(decided_by) -> bool:
    """The agent's own name in any spelling, or nobody, as every reader of the decision log matches it."""
    return not isinstance(decided_by, str) or decided_by.strip().lower() in ("", "ai")


def switch_path(root: Path) -> Path:
    return Path(root) / SWITCH_DIR / SWITCH_FILE


def _log_path(root: Path) -> Path:
    return Path(root) / "evidence" / A.DECISION_LOG


def _read_text(path: Path) -> str:
    """The file as UTF-8 text, or SwitchError naming why not: a file that cannot be decoded decides nothing."""
    try:
        return path.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        raise SwitchError(f"{path} is not UTF-8 text (byte {exc.start}); the switch cannot be read") from None
    except OSError as exc:
        raise SwitchError(f"{path} cannot be read ({exc.strerror}); the switch cannot be read") from None


def _last_decision(root: Path) -> dict | None:
    """The last set_autonomy_mode line of the decision log, or None. A line that is not a JSON
    object is refused: a log that cannot be read whole decides nothing."""
    path = _log_path(root)
    if path.is_symlink():
        raise SwitchError(f"{path} is a link; the decision log is read only as a plain file")
    if not path.is_file():
        return None
    last = None
    for n, line in enumerate(_read_text(path).splitlines(), 1):
        if not line.strip():
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError as exc:
            raise SwitchError(f"{path}:{n} is not JSON ({exc.msg}); the switch cannot be read") from None
        if not isinstance(entry, dict):
            raise SwitchError(f"{path}:{n} is not a JSON object; the switch cannot be read")
        if entry.get("question") == QUESTION:
            last = entry
    return last


def _signed_decision(root: Path, problem: str | None) -> dict | None:
    """Where the trust root requires signing (core.decisions): the set_autonomy_mode line the person
    signed with the NEWEST `at` -- never the last in file order, so a copy of an old signed `auto`
    appended after the person's `hitl` changes nothing. Lines that are not the person's are passed
    over, not obeyed. A broken trust root refuses the switch."""
    from core import decisions
    if problem:
        raise SwitchError(f"{problem}: the switch cannot be read")
    path = _log_path(root)
    if path.is_symlink():
        raise SwitchError(f"{path} is a link; the decision log is read only as a plain file")
    if not path.is_file():
        return None
    _last_decision(root)   # the same refusals for a log that cannot be read whole
    t = decisions.trust()
    best, best_at = None, None
    for line in _read_text(path).splitlines():
        if not line.strip():
            continue
        entry = json.loads(line)
        if entry.get("question") != QUESTION or decisions.refusal(root, entry, t=t):
            continue
        try:
            at = datetime.fromisoformat(str(entry.get("at")))
        except ValueError:
            continue
        if at.tzinfo is None:
            continue
        if best_at is None or at >= best_at:
            best, best_at = entry, at
    return best


def _expired(entry: dict, now: datetime | None = None) -> str | None:
    """A signed `auto` holds until its expires_at: the moment it lapsed, or None while it holds."""
    if entry.get("answer") != "auto":
        return None
    try:
        until = datetime.fromisoformat(str(entry.get("expires_at")))
        if until.tzinfo is None:
            raise ValueError
    except ValueError:
        return "never (a signed auto carries no expires_at)"
    return until.isoformat() if (now or datetime.now(timezone.utc)) >= until else None


def not_auto_at(root: Path, when, t=None) -> str | None:
    """None when the person's switch stood at `auto` at the moment `when` (an ISO time); else why
    not. The audit's question for each controller run in auto (core.decisions.effects), by
    current()'s own rules: where signing is required, the counting set_autonomy_mode line with the
    newest `at` not after `when`, which must be auto and not lapsed at `when`; else the last such
    line in file order, decided by a human."""
    from core import decisions
    try:
        at = datetime.fromisoformat(str(when))
        if at.tzinfo is None:
            raise ValueError
    except ValueError:
        return f"its time {when!r} cannot be read"
    entries, problems = decisions.read_log(root, A.DECISION_LOG)
    if problems:
        return f"the decision log cannot be read whole ({problems[0]})"
    t = decisions.trust() if t is None else t
    signing, problem = decisions.enforced(root, t)
    if problem:
        return problem
    best, best_at = None, None
    for entry in entries:
        if entry.get("question") != QUESTION or is_agent(entry.get("decided_by")):
            continue
        if signing and decisions.refusal(root, entry, t=t):
            continue
        try:
            e_at = datetime.fromisoformat(str(entry.get("at")))
        except ValueError:
            continue
        if e_at.tzinfo is None or e_at > at:
            continue
        if not signing or best_at is None or e_at >= best_at:
            best, best_at = entry, e_at
    if best is None:
        return f"no counting {QUESTION} line set auto before it"
    if best.get("answer") != "auto":
        return f"the person's switch stood at {best.get('answer')!r} (set {best.get('at')})"
    if signing:
        lapsed = _expired(best, at)
        if lapsed:
            return f"the person's signed auto had lapsed ({lapsed})"
    return None


def _read_file(root: Path) -> dict | None:
    import yaml
    path = switch_path(root)
    for p in (path.parent, path):
        if p.is_symlink():
            raise SwitchError(f"{p} is a link; the switch is read only from a plain file")
    if not path.exists():
        return None
    if not path.is_file():
        raise SwitchError(f"{path} is not a regular file")
    try:
        doc = yaml.safe_load(_read_text(path))
    except yaml.YAMLError as exc:
        raise SwitchError(f"{path} is not YAML: {exc}") from None
    if not isinstance(doc, dict) or doc.get("schema_version") != SCHEMA or doc.get("mode") not in MODES:
        raise SwitchError(f"{path} is not a {SCHEMA} document with mode one of {', '.join(MODES)}")
    return doc


def current(root: Path) -> dict:
    """{"mode", "source", "decided_by", "at"} the controller runs under; raises SwitchError, naming why."""
    from core import decisions
    signing, problem = decisions.enforced(root)
    doc = _read_file(root)
    last = _signed_decision(root, problem) if signing else _last_decision(root)
    if signing and last is not None:
        lapsed = _expired(last)
        if lapsed:
            return {"mode": DEFAULT, "source": f"the person's signed auto expired ({lapsed}); set it again",
                    "decided_by": last.get("decided_by"), "at": last.get("at")}
    if doc is None and last is None:
        return {"mode": DEFAULT, "source": "default (no switch set)", "decided_by": None, "at": None}
    if last is None:
        raise SwitchError(f"{switch_path(root)} says mode {doc['mode']!r}, but the decision log has no "
                          f"{QUESTION} line: the switch is set only by `core.autonomy set`, by a human")
    if is_agent(last.get("decided_by")):
        raise SwitchError(f"the last {QUESTION} line was decided by {last.get('decided_by')!r}: the switch "
                          f"is the human's")
    answer = last.get("answer")
    if doc is None:
        raise SwitchError(f"the decision log sets mode {answer!r}, but {switch_path(root)} is missing")
    if doc["mode"] != answer or doc.get("decided_by") != last.get("decided_by"):
        raise SwitchError(f"{switch_path(root)} (mode {doc['mode']!r}, by {doc.get('decided_by')!r}) disagrees "
                          f"with the last {QUESTION} line (mode {answer!r}, by {last.get('decided_by')!r}): "
                          f"the switch is set only by `core.autonomy set`")
    return {"mode": answer, "source": str(Path(SWITCH_DIR) / SWITCH_FILE), "decided_by": last.get("decided_by"),
            "at": last.get("at")}


def set_mode(root: Path, mode: str, decided_by: str, hours: int = AUTO_HOURS) -> dict:
    """Record the human's switch and write the file. The agent's name is refused before anything is written.
    Where the trust root requires signing, `auto` is signed with an expiry `hours` from now."""
    if mode not in MODES:
        raise SwitchError(f"mode {mode!r} is not one of {', '.join(MODES)}")
    if is_agent(decided_by):
        raise SwitchError(f"decided_by {decided_by!r} is the agent's own name: {A.RESERVED[QUESTION]}")
    if not 1 <= int(hours) <= MAX_AUTO_HOURS:
        raise SwitchError(f"--hours {hours}: an auto switch holds 1 to {MAX_AUTO_HOURS} hours")
    import yaml
    from core.evidence.write import confined_evidence_dir, open_in_dir
    # Every check of the target comes BEFORE the decision line, so a refusal writes nothing at all
    # (review of r165): a link at .aec/ or the file, a target that is not a regular file.
    target = switch_path(root)
    if target.parent.is_symlink() or target.is_symlink():
        raise SwitchError(f"{target} or its directory is a link; the switch is written only as a plain file")
    if target.parent.exists() and not target.parent.is_dir():
        raise SwitchError(f"{target.parent} is not a directory")
    if target.exists() and not target.is_file():
        raise SwitchError(f"{target} exists and is not a regular file")
    log = confined_evidence_dir(Path(root), create=True) / A.DECISION_LOG
    target.parent.mkdir(parents=True, exist_ok=True)
    from core import decisions
    from datetime import timedelta
    now = datetime.now(timezone.utc).replace(microsecond=0)
    expires = now + timedelta(hours=int(hours)) if mode == "auto" and decisions.enforced(root)[0] else None
    entry = A.record(QUESTION, mode, f"the human sets the autonomy switch to {mode}", decided_by, log_path=log,
                     at=now, expires_at=expires)
    text = yaml.safe_dump({"schema_version": SCHEMA, "mode": mode, "decided_by": decided_by, "at": entry["at"]},
                          sort_keys=True)
    fd = open_in_dir(target.parent, target.name, os.O_WRONLY | os.O_CREAT | os.O_TRUNC)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)
    return entry


def llm_spend_text(root: Path) -> str:
    """scope.yaml's budgets.llm_spend, as the reports state it. Nothing in the core enforces it."""
    import yaml
    path = Path(root) / "scope.yaml"
    try:
        doc = yaml.safe_load(path.read_text(encoding="utf-8")) if path.is_file() and not path.is_symlink() else None
    except (OSError, ValueError, yaml.YAMLError):   # ValueError: UnicodeDecodeError, an unreadable scope
        doc = None
    budgets = doc.get("budgets") if isinstance(doc, dict) else None
    value = budgets.get("llm_spend") if isinstance(budgets, dict) else None
    if value == "unlimited":
        return "LLM spend: not capped (the human's decision)"
    if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0:
        return f"LLM spend: {value} USD by the scope (set on the key by the human; the core does not enforce it)"
    return "LLM spend: unanswered in scope.yaml"


def describe(state: dict) -> str:
    who = f", set by {state['decided_by']} at {state['at']}" if state.get("decided_by") else ""
    return f"mode {state['mode']} ({state['source']}{who})"


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="python3.10 -I CORE/bin/aec core.autonomy",
                                 description="the human's autonomy switch: auto or hitl")
    sub = ap.add_subparsers(dest="command", required=True)
    s = sub.add_parser("set", help="set the switch (a human's decision, recorded in the decision log)")
    s.add_argument("--mode", required=True, choices=MODES)
    s.add_argument("--decided-by", required=True)
    s.add_argument("--hours", type=int, default=AUTO_HOURS,
                   help="where decisions are signed, how long a signed auto holds (default 24)")
    s.add_argument("--root", type=Path, default=None)
    w = sub.add_parser("show", help="the mode a controller run with no flag uses")
    w.add_argument("--root", type=Path, default=None)
    args = ap.parse_args(argv)
    from core.paths import project_root
    try:
        root = Path(args.root) if args.root else project_root()
        if args.command == "set":
            set_mode(root, args.mode, args.decided_by, args.hours)
        print(f"autonomy: {describe(current(root))}")
        return 0
    except (SwitchError, A.ReservedDecisionError, OSError, ValueError) as exc:
        print(f"autonomy: refused -- {exc}", file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001 -- not a project, a broken log: a reason, never a traceback
        print(f"autonomy: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
