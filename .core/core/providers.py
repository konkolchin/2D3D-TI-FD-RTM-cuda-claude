"""Target-layer functions the core calls without naming their module.

The core knows neither the library nor the GPU. Where it must call into the
target layer -- the host probe's GPU section -- the module is DATA:
contracts/gates.yaml, `providers: {<name>: {module, function}}`, validated with
the gate registry. provider(name) returns that function, or None while the
entry, the module or the function is absent, so a caller can degrade (the
probe reports not_available). A module that exists but fails while importing
is not absent: its error propagates, and a broken provider is never mistaken
for a missing one.
"""
from __future__ import annotations

import importlib
import importlib.util
import sys
from pathlib import Path
from typing import Callable


def _from_core_root(module: str, core_root: Path):
    """Load `module` from its file under `core_root` -- never by name over sys.path.

    Each package on the way and the module itself are loaded from their own
    files under the core root; one already imported is reused only when it came
    from that same file. None when a file is absent; a module that fails while
    importing raises.
    """
    parts = module.split(".")
    loaded = None
    for i in range(1, len(parts) + 1):
        name, base = ".".join(parts[:i]), Path(core_root).joinpath(*parts[:i])
        leaf = i == len(parts)
        if (base / "__init__.py").is_file() and not (leaf and base.with_suffix(".py").is_file()):
            path, search = base / "__init__.py", [str(base)]
        elif leaf and base.with_suffix(".py").is_file():
            path, search = base.with_suffix(".py"), None
        else:
            return None
        have = sys.modules.get(name)
        if have is not None and getattr(have, "__file__", None) and Path(have.__file__).resolve() == path.resolve():
            loaded = have
            continue
        spec = importlib.util.spec_from_file_location(name, path, submodule_search_locations=search)
        loaded = importlib.util.module_from_spec(spec)
        sys.modules[name] = loaded
        try:
            spec.loader.exec_module(loaded)
        except BaseException:
            sys.modules.pop(name, None)
            raise
    return loaded


def provider(name: str, *, registry: dict | None = None, core_root: Path | None = None) -> Callable | None:
    """The function registered as provider `name`, or None while it is absent.

    Resolved under the core root only (as core.loop.gates.module_exists): a
    same-named module planted in the project, the cwd or on PYTHONPATH is never
    the one loaded, whatever sys.path holds.
    """
    from core.loop.gates import load_registry, validate_registry
    from core.paths import CORE_ROOT

    registry = load_registry() if registry is None else validate_registry(registry)
    entry = (registry.get("providers") or {}).get(name)
    if entry is None:
        return None
    module = _from_core_root(entry["module"], CORE_ROOT if core_root is None else core_root)
    if module is None:
        return None
    fn = getattr(module, entry["function"], None)
    return fn if callable(fn) else None
