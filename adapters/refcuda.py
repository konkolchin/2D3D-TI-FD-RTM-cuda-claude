#!/usr/bin/env python3
"""The CUDA side of the reference: run on the owner's CUDA host by `reference.py build`.

    python3 -I refcuda.py --stage DIR --src CLONE --sha SHA --gpu GPU-UUID [--nvcc PATH]

DIR holds what reference.py copied over: cases.py, make_models.py, metrics.c,
the patch(es) under patches/, and refs_inputs/ (the committed grids). This:
  1. clones CLONE into DIR/src, checks out SHA and checks HEAD is SHA;
  2. applies every DIR/patches/*.patch in order with `git apply` (strict);
  3. builds the six programs with upstream's own Makefile and NVCC, unmodified;
  4. builds the metrics tool with gcc;
  5. runs every case of the patched tree's tests/cases.json with only GPU-UUID visible
     (CUDA_VISIBLE_DEVICES);
  6. prints one JSON document on stdout: the facts of the host and every case's metrics.
Exit 0 done; 1 a program started and failed; 2 could not run.
"""
import argparse
import importlib.util
import json
import os
import platform
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path


def sh(argv, **kw):
    r = subprocess.run(argv, capture_output=True, text=True, **kw)
    return r.returncode, (r.stdout + r.stderr)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--stage", required=True)
    ap.add_argument("--src", required=True)
    ap.add_argument("--sha", required=True)
    ap.add_argument("--gpu", required=True)
    ap.add_argument("--nvcc", default="/usr/local/cuda/bin/nvcc")
    a = ap.parse_args()
    stage = Path(a.stage).resolve()
    spec = importlib.util.spec_from_file_location("cases", stage / "cases.py")
    cases = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cases)
    log = []

    def step(argv, cwd=None, env=None):
        rc, out = sh(argv, cwd=cwd, env=env)
        log.append({"argv": argv, "cwd": str(cwd or ""), "exit": rc, "output": out[-4000:]})
        if rc != 0:
            print(json.dumps({"failed_step": log[-1]}), file=sys.stderr)
            sys.exit(2)
        return out

    src = stage / "src"
    step(["git", "clone", "-q", "--no-checkout", a.src, str(src)])
    step(["git", "checkout", "-q", "--detach", a.sha], cwd=src)
    head = step(["git", "rev-parse", "HEAD"], cwd=src).strip()
    if head != a.sha:
        print("HEAD %s is not %s" % (head, a.sha), file=sys.stderr)
        return 2
    patches = sorted((stage / "patches").glob("*.patch"))
    for p in patches:
        step(["git", "apply", "--whitespace=nowarn", str(p)], cwd=src)
    step(["make", "NVCC=" + a.nvcc, "all"], cwd=src)
    bindir = stage / "bin"
    bindir.mkdir(exist_ok=True)
    for b in cases.BINARIES:
        os.replace(src / b, bindir / b)
    step(["gcc", "-O2", "-o", str(bindir / "metrics"), str(stage / "metrics.c"), "-lm"])

    staged = cases.stage_models(stage / "make_models.py", sys.executable, stage / "refs_inputs", stage / "models")
    env = dict(os.environ, CUDA_VISIBLE_DEVICES=a.gpu, CUDA_DEVICE_ORDER="PCI_BUS_ID")
    results = []
    try:
        for c in cases.load_cases(src):
            results.append(cases.run_case(c, bindir, stage / "runs", staged, bindir / "metrics", env))
    except cases.RunFailed as e:
        print("RUN FAILED: %s" % e, file=sys.stderr)
        return 1
    except cases.CouldNotRun as e:
        print("COULD NOT RUN: %s" % e, file=sys.stderr)
        return 2

    facts = {
        "host": platform.node(),
        "date_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "source": a.src, "sha": head,
        "patches": [{"name": p.name, "sha256": cases.sha256(p)} for p in patches],
        "nvcc": sh([a.nvcc, "--version"])[1].strip().splitlines()[-1],
        "gpu": sh(["nvidia-smi", "--query-gpu=name,uuid,driver_version", "--format=csv,noheader",
                   "-i", a.gpu])[1].strip(),
        "gcc": sh(["gcc", "--version"])[1].splitlines()[0],
        "cuda_visible_devices": a.gpu,
        "binaries": {b: cases.sha256(bindir / b) for b in cases.BINARIES},
        "build_log": log,
    }
    print(json.dumps({"facts": facts, "results": results}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
