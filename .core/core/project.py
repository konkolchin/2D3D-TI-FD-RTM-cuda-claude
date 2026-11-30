"""The project description: what an enablement project must turn green.

`project.yaml` (schema `project.v1`, contracts/project.schema.json) names the
components and their patch series, the targets, the four adapter executables,
and the gate ladder: ordered layers of gates, each gate either `common` (one
cell) or `per_target` (one cell per target). Verdict, controller, replay and
observer all derive from this one file; no gate, layer or target name lives in
the core's code.

Validation is two passes: the schema (shape), then what a schema cannot say --
gate ids unique across layers; every target backed by a profile file
`<targets_dir>/<id>.yaml`, and no target named `common` (that literal marks a
common gate's cell); every selftest case naming a declared gate. The profile directory is an argument: it defaults
to the core's own `amd/targets/`, and tests point it at fixture profiles.

Every problem names the offending field as a path (`targets[1]`,
`layers[1].gates[0].id`, `adapters.build`), so whoever fixes the file is told
where, not only what.

CLI:

    python3.10 -I bin/aec core.project validate [ROOT] [--targets-dir DIR]

ROOT defaults to the project resolved by core.paths. Exit 0 valid, 2 invalid,
unreadable or no project (one `  <field>: <message>` line per problem on
stderr).
"""
from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

import jsonschema
import yaml

from core.messages import schema_problem, shown_key, yaml_problem
from core.paths import CORE_ROOT, PROJECT_FILE, ProjectNotFoundError, project_root

SCHEMA_PATH = CORE_ROOT / "contracts" / "project.schema.json"
DEFAULT_TARGETS_DIR = CORE_ROOT / "amd" / "targets"
SCOPES = ("common", "per_target")
COMMON = "common"


class ProjectError(ValueError):
    """project.yaml is unreadable or invalid.

    `problems` is a list of (field, message); str() joins them, each prefixed
    by its field path.
    """

    def __init__(self, problems: list[tuple[str, str]], source: Path | None = None):
        self.problems = list(problems)
        self.source = source
        where = f"{source}: " if source else ""
        super().__init__(where + "; ".join(f"{f}: {m}" for f, m in self.problems))


@dataclass(frozen=True)
class Component:
    name: str
    source: str
    sha: str
    patches: str  # relative to the project root, as written; not resolved


@dataclass(frozen=True)
class Gate:
    id: str
    layer: str
    scope: str  # "common" | "per_target"
    required: bool


@dataclass(frozen=True)
class Layer:
    id: str
    title: str
    gates: tuple[Gate, ...]


@dataclass(frozen=True)
class SelftestCase:
    id: str
    kind: str
    gate: str


@dataclass(frozen=True)
class Project:
    name: str
    components: tuple[Component, ...]
    targets: tuple[str, ...]
    adapters: dict[str, tuple[str, ...]]
    layers: tuple[Layer, ...]
    selftest_cases: tuple[SelftestCase, ...]
    delivery: dict = field(default_factory=dict)  # the human's delivery settings (require_sandbox, sandbox)
    # selftest.carry: paths under work/ copied into every selftest scratch clone (core.selftest)
    selftest_carry: tuple[str, ...] = ()
    test_surface: tuple[str, ...] = ()            # globs fencing what is tested (core.weakening.surface)
    bench: dict = field(default_factory=dict)     # the bench gate's settings (repeats)

    def gates(self) -> tuple[Gate, ...]:
        """Every gate, in ladder order (layer order, then order within it)."""
        return tuple(g for layer in self.layers for g in layer.gates)

    def required_cells(self) -> frozenset[tuple[str, str]]:
        """(gate_id, target) for each required per-target gate and target;
        (gate_id, "common") for each required common gate."""
        cells: set[tuple[str, str]] = set()
        for gate in self.gates():
            if not gate.required:
                continue
            if gate.scope == COMMON:
                cells.add((gate.id, COMMON))
            else:
                cells.update((gate.id, t) for t in self.targets)
        return frozenset(cells)


def _field(path) -> str:
    out = ""
    for part in path:
        if isinstance(part, int):
            out += f"[{part}]"
        else:
            out += f".{part}" if out else str(part)
    return out or PROJECT_FILE


def _schema_problems(doc) -> list[tuple[str, str]]:
    schema = json.loads(SCHEMA_PATH.read_text())
    validator = jsonschema.Draft7Validator(schema)
    problems: list[tuple[str, str]] = []
    for err in sorted(validator.iter_errors(doc), key=lambda e: [str(p) for p in e.absolute_path]):
        path = list(err.absolute_path)
        if err.validator == "required" and isinstance(err.instance, dict):
            # one error per missing property; name the property itself
            for prop in err.validator_value:
                if prop not in err.instance:
                    entry = (_field(path + [prop]), "required field is missing")
                    if entry not in problems:
                        problems.append(entry)
        elif err.validator == "additionalProperties" and isinstance(err.instance, dict):
            known = set(err.schema.get("properties", {}))
            for prop in err.instance:
                if prop not in known:
                    entry = (_field(path + [shown_key(prop)]), "unknown field")
                    if entry not in problems:
                        problems.append(entry)
        else:
            problems.append((_field(path), schema_problem(err)))
    return problems


ROLES = ("development", "acceptance")


def core_development_arches() -> frozenset:
    """The arches the core's own pinned amd/targets marks role: development (its development cards)."""
    import yaml
    out = set()
    for profile in sorted(DEFAULT_TARGETS_DIR.glob("*.yaml")):
        try:
            doc = yaml.safe_load(profile.read_text(encoding="utf-8")) or {}
        except (OSError, yaml.YAMLError):
            continue
        if isinstance(doc, dict) and doc.get("role") == "development" and isinstance(doc.get("arch"), str):
            out.add(doc["arch"])
    return frozenset(out)


def target_roles(targets, targets_dir: Path) -> tuple[dict, list[tuple[str, str]]]:
    """({target: role}, [(field, problem)]) from the target profiles. Fail closed (the orchestrator's
    ruling on r160's return): only an explicit `role: acceptance` is acceptance; a missing role, an
    unknown one, an unreadable profile is development. A profile may not claim acceptance for an arch
    the core's own profiles mark development (its development card can never become the claim by
    relabelling): that is a problem, by name, and the role read is development. Acceptance is valid
    only for an arch the core's provider `acceptance_arches` holds (the target layer's AMD Instinct
    architectures, extended only by a change to the core); any other arch is refused the same way. The
    development-arch rule stays as a second line, with its own message."""
    import yaml
    from core.providers import provider
    dev = core_development_arches()
    allowed_of = provider("acceptance_arches")
    try:
        allowed = frozenset(allowed_of()) if allowed_of is not None else frozenset()
    except Exception:  # noqa: BLE001 - an allowlist that cannot be had allows nothing
        allowed = frozenset()
    roles, problems = {}, []
    for ti, target in enumerate(targets):
        try:
            doc = yaml.safe_load((Path(targets_dir) / f"{target}.yaml").read_text(encoding="utf-8")) or {}
        except (OSError, yaml.YAMLError):
            doc = None
        role = doc.get("role") if isinstance(doc, dict) else None
        arch = doc.get("arch") if isinstance(doc, dict) and isinstance(doc.get("arch"), str) else ""
        if role == "acceptance" and arch.split(":", 1)[0] in dev:  # a feature suffix is not the arch
            problems.append((f"targets[{ti}]", f"target profile {target!r} claims role acceptance for "
                                               f"{arch.split(':', 1)[0]}, which the core's own profiles mark as a "
                                               f"development card: it can never be the result that counts"))
            role = "development"
        elif role == "acceptance" and arch.split(":", 1)[0] not in allowed:
            problems.append((f"targets[{ti}]", f"target profile {target!r} claims role acceptance for "
                                               f"{arch.split(':', 1)[0] or 'no arch'}, which is not an AMD "
                                               f"Instinct architecture the core holds (acceptance_arches): only "
                                               f"the Instinct result counts"))
            role = "development"
        roles[target] = role if role in ROLES else "development"
    return roles, problems


def _semantic_problems(doc: dict, targets_dir: Path) -> list[tuple[str, str]]:
    problems: list[tuple[str, str]] = []
    seen: dict[str, str] = {}
    for li, layer in enumerate(doc["layers"]):
        for gi, gate in enumerate(layer["gates"]):
            here = f"layers[{li}].gates[{gi}].id"
            if gate["id"] in seen:
                problems.append((here, f"duplicate gate id {gate['id']!r}, first at {seen[gate['id']]}; "
                                       f"gate ids are unique across layers"))
            else:
                seen[gate["id"]] = here
    for ti, target in enumerate(doc["targets"]):
        if target == COMMON:
            problems.append((f"targets[{ti}]", f"{COMMON!r} is reserved: it marks a common gate's cell, "
                                               f"so a per-target cell for it would read as a common one"))
            continue
        profile = targets_dir / f"{target}.yaml"
        if not profile.is_file():
            problems.append((f"targets[{ti}]", f"no target profile {target!r} ({profile} does not exist)"))
    present = [t for t in doc["targets"] if t != COMMON and (targets_dir / f"{t}.yaml").is_file()]
    problems += target_roles(present, targets_dir)[1]
    for ci, case in enumerate(doc["selftest"]["cases"]):
        if case["gate"] not in seen:
            problems.append((f"selftest.cases[{ci}].gate",
                             f"names no declared gate ({case['gate']!r}); declared: {sorted(seen)}"))
    for ki, rel in enumerate(doc["selftest"].get("carry") or ()):
        parts = PurePosixPath(rel).parts
        if (PurePosixPath(rel).is_absolute() or "\\" in rel or len(parts) < 2 or parts[0] != "work"
                or any(p in ("..", ".", "") for p in parts) or parts[1] == "selftest"):
            problems.append((f"selftest.carry[{ki}]",
                             f"{rel!r} is not a plain path under work/ (no '..', not work/ itself, not "
                             f"work/selftest/): only what git does not carry and a gate needs is copied"))
    return problems


def _patches_problems(doc: dict, root: Path) -> list[tuple[str, str]]:
    """Each component's patches directory is a relative path inside the project
    (audit L7): a series outside it would put foreign files into the recipe hash."""
    problems: list[tuple[str, str]] = []
    real_root = Path(root).resolve()
    for ci, comp in enumerate(doc["components"]):
        rel = Path(comp["patches"])
        field = f"components[{ci}].patches"
        if rel.is_absolute() or ".." in rel.parts:
            problems.append((field, f"{comp['patches']!r} must be a path inside the project, relative to its "
                                    f"root, with no '..'"))
            continue
        real = (real_root / rel).resolve()
        if real != real_root and real_root not in real.parents:
            problems.append((field, f"{comp['patches']!r} resolves to {real}, outside the project {real_root}"))
    return problems


def load_project(root: Path | None = None, *, targets_dir: Path | None = None) -> Project:
    """Load and validate `<root>/project.yaml` (root default: core.paths.project_root()).

    Raises ProjectError naming every offending field; ProjectNotFoundError
    when root is None and no project can be resolved.
    """
    root = project_root() if root is None else Path(root)
    targets_dir = DEFAULT_TARGETS_DIR if targets_dir is None else Path(targets_dir)
    path = root / PROJECT_FILE
    try:
        doc = yaml.safe_load(path.read_text())
    except OSError as exc:
        raise ProjectError([(PROJECT_FILE, f"cannot read: {exc.strerror or exc}")], path) from None
    except yaml.YAMLError as exc:
        raise ProjectError([(PROJECT_FILE, yaml_problem(exc))], path) from None

    problems = _schema_problems(doc)
    if not problems:
        problems = _semantic_problems(doc, targets_dir) + _patches_problems(doc, root)
    if problems:
        raise ProjectError(problems, path)

    return Project(
        name=doc["name"],
        components=tuple(Component(c["name"], c["source"], c["sha"], c["patches"])
                         for c in doc["components"]),
        targets=tuple(doc["targets"]),
        adapters={k: tuple(v) for k, v in doc["adapters"].items()},
        layers=tuple(Layer(layer["id"], layer["title"],
                           tuple(Gate(g["id"], layer["id"], g["scope"], g["required"])
                                 for g in layer["gates"]))
                     for layer in doc["layers"]),
        selftest_cases=tuple(SelftestCase(c["id"], c["kind"], c["gate"])
                             for c in doc["selftest"]["cases"]),
        selftest_carry=tuple(doc["selftest"].get("carry") or ()),
        delivery=dict(doc.get("delivery") or {}),
        test_surface=tuple(doc.get("test_surface") or ()),
        bench=dict(doc.get("bench") or {}),
    )


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="python3.10 -I bin/aec core.project",
                                     description="validate an enablement project's project.yaml")
    sub = parser.add_subparsers(dest="command", required=True)
    val = sub.add_parser("validate", help="exit 0 if project.yaml is valid, 2 otherwise")
    val.add_argument("root", nargs="?", type=Path, default=None,
                     help="project root (default: resolved by core.paths)")
    val.add_argument("--targets-dir", type=Path, default=None,
                     help=f"target profile directory (default: {DEFAULT_TARGETS_DIR})")
    args = parser.parse_args(argv)

    try:
        project = load_project(args.root, targets_dir=args.targets_dir)
    except ProjectNotFoundError as exc:
        print(f"core.project: {exc}", file=sys.stderr)
        return 2
    except ProjectError as exc:
        print(f"core.project: {exc.source}: invalid project description", file=sys.stderr)
        for field, message in exc.problems:
            print(f"  {field}: {message}", file=sys.stderr)
        return 2
    print(f"core.project: OK -- {project.name}: {len(project.gates())} gates, "
          f"{len(project.targets)} targets, {len(project.required_cells())} required cells")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
