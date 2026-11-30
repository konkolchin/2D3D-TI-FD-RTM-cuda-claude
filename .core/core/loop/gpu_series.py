"""GPU approval for a bounded SERIES of passes on a shared host (the owner's decision, 2026-11-19).

Before, the human was asked before every device-touching gate: four or five
times per controller pass. Now the human approves a series once, with bounds:

  * what is approved: one target, its device (by UUID), the list of gates that
    touch the card in a pass, a MAXIMUM NUMBER OF PASSES and a wall-clock
    EXPIRY, under the project's current freeze commit;
  * the record: a decision-log entry (core.loop.autonomy.record, question
    use_gpu_on_shared_host -- RESERVED, so only a human records it; decided_by
    is self-declared, as everywhere in the log) whose answer carries those
    bounds as JSON;
  * consumption: each controller pass that runs a device gate under it
    appends one line to evidence/gpu_series_passes.jsonl (approval id, pass
    number, recipe_hash) -- beside the decision log, tracked, so a reset of
    state/ (a fresh budget) does not reset the series and a deleted line shows
    in git -- so a pass is counted once and the next pass prints what changed;
  * it ENDS at max_passes, at expiry, when the target, the device or the gate
    list differs from what was approved, or when a new freeze exists -- then
    the controller stops and asks again. A change of the PATCH SERIES does not
    end it: fixing and rerunning is what a series is for.

The series may also name PEERS by PCI address (approve --peers): the host's other GPUs that the
isolated delivery run may see beside the card. The KFD driver attaches every GPU to a process,
so that run needs their render nodes too; an integrated GPU has no UUID to name it by (rocminfo
GPU-XX), hence the address, a field of its own beside device_uuid. core.deliver reads it
(approved_peers) under its PEER_POLICY.

What does NOT relax: before every pass and every device gate the card's
process list is read (the target layer's device_holders provider); a FOREIGN
process on the card stops the series at once and returns the question to the
human. CPU-only runs need no approval and consume none. Nothing outside the
approved gate list runs under it.

The device and the holders are read only when an approval exists: asking
needs no device tool (the human's `approve` resolves the device's UUID).

Hardened after review session 8's security pass (2026-11-19): machine.shared is
read from the scope the freeze recorded, and a scope changed since then refuses
every device gate (device_policy, S1); a series is at most MAX_PASSES passes and
MAX_MINUTES minutes (S5); the agent's name counts in any spelling (S3); a log
line that is valid JSON but not an object stops the series, named (S6). The
same-user limits (S2: decided_by is self-declared; S4: truncating the passes log
resets the count) are stated in contracts/README.md.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

QUESTION = "use_gpu_on_shared_host"
PASSES_LOG = "gpu_series_passes.jsonl"  # in the project's evidence/
DEFAULT_PASSES, DEFAULT_MINUTES = 5, 60
# The ceiling of one series (review session 8's S5; the orchestrator's reading of "bounded"):
# approve refuses above it, and a decision-log line above it (written by hand) covers nothing.
# The owner can lift it here.
MAX_PASSES, MAX_MINUTES = 20, 24 * 60
SCOPE_CHANGED = "scope_changed_since_freeze"
FREEZE_UNVERIFIED = "freeze_not_verified"


def _is_ai(decided_by) -> bool:
    """The agent's own name in any spelling: "ai", "AI", " ai", or nobody at all."""
    return not isinstance(decided_by, str) or decided_by.strip().lower() in ("", "ai")


def _freeze_artifact_present(root: Path) -> bool:
    """Whether a reference_freeze artifact is in the working tree or in HEAD -- told apart from
    "it says nothing". An object store that returns another object's bytes counts as present.
    (With no freeze at all, every device gate refuses in core.frozen.gate_preamble anyway.)"""
    from core import frozen, gitenv
    art = frozen.artifact_path(root)
    if art.exists() or art.is_symlink():
        return True
    try:
        return gitenv.read_blob(root, "HEAD", art.relative_to(root).as_posix()) is not None
    except gitenv.ObjectError:
        return True
    except gitenv.GitError:
        return False


def device_policy(root: Path) -> tuple[bool, str | None]:
    """(shared, refusal): whether the GPU question is asked, and why no device gate may run at all.

    machine.shared decides whether a device gate runs without the human's yes, so it is never
    read from a scope the freeze did not record (review session 8's S1):
      * after a freeze, the scope is read only when its bytes ARE the ones the freeze hashed
        (scope_hash), and those same bytes are parsed. Any other scope -- edited, committed or
        not, replaced by a link, missing -- gives a refusal naming scope_changed_since_freeze:
        no device gate runs, whatever the flags, until the scope is restored or re-frozen;
      * before a freeze, the live scope is read;
      * either way, only the boolean false is "not shared": a missing, unreadable or unset value,
        or any doubt, reads as shared.
    """
    import yaml

    from core import frozen
    root = Path(root)
    path = root / frozen.SCOPE_FILE
    try:
        payload = frozen._frozen_payload(root)
    except Exception:  # noqa: BLE001 -- a freeze that cannot be read: the safe side, and no device run
        return True, f"{SCOPE_CHANGED}: the freeze cannot be read, so the scope it recorded is unknown"
    if not payload and _freeze_artifact_present(root):
        # A freeze artifact is there, but no record could be read from it: never "no freeze".
        return True, (f"{SCOPE_CHANGED}: a freeze artifact exists but its record cannot be read, so the scope "
                      f"it froze is unknown")
    want = payload.get("scope_hash") if payload else None
    if payload and not isinstance(want, str):
        return True, f"{SCOPE_CHANGED}: the freeze records no scope_hash, so the frozen scope is unknown"
    if payload:
        # The device decision rests on a freeze the freeze check VERIFIES here, not on a later
        # gate's preamble: a freeze artifact rewritten after its commit (a forged scope_hash),
        # or a working copy of it that differs from HEAD's, is refused now (core.frozen.assert_frozen).
        from core import verdict
        problems = verdict.check_freeze(root)
        if problems:
            return True, (f"{FREEZE_UNVERIFIED}: the freeze does not hold ({problems[0]}), so the scope it "
                          f"recorded cannot be trusted")
    if path.is_symlink():
        return True, (f"{SCOPE_CHANGED}: scope.yaml is a link, not the file the freeze recorded"
                      if payload else None)
    try:
        data = path.read_bytes()
    except OSError:
        return True, (f"{SCOPE_CHANGED}: scope.yaml cannot be read, so it is not the scope the freeze recorded"
                      if payload else None)
    if payload:
        now = "sha256:" + hashlib.sha256(data).hexdigest()
        if now != want:
            return True, (f"{SCOPE_CHANGED}: scope.yaml is not the one the freeze recorded ({now[:19]}..., "
                          f"frozen {want[:19]}...): machine.shared decides whether the card may be used, "
                          f"so no device gate runs until the scope is restored or a new freeze records it")
    try:
        doc = yaml.safe_load(data.decode("utf-8"))
        shared = ((doc or {}).get("machine") or {}).get("shared")
    except Exception:  # noqa: BLE001 -- unreadable: shared, the safe side
        return True, None
    return shared is not False, None


@dataclass(frozen=True)
class Approval:
    id: str
    target: str
    device_uuid: str
    gates: tuple[str, ...]
    max_passes: int
    expires_at: datetime
    freeze_commit: str | None
    decided_by: str
    at: str
    # The other GPUs on the host the isolated delivery run may see beside the card, by PCI
    # address (peer_problem's form): the KFD driver attaches every GPU to a process, so the run
    # needs their render nodes too (amd/delivery_device.py). Empty: no peer is approved.
    peers: tuple[str, ...] = ()


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def _evidence(root: Path, *, create: bool = False) -> Path:
    """The project's own evidence/, through the one resolver every evidence writer uses."""
    from core.evidence.write import confined_evidence_dir
    return confined_evidence_dir(Path(root), create=create)


def _log_path(root: Path) -> Path:
    from core.loop.autonomy import DECISION_LOG
    return _evidence(root, create=True) / DECISION_LOG


def freeze_commit(root: Path) -> str | None:
    """The committed reference freeze's refs_commit, or None when there is none."""
    from core import frozen
    try:
        return (frozen._frozen_payload(Path(root)) or {}).get("refs_commit")
    except Exception:  # noqa: BLE001 -- no freeze readable: no series can match it
        return None


def approve(root: Path, *, target: str, device_uuid: str, gates, max_passes: int = DEFAULT_PASSES,
            minutes: int = DEFAULT_MINUTES, decided_by: str, now: datetime | None = None,
            peers=()) -> Approval:
    """Record a human's approval of a series (refused for decided_by "ai": the question is reserved)."""
    from core.loop import autonomy
    if max_passes < 1 or minutes < 1:
        raise ValueError("a series needs at least one pass and one minute")
    if max_passes > MAX_PASSES or minutes > MAX_MINUTES:
        raise ValueError(f"a series is at most {MAX_PASSES} passes and {MAX_MINUTES // 60} hours (the core's "
                         f"ceiling, core.loop.gpu_series MAX_PASSES and MAX_MINUTES); asked for {max_passes} "
                         f"passes and {minutes} minutes")
    if not device_uuid:
        raise ValueError("a series names the device by its UUID")
    peers = list(peers)
    why = peer_problem(peers)
    if why:
        raise ValueError(why)
    now = now or _now()
    series = {"target": target, "device_uuid": device_uuid, "gates": sorted(set(gates)),
              "max_passes": int(max_passes), "expires_at": (now + timedelta(minutes=minutes)).isoformat(),
              "freeze_commit": freeze_commit(root)}
    if peers:  # recorded only when named: a series without peers reads as before
        series["peers"] = sorted(set(peers))
    autonomy.record(QUESTION, json.dumps({"series": series}, sort_keys=True),
                    f"a bounded series of {max_passes} GPU passes on {target}, for {minutes} minutes",
                    decided_by, log_path=_log_path(root), at=now)  # one clock: `at` and the expiry agree
    return latest(root, target)


def log_problems(root: Path) -> list[str]:
    """The decision log's lines that are valid JSON but not a decision object, named by number.
    Such a line is no decision anyone could have recorded (core.loop.autonomy writes objects
    only), so while one is there no series is trusted (review session 8's S6). A line that does
    not parse at all -- a torn last write -- is skipped, as before."""
    try:
        lines = _log_path(root).read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    out = []
    for n, line in enumerate(lines, 1):
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if not isinstance(entry, dict):
            out.append(f"line {n} of {_log_path(root).name} is not a decision object ({type(entry).__name__})")
    return out


def approvals(root: Path) -> list[Approval]:
    """Every series approval in the decision log, oldest first. A line that does not parse, or is
    not an object (log_problems names it), is skipped; the agent's own name in any spelling
    approves nothing.

    A series line a person decided that cannot be read as one (malformed_series names it: a field
    missing or of the wrong type, a peer list no approve could have written) FAILS CLOSED: it
    withdraws every approval before it, whatever its target, so an older series -- one naming
    peers, say -- never comes back because a newer line was spoiled (review 16's F2). Only a
    readable series recorded after it approves again."""
    return _read_approvals(root)[0]


def malformed_series(root: Path) -> list[str]:
    """The series lines a person decided that no approve could have written, named by number:
    each withdrew every approval recorded before it (approvals)."""
    return _read_approvals(root)[1]


def _read_approvals(root: Path) -> tuple[list[Approval], list[str]]:
    from core import decisions
    path = _log_path(root)
    out: list[Approval] = []
    spoiled: list[str] = []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return out, spoiled
    trust = None
    for n, line in enumerate(lines, 1):
        try:
            entry = json.loads(line)
        except ValueError:
            continue  # a torn write: no decision (log_problems' rule)
        if not isinstance(entry, dict):
            continue  # log_problems names it, and no series is trusted while it is there
        if entry.get("question") != QUESTION or _is_ai(entry.get("decided_by")):
            continue
        trust = decisions.trust() if trust is None else trust
        if decisions.refusal(root, entry, t=trust):
            continue  # not the person's (unsigned or forged where the trust root requires a signature)
        try:
            s = json.loads(entry["answer"])["series"]
            why = series_problem(s)
            if why:
                raise ValueError(why)  # a series no approve could have written approves nothing
            peers = s.get("peers", [])
            out.append(Approval(id="sha256:" + hashlib.sha256(line.encode()).hexdigest()[:16],
                                target=str(s["target"]), device_uuid=str(s["device_uuid"]),
                                gates=tuple(sorted(s["gates"])), max_passes=int(s["max_passes"]),
                                expires_at=datetime.fromisoformat(s["expires_at"]),
                                freeze_commit=s.get("freeze_commit"), decided_by=str(entry["decided_by"]),
                                at=str(entry["at"]), peers=tuple(sorted(set(peers)))))
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            spoiled.append(f"line {n} of {path.name} is a series line no approve could have written "
                           f"({type(exc).__name__}): it withdrew {len(out)} earlier approval(s)")
            out = []  # fail closed: nothing recorded before it approves any more
    return out, spoiled


def latest(root: Path, target: str) -> Approval | None:
    found = [a for a in approvals(root) if a.target == target]
    return found[-1] if found else None


def _passes(root: Path) -> list[dict]:
    """The pass records; a line that does not parse, or is not an object, is left out here and
    named by passes_problems (which stops the series: the count cannot be trusted)."""
    try:
        lines = (_evidence(root) / PASSES_LOG).read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict):
            out.append(entry)
    return out


def passes_problems(root: Path) -> list[str]:
    try:
        lines = (_evidence(root) / PASSES_LOG).read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    out = []
    for n, line in enumerate(lines, 1):
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if not isinstance(entry, dict):
            out.append(f"line {n} of {PASSES_LOG} is not a pass record ({type(entry).__name__})")
    return out


def used(root: Path, approval: Approval) -> int:
    return sum(1 for p in _passes(root) if p.get("approval") == approval.id)


def why_not(approval: Approval | None, *, target: str, device_uuid: str | None, gates, freeze: str | None,
            used_passes: int, now: datetime) -> str | None:
    """Why `approval` does not cover this pass, or None when it does."""
    if approval is None:
        return "no series is approved for this target"
    if approval.target != target:
        return f"the series approved is for target {approval.target}, not {target}"
    try:
        approved_at = datetime.fromisoformat(approval.at)
        lifetime = approval.expires_at - approved_at
    except (TypeError, ValueError):
        return f"the series' approval time {approval.at!r} cannot be read, so its lifetime is unknown"
    # A line whose `at` is moved up to just before a far expiry (review session 8's return) is
    # refused here: `at` may not lie after the moment of this check. With `at` <= now and the
    # lifetime within the ceiling, the expiry is within the ceiling from now as well.
    if approved_at > now:
        return f"the series is recorded as approved at {approval.at}, in the future: it covers nothing"
    if approval.max_passes > MAX_PASSES or lifetime > timedelta(minutes=MAX_MINUTES):
        return (f"the series is above the core's ceiling of {MAX_PASSES} passes and {MAX_MINUTES // 60} hours "
                f"({approval.max_passes} passes, {lifetime} from its approval): it covers nothing")
    if used_passes >= approval.max_passes:
        return f"the series is used up: {used_passes} of {approval.max_passes} passes"
    if now >= approval.expires_at:
        return f"the series expired at {approval.expires_at.isoformat()}"
    if device_uuid != approval.device_uuid:
        return f"the device is not the one approved ({approval.device_uuid})"
    if tuple(sorted(set(gates))) != approval.gates:
        return f"the gates that touch the card ({', '.join(sorted(set(gates)))}) are not the ones approved " \
               f"({', '.join(approval.gates)})"
    if freeze != approval.freeze_commit:
        return "a new freeze exists since the series was approved"
    return None


def consume(root: Path, approval: Approval, *, recipe_hash: str, now: datetime | None = None) -> tuple[int, str | None]:
    """Count one pass of `approval`; (its number, the previous pass's recipe_hash or None)."""
    mine = [p for p in _passes(root) if p.get("approval") == approval.id]
    number = len(mine) + 1
    line = json.dumps({"approval": approval.id, "pass": number, "recipe_hash": recipe_hash,
                       "at": (now or _now()).isoformat()}, sort_keys=True) + "\n"
    from core.evidence.write import open_in_dir
    fd = open_in_dir(_evidence(root, create=True), PASSES_LOG, os.O_WRONLY | os.O_APPEND | os.O_CREAT)
    try:
        os.write(fd, line.encode())
    finally:
        os.close(fd)
    return number, (mine[-1].get("recipe_hash") if mine else None)


# --- which card a cell runs on ------------------------------------------------------------------
#
# A common-scope gate (selftest, touches_device: adapter) has one cell, target "common", and
# "common" has no target profile: its device cannot be read from it, and no series can be approved
# for it. It runs on a real card, and it is judged against THAT card's series: the project's one
# target, or - with several - the target the run names (--common-card). That target's series lists
# the common gates beside its own, so ONE series per card covers its passes, selftest included.

COMMON = "common"


def card_target(cell_target: str, targets, common_card: str | None = None) -> tuple[str | None, str | None]:
    """(the target whose card `cell_target`'s cell runs on, None) or (None, why it cannot be told)."""
    targets = tuple(targets)
    if cell_target != COMMON:
        return cell_target, None
    if common_card is not None:
        if common_card not in targets:
            return None, (f"--common-card {common_card!r} is not one of the project's targets "
                          f"({', '.join(targets)})")
        return common_card, None
    if len(targets) == 1:
        return targets[0], None
    return None, (f"a common gate touches a card and the project has {len(targets)} targets "
                  f"({', '.join(targets)}): name the card the common gates run on with --common-card <target>; "
                  f"that target's series lists the common gates")


def card_gates(cells, card: str, touches, *, targets, common_card: str | None = None) -> list[str]:
    """The gates a series for `card` covers in one pass: its own device cells and, when the common
    cells run on this card, the common device cells. `cells` yields (gate_id, cell_target);
    `touches(gate_id, cell_target)` says whether the cell touches the card."""
    out = set()
    for gate_id, cell_target in cells:
        if not touches(gate_id, cell_target):
            continue
        if cell_target == card or (cell_target == COMMON
                                   and card_target(COMMON, targets, common_card)[0] == card):
            out.add(gate_id)
    return sorted(out)


def common_mask_env(uuid, base=None) -> dict:
    """The environment of a common device gate: `base` (default os.environ) masked to exactly
    the card `uuid` names, by UUID, through the target layer (provider device_mask_env) - the same
    mask a per-target gate gets from its target's run wrapper. COOPERATIVE, not isolation: a child
    that resets the variable or opens the device nodes itself sees every card; the foreign-holder
    check and the sampler catch that (contracts/README.md). ValueError when it cannot
    be made: no target layer, no UUID, several cards, an index - the gate is then not run."""
    from core.providers import provider
    if not isinstance(uuid, str) or not uuid or "," in uuid:
        raise ValueError(f"the common gate cannot be masked to one card: device {uuid!r} is not exactly one UUID")
    fn = provider("device_mask_env")
    if fn is None:
        raise ValueError("the common gate cannot be masked: the target layer has no device_mask_env")
    return fn(uuid, base)


def common_card_uuid(active: dict, card: str, targets_dir=None) -> str | None:
    """The card a common gate is confined to: the device of the series that covers this pass on
    `card` (what the human approved), else - under --gpu-approved, or on a dedicated host where no
    approval is asked - the card's own UUID as the target layer reads it. None when neither names one."""
    current = active.get(card)
    if current is not None:
        return current[0].device_uuid
    try:
        return identity(card, targets_dir)
    except Exception:  # noqa: BLE001 - unreadable: no UUID, so no mask, so no run
        return None


# --- the target layer's device readings (providers; never called without an approval) ---------

def identity(target: str, targets_dir: Path | None = None) -> str | None:
    if target == COMMON:  # no profile: the card is the real target's (card_target), never "common"
        raise ValueError("'common' names no card; the device is read from the target the common gates run on")
    from core.providers import provider
    fn = provider("device_identity")
    if fn is None:
        return None
    return (fn(target, targets_dir=targets_dir) or {}).get("uuid")


def foreign_holders(target: str, targets_dir: Path | None = None) -> list | None:
    """The card's holders other than this process tree; None when they cannot be observed."""
    from core.bench import foreign_holders as _foreign
    from core.providers import provider
    fn = provider("device_holders")
    if fn is None:
        return None
    return _foreign(fn(target, targets_dir=targets_dir) or [])


def cover(root: Path, *, target: str, gate_id: str, device_gates, recipe_hash: str,
          targets_dir: Path | None, active: dict) -> tuple[str | None, str]:
    """(why not, note): why the approved series does NOT cover running `gate_id` now, or None
    with a note to print when it does. `active` maps target -> (approval, pass number) for this
    invocation: the first device gate of a pass validates the series and consumes one pass; every
    device gate re-reads the card's holders and the expiry. The one rule for the controller and
    for replay."""
    broken = log_problems(root) + passes_problems(root)
    if broken:
        active.pop(target, None)
        return "no series is trusted while the logs hold a line no core wrote: " + "; ".join(broken), ""
    approval = latest(root, target)
    if approval is None:
        spoiled = malformed_series(root)
        return "no series is approved for this target" + (
            " (" + "; ".join(spoiled) + ")" if spoiled else ""), ""
    current = active.get(target)
    freeze = freeze_commit(root)
    try:
        if current is None:
            why = why_not(approval, target=target, device_uuid=identity(target, targets_dir), gates=device_gates,
                          freeze=freeze, used_passes=used(root, approval), now=_now())
        else:
            why = (f"the series expired at {approval.expires_at.isoformat()}"
                   if _now() >= approval.expires_at else None)
        if why is None and gate_id not in approval.gates:
            why = f"gate {gate_id} is not in the approved gate list"
        if why is None:
            foreign = foreign_holders(target, targets_dir)
            if foreign is None:
                why = "the card's processes cannot be observed on this host"
            elif foreign:
                why = ("a FOREIGN process holds the card (" + ", ".join(
                    f"pid {h.get('pid')} {h.get('name', '')}".strip() if isinstance(h, dict) else str(h)
                    for h in foreign) + "); it is never signalled or waited out")
    except Exception as exc:  # noqa: BLE001 -- the device cannot be read: no series can be trusted
        why = f"the device cannot be read ({type(exc).__name__})"
    if why is not None:
        active.pop(target, None)
        return why, ""
    if current is not None:
        return None, ""
    number, previous = consume(root, approval, recipe_hash=recipe_hash)
    active[target] = (approval, number)
    changed = " -- the patch series changed since the previous pass" if previous and previous != recipe_hash else ""
    return None, (f"GPU series {approval.id} (approved by {approval.decided_by}): pass {number} of "
                  f"{approval.max_passes} on {target}, until {approval.expires_at.isoformat()}{changed}")


TARGET_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
# A peer GPU by its PCI address, domain:bus:device.function in lower case, as sysfs spells it.
PEER_FORM = re.compile(r"[0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-7]")


def series_problem(s) -> str | None:
    """Why `s` is not a series approve could have written; None when it is. Every field is checked
    for the TYPE approve writes, not coerced (review 16's F9): a max_passes of True or 2.5, a target
    that is no string, a gates string (whose letters would read as gates) is a spoiled line."""
    if not isinstance(s, dict):
        return f"the series is a {type(s).__name__}, not an object"
    for key in ("target", "device_uuid"):
        if not isinstance(s.get(key), str) or not s[key]:
            return f"its {key} {s.get(key)!r} is not a non-empty string"
    gates = s.get("gates")
    if not isinstance(gates, list) or not gates or not all(isinstance(g, str) and g for g in gates):
        return f"its gates {gates!r} is not a non-empty list of gate names"
    passes = s.get("max_passes")
    if type(passes) is not int or passes < 1:
        # the ceiling (MAX_PASSES) is why_not's, which names it; here only what approve's int could be
        return f"its max_passes {passes!r} is not a whole number of at least 1"
    expires = s.get("expires_at")
    if not isinstance(expires, str):
        return f"its expires_at {expires!r} is not a timestamp"
    try:
        if datetime.fromisoformat(expires).tzinfo is None:
            return f"its expires_at {expires!r} names no time zone"
    except ValueError:
        return f"its expires_at {expires!r} is not a timestamp"
    if s.get("freeze_commit") is not None and not isinstance(s["freeze_commit"], str):
        return f"its freeze_commit {s['freeze_commit']!r} is not a commit"
    return peer_problem(s.get("peers", []))


def peer_problem(peers) -> str | None:
    """Why `peers` is not a list of peer GPUs' PCI addresses; None when it is (an empty list is)."""
    if not isinstance(peers, list) or not all(isinstance(p, str) and PEER_FORM.fullmatch(p) for p in peers):
        return (f"--peers {peers!r} is not a list of PCI addresses (domain:bus:device.function, lower-case "
                f"hex, as in 0000:10:00.0)")
    return None


def approved_peers(root: Path, *, target: str, device_uuid: str, gate_id: str,
                   now: datetime | None = None) -> tuple[tuple[str, ...], str | None]:
    """(the peers the newest series for `target` lets `gate_id` see beside the card, None), or
    ((), why it lets it see none). The series must be trusted (no foreign log line), recorded for
    this card, list the gate, and be live under this freeze (why_not). Its pass count is READ,
    never assumed (review 16's F4): the controller counts a pass before its gates run (cover), so a
    gate inside a pass sees at least one pass of the series counted and at most max_passes; none
    counted means the gate runs outside any pass of the series, and binds no peer."""
    broken = log_problems(root) + passes_problems(root)
    if broken:
        return (), "no series is trusted while the logs hold a line no core wrote: " + "; ".join(broken)
    approval = latest(root, target)
    counted = used(root, approval) if approval is not None else 0
    why = why_not(approval, target=target, device_uuid=device_uuid,
                  gates=approval.gates if approval else (), freeze=freeze_commit(root),
                  used_passes=max(counted - 1, 0),  # this pass is already counted: the ones before it
                  now=now or _now())
    if why is None and counted == 0:
        why = (f"no pass of series {approval.id} has been counted: the gate runs outside a pass the "
               f"controller counted")
    if why is None and gate_id not in approval.gates:
        why = f"gate {gate_id} is not in the approved gate list"
    return ((approval.peers, None) if why is None else ((), why))


def uuid_problem(device_uuid) -> str | None:
    """Why `device_uuid` is not the UUID of one card, by the target layer's form; None when it is.
    With no target layer to say the form, no UUID is taken (fail closed)."""
    from core.providers import provider
    if not isinstance(device_uuid, str) or not device_uuid:
        return "a series names the device by its UUID, and none was given or read from the target layer"
    form = provider("device_uuid_form")
    if form is None:
        return "the target layer has no device_uuid_form, so the UUID's form cannot be checked"
    if not form(device_uuid):
        return (f"--device-uuid {device_uuid!r} is not the UUID of one card (rocminfo's Uuid line, "
                f"GPU- and 12 to 32 hex digits)")
    return None


def device_gate_set(project, card: str, *, cpu_only: bool = False) -> list[str]:
    """The gates that touch `card` in one pass of `project`'s ladder, as the controller asks for
    them (card_gates over the same cells). A common gate is counted on this card when the project
    has one target, or -- several targets, the card the common gates run on named at run time with
    --common-card -- on any of them."""
    from core.loop import gates as G
    cells = [(g.id, t) for g in project.gates()
             for t in ((COMMON,) if g.scope == COMMON else project.targets)]
    common_card = card if len(project.targets) > 1 else None
    return card_gates(cells, card, lambda g, _t: G.touches_device(g, cpu_only=cpu_only),
                      targets=project.targets, common_card=common_card)


def request_problems(root: Path, *, target: str, gates, device_uuid,
                     targets_dir: Path | None = None) -> tuple[list[str], list[str]]:
    """(problems, the gates the controller asks for on this card) for a series asked for on the
    command line. The command is copied from the README or a stop, so a placeholder typed as
    written (TARGET, GATES, GPU-UUID) must be refused, not recorded (r204's follow-up): the target
    is one of the project's targets with a profile in the targets directory; each gate is one the
    registry knows and one that touches this card in the project; the UUID has the form of one
    card's. An approval whose gates are not exactly the controller's set covers no pass (why_not);
    a subset is taken (a CPU-only run asks for fewer), and the full set is returned to be shown."""
    from core.loop import gates as G
    from core.project import DEFAULT_TARGETS_DIR, ProjectError, load_project
    problems: list[str] = []
    targets_dir = DEFAULT_TARGETS_DIR if targets_dir is None else Path(targets_dir)
    project = None
    try:
        project = load_project(Path(root), targets_dir=targets_dir)
    except (ProjectError, OSError) as exc:
        problems.append(f"the project cannot be read, so no series can be checked against it: {exc}")
    if target == COMMON:
        problems.append("'common' names no card: approve the series of the target the common gates run on")
    elif not TARGET_NAME.fullmatch(target) or not (targets_dir / f"{target}.yaml").is_file():
        known = sorted(p.stem for p in targets_dir.glob("*.yaml"))
        problems.append(f"--target {target!r} has no profile in {targets_dir} (known: {', '.join(known) or 'none'})")
    elif project is not None and target not in project.targets:
        problems.append(f"--target {target!r} is not one of the project's targets ({', '.join(project.targets)})")
    asked = [g.strip() for g in gates]
    registry = G.load_registry()["gates"]
    unknown = [g for g in asked if g not in registry]
    if not asked or "" in asked:
        problems.append("--gates is a comma-separated list of gate ids with no empty entry")
    if unknown:
        problems.append(f"--gates names {', '.join(map(repr, unknown))}, not a gate the registry knows "
                        f"(contracts/gates.yaml)")
    full: list[str] = []
    if project is not None and not problems:
        full = device_gate_set(project, target)
        foreign = [g for g in asked if g not in full]
        if foreign:
            problems.append(f"--gates names {', '.join(foreign)}, which does not touch the card of {target} in "
                            f"this project; the gates that do are {', '.join(full) or 'none'}")
    why = uuid_problem(device_uuid)
    if why:
        problems.append(why)
    return problems, full


def ask_text(target: str, gates, *, freeze: str | None, aec: str) -> str:
    """What the stop prints: the series asked for, and the command the human runs to approve it."""
    names = ", ".join(sorted(set(gates)))
    return (f"GPU series asked for target {target}: the gates that touch the card in a pass are {names}; "
            f"proposed bounds {DEFAULT_PASSES} passes, {DEFAULT_MINUTES} minutes (the human's to change, up to "
            f"the core's ceiling of {MAX_PASSES} passes and {MAX_MINUTES // 60} hours); "
            f"freeze {freeze or 'none'}; the device is named by its UUID when the human approves. To approve, "
            f"the human runs: python3.10 -I {aec} core.loop.gpu_series approve --target {target} "
            f"--gates {','.join(sorted(set(gates)))} --max-passes {DEFAULT_PASSES} --minutes {DEFAULT_MINUTES} "
            f"--decided-by <name>")


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="core.loop.gpu_series", description="approve a bounded GPU series")
    sub = parser.add_subparsers(dest="command", required=True)
    a = sub.add_parser("approve", help="record a human's approval of a series of GPU passes")
    a.add_argument("--root", type=Path, default=None)
    a.add_argument("--target", required=True)
    a.add_argument("--gates", required=True, help="comma-separated: the gates that touch the card in a pass")
    a.add_argument("--max-passes", type=int, default=DEFAULT_PASSES)
    a.add_argument("--minutes", type=int, default=DEFAULT_MINUTES)
    a.add_argument("--decided-by", required=True)
    a.add_argument("--device-uuid", default=None, help="default: read from the target layer (device_identity)")
    a.add_argument("--targets-dir", type=Path, default=None)
    a.add_argument("--peers", default="", help="comma-separated PCI addresses of the other GPUs the isolated "
                   "delivery run may see beside the card (the KFD driver attaches them all), as the "
                   "delivery gate's refusal names them; default: none")
    s = sub.add_parser("show", help="the series approvals and the passes used")
    s.add_argument("--root", type=Path, default=None)
    args = parser.parse_args(argv)
    from core.paths import project_root
    root = Path(args.root) if args.root else project_root()
    try:
        if args.command == "approve":
            uuid = args.device_uuid
            if uuid is None and args.target != COMMON and TARGET_NAME.fullmatch(args.target):
                uuid = identity(args.target, args.targets_dir)
            asked = args.gates.split(",")
            problems, full = request_problems(root, target=args.target, gates=asked, device_uuid=uuid,
                                              targets_dir=args.targets_dir)
            peers = args.peers.split(",") if args.peers else []  # by exact spelling: nothing stripped
            why = peer_problem(peers)
            if why:
                problems.append(why)
            if problems:
                for problem in problems:
                    print(f"core.loop.gpu_series: refused: {problem}", file=sys.stderr)
                print("core.loop.gpu_series: nothing recorded; the values to give are the ones the "
                      "controller's stop prints", file=sys.stderr)
                return 2
            got = approve(root, target=args.target, device_uuid=uuid or "", gates=args.gates.split(","),
                          max_passes=args.max_passes, minutes=args.minutes, decided_by=args.decided_by,
                          peers=peers)
            print(f"approved {got.id}: {got.max_passes} passes on {got.target} ({got.device_uuid}) until "
                  f"{got.expires_at.isoformat()}, gates {', '.join(got.gates)}"
                  + (f", peers {', '.join(got.peers)}" if got.peers else ""))
            if list(got.gates) != full:
                print(f"note: a full pass on {got.target} asks for {', '.join(full)}; this series covers only a "
                      f"pass whose card gates are exactly {', '.join(got.gates)} (a CPU-only run)")
            return 0
        for ap in approvals(root):
            print(f"{ap.id} {ap.target} {ap.device_uuid} gates={','.join(ap.gates)} "
                  + (f"peers={','.join(ap.peers)} " if ap.peers else "") +
                  f"passes={used(root, ap)}/{ap.max_passes} expires={ap.expires_at.isoformat()} by {ap.decided_by}")
        for problem in log_problems(root) + passes_problems(root):
            print(f"untrusted: {problem} -- no series is trusted while it is there")
        for problem in malformed_series(root):
            print(f"withdrawn: {problem}")
        return 0
    except (ValueError, PermissionError) as exc:
        print(f"core.loop.gpu_series: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
