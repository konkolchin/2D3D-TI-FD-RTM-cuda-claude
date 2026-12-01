#!/usr/bin/env python3.10
"""The reference adapter of 2d3d-ti-fd-rtm (contracts: reference_expected.v1, reference_measured.v1).

    reference.py TREE build --out DIR
    reference.py TREE run --out FILE --target T

TREE is the materialised library ({tree:2d3d-ti-fd-rtm}); `build` does not read it.

build -- the frozen reference, by an independent path: the ORIGINAL CUDA code at the
  pinned commit, plus only patches 0001 (ns= on the command line), 0002 (tests/cases.json,
  the case list), both the owner's decisions of 30 November 2026, and 0003 (vti2d_FD_RTM's
  adcigs_smiled buffer one column too small: upstream aborts in kind=2; the owner's decision
  of 1 December 2026), built with nvcc and run on the owner's RTX 4080 host over ssh
  (refcuda.py). Nothing runs on the AMD card. It writes into DIR:
    expected.json        every metric of every case, at the owner's 1% (cases.expected_metrics)
    cuda_reference.json  the CUDA host's facts, the build log and every measured value
    inputs/              the committed grids the cases read (BP, 2-D waxian), frozen with refs/
run -- the target computation on the GPU: every case of the tree's tests/cases.json, built for HIP by the build
  adapter, each under a rocprofv3 kernel trace, measured exactly as on the CUDA side. Writes
  MEASURED values only; the core judges them against refs/expected.json.

Exit 0 done; 1 a program under test started and failed; 2 could not run.
"""
import argparse
import importlib.util
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent

# The owner's CUDA host (30 November 2026): its clone of upstream and its one card, by UUID.
CUDA_HOST = "kvkol@172.19.140.40"
CUDA_CLONE = "/home/kvkol/2D3D-TI-FD-RTM-cuda-claude-nvidia"
CUDA_GPU = "GPU-5646e7a4-53f9-a20a-098e-3d466fdd1136"
SOURCE = "https://github.com/Rtoax/2D3D-TI-FD-RTM-cuda"
SHA = "8ff789ca8fb5acc08a672561722488077b50ae8a"


def load(name):
    spec = importlib.util.spec_from_file_location(name, HERE / (name + ".py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


cases = load("cases")


def write_json(path, doc):
    path = Path(path)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")
    with os.fdopen(fd, "w") as f:
        json.dump(doc, f, indent=1, sort_keys=False)
        f.write("\n")
    os.replace(tmp, path)


def build(out):
    out = Path(out)
    if out.exists() and any(out.iterdir()):
        print("reference build: %s is not empty; the reference is written once" % out, file=sys.stderr)
        return 2
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    local = Path(tempfile.mkdtemp(prefix="refbuild-"))
    remote = "aec-refbuild-2d3d-%s" % stamp
    try:
        for f in ("cases.py", "refcuda.py", "make_models.py", "metrics.c"):
            shutil.copy(HERE / f, local / f)
        (local / "patches").mkdir()
        # Only the three patches the frozen reference was built with (never the port's own).
        for p in sorted((ROOT / "patches" / "2d3d-ti-fd-rtm").glob("000[123]-*.patch")):
            shutil.copy(p, local / "patches" / p.name)
        (local / "refs_inputs").mkdir()
        for key in ("bp", "waxian2d"):
            for name, src, digest in cases.INPUTS[key]:
                shutil.copy(ROOT / "inputs" / name, local / "refs_inputs" / name)
        ssh = ["ssh", "-o", "BatchMode=yes", CUDA_HOST]
        r = subprocess.run(ssh + ["mkdir", remote], capture_output=True, text=True)
        if r.returncode != 0:
            print("reference build: cannot reach %s: %s" % (CUDA_HOST, r.stderr.strip()), file=sys.stderr)
            return 2
        r = subprocess.run(["scp", "-o", "BatchMode=yes", "-q", "-r"] + [str(p) for p in local.iterdir()]
                           + ["%s:%s/" % (CUDA_HOST, remote)], capture_output=True, text=True)
        if r.returncode != 0:
            print("reference build: copy failed: %s" % r.stderr.strip(), file=sys.stderr)
            return 2
        cmd = "cd %s && python3 -I refcuda.py --stage . --src %s --sha %s --gpu %s" % (
            shlex.quote(remote), shlex.quote(CUDA_CLONE), SHA, CUDA_GPU)
        r = subprocess.run(ssh + [cmd], capture_output=True, text=True)
        sys.stderr.write(r.stderr)
        if r.returncode != 0:
            return 1 if r.returncode == 1 else 2
        doc = json.loads(r.stdout)
        out.mkdir(parents=True, exist_ok=True)
        (out / "inputs").mkdir()
        for p in sorted((local / "refs_inputs").iterdir()):
            shutil.copy(p, out / "inputs" / p.name)
        doc["facts"]["remote_stage"] = "%s:~/%s" % (CUDA_HOST, remote)
        doc["facts"]["command"] = cmd
        write_json(out / "cuda_reference.json", doc)
        write_json(out / "expected.json", {"schema_version": "reference_expected.v1",
                                           "metrics": cases.expected_metrics(doc["results"])})
        print("reference build: %d cases, %d metrics, on %s" % (
            len(doc["results"]), len(cases.expected_metrics(doc["results"])), doc["facts"]["gpu"]))
        return 0
    finally:
        shutil.rmtree(local, ignore_errors=True)


def prefix_for(target):
    """Where the build adapter installed: the delivery's venv, else the build gate's prefix."""
    venv = os.environ.get("VIRTUAL_ENV")
    if venv:
        return Path(venv)
    return ROOT / "work" / "runs" / target / "build" / "prefix"


def check_prefix(prefix, tree):
    st = prefix / "aec-build-stamp.json"
    if not st.is_file():
        raise cases.CouldNotRun("no build at %s: run the build gate first" % prefix)
    got = json.loads(st.read_text()).get("tree_digest")
    if got != cases.tree_digest(tree):
        raise cases.CouldNotRun("the build at %s is of another tree: run the build gate again" % prefix)


def models_dir():
    w = ROOT / "work"
    if w.is_dir() and os.access(w, os.W_OK):
        return w / "models"
    return Path(tempfile.gettempdir()) / "aec-models"


def tracer(case_dir):
    rp = shutil.which("rocprofv3")
    if not rp:
        raise cases.CouldNotRun("rocprofv3 not found on PATH")
    return [rp, "--kernel-trace", "--output-format", "csv", "-d", str(case_dir / "trace"), "-o", "kt", "--"]


def run_all(tree, target, workdir, wrap):
    prefix = prefix_for(target)
    check_prefix(prefix, tree)
    staged = cases.stage_models(HERE / "make_models.py", sys.executable, ROOT / "refs" / "inputs", models_dir())
    env = dict(os.environ)
    results = []
    for c in cases.load_cases(tree):
        results.append(cases.run_case(c, prefix / "bin", workdir, staged, prefix / "bin" / "metrics", env, wrap=wrap))
    return results


def run(tree, out, target):
    out = Path(out)
    workdir = out.parent / "cases"
    results = run_all(tree, target, workdir, tracer)
    write_json(out.parent / "cases.json", {"target": target,
                                          "rocr_visible_devices": os.environ.get("ROCR_VISIBLE_DEVICES"),
                                          "results": results})
    write_json(out, {"schema_version": "reference_measured.v1",
                     "metrics": [{"name": n, "measured": v} for n, v in cases.metric_values(results)]})
    return 0


def main(argv):
    if argv and argv[0] == "build":          # by hand at adapt step 4: no tree needed
        argv = [""] + argv
    if len(argv) < 2:
        print("usage: reference.py [TREE] build|run ...", file=sys.stderr)
        return 2
    tree, verb, rest = Path(argv[0]), argv[1], argv[2:]
    ap = argparse.ArgumentParser(prog="reference.py " + verb)
    ap.add_argument("--out", required=True)
    if verb == "run":
        ap.add_argument("--target", required=True)
    elif verb != "build":
        print("reference.py: unknown verb %r" % verb, file=sys.stderr)
        return 2
    a = ap.parse_args(rest)
    try:
        return build(a.out) if verb == "build" else run(tree, a.out, a.target)
    except cases.CouldNotRun as e:
        print("could not run: %s" % e, file=sys.stderr)
        return 2
    except cases.RunFailed as e:
        print("run failed: %s" % e, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
