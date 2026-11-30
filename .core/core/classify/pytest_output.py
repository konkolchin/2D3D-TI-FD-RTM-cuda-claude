"""Turn pytest's terminal output into a normalised test run (test_run.v1).

pytest's report is a format someone else defines, so this parser is strict:
text it does not recognise RAISES UnrecognisedOutputError, it never returns an
empty run. It reads the output of `pytest -v -rA` (the per-test lines of `-v`,
the failure sections, the short summary of `-rA`), with or without the
capture header written by tests/fixtures/captured/*/scripts/cap.sh, and
cross-checks what it parsed against pytest's own final summary line.

  * each per-test line gives an id and an outcome (PASSED, FAILED, SKIPPED,
    ERROR; XFAIL counts as skipped, XPASS as passed);
  * a failed or erroring test's message is the full `E ` text of its section
    in FAILURES / ERRORS, not the truncated short summary;
  * an error that belongs to no test -- `ERROR collecting <module>`,
    `Interrupted: ...` -- becomes a diagnostic of the run;
  * executed counts the tests that ran: passed, failed or error.

merge_repeats(runs) folds N runs of the same suite into one document with
`repeats` = N and, per test, `repeats_failed` = the runs it failed in.

CLI:  python3.10 -I bin/aec core.classify.pytest_output CAPTURE... --out FILE
      Several files are repeats of one suite. Exit 0 written, 2 unreadable or
      not a pytest run.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

from core.evidence.write import atomic_write_text

SCHEMA_VERSION = "test_run.v1"
_CAPTURE_START = "# ---- output (stdout+stderr) ----"
_CAPTURE_END = re.compile(r"^# ---- exit code: -?\d+ ----$", re.MULTILINE)
_SESSION = re.compile(r"^=+ test session starts =+$", re.MULTILINE)
_RESULT = re.compile(r"^(?P<id>\S+::\S+) (?P<o>PASSED|FAILED|SKIPPED|ERROR|XFAIL|XPASS)\b")
_BANNER = re.compile(r"^=+ (?P<title>.*?) =+$")
_HEADER = re.compile(r"^_{3,} (?P<name>.+?) _{3,}$")
_FINAL = re.compile(r"^=+ (?P<body>.*?) in [\d.]+s(?: \([^)]*\))? =+$")
_COUNT = re.compile(r"(\d+) (passed|failed|skipped|errors?|deselected|xfailed|xpassed|warnings?)")
_OUTCOME = {"PASSED": "passed", "FAILED": "failed", "SKIPPED": "skipped", "ERROR": "error",
            "XFAIL": "skipped", "XPASS": "passed"}
RAN = ("passed", "failed", "error")


class UnrecognisedOutputError(ValueError):
    """The text is not a pytest run this parser can read, or it contradicts itself."""


def _body(text: str) -> str:
    if _CAPTURE_START in text:
        text = text.split(_CAPTURE_START, 1)[1]
        m = _CAPTURE_END.search(text)
        if m:
            text = text[:m.start()]
    return text


def _sections(lines: list[str]) -> dict[str, list[str]]:
    """Header name -> its `E ` lines, inside the FAILURES and ERRORS sections."""
    out: dict[str, list[str]] = {}
    in_section, current = False, None
    for line in lines:
        banner = _BANNER.match(line)
        if banner and not _HEADER.match(line):
            in_section = banner.group("title") in ("FAILURES", "ERRORS")
            current = None
            continue
        if not in_section:
            continue
        header = _HEADER.match(line)
        if header:
            current = header.group("name")
            out.setdefault(current, [])
        elif current is not None and line.startswith("E "):
            out[current].append(line[1:].strip())
    return out


def parse(text: str) -> dict:
    body = _body(text)
    if not _SESSION.search(body):
        raise UnrecognisedOutputError("no 'test session starts' banner: not a pytest run")
    lines = body.splitlines()

    outcomes: dict[str, str] = {}
    for line in lines:
        m = _RESULT.match(line)
        if m:
            new = _OUTCOME[m.group("o")]
            # A teardown error after a pass reports the same id twice; the error wins.
            if outcomes.get(m.group("id")) not in ("failed", "error"):
                outcomes[m.group("id")] = new

    finals = [_FINAL.match(line) for line in lines]
    finals = [m for m in finals if m]
    if not finals:
        raise UnrecognisedOutputError("no final summary line: the run did not finish or is not pytest")
    counts: dict[str, int] = {}
    for n, word in _COUNT.findall(finals[-1].group("body")):
        key = {"error": "errors", "warning": "warnings"}.get(word, word)
        counts[key] = counts.get(key, 0) + int(n)

    sections = _sections(lines)
    tests, diagnostics = [], []
    for tid, outcome in outcomes.items():
        name = tid.split("::", 1)[1].replace("::", ".")
        msg_lines = sections.get(name, []) + sections.get(f"ERROR at setup of {name}", []) \
            + sections.get(f"ERROR at teardown of {name}", [])
        tests.append({"id": tid, "outcome": outcome,
                      "message": "\n".join(msg_lines) if outcome in ("failed", "error") else "",
                      "repeats_failed": 1 if outcome in ("failed", "error") else 0})
    collection_errors = 0
    for name, msg_lines in sections.items():
        if name.startswith("ERROR collecting "):
            collection_errors += 1
            diagnostics.append("\n".join([name, *msg_lines]))
    diagnostics += [line.strip("! ").strip() for line in lines if line.startswith("!") and "Interrupted" in line]

    got = {k: sum(1 for t in tests if t["outcome"] == k) for k in ("passed", "failed", "skipped", "error")}
    want = {"passed": counts.get("passed", 0) + counts.get("xpassed", 0),
            "failed": counts.get("failed", 0),
            "skipped": counts.get("skipped", 0) + counts.get("xfailed", 0),
            "error": counts.get("errors", 0) - collection_errors}
    if got != want:
        raise UnrecognisedOutputError(f"per-test lines {got} disagree with pytest's summary {want} "
                                      f"({finals[-1].group('body')!r}); run pytest with -v -rA")
    doc = {"schema_version": SCHEMA_VERSION, "runner_kind": "pytest",
           "executed": sum(1 for t in tests if t["outcome"] in RAN), "repeats": 1, "tests": tests}
    if diagnostics:
        doc["diagnostics"] = diagnostics
    return doc


def merge_repeats(runs: list[dict]) -> dict:
    """Fold N runs of one suite into one test_run with repeats = N."""
    if not runs:
        raise UnrecognisedOutputError("no runs to merge")
    ids = [t["id"] for t in runs[0]["tests"]]
    for r in runs[1:]:
        if [t["id"] for t in r["tests"]] != ids:
            raise UnrecognisedOutputError("the repeats did not run the same tests")
    tests = []
    for i, tid in enumerate(ids):
        per = [r["tests"][i] for r in runs]
        failed = [t for t in per if t["outcome"] in ("failed", "error")]
        kinds = {t["outcome"] for t in per}
        outcome = per[0]["outcome"] if len(kinds) == 1 else (failed[0]["outcome"] if failed else "passed")
        tests.append({"id": tid, "outcome": outcome,
                      "message": next((t["message"] for t in failed if t["message"]), ""),
                      "repeats_failed": sum(t["repeats_failed"] for t in per)})
    diagnostics: list[str] = []
    for r in runs:
        for d in r.get("diagnostics", []):
            if d not in diagnostics:
                diagnostics.append(d)
    doc = {"schema_version": SCHEMA_VERSION, "runner_kind": "pytest",
           "executed": sum(1 for t in tests if t["outcome"] in RAN),
           "repeats": sum(r["repeats"] for r in runs), "tests": tests}
    if diagnostics:
        doc["diagnostics"] = diagnostics
    return doc


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description="pytest output -> test_run.v1")
    ap.add_argument("captures", nargs="+", type=Path, help="one file per repeat of the suite")
    ap.add_argument("--out", type=Path, required=True)
    args = ap.parse_args(argv)
    try:
        runs = [parse(p.read_text(encoding="utf-8")) for p in args.captures]
    except (OSError, UnrecognisedOutputError) as exc:
        print(f"pytest-output: {exc}", file=sys.stderr)
        return 2
    doc = runs[0] if len(runs) == 1 else merge_repeats(runs)
    atomic_write_text(args.out, json.dumps(doc, indent=2) + "\n")
    print(f"pytest-output: wrote {args.out} ({doc['executed']} executed, {doc['repeats']} repeat(s))")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
