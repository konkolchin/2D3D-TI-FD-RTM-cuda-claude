"""Classifier: map one failed run to exactly one class, by a rule table.

A red run is not a boolean. This turns it into a LABELLED red run with a
deterministic rule pack -- no LLM in the path, by design. Rules are first
match wins; an unmatched case is `unclassified` and BLOCKS the gate (exit 1),
because silence is never green. Routing a class to a phase is core.rework's
job; classification and routing are deliberately separate.

Packs live in core/classify/packs/<pack>.yaml, one per runner kind: "gtest",
"pytest", "build".

Three inputs, and the PHASE picks the pack (pack_for): a build is judged by
the build pack whatever runner the project names, a test run by its runner's:
  * a CASE -- the fields the rules read: phase, status, outcomes, known_gap_id,
    exit_code, stdout, failures[], artifact_error, executed;
  * a normalised TEST RUN (test_run.v1: schema_version, runner_kind, executed,
    repeats, tests[{id, outcome, message, repeats_failed}], diagnostics[]),
    turned into a case by case_from_test_run() (phase test). Its shape is the
    one contract C3 defines; this module checks only what it reads;
  * a BUILD's exit code and its output (the build gate captures both streams),
    turned into a case by case_from_build() (phase build).

CLI:  python3.10 -I bin/aec core.classify.run FILE [--pack PACK]
      FILE is a case or a test_run.v1 document. A test run picks its pack from
      runner_kind unless --pack is given; a case needs --pack.
      python3.10 -I bin/aec core.classify.run LOG --phase build --exit-code N
      LOG is a raw build log, classified as the build gate classifies one.
      Prints `class/reason` (or `unclassified`). Exit 0 classified,
      1 unclassified, 2 unreadable input or a usage / authoring error.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

import yaml

from core.messages import yaml_problem

PACKS_DIR = Path(__file__).resolve().parent / "packs"
PACKS = ("gtest", "pytest", "build")
# The packs a test run may name as its runner_kind (contracts/test_run.v1.json's
# enum, which adds "none": no pack fits). build classifies build logs, not tests.
TEST_PACKS = ("gtest", "pytest")
NO_PACK = "none"
PHASES = ("build", "test")
BUILD_PACK = "build"
ERROR_LINE = re.compile(r"\berror\b", re.IGNORECASE)
ERROR_LINE_MAX = 300
TEST_RUN_VERSION = "test_run.v1"
FAILED_OUTCOMES = ("failed", "error")
RAN_OUTCOMES = ("passed", "failed", "error")

# Predicate keys a rule's `when` block may use. An unknown key is an authoring
# error, refused rather than ignored: a typo must not weaken a rule.
_KNOWN_PREDICATES = {"status", "outcomes_mixed", "known_gap", "failures_empty", "exit_nonzero",
                     "executed_zero", "log_matches", "assertion_matches", "phase",
                     "diagnostics_matches", "cause_matches", "assertion_failed", "some_passed"}

# An assertion failure: a test's own check said no. Its text is the TEST's to
# write -- "AssertionError: wrong result (hipErrorNoDevice)" -- so a cause read
# from it would let a port failure steer itself to env. Env and harness rules
# read the diagnostics (cause_matches also reads failures that are NOT
# assertion failures: an exception the library raised, such as a backend that
# refuses for want of a device).
# Test-authored failure text: an AssertionError, an `assert` line as pytest
# prints it (bare, or with its "E   " prefix when an adapter passes the raw
# lines on), pytest.fail()'s "Failed: ...", and numpy's assert_allclose report --
# matched case-insensitively.
ASSERTION_FAILURE = re.compile(
    r"AssertionError|^(?:E\s+)?assert\b|^(?:E\s+)?Failed: |Not equal to tolerance|Mismatched elements"
    r"|Max (?:absolute|relative) difference", re.IGNORECASE | re.MULTILINE)


def load_rules_file(path: Path | str) -> list[dict]:
    try:
        doc = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ValueError(f"{path}: {yaml_problem(exc)}") from None
    if not isinstance(doc, dict) or not isinstance(doc.get("rules"), list) or not doc["rules"]:
        raise ValueError(f"{path}: expected a mapping with a non-empty 'rules' list")
    for r in doc["rules"]:
        unknown = set(r.get("when", {})) - _KNOWN_PREDICATES
        if unknown:
            raise ValueError(f"rule {r.get('id')!r}: unknown predicate(s) {sorted(unknown)}")
    return doc["rules"]


def load_rules(pack: str) -> list[dict]:
    if pack not in PACKS:
        raise ValueError(f"unknown pack {pack!r}; expected one of {list(PACKS)}")
    return load_rules_file(PACKS_DIR / f"{pack}.yaml")


def pack_for(phase: str, runner_kind: str | None = None) -> str:
    """The pack a red run of `phase` is classified with: a build by the build pack, whatever
    runner the project names; a test run by its runner's pack. Anything else is refused."""
    if phase == "build":
        return BUILD_PACK
    if phase == "test" and runner_kind in TEST_PACKS:
        return runner_kind
    raise ValueError(f"no pack for phase {phase!r} with runner kind {runner_kind!r}: a build uses the build "
                     f"pack, a test run one of {list(TEST_PACKS)}")


def _context(case: dict) -> dict:
    """Derive the deterministic facts the predicates test."""
    outcomes = case.get("outcomes") or []
    failures = case.get("failures") or []
    exit_code = case.get("exit_code")
    assertion_text = "\n".join(str(f) for f in failures)
    diagnostics_text = "\n".join([str(case.get("stdout", "")), str(case.get("artifact_error") or "")])
    log_text = "\n".join([str(case.get("stdout", "")), assertion_text,
                          str(case.get("artifact_error") or "")])
    raised = [str(f) for f in failures if not ASSERTION_FAILURE.search(str(f))]
    cause_text = "\n".join([diagnostics_text, *raised])
    return {
        # The same text means different things in each phase: an undefined
        # reference during a BUILD is a port defect a link patch fixes, during
        # a TEST RUN it is the environment the binary was launched in.
        "phase": case.get("phase", "test"),
        "status": case.get("status", "failed"),
        "outcomes_mixed": len(set(outcomes)) > 1,
        "known_gap": bool(case.get("known_gap_id")),
        "failures_empty": len(failures) == 0,
        "exit_nonzero": isinstance(exit_code, int) and exit_code != 0,
        "executed_zero": case.get("executed") == 0,
        "assertion_text": assertion_text,
        "log_text": log_text,
        "diagnostics_text": diagnostics_text,
        "cause_text": cause_text,
        # Any failure is an assertion failure: the test ran (its module
        # imported) and its own check said no -- that outranks diagnostics.
        "assertion_failed": any(ASSERTION_FAILURE.search(str(f)) for f in failures),
        # Some test of this very run passed. The adapter's word, like all of it.
        "some_passed": bool(case.get("passed")),
    }


def _any_match(patterns: list[str], text: str) -> bool:
    # IGNORECASE only, as in the source engine: the ported packs were written
    # against it (a `$` there means end of text). A pattern that needs line
    # anchors says so itself with (?m).
    return any(re.search(p, text, re.IGNORECASE) for p in patterns)


def _rule_matches(when: dict, ctx: dict) -> bool:
    for key, expected in when.items():
        if key == "log_matches":
            if not _any_match(expected, ctx["log_text"]):
                return False
        elif key == "assertion_matches":
            if not _any_match(expected, ctx["assertion_text"]):
                return False
        elif key == "diagnostics_matches":
            if not _any_match(expected, ctx["diagnostics_text"]):
                return False
        elif key == "cause_matches":
            if not _any_match(expected, ctx["cause_text"]):
                return False
        elif ctx[key] != expected:
            return False
    return True


def classify(case: dict, rules: list[dict]) -> tuple[str, str]:
    """Return (class, reason); ('unclassified', '') if no rule fires."""
    ctx = _context(case)
    for rule in rules:
        if _rule_matches(rule.get("when", {}), ctx):
            return rule["class"], rule.get("reason", "")
    return "unclassified", ""


def case_from_build(exit_code: int, output: str) -> dict:
    """The case a build's exit code and its whole output make: phase build. Exit 0 is a build that
    succeeded whatever it printed; any other exit is a failed build, judged on its output."""
    if not isinstance(exit_code, int) or isinstance(exit_code, bool):
        raise ValueError(f"a build's exit code must be an integer, got {exit_code!r}")
    passed = exit_code == 0
    return {"phase": "build", "status": "passed" if passed else "failed",
            "outcomes": ["passed"] if passed else ["failed"], "exit_code": exit_code,
            "failures": [], "stdout": str(output or "")}


def classify_build(exit_code: int, output: str) -> tuple[str, str]:
    """(class, reason) of one build, by the build pack."""
    return classify(case_from_build(exit_code, output), load_rules(pack_for("build")))


def first_errors(output: str, *, limit: int = 8, names: dict[str, str] | None = None) -> list[str]:
    """The first `limit` lines of `output` that say `error`, in order, each at most ERROR_LINE_MAX
    characters, every absolute path in `names` shown by its name instead (longest first), so
    what a request shows names no directory of the host."""
    pairs = sorted((names or {}).items(), key=lambda kv: len(kv[0]), reverse=True)
    out = []
    for line in str(output or "").splitlines():
        if not ERROR_LINE.search(line):
            continue
        for path, name in pairs:
            line = line.replace(path, name)
        from core import redact
        line = redact.text(line).strip()  # a remote with its credentials is shown by its host only
        out.append(line if len(line) <= ERROR_LINE_MAX else line[:ERROR_LINE_MAX - 3] + "...")
        if len(out) >= limit:
            break
    return out


def case_from_test_run(doc: dict) -> dict:
    """Turn a test_run.v1 document into the case the rules read.

    status is `passed` only if something ran, nothing failed or errored in any
    repeat, and no diagnostic reports a problem -- an empty run is never
    `passed`. A test that failed in some but not all repeats makes the
    outcomes mixed (the flaky signal).
    """
    if not isinstance(doc, dict) or doc.get("schema_version") != TEST_RUN_VERSION:
        raise ValueError(f"not a {TEST_RUN_VERSION} document")
    tests, repeats, executed = doc.get("tests"), doc.get("repeats"), doc.get("executed")
    if not isinstance(tests, list) or not isinstance(repeats, int) or repeats < 1 \
            or not isinstance(executed, int) or executed < 0:
        raise ValueError(f"{TEST_RUN_VERSION}: tests, repeats >= 1 and executed >= 0 are required")
    ran = sum(1 for t in tests if t.get("outcome") in RAN_OUTCOMES)
    if ran != executed:
        raise ValueError(f"{TEST_RUN_VERSION}: executed is {executed} but {ran} tests ran")

    failing = [t for t in tests if t.get("outcome") in FAILED_OUTCOMES or t.get("repeats_failed", 0) > 0]
    diagnostics = [str(d) for d in doc.get("diagnostics") or []]
    # Flaky needs a failure ABSENT in some repeats -- and the repeat counts come
    # from the adapter, which the agent writes: a test that failed in every
    # repeat (or failed with no repeat count) is a deterministic failure, and the
    # run is not flaky whatever another test's counts say.
    deterministic = any(t.get("outcome") in FAILED_OUTCOMES
                        and t.get("repeats_failed", 0) in (0, repeats) for t in tests) \
        or any(t.get("repeats_failed", 0) >= repeats for t in tests)
    mixed = not deterministic and any(0 < t.get("repeats_failed", 0) < repeats for t in tests)
    passed = executed > 0 and not failing and not diagnostics
    return {
        "phase": "test",  # a test run's case: its pack is the runner's (pack_for)
        "status": "passed" if passed else "failed",
        "outcomes": ["passed", "failed"] if mixed else (["passed"] if passed else ["failed"]),
        "executed": executed,
        "passed": sum(1 for t in tests if t.get("outcome") == "passed" and not t.get("repeats_failed", 0)),
        "failures": [t.get("message") or f"{t.get('id')}: {t.get('outcome')}" for t in failing],
        "stdout": "\n".join(diagnostics),
    }


def classify_test_run(doc: dict, rules: list[dict]) -> tuple[str, str]:
    return classify(case_from_test_run(doc), rules)


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description="classify one case or test run")
    ap.add_argument("file", type=Path)
    ap.add_argument("--pack", default="", help="one of " + ", ".join(PACKS) + "; empty means none")
    ap.add_argument("--phase", choices=PHASES, default=None,
                    help="build: FILE is a raw build log, classified by the build pack (needs --exit-code)")
    ap.add_argument("--exit-code", type=int, default=None, help="the build's exit code (with --phase build)")
    args = ap.parse_args(argv)
    if args.phase == "build":
        if args.exit_code is None:
            print("classify: a build log needs --exit-code: the log alone does not say whether the build failed",
                  file=sys.stderr)
            return 2
        try:
            cls, reason = classify_build(args.exit_code, args.file.read_text(encoding="utf-8", errors="replace"))
        except (OSError, ValueError) as exc:
            print(f"classify: {exc}", file=sys.stderr)
            return 2
        print(f"{cls}/{reason}" if reason else cls)
        return 1 if cls == "unclassified" else 0
    try:
        doc = json.loads(args.file.read_text(encoding="utf-8"))
        is_run = isinstance(doc, dict) and doc.get("schema_version") == TEST_RUN_VERSION
        pack = args.pack or (doc.get("runner_kind") if is_run else None) or None
        if pack is None:
            raise ValueError("a case needs --pack; only a test run names its runner_kind")
        rules = load_rules(pack)
        cls, reason = classify_test_run(doc, rules) if is_run else classify(doc, rules)
    except (OSError, ValueError) as exc:
        print(f"classify: {exc}", file=sys.stderr)
        return 2
    print(f"{cls}/{reason}" if reason else cls)
    return 1 if cls == "unclassified" else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
