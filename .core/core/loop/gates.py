"""From a gate id in project.yaml to the entry point that evaluates it.

The join between the core's controller and every gate's author is DATA:
contracts/gates.yaml, validated by contracts/gates.schema.json. The core's code
names no gate module of the target layer; the registry does, and the core
reads it. The contract every entry point follows is in contracts/README.md
("Gate entry points").

problems(project) lists, for EVERY offending gate at once, what stops the
controller before anything runs: an id with no entry, an entry not built yet
(no module), a module that does not exist under the core root -- each naming
the task that supplies it -- and a scope that differs from the registry's. An
unknown or unbuilt gate is never skipped: a ladder that silently loses a gate
reports green on less than it claims.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

import jsonschema
import yaml

from core.paths import CORE_ROOT

REGISTRY_PATH = CORE_ROOT / "contracts" / "gates.yaml"
SCHEMA_PATH = CORE_ROOT / "contracts" / "gates.schema.json"


class _UniqueKeyLoader(yaml.SafeLoader):
    """yaml.SafeLoader that refuses a duplicate key instead of keeping the last one."""


def _unique_mapping(loader, node, deep=False):
    seen = set()
    for key_node, _ in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if key in seen:
            raise yaml.constructor.ConstructorError(
                None, None, f"duplicate key {key!r} (line {key_node.start_mark.line + 1}): a registry "
                            f"or contract never keeps the last of two", key_node.start_mark)
        seen.add(key)
    return yaml.SafeLoader.construct_mapping(loader, node, deep=deep)


_UniqueKeyLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _unique_mapping)


def load_unique(text: str):
    """yaml.safe_load, but a duplicate key anywhere is a yaml error, not last-wins."""
    return yaml.load(text, Loader=_UniqueKeyLoader)  # noqa: S506 -- a SafeLoader subclass


class GatesError(ValueError):
    """The registry is malformed, or a gate cannot be run."""


@dataclass(frozen=True)
class EntryPoint:
    gate: str
    kind: str          # "entry_point" | "adapter"
    module: str
    scope: str         # "common" | "per_target"
    supplied_by: str
    touches_device: str = "never"  # "always" | "adapter" | "never"
    adapter: str | None = None


def validate_registry(registry: object) -> dict:
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    errors = sorted(jsonschema.Draft7Validator(schema).iter_errors(registry), key=lambda e: list(e.path))
    if errors:
        raise GatesError("gate registry invalid: " + "; ".join(
            f"{'.'.join(map(str, e.path)) or '<root>'}: {e.message}" for e in errors))
    return registry  # type: ignore[return-value]


def load_registry(path: Path | None = None) -> dict:
    path = REGISTRY_PATH if path is None else Path(path)
    try:
        doc = load_unique(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise GatesError(f"gate registry {path} unreadable: {exc}") from exc
    return validate_registry(doc)


def module_exists(module: str, core_root: Path) -> bool:
    """`module` is a file under `core_root` -- found there, never on whatever sys.path holds."""
    base = Path(core_root).joinpath(*module.split("."))
    return base.with_suffix(".py").is_file() or (base / "__init__.py").is_file()


def _problem(gate_id: str, scope: str, entry: dict | None, core_root: Path) -> str | None:
    if entry is None:
        return f"gate {gate_id}: no entry in contracts/gates.yaml; no task supplies it"
    if entry["scope"] != scope:
        return (f"gate {gate_id}: declared with scope {scope}, the registry says {entry['scope']} "
                f"(supplied by {entry['supplied_by']})")
    if entry["module"] is None:
        return f"gate {gate_id}: not built yet -- task {entry['supplied_by']} supplies it"
    if not module_exists(entry["module"], core_root):
        return (f"gate {gate_id}: module {entry['module']} not found under {core_root} -- "
                f"task {entry['supplied_by']} supplies it")
    return None


def is_unbuilt(gate_id: str, entry: dict | None, core_root: Path) -> bool:
    """A registry entry whose module is not built yet (null, or not under the core):
    a known gate still to come -- not a mistake in the project."""
    return entry is not None and (entry["module"] is None or not module_exists(entry["module"], core_root))


def problems(project, *, registry: dict | None = None, core_root: Path | None = None,
             include_unbuilt: bool = True) -> list[str]:
    """Everything that stops `project`'s ladder from running, one line per offending gate.

    With include_unbuilt=False a gate the registry knows but the core has not
    built yet is left out: the controller runs the rest and reports that gate
    as not verified (its cell has no artifact), it does not refuse the ladder.
    """
    registry = load_registry() if registry is None else validate_registry(registry)
    core_root = CORE_ROOT if core_root is None else Path(core_root)
    out = []
    for gate in project.gates():
        entry = registry["gates"].get(gate.id)
        p = _problem(gate.id, gate.scope, entry, core_root)
        if p and (include_unbuilt or entry is None or entry["scope"] != gate.scope
                  or not is_unbuilt(gate.id, entry, core_root)):
            out.append(p)
    return out


def unbuilt(project, *, registry: dict | None = None, core_root: Path | None = None) -> dict[str, str]:
    """{gate id: why} for each of `project`'s gates the registry knows but the core has not built."""
    registry = load_registry() if registry is None else validate_registry(registry)
    core_root = CORE_ROOT if core_root is None else Path(core_root)
    out = {}
    for gate in project.gates():
        entry = registry["gates"].get(gate.id)
        if entry is not None and entry["scope"] == gate.scope and is_unbuilt(gate.id, entry, core_root):
            out[gate.id] = _problem(gate.id, gate.scope, entry, core_root)
    return out


def entry_point(gate_id: str, *, scope: str | None = None, registry: dict | None = None,
                core_root: Path | None = None) -> EntryPoint:
    """The entry point of one gate; GatesError if problems() would report it."""
    registry = load_registry() if registry is None else validate_registry(registry)
    core_root = CORE_ROOT if core_root is None else Path(core_root)
    entry = registry["gates"].get(gate_id)
    p = _problem(gate_id, scope or (entry or {}).get("scope", ""), entry, core_root)
    if p:
        raise GatesError(p)
    return EntryPoint(gate=gate_id, kind=entry["kind"], module=entry["module"], scope=entry["scope"],
                      supplied_by=entry["supplied_by"], touches_device=entry["touches_device"],
                      adapter=entry.get("adapter"))


# The gate modules that APPLY --cpu-only: they run the project's code under the target
# layer's cpu_only_env and start no run wrapper. Only for these does a CPU-only run
# leave the card alone; every other gate given --cpu-only either refuses it by name
# (bench, the amd gates: cpu_only_device_gate) or does not act on it at all
# (core.deliver, core.selftest's own cases) -- so for them --cpu-only lifts nothing.
APPLIES_CPU_ONLY = frozenset({"core.loop.adapter_gate"})


def runs_cpu_only(gate_id: str, *, registry: dict | None = None) -> bool:
    """Whether running `gate_id` with --cpu-only keeps it off the card: an `adapter` gate whose
    module applies cpu_only_env, or a gate that never touches the device."""
    registry = load_registry() if registry is None else validate_registry(registry)
    entry = registry["gates"].get(gate_id)
    if entry is None:
        raise GatesError(f"gate {gate_id}: no entry in contracts/gates.yaml")
    mode = entry["touches_device"]
    return mode == "never" or (mode == "adapter" and entry.get("module") in APPLIES_CPU_ONLY)


def touches_device(gate_id: str, *, cpu_only: bool = False, registry: dict | None = None) -> bool:
    """Whether running `gate_id` may open the GPU.

    `always` does; `adapter` (the gate runs the project's code) is treated as
    `always` unless the run is CPU-only (under cpu_only_env); `never` does not.
    """
    registry = load_registry() if registry is None else validate_registry(registry)
    entry = registry["gates"].get(gate_id)
    if entry is None:
        raise GatesError(f"gate {gate_id}: no entry in contracts/gates.yaml")
    mode = entry["touches_device"]
    return mode == "always" or (mode == "adapter" and not cpu_only)


PLACEHOLDERS = ("{python}", "{aec}", "{target}", "{telemetry}")


def substitute_wrapper(wrapper: list[str], *, python: str, target: str, telemetry: str,
                       aec: str | None = None) -> list[str]:
    """A target's run_wrapper with the whole elements {python}, {aec}, {target}, {telemetry} replaced.

    {aec} is the launcher of the core the caller runs from (core.launch.LAUNCHER;
    in a project, <root>/.core/bin/aec), so a wrapper that is itself a core
    module starts as `{python} -I {aec} <module>`, never `-m`.

    Nothing else is interpolated: a placeholder inside a longer string, any
    other brace, and anything a shell would read stay exactly as written, and
    no shell ever runs the result.
    """
    if aec is None:
        from core import launch
        aec = str(launch.LAUNCHER)
    values = {"{python}": python, "{aec}": aec, "{target}": target, "{telemetry}": telemetry}
    return [values.get(element, element) for element in wrapper]


def child_argv(entry: EntryPoint, target: str, root: Path, *, targets_dir: Path | None = None,
               gpu_approved: bool = False, cpu_only: bool = False, timeout: float | None = None,
               budget_deadline: bool = False, interpreter: str | None = None) -> list[str]:
    """The argv that runs one gate, by the entry-point contract: through core.launch, never -m.

    Every gate takes every common argument (core.frozen.gate_parser), so the
    same set goes to each, whether or not the gate acts on it."""
    from core import launch

    args = ["--gate", entry.gate, "--target", target, "--root", str(root)]
    if targets_dir is not None:
        args += ["--targets-dir", str(targets_dir)]
    if gpu_approved:
        args.append("--gpu-approved")
    if cpu_only:
        args.append("--cpu-only")
    if timeout is not None:
        args += ["--timeout", f"{timeout:.1f}"]
    if budget_deadline:
        args.append("--budget-deadline")
    return launch.argv(entry.module, *args, interpreter=interpreter)
