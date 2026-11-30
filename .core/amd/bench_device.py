"""The bench's view of the device, for the core (task A15).

The core may not import amd/, so it reaches these by name through
contracts/gates.yaml `providers` (core.providers.provider):

    device_identity(target_id, *, targets_dir=None, run=None) -> {"uuid", "name"}
        The target's device(s) on this host, read from an unmasked rocminfo
        report: the UUIDs and agent names joined with commas (a host with two
        cards of the target runs on both, amd.host_profile.choose).
    device_holders(target_id, *, targets_dir=None, run=None) -> [{"pid", "name"}]
        The processes holding the card now, from `rocm-smi --showpids`
        (amd.gpu_exclusivity). An idle card is []. The core drops its own
        process tree (the adapter it is timing) before it reads the result.

    repeat_provenance(telemetry, target_id, *, targets_dir=None) -> {"status", "class", "reasons"}
        Whether ONE bench repeat's telemetry (written by the target's run_wrapper,
        amd.sampler) shows the device doing that run's work, by amd.provenance's
        rules: complete and usable, the run's own pids on the card in the window,
        launched under the selection's mask, no foreign holder, a quiet baseline,
        a GPU signal. The bench has no adapter report, so the claim judged is the
        neutral one (executed on the GPU, on the device sampled, no markers): every
        verdict here comes from what the core observed. Anything but a pass voids
        the bench's measurement. What it cannot see: a port that uses the GPU for
        something and still returns the frozen answer -- the selftest's
        out_of_tolerance case and the remote reproduction are those defences.

`run` is the injected runner of amd.host_profile / amd.gpu_exclusivity, so a
check runs on captured reports and never touches a device.
"""
from __future__ import annotations

from pathlib import Path

import json

from amd import gpu_exclusivity, host_profile, provenance, targets


def device_identity(target_id: str, *, targets_dir: Path | None = None, run=None) -> dict:
    target = targets.load_target(target_id, targets_dir)
    agents = targets.parse_rocminfo(host_profile.read_rocminfo(run))
    found = target.devices(agents)
    host_profile.choose(target, agents)  # the same refusals as a device run: absent, no UUID
    return {"uuid": ",".join(a.uuid for a in found), "name": ", ".join(a.name for a in found)}


def device_holders(target_id: str, *, targets_dir: Path | None = None, run=None) -> list:
    procs = gpu_exclusivity.kfd_processes(gpu_exclusivity.read_showpids(run))
    return [{"pid": p.pid, "name": p.name} for p in sorted(procs, key=lambda p: p.pid)]


def repeat_provenance(telemetry, target_id: str, *, targets_dir: Path | None = None) -> dict:
    try:
        doc = json.loads(Path(telemetry).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return {"status": "void", "class": "harness",
                "reasons": [f"no readable telemetry for the repeat ({type(exc).__name__})"]}
    target = targets.load_target(target_id, targets_dir)
    device = doc.get("device_uuid") if isinstance(doc, dict) else None
    claim = {"schema_version": "provenance_report.v1", "executed_on_gpu": True,
             "device_uuid": device if isinstance(device, str) else None, "backend": "bench", "markers": []}
    try:
        verdict = provenance.decide(claim, doc, target)
    except provenance.TelemetryError as exc:
        return {"status": "void", "class": "harness", "reasons": [f"the telemetry is malformed: {exc}"]}
    return {"status": verdict["status"], "class": verdict["class"], "reasons": list(verdict.get("reasons") or [])}
