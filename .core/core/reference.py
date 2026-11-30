"""The reference judge: the core decides a result against the FROZEN reference (audit H5).

An adapter that both measures a result and supplies the reference and the
tolerance it is compared with can declare any result green. So the two are
split. `reference run` reports only what it measured (reference_measured.v1),
and what the result must be is read by the core itself from refs/expected.json
(reference_expected.v1), frozen with the rest of refs/. Nothing is ever taken
from the working copy or from the adapter.

    judge(root, measured, *, tolerances=None) -> Decision(green, problems, fields)

Three checks, all of which must hold:

  1. THE FREEZE HOLDS AT THE COMMIT JUDGED. HEAD is resolved ONCE, to one
     commit id, and never read again. core.frozen.assert_frozen_at(root, that
     id) checks the freeze at it (the artifact, refs/ against SHA256SUMS,
     history, replacement objects, the push against the remote's one trusted
     branch). Every byte is read at that same commit, through core.gitenv: the
     freeze artifact, SHA256SUMS (which must hash to the freeze's
     sums_sha256), and expected.json (which must hash to its entry in those
     same sums bytes). The freeze checked is the freeze read, so moving HEAD
     away and back around the check (ABA) changes nothing judged. The working
     copy is never read; assert_frozen_at's notes go to fields.freeze_notes.
     The reference GATE's preamble (core.frozen.gate_preamble) still checks
     the freeze at HEAD at its own moment, before the adapter runs; the judge
     does not rely on it: it pins its own commit and checks the freeze there
     again, so a HEAD that moved between the preamble and the judge is judged
     at the commit actually read.
  2. COVERAGE BOTH WAYS. Every frozen metric is measured, and every
     measurement is a frozen metric; a name given twice is red. A measured
     document that carries a `reference` or a `tolerance` is refused
     (reference_measured.v1 has no place for them), and its numbers are never
     used.
  3. THE CORE'S RECOMPUTATION. abs: |measured - reference| <= tolerance; rel:
     <= tolerance * |reference| -- against a reference of 0 the bound is 0, so
     only an exact match passes. Every number -- the measurement, the frozen
     reference and tolerance, a project tolerance -- must convert to a finite
     float: NaN, an infinity, 1e400 written in the file or an integer too large
     for a float (10**400) is red, never an exception and never an unbounded
     tolerance. `tolerances` (the project's per-target narrowing, by metric
     name) may only TIGHTEN: a tolerance wider than the frozen one is not
     honoured. The frozen one is used, and the attempt is named as a problem.

What the judge does NOT prove: it trusts that `measured` is what the run
produced -- the adapter's word, which the gate that ran it stands behind --
and it says nothing about where that run executed (its GPU provenance is the
provenance gate's). Nor does it judge whether the frozen tolerances are wise:
it refuses non-finite ones, and the freeze shows the human what is frozen.

`fields` is what a gate records: refs_commit, sums_sha256 (the freeze's),
expected_sha256, judged_at (the commit read), freeze_notes, reason_codes (one
per problem, from REASON_CODES, e.g. outside_tolerance), and per metric its
measured value, frozen reference, tolerance applied, kind and ok. A Decision
carries the same codes as `codes`, in the order of its problems.

    sums_sha256(root) -> str
        The frozen reference's identity, the freeze's sums_sha256, after
        checking that the SHA256SUMS committed at HEAD (read once, through
        core.gitenv) still hashes to it.
        Raises core.frozen.FrozenError otherwise.

CLI:

    python3.10 -I CORE/bin/aec core.reference judge FILE --root ROOT

Exit 0 green, 1 red (each problem on stderr), 2 unreadable or usage. The
fields go to stdout as JSON.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

import jsonschema

from core.paths import CORE_ROOT

EXPECTED_FILE = "expected.json"
MEASURED = "reference_measured.v1"
EXPECTED = "reference_expected.v1"
CONTRACTS = CORE_ROOT / "contracts"


@dataclass(frozen=True)
class Decision:
    green: bool
    problems: tuple[str, ...] = ()
    fields: dict = field(default_factory=dict)
    codes: tuple[str, ...] = ()  # one machine-readable reason per problem, in the same order (REASON_CODES)


# The closed set of reasons a problem carries (Decision.codes, fields["reason_codes"]).
REASON_CODES = {
    "freeze_not_held": "the frozen reference does not hold at the commit judged",
    "expected_invalid": "refs/expected.json, frozen, is not a valid reference_expected.v1",
    "frozen_not_finite": "a frozen reference or tolerance is not a finite number",
    "measured_refused": "the measured document is not a bare reference_measured.v1",
    "measured_twice": "a metric is measured twice",
    "not_frozen": "a metric is measured, but no such metric is frozen",
    "not_measured": "a frozen metric is not measured",
    "not_finite": "a measurement is not a finite number",
    "tolerance_invalid": "the project's tolerance is not a non-negative number",
    "wider_tolerance_refused": "the project's tolerance is wider than the frozen one",
    "outside_tolerance": "a measurement lies outside its tolerance",
}


def _schema(name: str) -> dict:
    return json.loads((CONTRACTS / f"{name}.json").read_text(encoding="utf-8"))


def _path(parts) -> str:
    out = ""
    for p in parts:
        out += f"[{p}]" if isinstance(p, int) else (f".{p}" if out else str(p))
    return out or "(document)"


def _schema_problems(doc, name: str) -> list[str]:
    """Field and broken rule only: never the value (a document may hold anything)."""
    errors = sorted(jsonschema.Draft7Validator(_schema(name)).iter_errors(doc), key=lambda e: list(map(str, e.path)))
    out = []
    for e in errors:
        if e.validator == "additionalProperties" and isinstance(e.instance, dict):
            known = set((e.schema or {}).get("properties", {}))
            extra = sorted(str(k) for k in e.instance if k not in known)
            shown = ", ".join(k for k in extra if k.isidentifier() and len(k) <= 32) or "(not shown)"
            out.append(f"{name}: {_path(e.absolute_path)}: field(s) it has no place for: {shown}")
        else:
            out.append(f"{name}: {_path(e.absolute_path)}: breaks the schema rule `{e.validator}`")
    return out


def _loads(text: str):
    def refuse(name):
        raise ValueError(f"{name} is not a JSON number")
    return json.loads(text, parse_constant=refuse)


def _finite(value) -> float | None:
    """`value` as a finite float, or None: a bool, a non-number, NaN, an infinity, or an
    integer too large for a float (10**400) is not a finite number -- red, never an exception."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) else None


# A full hex object id (SHA-1 or SHA-256): the only form a value read from a file may take
# before it becomes a git argument -- never a ref name, never anything starting with "-".
_OID = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")


def _object_id(value, what: str) -> str:
    """`value` when it is a full hex object id; else core.frozen.FrozenError naming `what`."""
    from core import frozen

    if not isinstance(value, str) or not _OID.match(value):
        raise frozen.FrozenError(f"{what} is not a full hex object id")
    return value


def _head(root: Path) -> str:
    """HEAD resolved to one commit id, through core.gitenv. Raises core.frozen.FrozenError."""
    from core import frozen, gitenv

    try:
        proc = gitenv.run(Path(root), "rev-parse", "--verify", "HEAD^{commit}")
    except gitenv.GitError as exc:
        raise frozen.FrozenError(f"HEAD cannot be resolved: {exc}") from None
    commit = (proc.stdout or "").strip()
    if proc.returncode != 0 or not commit:
        raise frozen.FrozenError("HEAD cannot be resolved to a commit")
    return _object_id(commit, "HEAD")


def _head_and_branch(root: Path) -> tuple[str, str | None]:
    """(HEAD's commit id, the branch HEAD is on or None when detached), from ONE git call, so HEAD
    cannot move between the two reads. Raises core.frozen.FrozenError."""
    from core import frozen, gitenv

    try:
        proc = gitenv.run(Path(root), "rev-parse", "HEAD^{commit}", "--symbolic-full-name", "HEAD")
    except gitenv.GitError as exc:
        raise frozen.FrozenError(f"HEAD cannot be resolved: {exc}") from None
    lines = (proc.stdout or "").split()
    if proc.returncode != 0 or len(lines) != 2:
        raise frozen.FrozenError("HEAD cannot be resolved to a commit")
    ref = lines[1]
    return _object_id(lines[0], "HEAD"), (ref[len("refs/heads/"):] if ref.startswith("refs/heads/") else None)


def _push_branch(root: Path, head_branch: str | None, remote: str = "origin") -> tuple[str | None, list[str]]:
    """The branch the push is judged against: None (assert_frozen_at then takes the remote's default
    branch) when refs/remotes/<remote>/HEAD is set, as a clone sets it; otherwise the branch HEAD was
    on when the commit was pinned -- the rule the judge used before it pinned (a project made by
    init and `git push -u` has no remote default branch). A detached HEAD gives None, and the
    freeze is then refused for want of a branch."""
    from core import gitenv

    proc = gitenv.run(Path(root), "symbolic-ref", "-q", f"refs/remotes/{remote}/HEAD")
    if proc.returncode == 0 and (proc.stdout or "").strip():
        return None, []
    if head_branch is None:
        return None, []
    return head_branch, [f"the push is judged against {remote}/{head_branch}, the branch HEAD was on when the "
                         f"commit was pinned: refs/remotes/{remote}/HEAD is not set here"]


def _blob(root: Path, commit: str, rel: str) -> bytes | None:
    from core import frozen, gitenv

    try:
        return gitenv.read_blob(Path(root), commit, rel)
    except (gitenv.GitError, gitenv.ObjectError) as exc:
        raise frozen.FrozenError(f"{rel} cannot be read at {commit[:12]}: {exc}") from None


def _committed_freeze(root: Path, commit: str) -> tuple[dict, str, bytes]:
    """(the freeze artifact, its sums_sha256, the SHA256SUMS bytes), all read at ONE commit
    through core.gitenv (no replacement object honoured, every blob re-hashed), the sums
    checked against the freeze. Raises core.frozen.FrozenError."""
    from core import frozen

    root = Path(root)
    rel_art = frozen.artifact_path(root).relative_to(root).as_posix()
    art_bytes = _blob(root, commit, rel_art)
    sums_bytes = _blob(root, commit, f"{frozen.REFS_DIRNAME}/{frozen.SUMS_NAME}")
    if art_bytes is None:
        raise frozen.FrozenError(f"{commit[:12]} holds no {rel_art}: the reference was never frozen")
    if sums_bytes is None:
        raise frozen.FrozenError(f"{commit[:12]} holds no {frozen.REFS_DIRNAME}/{frozen.SUMS_NAME}")
    try:
        art = json.loads(art_bytes.decode("utf-8"))
        recorded = art["payload"]["sums_sha256"]
        art["payload"]["refs_commit"]
    except (UnicodeDecodeError, ValueError, KeyError, TypeError):
        raise frozen.FrozenError(f"{rel_art} at {commit[:12]} is not a freeze artifact") from None
    if hashlib.sha256(sums_bytes).hexdigest() != recorded:
        raise frozen.FrozenError(f"the {frozen.SUMS_NAME} at {commit[:12]} is not the frozen one")
    return art, recorded, sums_bytes


def _bound_to_freeze(root: Path, commit: str, refs_commit: str) -> list[str]:
    """The commit read is the frozen one's descendant with refs/ unchanged since the freeze: the
    bytes read at `commit` are bound to the freeze's history, beside assert_frozen_at's check at
    that same commit (a second, independent tie of what is read to what was frozen)."""
    from core import frozen, gitenv

    try:
        _object_id(commit, "the commit judged")
        _object_id(refs_commit, "the freeze's refs_commit")
    except frozen.FrozenError as exc:
        return [f"the frozen reference does not hold: {exc}"]
    try:
        ancestor = gitenv.run(Path(root), "merge-base", "--is-ancestor", "--", refs_commit, commit)
        here = gitenv.run(Path(root), "rev-parse", f"{commit}:{frozen.REFS_DIRNAME}")
        there = gitenv.run(Path(root), "rev-parse", f"{refs_commit}:{frozen.REFS_DIRNAME}")
    except gitenv.GitError as exc:
        return [f"the frozen reference does not hold: {exc}"]
    if ancestor.returncode != 0:
        return [f"the commit read ({commit[:12]}) does not descend from the freeze ({refs_commit[:12]})"]
    if here.returncode != 0 or there.returncode != 0 or here.stdout.strip() != there.stdout.strip():
        return [f"refs/ at the commit read ({commit[:12]}) is not refs/ as frozen at {refs_commit[:12]}"]
    return []


def sums_sha256(root: Path) -> str:
    """The freeze's sums_sha256, checked against the SHA256SUMS committed at HEAD."""
    return _committed_freeze(root, _head(root))[1]


def _frozen_expectations(root: Path) -> tuple[dict | None, dict, list[tuple[str, str]]]:
    """(expected document, fields, [(code, problem)]): check 1, the whole freeze holds AT ONE COMMIT.

    HEAD is resolved ONCE, to a commit id, and everything is judged at that id:
    core.frozen.assert_frozen_at(root, commit) checks the freeze there (the artifact, refs/
    against SHA256SUMS, history, replacement objects, the push against the remote's one trusted
    branch), and every byte the judge uses is read at that same commit: the freeze artifact,
    SHA256SUMS (checked against the freeze) and expected.json (checked against those same sums
    bytes). HEAD is never read again: what moves it afterwards changes nothing that was judged,
    so no re-check is needed (an ABA move of HEAD around the check is what this closes)."""
    from core import frozen

    fields: dict = {}
    held_out = "freeze_not_held"
    try:
        commit, head_branch = _head_and_branch(root)
        branch, branch_notes = _push_branch(root, head_branch)
    except frozen.FrozenError as exc:
        return None, fields, [(held_out, f"the frozen reference does not hold: {exc}")]
    fields["judged_at"] = commit
    held, notes = frozen.assert_frozen_at(root, commit, branch=branch)
    fields["freeze_notes"] = [*branch_notes, *notes]
    if held:
        return None, fields, [(held_out, f"the frozen reference does not hold: {p}") for p in held]
    try:
        art, fields["sums_sha256"], sums_bytes = _committed_freeze(root, commit)
        entries, bad = frozen.parse_sums(sums_bytes.decode("utf-8", errors="replace"))
        data = _blob(root, commit, f"{frozen.REFS_DIRNAME}/{EXPECTED_FILE}")
    except frozen.FrozenError as exc:
        return None, fields, [(held_out, f"the frozen reference does not hold: {exc}")]
    fields["refs_commit"] = art["payload"]["refs_commit"]
    bound = _bound_to_freeze(root, commit, fields["refs_commit"])
    if bound:
        return None, fields, [(held_out, p) for p in bound]
    if bad or EXPECTED_FILE not in entries or data is None:
        return None, fields, [(held_out, f"refs/{EXPECTED_FILE} is not part of the frozen reference")]
    if hashlib.sha256(data).hexdigest() != entries[EXPECTED_FILE]:
        return None, fields, [(held_out, f"refs/{EXPECTED_FILE} at {commit[:12]} is not the frozen one")]
    fields["expected_sha256"] = "sha256:" + hashlib.sha256(data).hexdigest()
    try:
        doc = _loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None, fields, [("expected_invalid", f"refs/{EXPECTED_FILE} is not JSON")]
    problems = _schema_problems(doc, EXPECTED)
    if problems:
        return None, fields, [("expected_invalid", p) for p in problems]
    names = [m["name"] for m in doc["metrics"]]
    dup = sorted({n for n in names if names.count(n) > 1})
    if dup:
        return None, fields, [("expected_invalid", f"refs/{EXPECTED_FILE}: metric(s) frozen twice: {', '.join(dup)}")]
    return doc, fields, []


def judge(root: Path, measured, *, tolerances: dict | None = None) -> Decision:
    """Judge one measured document against the frozen expectations of project `root`."""
    root = Path(root)
    expected, fields, coded = _frozen_expectations(root)

    def add(code: str, text: str) -> None:
        if code not in REASON_CODES:  # a closed set, as core.frozen's and the provenance gate's
            raise ValueError(f"reason code {code!r} is not in REASON_CODES")
        coded.append((code, text))

    def decision(green: bool) -> Decision:
        fields["reason_codes"] = [c for c, _ in coded]
        return Decision(green, tuple(t for _, t in coded), fields, tuple(c for c, _ in coded))

    shape = _schema_problems(measured, MEASURED)
    for p in shape:
        add("measured_refused",
            f"the measured document is refused (it reports what was measured, nothing else): {p}")
    if expected is None or shape:
        return decision(False)

    got: dict[str, float] = {}
    for m in measured["metrics"]:
        if m["name"] in got:
            add("measured_twice", f"{m['name']}: measured twice")
        got[m["name"]] = m["measured"]
    frozen_names = [m["name"] for m in expected["metrics"]]
    for extra in sorted(set(got) - set(frozen_names)):
        add("not_frozen", f"{extra}: measured, but no such metric is frozen")
    tolerances = dict(tolerances or {})
    rows = []
    for m in expected["metrics"]:
        name, kind = m["name"], m["kind"]
        ref, tol = _finite(m["reference"]), _finite(m["tolerance"])
        if ref is None or tol is None:
            add("frozen_not_finite", f"{name}: the frozen expectation is not a finite number")
            rows.append({"name": name, "reference": None, "tolerance": None, "kind": kind,
                         "measured": _finite(got.get(name)), "ok": False})
            continue
        if name in tolerances:
            asked = _finite(tolerances[name])
            if asked is None or asked < 0:
                add("tolerance_invalid",
                    f"{name}: the project's tolerance is not a non-negative number; the frozen one applies")
            elif asked > tol:
                add("wider_tolerance_refused",
                    f"{name}: the project's tolerance {asked!r} is wider than the frozen {tol!r}: "
                    f"not honoured, the frozen one applies")
            else:
                tol = asked
        value = _finite(got.get(name))
        row = {"name": name, "reference": ref, "tolerance": tol, "kind": kind, "measured": value, "ok": False}
        if name not in got:
            add("not_measured", f"{name}: frozen, but not measured")
        elif value is None:
            add("not_finite", f"{name}: the measurement is not a finite number")
        else:
            bound = tol if kind == "abs" else tol * abs(ref)
            row["ok"] = abs(value - ref) <= bound
            if not row["ok"]:
                add("outside_tolerance", f"{name}: measured {value!r} vs frozen reference {ref!r} is outside {kind} "
                                         f"tolerance {tol!r}")
        rows.append(row)
    fields["metrics"] = rows
    return decision(not coded)


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="python3.10 -I CORE/bin/aec core.reference")
    sub = parser.add_subparsers(dest="command", required=True)
    j = sub.add_parser("judge", help="exit 0 green, 1 red, 2 unreadable")
    j.add_argument("file", type=Path)
    j.add_argument("--root", type=Path, required=True)
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return 2 if exc.code else 0
    try:
        doc = _loads(args.file.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        print(f"core.reference: cannot read {args.file}: {type(exc).__name__}", file=sys.stderr)
        return 2
    decision = judge(args.root, doc)
    print(json.dumps(decision.fields, indent=2, sort_keys=True))
    if decision.green:
        return 0
    for p in decision.problems:
        print(f"  {p}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
