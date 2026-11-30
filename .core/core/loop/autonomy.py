"""What an AI verifier may decide in autonomous mode, and what it may never decide.

Autonomous mode replaces the human for JUDGEMENT calls, so the loop does not
stall waiting for someone. The boundary is not difficulty; it is WHO BENEFITS
FROM "YES".

  DELEGABLE  assessments whose wrong answer is VISIBLE in the next iteration:
             was that failure unstable, which defect first, does this patch
             aim at the failure it cites, is another iteration worth it. Get
             one wrong and the gate stays red -- the loop is slowed, not fooled.

  RESERVED   decisions that CHANGE WHAT COUNTS AS SUCCESS: quarantine a
             failure, raise a budget, change the reference, change the scope.
             A wrong answer is invisible by construction -- the gate goes green
             and nothing downstream disagrees -- and the agent stopped at a red
             gate is exactly the party that wants the answer "yes".

route(question, autonomous) -> "ai" | "human"; a reserved question in
autonomous mode raises ReservedDecisionError, and an unclassified question
raises ValueError in either mode (a decision nobody classified must not default
to delegable).

record() appends every decision, with its question, answer, rationale and who
decided, to <project>/evidence/autonomous_decisions.jsonl. It routes first, so
a reserved question decided by the AI raises before anything is written. Said
plainly: on a host with no trust root `decided_by` is self-declared -- a log, not an
enforcement. Where the person installed one, the reserved questions they record with an approve
command are signed and every reader verifies them (core.decisions).
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from core.evidence.write import confined_evidence_dir, open_in_dir
from core.paths import project_root

DECISION_LOG = "autonomous_decisions.jsonl"

DELEGABLE = {
    "flaky_disposition": "is this failure unstable across repeats, or genuinely red",
    "defect_priority": "which of several port failures to address first",
    "patch_adequacy": "does the proposed patch address the failure it cites",
    "retry_worthwhile": "is another iteration likely to differ from the last",
}

RESERVED = {
    "quarantine_failure": "a quarantined failure stops counting against the verdict",
    "raise_budget": "the budget is the limit on the loop itself",
    "change_reference": "the frozen reference is the bar every result is judged by",
    "change_refs": "refs/ holds the frozen expectations; changing it is a re-freeze",
    "refreeze_reference": "a re-freeze supersedes the bar every result is judged by; only the person approves "
                          "it, for exactly the current freeze, with the reason (core.frozen approve-refreeze)",
    "change_tolerances": "a tolerance decides what counts as correct; it comes from the human's scope",
    "change_scope": "the scope decides what the port must prove at all",
    "choose_candidate": "which library to port is the owner's decision",
    "adopt_legacy_decisions": "the person accepts, by signing their hashes, unsigned reserved decisions "
                              "recorded before the trust root required signing (core.decisions adopt)",
    "approve_test_surface_change": "a change to the test surface changes what is tested and what counts as "
                                   "passing; only a human approves it, for one exact diff (its surface_sha256)",
    "change_pinned_core": "the pinned core is the code every gate runs; re-pinning it is the person's decision, "
                          "for one exact pin (core.lock's commit and files sha256)",
    "set_autonomy_mode": "whether the loop answers the delegable judgements without a human is the "
                         "human's switch (core.autonomy set); the agent never flips it",
    "use_gpu_on_shared_host":"the owner's rule on a shared host: the human approves a bounded SERIES of "
                              "passes (core.loop.gpu_series approve: target, device, gate list, max passes, "
                              "expiry); a foreign process on the card stops it and the question returns to the "
                              "human; the replay asks the same way (--gpu-approved records one yes)",
}


class ReservedDecisionError(PermissionError):
    """An AI verifier was asked to decide something reserved to a human.

    Raised rather than answered "no": a caller told "no" keeps asking, and the
    first change that made the answer configurable would open the door.
    """


def route(question: str, autonomous: bool) -> str:
    """'ai' or 'human': who answers `question`."""
    if question in RESERVED:
        if autonomous:
            raise ReservedDecisionError(
                f"{question!r} is reserved to a human even in autonomous mode: {RESERVED[question]}. "
                f"The loop escalates and stops rather than answer it.")
        return "human"
    if question not in DELEGABLE:
        raise ValueError(f"unknown decision {question!r}: neither delegable nor reserved, "
                         f"and an unclassified decision is not delegable by default")
    return "ai" if autonomous else "human"


def _open_log(path: Path) -> int:
    """The log, opened to append. In a directory that is not the caller's (the agent's evidence/ in a
    project the agent runs as its own OS user, core.agent_user) the entry in it is the agent's to
    choose: only a regular file of the caller's own with one link is written - never a file the
    agent made, nor a hard link to another file of the caller's. open_in_dir refuses a link and
    anything but a regular file, without blocking."""
    try:
        fd = open_in_dir(path.parent, path.name, os.O_WRONLY | os.O_APPEND | os.O_CREAT)
    except PermissionError as exc:
        raise PermissionError(f"the decision log {path} cannot be written ({exc.strerror}). In a project the "
                              f"agent runs as its own OS user the log is yours: rerun the decision-log lines of "
                              f"core.agent_user plan; nothing recorded") from None
    try:
        if os.stat(path.parent).st_uid != os.geteuid():
            st = os.fstat(fd)
            if st.st_uid != os.geteuid() or st.st_nlink != 1:
                raise PermissionError(f"the decision log {path} is not a file of yours with one link (owner uid "
                                      f"{st.st_uid}, {st.st_nlink} link(s)) in a directory that is not yours: it is "
                                      f"not written. Rerun the decision-log lines of core.agent_user plan; nothing "
                                      f"recorded")
    except BaseException:
        os.close(fd)
        raise
    return fd


def record(question: str, answer: str, rationale: str, decided_by: str,
           log_path: Path | None = None, at: datetime | None = None,
           expires_at: datetime | None = None) -> dict[str, Any]:
    """Append one decision to the audit log; refuse, writing nothing, what `decided_by` may not decide.
    The agent's own name is matched in any spelling -- "AI", " ai", "" (nobody) -- as the readers
    of the log (core.weakening.surface, core.init_project, core.loop.gpu_series) match it.
    `at` is the moment the decision is stamped with (default: now): a caller whose answer is
    computed from a moment of its own (a series' expiry) passes that same moment, so the two
    never come from two reads of the clock.

    A reserved question the person records with an approve command (core.decisions.SIGNED) is
    signed with the person's key (AEC_SIGNING_KEY) before it is written; when the host's trust
    root requires a signature and no key is named, DecisionError is raised and nothing is written.
    `expires_at`, when given, is recorded and signed with the decision."""
    agent = not isinstance(decided_by, str) or decided_by.strip().lower() in ("", "ai")
    route(question, autonomous=agent)
    stamp = (at or datetime.now(timezone.utc)).astimezone(timezone.utc).replace(microsecond=0)
    entry = {
        "at": stamp.isoformat(),
        "question": question, "answer": answer, "rationale": rationale,
        "decided_by": decided_by, "delegable": question in DELEGABLE,
    }
    if expires_at is not None:
        entry["expires_at"] = expires_at.astimezone(timezone.utc).replace(microsecond=0).isoformat()
    path = log_path if log_path is not None else confined_evidence_dir(project_root(), create=True) / DECISION_LOG
    from core import decisions
    decisions.sign_entry(entry, decisions._root_of(path))  # signs, or refuses before any write
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = _open_log(path)
    with os.fdopen(fd, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, sort_keys=True) + "\n")
    return entry
