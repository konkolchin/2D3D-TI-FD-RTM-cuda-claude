#!/usr/bin/env python3.10
"""The build adapter of 2d3d-ti-fd-rtm (contract: no document, the exit code is the answer).

    build.py TREE materialise|build|install --prefix DIR --target T

TREE is the materialised library ({tree:2d3d-ti-fd-rtm}): the pinned commit plus the
patch series. The HIP build is the series' own: `make -f Makefile.hip OFFLOAD_ARCH=<arch> all`
must leave the six programs in TREE. Upstream ships no Makefile.hip, so before the port's
patches exist this build fails, as it should. Then:
  - the six programs are copied to DIR/bin;
  - the metrics tool (adapters/metrics.c) is compiled with gcc to DIR/bin/metrics;
  - DIR/aec-build-stamp.json records the tree it was built from (cases.tree_digest), so a
    run refuses a build of another tree.

materialise: the core materialises the tree; this checks only that TREE exists.
build and install do the same; install is what the isolated delivery calls.
Exit 0 built; 1 the build ran and failed (the compiler's and make's output on stdout and
stderr, whole); 2 could not run.
"""
import argparse
import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ARCH = {"gfx1100": "gfx1100"}   # target id -> --offload-arch: the profile's `arch` (.core/amd/targets/)


def load(name):
    spec = importlib.util.spec_from_file_location(name, HERE / (name + ".py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def main(argv):
    if len(argv) < 2:
        print("usage: build.py TREE materialise|build|install --prefix DIR --target T", file=sys.stderr)
        return 2
    tree, verb = Path(argv[0]), argv[1]
    ap = argparse.ArgumentParser(prog="build.py " + verb)
    ap.add_argument("--prefix", required=True)
    ap.add_argument("--target")
    a = ap.parse_args(argv[2:])
    if not tree.is_dir():
        print("build: no tree at %s" % tree, file=sys.stderr)
        return 2
    if verb == "materialise":
        return 0
    if verb not in ("build", "install"):
        print("build: unknown verb %r" % verb, file=sys.stderr)
        return 2
    if a.target not in ARCH:
        print("build: no offload arch known for target %r" % a.target, file=sys.stderr)
        return 2
    for tool in ("make", "hipcc", "gcc"):
        if not shutil.which(tool):
            print("build: %s not found on PATH" % tool, file=sys.stderr)
            return 2
    cases = load("cases")
    digest = cases.tree_digest(tree)     # before make: a run sees the tree as materialised, unbuilt
    sys.stdout.flush()
    r = subprocess.run(["make", "-C", str(tree), "-f", "Makefile.hip", "OFFLOAD_ARCH=" + ARCH[a.target], "all"],
                       stdin=subprocess.DEVNULL)
    if r.returncode != 0:
        return 1
    prefix = Path(a.prefix)
    (prefix / "bin").mkdir(parents=True, exist_ok=True)
    missing = [b for b in cases.BINARIES if not (tree / b).is_file()]
    if missing:
        print("build: make -f Makefile.hip all left no %s" % ", ".join(missing))
        return 1
    for b in cases.BINARIES:
        shutil.copy2(tree / b, prefix / "bin" / b)
    r = subprocess.run(["gcc", "-O2", "-o", str(prefix / "bin" / "metrics"), str(HERE / "metrics.c"), "-lm"],
                       stdin=subprocess.DEVNULL)
    if r.returncode != 0:
        print("build: the metrics tool did not compile", file=sys.stderr)
        return 2
    with open(prefix / "aec-build-stamp.json", "w") as f:
        json.dump({"tree_digest": digest, "target": a.target,
                   "offload_arch": ARCH[a.target], "binaries": cases.BINARIES}, f, indent=1)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
