"""The onboarding scope: the human's answers, and whether they are complete.

`scope.yaml` in the enablement project (schema `scope.v1`,
contracts/scope.schema.json) holds one answer per field of spec section 7.
Every later phase refuses to start while a field is unanswered.

A field is every schema property that is not itself an object with
properties (FIELDS, in schema order). It is **unanswered** when it is absent
or null, when it is a blank string or the string `unknown` (an unknown fact
is no answer: the agent asks or probes instead of guessing), and, for
`targets` only, when the list is empty. `false`, `0` and an empty list are
answers.

Two passes: the schema checks the shape (types, enums, no unknown key) and
raises ScopeError on any violation; then `missing_in` lists the unanswered
fields.

Import from an F1-F3a candidate record (docs/reference/f1-f3a-candidate-record.md):
`from_record` copies only the fields the two share, by RECORD_MAP, and leaves
everything else unanswered, never defaulted, so `check` still lists it:

    record                          scope
    repository                      library.repository
    revision                        library.revision
    workload                        library.workload
    constraints.distribution_model  rights.distribution_model
    constraints.gpu_budget_usd      budgets.gpu_credits
    constraints.hyperloom_required  optimization.hyperloom  (true -> required;
                                    false stays open: it may be wanted or none)
    optimization_metric             optimization.metric
    reference                       correctness.reference_source  (only when it
                                    names exactly one of cpu, cuda, analytical)
    quality_gate                    correctness.tolerances

The record's `target_gpu` is free text naming one card; the scope's `targets`
is a list of target-profile ids, so it is never copied. The record says
nothing about delivery, verification, autonomy, confidentiality, data,
machine, git or handoff; those stay unanswered. A value `unknown` or blank is
never copied.

CLI:

    python3.10 -I bin/aec core.scope check [ROOT]
    python3.10 -I bin/aec core.scope import-record RECORD.yaml

`check`: ROOT defaults to the project resolved by core.paths. It checks
scope.yaml, and the caps of budgets.yaml and the pins of pins.yaml
(questionnaire_gaps), project.yaml's test_surface (test_surface_gaps), and that
verification.allow_not_verified names only targets (allowance_gaps). Exit 0 complete,
1 incomplete (one `  <field>: unanswered` line per field on stderr), 2
malformed, unreadable or no project. `import-record` prints the imported
scope as YAML on stdout (exit 0), or exits 2 on a malformed record.
"""
from __future__ import annotations

import argparse
import copy
import json
import sys
from pathlib import Path

import jsonschema
import yaml

from core.messages import schema_problem, yaml_problem
from core.paths import CORE_ROOT, ProjectNotFoundError, project_root

SCHEMA_PATH = CORE_ROOT / "contracts" / "scope.schema.json"
SCOPE_FILE = "scope.yaml"
SCHEMA_VERSION = "scope.v1"
NON_EMPTY_LISTS = ("targets",)
REFERENCE_SOURCES = ("cpu", "cuda", "analytical")


class ScopeError(ValueError):
    """The scope or a record is unreadable or has the wrong shape."""


def _schema() -> dict:
    return json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))


# Top-level keys about the answers, not answers themselves.
META_KEYS = ("schema_version", "provisional", "answered")
BUDGETS_PREFIX = "budgets.yaml:"


def _fields(node: dict, prefix: str = "") -> list[str]:
    out = []
    for name, sub in node.get("properties", {}).items():
        if not prefix and name in META_KEYS:
            continue
        if "properties" in sub:
            out += _fields(sub, f"{prefix}{name}.")
        else:
            out.append(f"{prefix}{name}")
    return out


FIELDS: tuple[str, ...] = tuple(_fields(_schema()))


def _lookup(doc: dict, path: str):
    node = doc
    for key in path.split("."):
        if not isinstance(node, dict) or key not in node:
            return None
        node = node[key]
    return node


def _unanswered(field: str, value) -> bool:
    if value is None:
        return True
    if isinstance(value, str) and value.strip().lower() in ("", "unknown"):
        return True
    return field in NON_EMPTY_LISTS and isinstance(value, list) and not value


def _validate(doc, schema: dict, what: str) -> None:
    errors = sorted(jsonschema.Draft7Validator(schema).iter_errors(doc), key=lambda e: list(e.path))
    if errors:
        raise ScopeError("; ".join(
            f"{what}{'.' if e.path else ''}{'.'.join(str(p) for p in e.path)}: {schema_problem(e)}"
            for e in errors))


def missing_in(doc) -> list[str]:
    """Unanswered fields of a parsed scope, in schema order. Raises
    ScopeError when the document does not have the scope's shape."""
    _validate(doc, _schema(), "scope")
    return [f for f in FIELDS if _unanswered(f, _lookup(doc, f))]


def _has(doc, dotted: str) -> bool:
    node = doc
    for key in dotted.split("."):
        if not isinstance(node, dict) or key not in node:
            return False
        node = node[key]
    return True


def provisional_in(doc, root: Path | None = None) -> list[str]:
    """The PROVISIONAL answers of a parsed scope: the paths in its top-level `provisional:` list,
    each a field of scope.yaml or, as `budgets.yaml:<dotted>`, of budgets.yaml. Raises ScopeError
    when the list is not a list of paths, or a path names no field of its file: a typo must not
    hide a proposal."""
    value = doc.get("provisional") if isinstance(doc, dict) else None
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(p, str) and p.strip() for p in value):
        raise ScopeError("scope: provisional must be a list of field paths")
    budgets = None
    out = []
    for path in value:
        if path.startswith(BUDGETS_PREFIX):
            if budgets is None:
                budgets, problem = _read_yaml(Path(root) / BUDGETS_FILE) if root is not None else (None, "no root")
                if problem:
                    raise ScopeError(f"scope: provisional {path!r}: budgets.yaml {problem}")
            if not _has(budgets, path[len(BUDGETS_PREFIX):]):
                raise ScopeError(f"scope: provisional {path!r} names no field of budgets.yaml")
        elif path not in FIELDS:
            raise ScopeError(f"scope: provisional {path!r} names no field of scope.yaml")
        out.append(path)
    return out


def provisional(root: Path) -> list[str]:
    """The PROVISIONAL answers of <root>/scope.yaml (see provisional_in)."""
    return provisional_in(load(root), root)


def load(root: Path) -> dict:
    path = Path(root) / SCOPE_FILE
    try:
        doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ScopeError(f"{path}: cannot be read ({exc.strerror})") from None
    except yaml.YAMLError as exc:
        raise ScopeError(f"{path}: {yaml_problem(exc)}") from None
    return doc


def missing(root: Path) -> list[str]:
    """Unanswered fields of <root>/scope.yaml. Raises ScopeError when it is
    missing, unreadable or malformed."""
    return missing_in(load(root))


# ------------------------------------------------------- the other answers

BUDGETS_FILE = "budgets.yaml"
PINS_FILE = "pins.yaml"
_CAP_SCOPES = ("per_work_unit.default", "per_project")


def _read_yaml(path: Path):
    """(document, problem): a problem is a short reason the file is not an answer."""
    if path.is_symlink():
        return None, "a symlink, never an answer: the file itself must hold the values"
    if not path.is_file():
        return None, "missing"
    try:
        return yaml.safe_load(path.read_text(encoding="utf-8")), None
    except (OSError, UnicodeDecodeError):
        return None, "cannot be read"
    except yaml.YAMLError as exc:
        return None, yaml_problem(exc)


def _answered_cap(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def questionnaire_gaps(root: Path) -> list[str]:
    """The unanswered parts of budgets.yaml and pins.yaml, one line each.

    budgets.yaml: every cap of per_work_unit.default and per_project
    (core.state.CAP_KEYS) set to a non-negative integer, never null and never
    absent. pins.yaml: core.pins.validate finds nothing. The person answers
    them at onboarding; nothing here supplies a default.
    """
    from core.pins import validate
    from core.state import CAP_KEYS

    root = Path(root)
    gaps: list[str] = []
    doc, problem = _read_yaml(root / BUDGETS_FILE)
    if problem:
        gaps.append(f"{BUDGETS_FILE}: {problem}")
    else:
        for where in _CAP_SCOPES:
            node = doc
            for part in where.split("."):
                node = node.get(part) if isinstance(node, dict) else None
            for cap in CAP_KEYS.values():
                value = node.get(cap) if isinstance(node, dict) else None
                if not _answered_cap(value):
                    gaps.append(f"{BUDGETS_FILE} {where}.{cap}: unanswered")
    doc, problem = _read_yaml(root / PINS_FILE)
    if problem:
        gaps.append(f"{PINS_FILE}: {problem}")
    else:
        gaps += [f"{PINS_FILE}: {p}" for p in validate(doc)]
    return gaps


def test_surface_gaps(root: Path) -> list[str]:
    """project.yaml's test_surface, missing or empty, as an unanswered item: the weakening gate
    refuses without it (core.weakening.surface), so a fresh project is told here first."""
    from core.weakening.surface import surface_problems

    doc, problem = _read_yaml(Path(root) / "project.yaml")
    if problem:
        return [f"project.yaml: {problem}"]
    value = doc.get("test_surface") if isinstance(doc, dict) else None
    if value is not None and not isinstance(value, list):
        return ["project.yaml test_surface: not a list of globs"]
    return [f"project.yaml test_surface: {p}" for p in surface_problems(value or [])]


COMMON_TARGET = "common"


def allowance_gaps(root: Path) -> list[str]:
    """verification.allow_not_verified entries that are not targets of the project.

    The field names TARGETS whose cells may stay not verified, so that a run that verified the
    other targets ends pass_partial; it never names a gate, a cell or `common`. An entry must be
    in scope.yaml's `targets` and, once project.yaml lists targets, there too: the verdict
    refuses anything else, but only at the end of a run, so the scope check says it first. A gate
    name is told as such ("bench is a gate; this field takes targets"), the commonest slip.
    Unreadable files are other checks' problems; an unanswered or empty field has no gap."""
    doc, problem = _read_yaml(Path(root) / SCOPE_FILE)
    if problem or not isinstance(doc, dict):
        return []
    verification = doc.get("verification")
    value = verification.get("allow_not_verified") if isinstance(verification, dict) else None
    if not isinstance(value, list) or not value:
        return []
    targets = [t for t in (doc.get("targets") or []) if isinstance(t, str)]
    project, problem = _read_yaml(Path(root) / "project.yaml")
    project_targets = None
    if not problem and isinstance(project, dict) and isinstance(project.get("targets"), list):
        listed = [t for t in project["targets"] if isinstance(t, str)]
        project_targets = listed or None  # the template's [~] lists none yet
    try:
        from core.loop.gates import GatesError, load_registry
        gates = set(load_registry()["gates"])
    except (ImportError, GatesError):
        gates = set()
    known = ", ".join(targets) or "none yet"
    out = []
    for entry in value:
        field = f"scope.yaml verification.allow_not_verified: {entry!r}"
        if entry == COMMON_TARGET:
            out.append(f"{field} is never allowed: the common cells are every target's, so they "
                       f"must be green; this field takes targets ({known})")
        elif entry in gates and entry not in targets:
            out.append(f"{field} -- {entry} is a gate; this field takes targets ({known}), and "
                       f"names a whole target whose cells may stay not verified")
        elif entry not in targets:
            out.append(f"{field} is not one of the scope's targets ({known})")
        elif project_targets is not None and entry not in project_targets:
            out.append(f"{field} is not one of project.yaml's targets ({', '.join(project_targets)})")
    return out


# ------------------------------------------------------------- record import

_TEXT = {"type": ["string", "null"]}
_OPEN = {}  # any value: carried by the record, not read by the import
RECORD_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "candidate_id": _OPEN, "project": _OPEN, "repository": _TEXT, "revision": _TEXT,
        "workload": _TEXT, "commercial_context": _OPEN, "proposed_amd_function": _OPEN,
        "target_gpu": _OPEN,
        "constraints": {
            "type": ["object", "null"],
            "additionalProperties": False,
            "properties": {
                "workdays": _OPEN,
                "gpu_budget_usd": {"type": ["number", "string", "null"]},
                "hyperloom_required": {"type": ["boolean", "string", "null"]},
                "distribution_model": _TEXT,
            },
        },
        "filters": _OPEN, "minimal_poc": _OPEN, "reference": _TEXT, "quality_gate": _TEXT,
        "optimization_metric": _TEXT, "f1_experiment": _OPEN, "critical_unknowns": _OPEN,
        "next_test": _OPEN, "final_decision": _OPEN,
    },
}


def _hyperloom(value):
    return "required" if value is True else None


def _reference(value):
    if isinstance(value, str) and value.strip().lower() in REFERENCE_SOURCES:
        return value.strip().lower()
    return None


def _budget(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _text(value):
    return None if _unanswered("", value) else value


# record path -> (scope field, how the value is carried over)
RECORD_MAP = {
    "repository": ("library.repository", _text),
    "revision": ("library.revision", _text),
    "workload": ("library.workload", _text),
    "constraints.distribution_model": ("rights.distribution_model", _text),
    "constraints.gpu_budget_usd": ("budgets.gpu_credits", _budget),
    "constraints.hyperloom_required": ("optimization.hyperloom", _hyperloom),
    "optimization_metric": ("optimization.metric", _text),
    "reference": ("correctness.reference_source", _reference),
    "quality_gate": ("correctness.tolerances", _text),
}


def empty_scope() -> dict:
    """A scope with every field unanswered."""
    doc: dict = {"schema_version": SCHEMA_VERSION}
    for field in FIELDS:
        *head, last = field.split(".")
        node = doc
        for key in head:
            node = node.setdefault(key, {})
        node[last] = None
    return doc


def from_record(record) -> dict:
    """A scope answering only what an F1-F3a candidate record answers (see
    the module docstring). Raises ScopeError on a record of another shape."""
    _validate(record, RECORD_SCHEMA, "record")
    repository = record.get("repository")
    if isinstance(repository, str) and any(c in repository for c in "@?#"):
        # Fail closed: a password may hold `/`, `?`, `#` or `@`, so the remote is
        # not parsed to cut the secret out; scope.yaml is tracked.
        raise ScopeError("record.repository: carries a user, a password, a query or a fragment "
                         "('@', '?' or '#'); scope.yaml is tracked, so write the remote without them "
                         "(credentials belong in .env), e.g. https://host/org/repo.git")
    doc = empty_scope()
    for source, (field, carry) in RECORD_MAP.items():
        value = carry(_lookup(record, source))
        *head, last = field.split(".")
        node = doc
        for key in head:
            node = node[key]
        node[last] = copy.deepcopy(value)
    return doc


# ------------------------------------------------------------------- CLI

def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="python3.10 -I bin/aec core.scope",
                                     description="check the onboarding scope, or import a candidate record")
    sub = parser.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("check")
    c.add_argument("root", nargs="?", type=Path)
    i = sub.add_parser("import-record")
    i.add_argument("record", type=Path)
    args = parser.parse_args(argv)

    if args.cmd == "import-record":
        try:
            try:
                record = yaml.safe_load(args.record.read_text(encoding="utf-8"))
            except OSError as exc:
                raise ScopeError(f"{args.record}: cannot be read ({exc.strerror})") from None
            except yaml.YAMLError as exc:
                raise ScopeError(f"{args.record}: {yaml_problem(exc)}") from None
            doc = from_record(record)
        except ScopeError as exc:
            print(f"scope: malformed record: {exc}", file=sys.stderr)
            return 2
        sys.stdout.write(yaml.safe_dump(doc, sort_keys=False))
        return 0

    try:
        root = args.root if args.root is not None else project_root()
        gaps = missing(root)
        others = questionnaire_gaps(root) + test_surface_gaps(root) + allowance_gaps(root)
        proposed = provisional(root)
    except ProjectNotFoundError as exc:
        print(f"scope: {exc}", file=sys.stderr)
        return 2
    except ScopeError as exc:
        print(f"scope: malformed: {exc}", file=sys.stderr)
        return 2
    if gaps or others:
        print(f"scope: INCOMPLETE -- {len(gaps)} field(s) unanswered, {len(others)} gap(s) in "
              f"{BUDGETS_FILE}, {PINS_FILE} and project.yaml", file=sys.stderr)
        for field in gaps:
            print(f"  {field}: unanswered", file=sys.stderr)
        for line in others:
            print(f"  {line}", file=sys.stderr)
        return 1
    if proposed:
        # Complete, so the phases go on; the freeze and the delivery wait for the person.
        print(f"scope: complete, {len(proposed)} PROVISIONAL -- proposed, not yet confirmed by the person; "
              f"the freeze and the delivery refuse until each is confirmed (removed from `provisional`)")
        for path in proposed:
            print(f"  PROVISIONAL: {path}")
        return 0
    print("scope: complete")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
