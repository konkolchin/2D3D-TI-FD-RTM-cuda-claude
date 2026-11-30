"""An exit-1 run whose cause is the ENVIRONMENT, not the port.

A target computation that exits 1 started and failed: the port's result, class port, and the
controller asks for a patch (core.loop.adapter_gate, core.bench). Some exit-1 runs are not the
port's, and no patch fixes them: the runtime found no device, the card was lost or reset, the run
ran out of memory while another process held the card, another process was on the card, or
processes escaped the run. Those are class env: the loop stops for the human.

    SIGNATURES      the closed list of output lines that say the environment failed. Each is
                    checked against fixtures in tests/fixtures/run_env/ (captured where the
                    failure can be provoked without a card: no_device; written after the HIP
                    runtime's messages where it cannot: device_lost, out_of_memory).
                    out_of_memory counts only with another holder seen on the card: a port can
                    allocate too much by itself.
    env_cause(output, *, foreign, escaped)
                    the cause, named ("<id>: <the line>"), or None (the port's).
    telemetry_seen(doc)
                    (foreign, escaped) from a sampler telemetry document (the target layer's run wrapper): a
                    holder whose pid is not one of the run's, and escaped processes. A missing
                    or malformed document says nothing.

A new signature is added here, with its fixture and its line in expected.yaml, never anywhere else.
"""
from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class Signature:
    id: str
    pattern: str
    needs_foreign: bool = False  # env only when another process held the card during the run

    def matches(self, text: str) -> bool:
        return self.line(text) is not None

    def line(self, text: str) -> str | None:
        rx = re.compile(self.pattern, re.IGNORECASE)
        for ln in str(text or "").splitlines():
            if rx.search(ln):
                return ln.strip()
        return None


SIGNATURES = (
    # hipErrorNoDevice, as hipGetErrorName and hipGetErrorString print it (captured, no device node).
    Signature("no_device", r"hipErrorNoDevice|no ROCm-capable device"),
    # The card lost or reset under the run: the runtime's hardware exception, a GPU reset.
    Signature("device_lost", r"HSA_STATUS_ERROR_HW_EXCEPTION|\bGPU reset\b|hipErrorDeviceLost|device (?:was )?lost"),
    # Out of memory - the environment's only while another process held the card.
    Signature("out_of_memory", r"hipErrorOutOfMemory|\bout of memory\b", needs_foreign=True),
)


def env_cause(output: str, *, foreign: bool, escaped: bool) -> str | None:
    """Why this exit-1 run failed because of its environment, named; None when it is the port's."""
    for sig in SIGNATURES:
        line = sig.line(output)
        if line is not None and (foreign or not sig.needs_foreign):
            return f"{sig.id}: {line[:300]}"
    if foreign:
        return "foreign_holder: another process held the card during the run"
    if escaped:
        return "escaped: processes escaped the run, so its failure may not be the port's"
    return None


def telemetry_seen(doc) -> tuple[bool, bool]:
    """(another process held the card, processes escaped) as a sampler telemetry document says.
    A foreign holder is counted as the target layer's provenance check counts one: a pid not among the run's, holding
    VRAM (vram_bytes > 0). A document with no run pids says nothing about holders: every holder
    would read as foreign."""
    if not isinstance(doc, dict):
        return False, False
    pids = doc.get("run_pids")
    own = {p for p in pids if isinstance(p, int)} if isinstance(pids, list) else set()
    foreign = False
    samples = doc.get("samples")
    if own and isinstance(samples, list):
        for sample in samples:
            holders = sample.get("holders") if isinstance(sample, dict) else None
            if isinstance(holders, list) and any(
                    isinstance(h, dict) and isinstance(h.get("pid"), int) and h["pid"] not in own
                    and isinstance(h.get("vram_bytes"), int) and h["vram_bytes"] > 0 for h in holders):
                foreign = True
    escaped = isinstance(doc.get("escaped"), list) and bool(doc["escaped"])
    return foreign, escaped
