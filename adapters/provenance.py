#!/usr/bin/env python3.10
"""The provenance adapter of 2d3d-ti-fd-rtm (contract: provenance_report.v1).

    provenance.py collect --run-dir DIR --out FILE --target T

Reads what `reference.py run` left in DIR: cases.json (the cases, and the
ROCR_VISIBLE_DEVICES mask the run was launched with) and, per case, the rocprofv3
kernel trace under DIR/cases/<case>/trace/. Declares:
  - rocprofv3-kernel-trace (required): every case's trace holds kernel dispatches,
    every one of them on a GPU agent of the target's arch;
  - every-case-traced (required): a trace exists for each of the seven cases.
device_uuid: the agent's UUID as rocprofv3 records it when it does, else the single
GPU-<uuid> of the launch mask, else null. The core judges, with its own telemetry.
Exit 0 written; 2 could not run (no cases.json).
"""
import argparse
import csv
import json
import os
import sys
import tempfile
from pathlib import Path

ARCH = {"gfx1100": "gfx1100"}


def rows(path):
    with open(path, newline="") as f:
        return list(csv.DictReader(f))


def pick(row, *names):
    low = {k.lower().replace(" ", "_"): v for k, v in row.items() if k}
    for n in names:
        if n in low and low[n] not in (None, ""):
            return low[n]
    return None


def main(argv):
    if not argv or argv[0] != "collect":
        print("usage: provenance.py collect --run-dir DIR --out FILE --target T", file=sys.stderr)
        return 2
    ap = argparse.ArgumentParser(prog="provenance.py collect")
    ap.add_argument("--run-dir", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--target", required=True)
    a = ap.parse_args(argv[1:])
    run_dir = Path(a.run_dir)
    cj = run_dir / "cases.json"
    if not cj.is_file():
        print("provenance: no %s: the reference run left nothing to read" % cj, file=sys.stderr)
        return 2
    info = json.loads(cj.read_text())
    arch = ARCH.get(a.target)
    mask = info.get("rocr_visible_devices") or ""
    uuid = None
    traced, all_on_gpu, evidence, problems = 0, True, [], []
    for res in info["results"]:
        tdir = run_dir / "cases" / res["id"] / "trace"
        ktraces = sorted(tdir.rglob("*kernel_trace.csv")) if tdir.is_dir() else []
        agents = {}
        for ap_ in sorted(tdir.rglob("*agent_info.csv")) if tdir.is_dir() else []:
            for r in rows(ap_):
                aid = pick(r, "logical_node_id", "node_id", "agent_id", "id")
                agents[aid] = r
                u = pick(r, "uuid", "agent_uuid")
                if u and pick(r, "type", "agent_type") in ("GPU", "2") and uuid is None:
                    uuid = u if u.startswith("GPU-") else "GPU-" + u
        n = 0
        for kt in ktraces:
            for r in rows(kt):
                n += 1
                aid = pick(r, "agent_id", "node_id")
                agent = agents.get(aid) or {}
                name = pick(agent, "name", "agent_name") or ""
                if arch and agents and name != arch:
                    all_on_gpu = False
                    problems.append("%s: dispatch on agent %s (%s)" % (res["id"], aid, name))
        if n:
            traced += 1
            evidence.append("%s: %d dispatches (%s)" % (res["id"], n, ktraces[0].relative_to(run_dir)))
        else:
            problems.append("%s: no kernel dispatch in its trace" % res["id"])
    if uuid is None and mask.startswith("GPU-") and "," not in mask:
        uuid = mask
    ncase = len(info["results"])
    markers = [
        {"name": "rocprofv3-kernel-trace", "required": True, "observed": traced == ncase and all_on_gpu,
         "evidence": "; ".join(evidence + problems)[:2000] or "no trace"},
        {"name": "every-case-traced", "required": True, "observed": traced == ncase and ncase > 0,
         "evidence": "%d of %d cases traced" % (traced, ncase)},
    ]
    doc = {"schema_version": "provenance_report.v1", "executed_on_gpu": traced == ncase and all_on_gpu,
           "device_uuid": uuid, "backend": "hip", "markers": markers}
    out = Path(a.out)
    fd, tmp = tempfile.mkstemp(dir=out.parent, prefix=".tmp-")
    with os.fdopen(fd, "w") as f:
        json.dump(doc, f, indent=1)
    os.replace(tmp, out)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
