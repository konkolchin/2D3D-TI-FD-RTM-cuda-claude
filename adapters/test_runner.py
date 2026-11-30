#!/usr/bin/env python3.10
"""The test runner of 2d3d-ti-fd-rtm (contract: test_run.v1).

    test_runner.py TREE --out FILE [--repeat N] [--target T]

Upstream ships no test suite. Confirmed by K.V. Kolchin on 30 November 2026
(notes/scope-proposal.md): the tests are the seven cases of the tree's tests/cases.json
(the six programs; vti2d_FD_RTM twice, kind=1 and kind=2; added by patch 0002, inside the
weakening gate's fence), one test per case, run on the GPU with
the build adapter's programs. A test PASSES when its
program exits 0, reports no input it could not open, writes at least one .dat
output, and every value it wrote is finite. Correctness against CUDA is the
reference gate's, not this runner's.

runner_kind is `none`: no core rule pack fits, so a red test goes to the human.
Exit 0 the document is written; 2 could not run (no build, an input missing).
"""
import argparse
import importlib.util
import json
import os
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent


def load(name):
    spec = importlib.util.spec_from_file_location(name, HERE / (name + ".py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def main(argv):
    if not argv:
        print("usage: test_runner.py TREE --out FILE [--repeat N] [--target T]", file=sys.stderr)
        return 2
    tree = Path(argv[0])
    ap = argparse.ArgumentParser(prog="test_runner.py")
    ap.add_argument("--out", required=True)
    ap.add_argument("--repeat", type=int, default=1)
    ap.add_argument("--target", default="gfx1100")
    a = ap.parse_args(argv[1:])
    if a.repeat < 1:
        print("test_runner: --repeat must be at least 1", file=sys.stderr)
        return 2
    ref = load("reference")
    cases = ref.cases
    try:
        case_list = cases.load_cases(tree)
        prefix = ref.prefix_for(a.target)
        ref.check_prefix(prefix, tree)
        staged = cases.stage_models(HERE / "make_models.py", sys.executable, ref.ROOT / "refs" / "inputs",
                                    ref.models_dir())
    except cases.CouldNotRun as e:
        print("could not run: %s" % e, file=sys.stderr)
        return 2
    out = Path(a.out)
    failed = {c["id"]: 0 for c in case_list}
    message = {c["id"]: "" for c in case_list}
    for rep in range(a.repeat):
        for c in case_list:
            try:
                cases.run_case(c, prefix / "bin", out.parent / "cases" / ("r%d" % rep), staged,
                               prefix / "bin" / "metrics", dict(os.environ))
            except cases.RunFailed as e:
                failed[c["id"]] += 1
                message[c["id"]] = str(e)
            except cases.CouldNotRun as e:
                print("could not run: %s" % e, file=sys.stderr)
                return 2
    tests = [{"id": "cases/" + c["id"], "outcome": "failed" if failed[c["id"]] else "passed",
              "message": message[c["id"]], "repeats_failed": failed[c["id"]]} for c in case_list]
    doc = {"schema_version": "test_run.v1", "runner_kind": "none", "executed": len(tests),
           "repeats": a.repeat, "tests": tests}
    fd, tmp = tempfile.mkstemp(dir=out.parent, prefix=".tmp-")
    with os.fdopen(fd, "w") as f:
        json.dump(doc, f, indent=1)
    os.replace(tmp, out)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
