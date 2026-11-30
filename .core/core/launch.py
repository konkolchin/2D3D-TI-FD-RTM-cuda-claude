"""Start a module of this core in a child process, the one way it is done.

    argv(module, *args, interpreter=None) -> list[str]
        [interpreter, "-I", <core>/bin/aec, module, *args]

The interpreter defaults to the one running now (sys.executable: the
justfile's PY / AEC_PYTHON). The child imports THIS core by its explicit
path, whatever its cwd and environment hold; see bin/aec. Pass the project
explicitly (an argument, or AEC_PROJECT_ROOT in the child's environment).

    interpreter() -> {executable, version, prefix}
        the interpreter running now; core.evidence records it in every
        artifact's host_fingerprint, so a reader of a verdict sees which
        Python produced each cell (AEC_PYTHON or PATH chose it).
"""
from __future__ import annotations

import sys

from core.paths import CORE_ROOT

LAUNCHER = CORE_ROOT / "bin" / "aec"


def interpreter() -> dict:
    """The interpreter running now: what every evidence artifact records."""
    return {"executable": sys.executable, "version": sys.version.split()[0], "prefix": sys.prefix}


def argv(module: str, *args: str, interpreter: str | None = None) -> list[str]:
    return [interpreter or sys.executable, "-I", str(LAUNCHER), module, *args]
