"""The Plug & Play decision of the intake phase, per target, and its check.

Does the unmodified library already run the target computation on AMD? The
agent runs the experiment (playbooks/intake.md) and writes one report per
target; `decide(report)` turns it into a decision. It is pure: it reads
nothing but the report and never trusts an exit code.

The rules are the F1 decision rules of the F1-F3a selection module
(docs/reference/f1-f3a-candidate-record.md), where its four-condition rule
against a false green is the plan's:

    decision           F1 status  when
    already_available  FAIL       installed, completed, gpu_kernels_executed
                                  and correct are all true, and no skipped
                                  test covers the target scenario. There is
                                  nothing to enable: report and stop.
    barrier            PASS       a condition is false, and the barrier is
                                  established: named, specific to AMD (with
                                  evidence), shown by its own captures, the
                                  failed attempt (the first false condition)
                                  carries its evidence, the run did not
                                  complete on the CPU, every standard
                                  alternative route is accounted for with
                                  evidence, and at least one was checked. The
                                  project continues.
    hold               HOLD       anything else: a run that completed on the
                                  CPU (an invalid test, whatever else the
                                  report says), a false condition with no
                                  established cause, a barrier without its
                                  evidence, an alternative not accounted for,
                                  a target scenario that was skipped.

Not a decision, but a malformed report (IntakeError, exit 2): no target
scenario defined (the methodology's NOT_EVALUATED), and an obstacle that is
NOT specific to AMD (no source published, the project builds nowhere): the
same obstacle stands on every platform and no adaptation for AMD removes it,
so there is no GPU scenario to enable. The agent stops and asks the human.
PASS* (a barrier read from sources, before the experiment) is the state a
candidate arrives in, never an output.

The report (JSON). Field names follow the record's `f1_experiment` block
where the two overlap; the four booleans are the plan's, each backed by the
evidence field named beside it:

    target                   str, the target id
    scenario                 str, the target GPU computation, backend named
    source_revision          str, the pinned upstream commit
    environment              object: GPU, OS, ROCm, tool and package versions
    install_commands         [evidence]   backs `installed`
    run_command              [evidence]   backs `completed`
    gpu_provenance           [evidence]   backs `gpu_kernels_executed`
    correctness_result       [evidence]   backs `correct`
    evidence_artifacts       [str], further files (result documents, traces)
    installed, completed, gpu_kernels_executed, correct   bool
    observed_barrier         str or null: the concrete observed obstacle
    barrier_evidence         [evidence]: the captures that show the obstacle
    barrier_specific_to_amd  null, or {value: bool, reason: str,
                             evidence: [evidence]}: is the obstacle one that
                             stands on AMD only, and why. Required with a
                             barrier
    third_party_routes       [{name, source, claim, status, evidence}]:
                             third-party CUDA-on-AMD layers found; status
                             not_tried (the default) or checked; never part
                             of the decision
    alternatives_checked     [{kind, route, status, outcome, evidence}]:
                             kind one of STANDARD_ROUTES; status `checked`
                             or `not_applicable` (outcome says why), and
                             evidence in both cases: the attempt, or the
                             capture that shows the reason
    skipped_tests            [{id, reason, covers_target_scenario: bool}]

    evidence = {command: str, exit_code: int or null, capture: str,
    sha256: str}, where capture is the path of the captured output, relative
    to the project, and sha256 its hash, recorded when the report is written
    (`python3.10 -I CORE/bin/aec core.intake seal REPORT --project PROJECT`).

`check` verifies that every cited capture exists inside the project (no
absolute path, no link, nothing resolving outside it) and still matches
its recorded sha256; a missing or altered capture is exit 1, naming it. So
"evidence" means a capture that exists. The limit, said plainly: the
captures are the agent's own files, so this proves that the report and its
evidence agree and were not altered afterwards, not that the evidence is
true.

CLI:

    python3.10 -I CORE/bin/aec core.intake decide REPORT.json
    python3.10 -I CORE/bin/aec core.intake seal REPORT.json --project PROJECT
    python3.10 -I CORE/bin/aec core.intake check PROJECT

`decide` prints the decision as JSON, exit 0; 2 on a malformed or
unreadable report. `check` is the entry condition of the adapt phase: exit 0
iff every target of PROJECT/scope.yaml has PROJECT/intake/TARGET/decision.json
equal to the decision re-derived from PROJECT/intake/TARGET/report.json, and
at least one target is `barrier`; 1 otherwise, naming each target; 2 on a
malformed scope, report or decision.
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
import re
import sys
from pathlib import Path

CONDITIONS = ("installed", "completed", "gpu_kernels_executed", "correct")
EVIDENCE_OF = {"installed": "install_commands", "completed": "run_command",
               "gpu_kernels_executed": "gpu_provenance", "correct": "correctness_result"}
F1_STATUS = {"already_available": "FAIL", "barrier": "PASS", "hold": "HOLD"}
# The standard routes to account for before anything is called a barrier:
# the project's documented GPU extra, the vendor's package of the GPU
# dependency, the vendor's container, and a portable layer the project
# already supports.
STANDARD_ROUTES = ("documented_gpu_extra", "vendor_package", "vendor_container", "portable_layer")
ROUTE_STATUS = ("checked", "not_applicable")
# A third-party layer that runs unmodified CUDA on AMD hardware is NOT a
# standard route: the purpose is AMD's own stack. Found, it is recorded
# (not_tried) and never turns a barrier into hold; only when the scope says
# delivery.third_party_compat_layers is true, and the human said yes to its
# licence, is it tried (checked, with evidence).
THIRD_PARTY_STATUS = ("not_tried", "checked")
KEYS = ("target", "scenario", "source_revision", "environment", *EVIDENCE_OF.values(),
        "evidence_artifacts", *CONDITIONS, "observed_barrier", "barrier_evidence",
        "barrier_specific_to_amd", "alternatives_checked", "third_party_routes", "skipped_tests")
INTAKE_DIR = "intake"


class IntakeError(ValueError):
    """The report is malformed."""


def _text(value, where: str) -> str:
    if not isinstance(value, str) or value.strip().lower() in ("", "unknown"):
        raise IntakeError(f"{where}: must be a non-blank string, not {value!r}")
    return value


def _evidence(items, where: str) -> list:
    if not isinstance(items, list):
        raise IntakeError(f"{where}: must be a list of evidence items")
    for i, item in enumerate(items):
        at = f"{where}[{i}]"
        if not isinstance(item, dict) or set(item) != {"command", "exit_code", "capture", "sha256"}:
            raise IntakeError(f"{at}: must have exactly command, exit_code, capture and sha256")
        _text(item["command"], f"{at}.command")
        _text(item["capture"], f"{at}.capture")
        if "\0" in item["capture"]:
            raise IntakeError(f"{at}.capture: a NUL byte in the path")
        if not isinstance(item["sha256"], str) or not re.fullmatch(r"[0-9a-f]{64}", item["sha256"]):
            raise IntakeError(f"{at}.sha256: must be the 64-hex sha256 of the capture "
                              f"(python3.10 -I CORE/bin/aec core.intake seal records it)")
        code = item["exit_code"]
        if code is not None and (isinstance(code, bool) or not isinstance(code, int)):
            raise IntakeError(f"{at}.exit_code: must be an integer or null")
    return items


def _validate(report) -> None:
    if not isinstance(report, dict):
        raise IntakeError("report: must be a JSON object")
    unknown = sorted(set(report) - set(KEYS))
    if unknown:
        raise IntakeError(f"report: unknown key(s) {', '.join(unknown)}")
    absent = [k for k in KEYS if k not in report]
    if absent:
        raise IntakeError(f"report: missing key(s) {', '.join(absent)}")
    _text(report["target"], "target")
    _text(report["scenario"], "scenario: the target GPU scenario is not defined; stop and ask the human")
    _text(report["source_revision"], "source_revision")
    if not isinstance(report["environment"], dict):
        raise IntakeError("environment: must be an object")
    for cond in CONDITIONS:
        if not isinstance(report[cond], bool):
            raise IntakeError(f"{cond}: must be true or false")
        items = _evidence(report[EVIDENCE_OF[cond]], EVIDENCE_OF[cond])
        if report[cond] and not items:
            raise IntakeError(f"{cond} is true but {EVIDENCE_OF[cond]} holds no evidence")
    if not isinstance(report["evidence_artifacts"], list) or \
            not all(isinstance(a, str) and a.strip() for a in report["evidence_artifacts"]):
        raise IntakeError("evidence_artifacts: must be a list of paths")
    _evidence(report["barrier_evidence"], "barrier_evidence")

    barrier = report["observed_barrier"]
    specific = report["barrier_specific_to_amd"]
    if barrier is not None:
        _text(barrier, "observed_barrier")
        if all(report[c] for c in CONDITIONS):
            raise IntakeError("observed_barrier is named but all four conditions hold: a route that "
                              "works is no barrier; put the question to the human instead")
        if specific is None:
            raise IntakeError("barrier_specific_to_amd: required with an observed_barrier")
    if specific is not None:
        if not isinstance(specific, dict) or set(specific) != {"value", "reason", "evidence"}:
            raise IntakeError("barrier_specific_to_amd: must have exactly value, reason and evidence")
        if not isinstance(specific["value"], bool):
            raise IntakeError("barrier_specific_to_amd.value: must be true or false")
        _text(specific["reason"], "barrier_specific_to_amd.reason")
        if not _evidence(specific["evidence"], "barrier_specific_to_amd.evidence"):
            raise IntakeError("barrier_specific_to_amd.evidence: the judgement needs its evidence")
        if not specific["value"]:
            raise IntakeError("barrier_specific_to_amd is false: an obstacle that stands on every "
                              "platform is not an AMD barrier and leaves no GPU scenario to enable; "
                              "stop and ask the human")

    alts = report["alternatives_checked"]
    if not isinstance(alts, list):
        raise IntakeError("alternatives_checked: must be a list")
    for i, alt in enumerate(alts):
        at = f"alternatives_checked[{i}]"
        if not isinstance(alt, dict) or set(alt) != {"kind", "route", "status", "outcome", "evidence"}:
            raise IntakeError(f"{at}: must have exactly kind, route, status, outcome and evidence")
        if alt["kind"] not in STANDARD_ROUTES:
            raise IntakeError(f"{at}.kind: must be one of {', '.join(STANDARD_ROUTES)}")
        if alt["status"] not in ROUTE_STATUS:
            raise IntakeError(f"{at}.status: must be one of {', '.join(ROUTE_STATUS)}")
        _text(alt["route"], f"{at}.route")
        _text(alt["outcome"], f"{at}.outcome")
        if not _evidence(alt["evidence"], f"{at}.evidence"):
            raise IntakeError(f"{at}.evidence: a {alt['status']} route needs its evidence (for "
                              f"not_applicable, the capture that shows the reason)")

    third = report["third_party_routes"]
    if not isinstance(third, list):
        raise IntakeError("third_party_routes: must be a list (empty when none was found)")
    for i, route in enumerate(third):
        at = f"third_party_routes[{i}]"
        if not isinstance(route, dict) or set(route) != {"name", "source", "claim", "status", "evidence"}:
            raise IntakeError(f"{at}: must have exactly name, source, claim, status and evidence")
        for key in ("name", "source", "claim"):
            _text(route[key], f"{at}.{key}")
        if route["status"] not in THIRD_PARTY_STATUS:
            raise IntakeError(f"{at}.status: must be one of {', '.join(THIRD_PARTY_STATUS)}")
        if route["status"] == "checked" and not _evidence(route["evidence"], f"{at}.evidence"):
            raise IntakeError(f"{at}.evidence: a checked route needs its evidence")
        _evidence(route["evidence"], f"{at}.evidence")

    skipped = report["skipped_tests"]
    if not isinstance(skipped, list):
        raise IntakeError("skipped_tests: must be a list (empty when nothing was skipped)")
    for i, test in enumerate(skipped):
        at = f"skipped_tests[{i}]"
        if not isinstance(test, dict) or set(test) != {"id", "reason", "covers_target_scenario"}:
            raise IntakeError(f"{at}: must have exactly id, reason and covers_target_scenario")
        _text(test["id"], f"{at}.id")
        if not isinstance(test["covers_target_scenario"], bool):
            raise IntakeError(f"{at}.covers_target_scenario: must be true or false")


def _barrier_gaps(report: dict, false: list[str]) -> list[str]:
    """Why a named barrier is not established, or [] when it is."""
    gaps = []
    if not report["barrier_evidence"]:
        gaps.append("barrier_evidence cites no capture that shows the obstacle")
    first = false[0]
    if not report[EVIDENCE_OF[first]]:
        gaps.append(f"{first} is false but {EVIDENCE_OF[first]} holds no evidence of the attempt")
    covered = {a["kind"] for a in report["alternatives_checked"]}
    missing = [k for k in STANDARD_ROUTES if k not in covered]
    if missing:
        gaps.append(f"standard routes not accounted for: {', '.join(missing)}")
    if not any(a["status"] == "checked" for a in report["alternatives_checked"]):
        gaps.append("no standard route was checked: when none applies at all, that is a question "
                    "for the human, not a barrier")
    return gaps


def decide(report: dict) -> dict:
    """The Plug & Play decision for one target (see the module docstring).
    Raises IntakeError on a malformed report."""
    _validate(report)
    false = [c for c in CONDITIONS if not report[c]]
    barrier = report["observed_barrier"]
    reasons: list[str] = []
    if not false:
        covering = [t["id"] for t in report["skipped_tests"] if t["covers_target_scenario"]]
        if covering:
            decision = "hold"
            reasons.append(f"skipped tests cover the target scenario: {', '.join(covering)}")
        else:
            decision = "already_available"
            reasons.append("installed, completed, GPU kernels executed and correct: nothing to enable")
    else:
        reasons.append(f"false: {', '.join(false)}")
        if report["completed"] and not report["gpu_kernels_executed"]:
            decision = "hold"
            reasons.append("the run completed without GPU kernels: the test is invalid, whatever "
                           "barrier is named")
        elif barrier is None:
            decision = "hold"
            reasons.append("no barrier established: the cause is unknown")
        else:
            gaps = _barrier_gaps(report, false)
            if gaps:
                decision = "hold"
                reasons += [f"barrier not established: {g}" for g in gaps]
            else:
                decision = "barrier"
                reasons.append(f"barrier: {barrier}")
    return {
        "target": report["target"],
        "decision": decision,
        "f1_status": F1_STATUS[decision],
        "observed_barrier": barrier if decision == "barrier" else None,
        "conditions": {c: report[c] for c in CONDITIONS},
        "reasons": reasons,
    }


def _evidence_items(report: dict) -> list[dict]:
    """Every evidence item of a report, in a fixed order."""
    items = [i for f in EVIDENCE_OF.values() for i in report.get(f) or []]
    items += list(report.get("barrier_evidence") or [])
    specific = report.get("barrier_specific_to_amd")
    if isinstance(specific, dict):
        items += list(specific.get("evidence") or [])
    for alt in report.get("alternatives_checked") or []:
        items += list(alt.get("evidence") or [])
    for route in report.get("third_party_routes") or []:
        items += list(route.get("evidence") or [])
    return items


def _capture_file(project: Path, rel: str) -> Path | str:
    """The capture `rel` inside `project`, or why it is not acceptable: an
    absolute path, a NUL in the path, a link, a path that resolves outside
    the project, a missing or empty file, or one without the provenance
    header the playbook asks for (it begins "# command:")."""
    if "\0" in rel:
        return "has a NUL byte in its path"
    if os.path.isabs(rel):
        return "is an absolute path; name it relative to the project"
    path = Path(project) / rel
    if path.is_symlink():
        return "is a link"
    real, root = os.path.realpath(path), os.path.realpath(project)
    if os.path.commonpath([real, root]) != root:
        return "is outside the project"
    if not path.is_file():
        return "is missing"
    with open(path, "rb") as fh:
        head = fh.read(len(PROVENANCE))
    if not head:
        return "is empty"
    if head != PROVENANCE:
        return "has no provenance header (its first line is not '# command: ...')"
    return path


PROVENANCE = b"# command:"


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def seal(report: dict, project: Path) -> dict:
    """A copy of `report` with each cited capture's sha256 recorded, read
    from the capture inside `project`. Raises IntakeError naming a capture
    that is missing, a link, or outside the project."""
    out = copy.deepcopy(report)
    for item in _evidence_items(out):
        found = _capture_file(project, str(item.get("capture", "")))
        if isinstance(found, str):
            raise IntakeError(f"capture {item.get('capture')!r} {found}")
        item["sha256"] = _sha256(found)
    return out


def _capture_problems(project: Path, report: dict) -> list[str]:
    problems = []
    for item in _evidence_items(report):
        rel = item["capture"]
        found = _capture_file(project, rel)
        if isinstance(found, str):
            problems.append(f"capture {rel} {found}")
        elif _sha256(found) != item["sha256"]:
            problems.append(f"capture {rel} is altered: its sha256 no longer matches the report")
    return problems


def _read_json(path: Path, what: str):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise IntakeError(f"{what} {path}: cannot be read as JSON ({exc})") from None


def check(project: Path) -> list[str]:
    """Problems that keep the adapt phase from starting, one per target or
    one for the project; [] when every scope target has a decision.json that
    re-derives from its report.json and at least one is `barrier`. Raises
    IntakeError on a malformed scope, report or decision."""
    from core import scope as scopemod
    try:
        doc = scopemod.load(Path(project))
        scopemod.missing_in(doc)  # the scope's own validation: shape and target ids
    except scopemod.ScopeError as exc:
        raise IntakeError(f"scope: {exc}") from None
    targets = doc.get("targets")
    if not isinstance(targets, list) or not targets:
        raise IntakeError("scope: targets is unanswered; close onboarding first")
    problems, barriers, decided = [], 0, []
    for target in targets:
        base = Path(project) / INTAKE_DIR / str(target)
        report_path, decision_path = base / "report.json", base / "decision.json"
        if not report_path.is_file() or not decision_path.is_file():
            problems.append(f"{target}: {INTAKE_DIR}/{target}/report.json and decision.json are not both there")
            continue
        report = _read_json(report_path, "report")
        derived = decide(report)
        recorded = _read_json(decision_path, "decision")
        captures = _capture_problems(Path(project), report)
        if report.get("target") != target:
            problems.append(f"{target}: report.json names target {report.get('target')!r}")
        elif captures:
            problems += [f"{target}: {c}" for c in captures]
        elif recorded != derived:
            problems.append(f"{target}: decision.json does not re-derive from report.json")
        elif derived["decision"] == "barrier":
            barriers += 1
        else:
            decided.append(f"{target}: {derived['decision']}")
    if not problems and barriers == 0:
        # Each target named with its decision: `hold` is a person's decision to come, not
        # "already available" - the words never blur the two.
        problems.append("no target is at `barrier`, so the port does not start: " + "; ".join(
            f"{d} ({'a person decides whether to go on' if d.endswith(': hold') else 'it already works there'})"
            for d in decided))
    return problems


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="python3.10 -I CORE/bin/aec core.intake",
                                     description="decide the Plug & Play experiment, or check intake")
    sub = parser.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("decide")
    d.add_argument("report", type=Path)
    c = sub.add_parser("check")
    c.add_argument("project", type=Path)
    s = sub.add_parser("seal")
    s.add_argument("report", type=Path)
    s.add_argument("--project", type=Path, required=True)
    args = parser.parse_args(argv)
    if args.cmd == "seal":
        try:
            sealed = seal(_read_json(args.report, "report"), args.project)
        except IntakeError as exc:
            print(f"intake: cannot seal: {exc}", file=sys.stderr)
            return 2
        print(json.dumps(sealed, indent=2))
        return 0
    if args.cmd == "check":
        try:
            problems = check(args.project)
        except IntakeError as exc:
            print(f"intake: malformed: {exc}", file=sys.stderr)
            return 2
        if problems:
            print("intake: NOT CLOSED", file=sys.stderr)
            for p in problems:
                print(f"  {p}", file=sys.stderr)
            return 1
        print("intake: closed -- every target decided, at least one barrier")
        return 0
    try:
        result = decide(_read_json(args.report, "report"))
    except IntakeError as exc:
        print(f"intake: malformed report: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
