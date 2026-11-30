"""The AMD toolchain provider: the ROCm and hipcc versions, from versions alone.

Registered in contracts/gates.yaml as the provider `toolchain_probe`, which
core.pins observe looks up by name (the core names no amd module):

    toolchain_probe() -> {"rocm": {"version"}, "hipcc": {"version", "path", "sha256"}}
        what this host's ROCm install says it is; an entry that cannot be
        established is left out, never guessed. No device is queried: the ROCm
        version is a file, and hipcc runs as `hipcc --version` only.

    rocm_version(rocm_root=None) -> str | None
        the BASE version of <rocm_root>/.info/version (default ROCM_ROOT): its
        leading x.y or x.y.z, never padded ("6.2" stays "6.2"); a build suffix
        "-<build>" is dropped ("6.2.4-120" -> "6.2.4"). None when the file is
        absent; anything else is refused (ToolchainError), never guessed. What
        the preflight gate compares with a profile's `rocm`, and what a
        captured profile records.
    rocm_build(rocm_root=None) -> str | None
        the file's full text ("6.2.4-120"), for evidence only.
    The ONE reader of that file: amd.fingerprint, the preflight gate and
    amd.capture_target call these.
    hipcc_version(rocm_root=None, *, run=None) -> dict | None
"""
from __future__ import annotations

import hashlib
import os
import re
import subprocess
from pathlib import Path

ROCM_ROOT = Path("/opt/rocm")
_VERSION = re.compile(r"^(\d+\.\d+(?:\.\d+)?)(?:-[0-9A-Za-z.]+)?$")
_HIP_VERSION = re.compile(r"^HIP version:\s*(\d+\.\d+\.\d+(?:[-.+][0-9A-Za-z.+-]+)?)\s*$", re.MULTILINE)
TIMEOUT_S = 60


class ToolchainError(ValueError):
    """A toolchain fact is present but not recognisable."""


def rocm_build(rocm_root: Path | None = None) -> str | None:
    path = Path(rocm_root or ROCM_ROOT) / ".info" / "version"
    if not path.is_file():
        return None
    text = path.read_text(encoding="utf-8").strip()
    if not _VERSION.match(text):
        raise ToolchainError(f"{path}: {text[:80]!r} is not a ROCm version (x.y or x.y.z, then an optional -build)")
    return text


def rocm_version(rocm_root: Path | None = None) -> str | None:
    text = rocm_build(rocm_root)
    return None if text is None else _VERSION.match(text).group(1)


def _run(argv: list[str]) -> tuple[int, str, str]:
    proc = subprocess.run(argv, capture_output=True, text=True, timeout=TIMEOUT_S,
                          env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"})
    return proc.returncode, proc.stdout, proc.stderr


def hipcc_version(rocm_root: Path | None = None, *, run=None, project: Path | None = None,
                  trust=None) -> dict | None:
    """hipcc's version by `<rocm_root>/bin/hipcc --version`, with its resolved path and sha256.

    hipcc is run only after the core's trust rule for tools (core.pins: it resolves outside the
    project, and neither it nor any ancestor is writable by this user; a script's #! interpreter
    passes the same rule), the rule pins.observe applies to every tool it records. Its sha256 is
    taken before and after the run; a file that changed in between is refused."""
    from core import pins

    path = Path(rocm_root or ROCM_ROOT) / "bin" / "hipcc"
    if not (path.is_file() and os.access(path, os.X_OK)):
        return None
    root = Path(project or Path.cwd())
    try:
        real = (trust or pins._trusted_path)("hipcc", path, root)
        pins._check_script_interpreter("hipcc", real, root, trust=trust)
    except pins.UntrustedToolError as exc:
        raise ToolchainError(f"hipcc is not run: {exc}") from None
    before = hashlib.sha256(real.read_bytes()).hexdigest()
    code, out, _ = (run or _run)([str(real), "--version"])
    after = hashlib.sha256(real.read_bytes()).hexdigest()
    if before != after:
        raise ToolchainError(f"{real} changed while its version was read: not recorded")
    m = _HIP_VERSION.search(out or "")
    if code != 0 or not m:
        raise ToolchainError(f"{real} --version did not report a HIP version (exit {code})")
    return {"version": m.group(1), "path": str(real), "sha256": "sha256:" + before}


def toolchain_probe(rocm_root: Path | None = None, *, run=None) -> dict:
    out: dict = {}
    version = rocm_version(rocm_root)
    if version is not None:
        out["rocm"] = {"version": version, "build": rocm_build(rocm_root)}
    hipcc = hipcc_version(rocm_root, run=run)
    if hipcc is not None:
        out["hipcc"] = hipcc
    return out


def build_toolchain(rocm_root: Path | None = None) -> dict:
    """What the build jail binds read-only and puts first on PATH for a build (core.loop.build_jail):
    the ROCm tree as it is reached (the /opt/rocm link and the directory it resolves to) and its
    bin/; and clang-offload-bundler, with which the jail lists a compressed offload bundle. Reads the
    filesystem only: no tool runs, no device opens. No ROCm tree -> nothing."""
    import os
    root = Path(rocm_root or ROCM_ROOT)
    if not root.exists():
        return {"binds": [], "path": [], "bundler": None}
    binds = [os.path.realpath(root)]
    if str(root) != binds[0]:
        binds.append(str(root))
    bundler = root / "lib" / "llvm" / "bin" / "clang-offload-bundler"
    return {"binds": binds, "path": [str(root / "bin")], "bundler": str(bundler) if bundler.exists() else None}
