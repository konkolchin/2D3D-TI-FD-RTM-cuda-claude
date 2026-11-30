"""Assert that the core checkout has its required skeleton.

The required layout is declared once, here. Each task that adds a top-level
part of the core (amd/, contracts/, playbooks/, AGENTS.md, ...) adds it to
these lists in the same commit, so the check never asserts a path nobody built.

The check only reads: the core never writes into its own tree at run time, so
there are no "ensured" runtime directories here.

    python3.10 -I bin/aec core.check_layout [--root DIR]     (default: the core checkout)

Exit 0 iff every required path exists, 1 otherwise (each missing path named).
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from core.paths import CORE_ROOT

REQUIRED_DIRS = (
    "amd",
    "bin",
    "amd/targets",
    "contracts",
    "core",
    "core/classify",
    "core/classify/packs",
    "core/evidence",
    "core/githooks",
    "core/weakening",
    "templates/project",
    "templates/project/adapters",
    "tests",
    "tests/unit",
    "tests/integration",
    "tests/smoke",
    "tests/smoke/gpu",
)

REQUIRED_FILES = (
    ".gitignore",
    "AGENTS.md",
    "CLAUDE.md",
    "GEMINI.md",
    "README.md",
    "justfile",
    "bin/aec",
    "core/launch.py",
    "core/__init__.py",
    "core/paths.py",
    "core/secrets.py",
    "core/frozen.py",
    "core/tripwire.py",
    "core/githooks/pre-commit",
    "core/githooks/pre-push",
    "core/gitenv.py",
    "core/weakening/__init__.py",
    "core/weakening/detect.py",
    "core/weakening/run.py",
    "core/weakening/surface.py",
    "core/scope.py",
    "core/autonomy.py",
    "core/reproduce.py",
    "core/selftest.py",
    "core/english_only.py",
    "core/intake.py",
    "core/redact.py",
    "contracts/scope.schema.json",
    "templates/project/scope.yaml",
    "templates/project/.env.template",
    "core/probe_host.py",
    "contracts/project.schema.json",
    "core/block_class.py",
    "core/cache.py",
    "core/check_layout.py",
    "core/classify/__init__.py",
    "core/classify/pytest_output.py",
    "core/classify/run.py",
    "core/classify/packs/build.yaml",
    "core/classify/packs/gtest.yaml",
    "core/classify/packs/pytest.yaml",
    "core/pins.py",
    "core/rework.py",
    "core/state.py",
    "core/tree.py",
    "core/evidence/__init__.py",
    "core/evidence/index.py",
    "core/evidence/validate.py",
    "core/evidence/write.py",
    "amd/__init__.py",
    "amd/targets.py",
    "amd/host_profile.py",
    "amd/fingerprint.py",
    "amd/gpu_exclusivity.py",
    "amd/clock_pinning.py",
    "amd/capability_inventory.py",
    "amd/provenance.py",
    "amd/gate_entry.py",
    "amd/sampler.py",
    "amd/preflight.py",
    "amd/probe/probe.hip.cpp",
    "contracts/evidence.v2.json",
    "contracts/target.schema.json",
    "core/project.py",
    "contracts/README.md",
    "contracts/test_run.v1.json",
    "contracts/reference_compare.v1.json",
    "contracts/provenance_report.v1.json",
    "core/adapters.py",
    "core/init_project.py",
    "templates/project/.gitignore",
    "templates/project/project.yaml",
    "tests/run_all.py",
)


def missing(root: Path) -> list[str]:
    out = [f"dir  {d}" for d in REQUIRED_DIRS if not (root / d).is_dir()]
    out += [f"file {f}" for f in REQUIRED_FILES if not (root / f).is_file()]
    return out


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="assert the core's required skeleton")
    parser.add_argument("--root", type=Path, default=CORE_ROOT)
    root = parser.parse_args(argv).root.resolve()
    gone = missing(root)
    if gone:
        print(f"check-layout: FAIL -- missing required paths under {root}:", file=sys.stderr)
        for m in gone:
            print(f"  {m}", file=sys.stderr)
        return 1
    print(f"check-layout: OK -- {len(REQUIRED_DIRS) + len(REQUIRED_FILES)} required paths present")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
