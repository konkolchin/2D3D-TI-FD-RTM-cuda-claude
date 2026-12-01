"""The target computation of this project: the runs of the six programs, and how to judge them.

The list of runs (seven: vti2d_FD_RTM twice) is the tree's tests/cases.json (load_cases).

Loaded by path (never imported by name: the adapters run under `python -I`).
Used on the AMD host by the reference/test_runner adapters and on the CUDA
host by the reference build (refcuda.py), so both sides run and measure the
same cases in the same way.

Each case runs in its own directory, with copies of its inputs, and every new
`*.dat` file it writes is measured by the `metrics` tool (metrics.c): its
length, its L2 norm, its largest absolute value, and the L2 norm of each of
NBLOCKS equal contiguous pieces. A program that exits non-zero, prints that it
could not open a file, or writes a non-finite value has FAILED (the adapter's
exit 1).
"""
import hashlib
import json
import math
import os
import shutil
import subprocess
import time
from pathlib import Path

NBLOCKS = 16
REL_TOL = 0.01          # the owner's 1% (scope.yaml correctness.tolerances)
FLOOR = 0.1             # a block under FLOOR x the file's block-RMS is judged absolutely (see expected_metrics)

# The six programs upstream's Makefile builds (TARGETS at the pinned commit).
BINARIES = ["tti2d_acousticFD", "tti2d_acousticRTM", "tti2d_elasticFD", "vti2d_FD_RTM", "vti3Dfd", "vti3Drtm"]

# The cases themselves live IN THE LIBRARY TREE, at tests/cases.json, added by patch 0002
# (adapters/prefreeze/, then patches/): the owner's decision of 30 November 2026, so that the
# weakening gate's fence (**/tests/**) covers the list of what is tested. Both sides read the
# list from the patched tree: the CUDA reference (refcuda.py) and the AMD runs.
CASES_FILE = "tests/cases.json"

# Every input file, by set: (name in the run directory, where it comes from, sha256).
# "refs": committed under refs/inputs/ (frozen). "gen": written by make_models.py (2d or 3d).
INPUTS = {
    "bp": [
        ("BP_vel.dat", "refs", "a1a27f571f23b82dade7239ec8601f912fa467edf3bafd73cdb0ddc5cf7f23cf"),
        ("BP_epsilon.dat", "refs", "d57c302bceb26950449605e116f8fe6636ee22ccae1150afb081e968f6f4654a"),
        ("BP_delta.dat", "refs", "9c18d3135f53efce209765a3ebc022c3488690d7f1728274773c0fda6af382f4"),
        ("BP_theta.dat", "refs", "f18e68d34915c40c7f91798ada894faf79659296dc4166f657d69a962da75142"),
    ],
    "waxian2d": [
        ("waxian_vel_201201201.dat", "refs", "b88624ba69f32e4dd72760e17219874c130791caa3dc72392435735188777a02"),
        ("waxian_eps_201201201.dat", "refs", "1fcda62ec264381af8a42920ef9b1b92db29965eda97156592ca6b9553d853ab"),
        ("waxian_del_201201201.dat", "refs", "1fcda62ec264381af8a42920ef9b1b92db29965eda97156592ca6b9553d853ab"),
    ],
    "thrust": [
        ("thrust_vel_711_300.dat", "gen2d", "8f045561c835146dbcd399e09dc6a78ffca9d199d82ef3540ce9cd3a4d439b0c"),
        ("thrust_epsilon_711_300.dat", "gen2d", "3671fb9d6561f168c68ae01d1af79b78a9e3ea429d823678844ca461ac78784a"),
        ("thrust_delta_711_300.dat", "gen2d", "d52ebf931710285b36921146112ed165c576d18b93763e9563d1a8cd2f996167"),
        ("thrust_theta_711_300.dat", "gen2d", "f60da7782dea61e66d21515b4aa6b24d4f0b6b9d1b9ab056064061f5c169dabb"),
    ],
    "waxian3d_301": [
        ("waxian_vel_301301201.dat", "gen3d", "c72b03697971b85821ba2610dd335c6cf395b42b537394f0d50bc389d669b337"),
        ("waxian_eps_301301201.dat", "gen3d", "060ddb8226e17df1dc08d62f6c9fa1d0f40a4aa87945efbda86bd8b9c87d2f76"),
        ("waxian_del_301301201.dat", "gen3d", "88150f31de417c55944973491518897215e1ab0e4ae2885b41cb4f977268ff2a"),
    ],
    "waxian3d_201": [
        ("waxian_vel_201201201.dat", "gen3d", "aac0f6688a70050e7684aa1c9355f8efdfb2ce470ab7ee38c38985eb54cba3b3"),
        ("waxian_eps_201201201.dat", "gen3d", "330d7f110ab7733a4d318a29091a311978ad610f2cd74fa5aeb334d65d7983e3"),
        ("waxian_del_201201201.dat", "gen3d", "7534e437bbca7069c62202005fa9a7c7fbc79297af7f646cecd3f95c8ba5e60e"),
    ],
}


class CouldNotRun(Exception):
    """exit 2: the program under test was never started."""


class RunFailed(Exception):
    """exit 1: the program under test started and failed."""


def load_cases(tree):
    """The cases of the tree's tests/cases.json, checked. CouldNotRun if absent or malformed."""
    p = Path(tree) / CASES_FILE
    if not p.is_file():
        raise CouldNotRun("no %s in the tree %s: patch 0002 adds it" % (CASES_FILE, tree))
    try:
        doc = json.loads(p.read_text())
        cases = doc["cases"]
    except (ValueError, KeyError, TypeError) as e:
        raise CouldNotRun("%s is not a case list: %s" % (p, e))
    seen = set()
    for c in cases:
        ok = (isinstance(c, dict) and set(c) == {"id", "bin", "args", "inputs"}
              and isinstance(c["id"], str) and c["id"] and c["id"] not in seen
              and c["bin"] in BINARIES and c["inputs"] in INPUTS
              and isinstance(c["args"], list) and all(isinstance(x, str) for x in c["args"]))
        if not ok:
            raise CouldNotRun("%s: bad case %r" % (p, c))
        seen.add(c["id"])
    if not cases:
        raise CouldNotRun("%s lists no case" % p)
    return cases


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def stage_models(make_models, python, refs_inputs, models_dir):
    """Write the generated grids once into models_dir and check every input's hash.

    Returns {set name: [(name, path)]}. CouldNotRun on a missing or wrong file."""
    models_dir = Path(models_dir)
    need2d = not all((models_dir / n).is_file() for n, src, _ in INPUTS["thrust"])
    need3d = not all((models_dir / "3d" / n).is_file() for k in ("waxian3d_301", "waxian3d_201")
                     for n, src, _ in INPUTS[k])
    for flag, need in (("--2d", need2d), ("--3d", need3d)):
        if need:
            r = subprocess.run([python, "-I", str(make_models), str(models_dir), flag],
                               capture_output=True, text=True)
            if r.returncode != 0:
                raise CouldNotRun("make_models.py %s failed: %s" % (flag, r.stderr.strip()[-400:]))
    where = {"refs": Path(refs_inputs), "gen2d": models_dir, "gen3d": models_dir / "3d"}
    staged = {}
    for key, files in INPUTS.items():
        staged[key] = []
        for name, src, digest in files:
            p = where[src] / name
            if not p.is_file():
                raise CouldNotRun("input %s missing at %s" % (name, p))
            got = sha256(p)
            if got != digest:
                raise CouldNotRun("input %s has sha256 %s, expected %s" % (p, got, digest))
            staged[key].append((name, p))
    return staged


def tree_digest(tree):
    """sha256 over every file of the tree except .git and build outputs, by relative path.

    The build adapter stamps its prefix with it; a run refuses a prefix built from another tree."""
    tree = Path(tree)
    h = hashlib.sha256()
    for p in sorted(tree.rglob("*")):
        rel = p.relative_to(tree).as_posix()
        if rel.split("/")[0] == ".git" or not p.is_file() or p.is_symlink():
            continue
        if p.suffix in (".o", ".dat", ".log") or p.name in BINARIES:
            continue
        h.update(rel.encode() + b"\0" + sha256(p).encode() + b"\n")
    return h.hexdigest()


def measure(metrics_bin, path):
    r = subprocess.run([str(metrics_bin), str(path), str(NBLOCKS)], capture_output=True, text=True)
    if r.returncode != 0:
        raise CouldNotRun("metrics tool failed on %s: %s" % (path, r.stderr.strip()))
    return json.loads(r.stdout)


def run_case(case, bindir, workdir, staged, metrics_bin, env, timeout=1800, wrap=None):
    """Run one case in workdir/<id>; return {"id", "seconds", "outputs": {file: metrics}}.

    wrap(case_dir) -> an argv prefix (the kernel tracer on the AMD side), or None."""
    exe = Path(bindir) / case["bin"]
    if not (exe.is_file() and os.access(exe, os.X_OK)):
        raise CouldNotRun("binary %s not built" % exe)
    d = Path(workdir) / case["id"]
    if d.exists():
        shutil.rmtree(d)
    d.mkdir(parents=True)
    names = set()
    for name, src in staged[case["inputs"]]:
        shutil.copyfile(src, d / name)
        names.add(name)
    argv = (wrap(d) if wrap else []) + [str(exe)] + case["args"]
    t0 = time.monotonic()
    try:
        r = subprocess.run(argv, cwd=d, env=env, stdin=subprocess.DEVNULL, capture_output=True,
                           text=True, errors="replace", timeout=timeout)
    except subprocess.TimeoutExpired:
        raise RunFailed("%s: timed out after %d s" % (case["id"], timeout))
    secs = time.monotonic() - t0
    log = "$ " + " ".join(argv) + "\n" + r.stdout + r.stderr
    (d / "run.log").write_text(log)
    bad = [ln for ln in log.splitlines() if "error open" in ln]
    if r.returncode != 0 or bad:
        tail = (bad or log.strip().splitlines()[-5:])
        raise RunFailed("%s: exit %d; %s" % (case["id"], r.returncode, " | ".join(tail)[:600]))
    outputs = {}
    for p in sorted(d.glob("*.dat")):
        if p.name in names:
            continue
        if p.stat().st_size == 0:
            # Upstream opens some outputs and never writes them (tti2d_acousticRTM's BP_snap.dat:
            # its snapshot code is commented out). Judged by its length alone, exactly.
            m = {"n": 0, "finite": True, "nonfinite": 0, "l2": 0.0, "maxabs": 0.0, "blocks": []}
        else:
            m = measure(metrics_bin, p)
        if not m["finite"]:
            raise RunFailed("%s: %s holds %d non-finite values" % (case["id"], p.name, m["nonfinite"]))
        m["sha256"] = sha256(p)
        outputs[p.name] = m
    if not outputs:
        raise RunFailed("%s: wrote no .dat output" % case["id"])
    return {"id": case["id"], "argv": [case["bin"]] + case["args"], "exit": r.returncode,
            "seconds": round(secs, 3), "outputs": outputs}


def metric_values(results):
    """[(name, value)] for every measured quantity of every case, in a fixed order."""
    out = []
    for res in results:
        for fname, m in sorted(res["outputs"].items()):
            base = "%s/%s" % (res["id"], fname)
            out.append((base + "/n", float(m["n"])))
            if m["n"] == 0:
                continue
            out.append((base + "/l2", m["l2"]))
            out.append((base + "/maxabs", m["maxabs"]))
            for i, b in enumerate(m["blocks"]):
                out.append(("%s/b%02d" % (base, i), b))
    return out


def expected_metrics(results):
    """reference_expected.v1 metrics from the CUDA results, at the owner's 1%.

    n: abs 0 (the file must have exactly the reference's length). l2 and maxabs: rel 1%.
    Each block: rel 1% of the block, but never tighter than 1% of FLOOR x the file's block-RMS
    (l2 / sqrt(NBLOCKS)); a block that is near zero in the reference is judged absolutely at that
    floor instead of at 1% of almost nothing."""
    ms = []
    for res in results:
        for fname, m in sorted(res["outputs"].items()):
            base = "%s/%s" % (res["id"], fname)
            ms.append({"name": base + "/n", "reference": float(m["n"]), "tolerance": 0.0, "kind": "abs"})
            if m["n"] == 0:          # an empty output: its length is the whole check
                continue
            ms.append({"name": base + "/l2", "reference": m["l2"], "tolerance": REL_TOL, "kind": "rel"})
            ms.append({"name": base + "/maxabs", "reference": m["maxabs"], "tolerance": REL_TOL, "kind": "rel"})
            rms = m["l2"] / math.sqrt(NBLOCKS)
            for i, b in enumerate(m["blocks"]):
                name = "%s/b%02d" % (base, i)
                if b >= FLOOR * rms:
                    ms.append({"name": name, "reference": b, "tolerance": REL_TOL, "kind": "rel"})
                else:
                    ms.append({"name": name, "reference": b, "tolerance": REL_TOL * FLOOR * rms, "kind": "abs"})
    return ms
