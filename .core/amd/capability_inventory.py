"""Which acceleration libraries this host provides. Informational, never gating.

Ported from the source's tools/capability_inventory.py at 80890ef. It records
hipBLASLt, hipBLAS and rocWMMA and their versions, so that "why was this run
slower?" has an answer in the evidence. A missing optional library is a fact
worth recording, never a reason to fail: the CLI always exits 0.

Silence is not absence either: every known capability is always listed with
an explicit `present` verdict, a `version` and the `evidence` path that
decided it. A library found but not identifiable is `present: true, version:
"unknown"`, never present without a version; an absent one has version None
(JSON null), the only None the inventory holds.

Versions are read from the files themselves:
  * a shared library -- the longest `lib<name>.so.X.Y.Z` soname suffix
    (ROCm 7.0.2 ships libhipblaslt.so.1.0.70002);
  * rocWMMA is header-only -- the ROCWMMA_VERSION_{MAJOR,MINOR,PATCH} macros
    of include/rocwmma/rocwmma-version.hpp.

The source caught every exception and called it absent; that is dropped. A
directory that cannot be listed is absent (nothing there can be found); a
header that exists but cannot be read is present, version "unknown". Anything
else is a defect and propagates.

CLI:
    python3.10 -I bin/aec amd.capability_inventory [--rocm-root DIR]
prints {schema_version, rocm_root, capabilities} as JSON; always exit 0.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

DEFAULT_ROCM_ROOT = Path("/opt/rocm")
UNKNOWN = "unknown"

# name -> ("lib", soname stem) | ("header", version header relative to the root)
CAPABILITIES: dict = {
    "hipblaslt": ("lib", "libhipblaslt.so"),
    "hipblas": ("lib", "libhipblas.so"),
    "rocwmma": ("header", "include/rocwmma/rocwmma-version.hpp"),
}

_SONAME_VERSION = re.compile(r"\.so\.([0-9][0-9.]*)$")
_MACRO = re.compile(r"#\s*define\s+ROCWMMA_VERSION_(MAJOR|MINOR|PATCH)\s+(\d+)")


def _probe_lib(rocm_root: Path, stem: str) -> dict:
    lib_dir = rocm_root / "lib"
    try:
        candidates = sorted(p for p in lib_dir.iterdir()
                            if p.name == stem or p.name.startswith(stem + "."))
    except OSError:
        candidates = []
    versioned = [(m.group(1), p) for p in candidates for m in [_SONAME_VERSION.search(p.name)] if m]
    if versioned:
        version, path = max(versioned, key=lambda t: len(t[0]))
        return {"present": True, "version": version, "evidence": str(path)}
    if candidates:
        return {"present": True, "version": UNKNOWN, "evidence": str(candidates[0])}
    return {"present": False, "version": None, "evidence": str(lib_dir / stem)}


def _probe_header(rocm_root: Path, rel: str) -> dict:
    header = rocm_root / rel
    if not header.is_file():
        return {"present": False, "version": None, "evidence": str(header)}
    try:
        text = header.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {"present": True, "version": UNKNOWN, "evidence": str(header)}
    parts = dict(_MACRO.findall(text))
    version = (f"{parts['MAJOR']}.{parts['MINOR']}.{parts['PATCH']}"
               if {"MAJOR", "MINOR", "PATCH"} <= set(parts) else UNKNOWN)
    return {"present": True, "version": version, "evidence": str(header)}


def inventory(rocm_root: Path | str | None = None) -> dict:
    """Every known capability, present or absent. Never gates."""
    root = Path(rocm_root) if rocm_root is not None else DEFAULT_ROCM_ROOT
    return {name: (_probe_lib(root, spec) if kind == "lib" else _probe_header(root, spec))
            for name, (kind, spec) in CAPABILITIES.items()}


def main(argv: list | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python3.10 -I bin/aec amd.capability_inventory")
    parser.add_argument("--rocm-root", type=Path, default=DEFAULT_ROCM_ROOT)
    try:
        args = parser.parse_args(argv)
    except SystemExit as e:
        return 2 if e.code else 0
    print(json.dumps({"schema_version": "capability_inventory.v1", "rocm_root": str(args.rocm_root),
                      "capabilities": inventory(args.rocm_root)}, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
