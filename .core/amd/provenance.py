"""GPU provenance: did the target computation run on the target's GPU.

Ported in spirit from the source's harness/provenance/check.py at 80890ef,
whose rule is the core of this one -- a run that claims the GPU but sampled an
idle card is not a slow result, it is void -- with generic inputs:

  * the adapter's provenance_report.v1 (contracts/, Task C3a): its claim
    `executed_on_gpu`, the `device_uuid` the runtime reported, and the markers
    it declared. The report is the party under test: it is never trusted for
    anything the core can observe itself, and it cannot name processes;
  * telemetry.v1, the core's own format, written by the sampler (amd.sampler,
    Task B3c) that wraps the run: the target, the device sampled and the
    target's devices (host_profile.select), the visibility mask the run was
    LAUNCHED with, the pids of the wrapper's own process group, whether the
    sampling held up (`usable`), the window, and per sample the card-wide
    utilisation, VRAM used and VRAM total, and every KFD holder with its own
    VRAM (rocm-smi --showpids rows).

decide(adapter_report, telemetry, target) is pure and returns
{status, class, reasons, observed, basis}.

VOID IS THE OUTCOME, THE CLASS SAYS WHOSE PROBLEM IT IS:
  void, class harness -- there is no provenance to judge: no report, no
      telemetry, the sampler marked it unusable (rocm-smi failed mid-run), no
      wrapper process group recorded, a window shorter than
      MIN_WINDOW_SAMPLES, fewer than MIN_BASELINE_SAMPLES before it, the run's
      own pids never on the card, or both signals at idle;
  void, class env -- the card or the launch cannot vouch for the run: the
      run was not launched under the target selection's mask (absent, another
      device's, an index; a run masked onto the integrated GPU, or a CPU
      process that merely opened KFD, shows up in the system-wide pid list
      all the same), a foreign holder with VRAM in the window or the
      baseline, a busy baseline (peak baseline utilisation at or above
      MIN_UTIL_PCT), or card-wide VRAM rising by more than the run's own pids
      account for plus MAX_UNEXPLAINED_VRAM_BYTES (a client rocm-smi
      --showpids cannot see, a display or graphics client, is loading the
      card: D1's capture shows 273 MB in use with no KFD pid at all).
  fail -- the run was observed and is not provenance of the target:
      class env when the report's device is null, not a target device or not
      the device sampled: a masking problem, which a patch to the library
      does not fix; class port when executed_on_gpu is false, a required
      marker was not observed, or one signal is over its floor and the other
      is not: the computation did not verifiably land on the GPU, which is the
      port's to fix. The class steers the controller: port asks for a patch,
      env does not.
  pass, class none -- all of: executed_on_gpu, every required marker
      observed, the report's device the sampled one and a target device, the
      launch mask the selection's, in-window peak utilisation >= MIN_UTIL_PCT,
      and the run's OWN pids' in-window peak VRAM >= MIN_VRAM_BYTES.

A holder whose VRAM is 0 in every sample it appears in is ignored, ours or
foreign: a library that only probes devices opens KFD without using the card.

A per-process VRAM figure above the card's VRAM total cannot be an allocation
on it: it is UNKNOWN, never bytes (D3's capture 14a shows 18446744073709547520,
2**64 - 4096, an unset counter, for a CPU-only MPI process that merely opened
KFD). An unknown figure of the run's own is counted as no bytes: the run's
memory signal rests on its KNOWN own figures alone. A run whose known own
figures do not reach MIN_VRAM_BYTES on the card, with some own figure
unknown, is red, class port ("own VRAM unknown"), with utilisation up; void,
class harness, with it idle. A run whose known own figures do reach it on the
card is not held back by an own pid with an unknown figure: whatever that pid
holds on the SAMPLED card is bounded by the card-wide rise, which must
already be explained by the known own figures within
MAX_UNEXPLAINED_VRAM_BYTES (else void, env, unexplained_vram), so it can add
nothing the check relies on. The case is real: an MPI program started
without mpirun forks Open MPI's singleton daemon `orted` into the run's
process group, and `orted` opens KFD with the unset counter on no GPU
(libEMM's gfx1100 reference run of 2026-11-23, captured in
tests/fixtures/captured/libemm-reference-run/). A foreign holder with such a
figure counts as holding VRAM and voids the run, class env -- the safe side.
And the run's own memory counts only as far as the sampled card shows it: its
in-window peak must be explained by the card-wide rise within
MAX_UNEXPLAINED_VRAM_BYTES, or it is on another device, or not real.

THE GAP THAT REMAINS, stated plainly: utilisation is card-wide and cannot be
attributed to a process (rocm-smi gives no per-process figure; CU OCCUPANCY
reads UNKNOWN here). A co-tenant that starts inside our window is invisible
to it, and a run that allocates MIN_VRAM_BYTES on the card and then computes
on the CPU while someone else loads the card passes both signals. What closes
that is an attributable compute marker -- a rocprofv3 kernel trace naming the
library's own kernels on the target device, as Task D1 captured. It is
optional in the first cut; the verdict's `basis` says whether a green rests on
"signals" only or on "signals+kernel-trace" (the adapter's marker named
KERNEL_TRACE_MARKER, observed), so a reader can tell a weak green from a
strong one.

THE THRESHOLDS ARE A FIRST CALIBRATION FROM ONE TINY REAL RUN, NOT A
DERIVATION: Task D1's PoreWise run (tests/fixtures/captured/porewise/17-*)
sampled 0 or 1 % utilisation in 24 of 25 in-window samples and 17 % once; its
process held 241 209 344 to 241 954 816 B of VRAM; card-wide VRAM rose from an
idle 273 477 632 B by 242 073 600 B, so 118 784 B of the rise is not its own.
Revisit them when a second workload is captured; do not tune them to make a
fixture pass.

THE TELEMETRY IS JUDGED AS THE RUN LEFT IT. The gate reads and hashes
run.json and telemetry.json BEFORE the project's provenance adapter runs (the
adapter is project code and can write into its run directory) and judges
those bytes: run.json's telemetry_sha256, written by the reference gate after
the wrapped run, must name them; the telemetry must carry the current
recipe_hash and pins_hash and a window inside run.json's started..ended; a
telemetry file that changes while the adapter runs is void. Each of these is
void, class harness, with the reason named.

Every verdict, and the gate's artifact (payload.reason_code), carries one
code from REASON_CODES beside its text: what a reader such as the selftest
matches on. A run whose run.json says cpu_only: true (A7b's --cpu-only: the
adapter run without the device wrapper, so no telemetry) is void, class
harness, reason_code cpu_only_run, and the adapter is not run: no evidence of
GPU execution, never "telemetry missing" by accident. never_held_card and
no_gpu_signal are the codes of DEVICE runs that did not use the card.

A telemetry without `complete: true` is void, class harness: the wrapper
writes complete false before the command starts and true only at its end,
so a wrapper killed by SIGKILL mid-run leaves a file that reads as void --
never as a short clean run. No telemetry at all is void as well.

THE LIMIT, NOT SOFTENED: the run, the adapter and the sampler all execute as
the same user. An agent that rewrites run.json and telemetry.json
consistently between the reference gate and this one is not stopped by any
of the above. These checks stop accidents and lazy forgery. What stands
against a determined forgery is an attributable kernel trace (the basis
"signals+kernel-trace") and the remote verification pass (Task B4) on a
machine the agent does not control.

A CPU-only run under amd.host_profile.cpu_only_env() (HWLOC_COMPONENTS=
-opencl,-gl, observed; every runtime's device list emptied, unverified until
the live check runs) did not open /dev/kfd in the owner's trace run, so a CPU
reference run of our own no longer shows up as a KFD holder; without it, an Open MPI start shows
as a holder with an unset VRAM counter (2**64 - 4096), which this module
reads as unknown and, when foreign, voids the run, class env.

A report that breaks provenance_report.v1 raises core.adapters.AdapterError;
telemetry that is malformed or for another target raises TelemetryError.
Neither is a verdict.

telemetry_from_samples() reads sampler output of D1's shape (a `## sample
<ISO time>` line, then `rocm-smi --showuse --showmemuse --showmeminfo vram
--showpids` output) for one rocm-smi index into telemetry.v1, and raises
amd.targets.UnrecognisedReportError on anything else; it never returns empty.
"""
from __future__ import annotations

import datetime as _dt
import re
import statistics
from typing import Iterable

from amd.targets import Target, UnrecognisedReportError
from core.adapters import PROVENANCE_REPORT, validate_document

TELEMETRY_SCHEMA = "telemetry.v1"

# --- calibrated against D1, see the module docstring ---------------------------
# In-window peak card-wide utilisation. D1's run peaked at 17 % once and sat at
# 0-1 % otherwise; an idle card samples 0. Also the busy-baseline bound.
MIN_UTIL_PCT = 5.0
# In-window peak VRAM of the run's own pids. D1's process held about 241 MB.
MIN_VRAM_BYTES = 64 * 1024 * 1024
# Card-wide VRAM rise (peak minus baseline median) the run's own pids may leave
# unexplained. In D1 118 784 B were; a client loading the card shows far more.
MAX_UNEXPLAINED_VRAM_BYTES = 64 * 1024 * 1024
# Samples needed inside the window. D1 sampled every ~0.27 s: under a second.
MIN_WINDOW_SAMPLES = 3
# Samples needed before the window, for the card-wide baseline.
MIN_BASELINE_SAMPLES = 1
# The marker name that, observed, makes a green rest on a kernel trace too.
KERNEL_TRACE_MARKER = "rocprofv3-kernel-trace"

VOID, FAIL, PASS = "void", "fail", "pass"
HARNESS, ENV, PORT, NONE = "harness", "env", "port", "none"
BASIS_SIGNALS, BASIS_TRACE = "signals", "signals+kernel-trace"


class TelemetryError(ValueError):
    """Telemetry is malformed or for another target. Not a verdict."""


def _time(value) -> _dt.datetime:
    if not isinstance(value, str):
        raise TelemetryError(f"timestamp {value!r} is not a string")
    try:
        t = _dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise TelemetryError(f"timestamp {value!r} is not ISO 8601") from None
    if t.tzinfo is None:
        raise TelemetryError(f"timestamp {value!r} has no time zone")
    return t


# ----------------------------------------------------------------- the parser

_SAMPLE = re.compile(r"^## sample (\S+)\s*$", re.MULTILINE)
_HOLDER = re.compile(r"^\s*(\d+)\s+\S[^\t]*?\s*\t+\s*\d+\s*\t+\s*(\d+)\b")


def telemetry_from_samples(text: str, *, gpu: int, target: str, device_uuid: str,
                           target_uuids: Iterable[str], start: str, end: str,
                           run_pids: Iterable[int], launch_mask, complete: bool) -> dict:
    """telemetry.v1 for rocm-smi index `gpu` from sampler output. `run_pids`,
    `launch_mask` and `complete` (the wrapper finished: its final write) are
    the wrapper's own record. Raises UnrecognisedReportError or TelemetryError."""
    parts = _SAMPLE.split(text)
    if len(parts) < 3:
        raise UnrecognisedReportError("no '## sample <time>' line: not a sampler log")
    pat = {k: re.compile(rf"^GPU\[{gpu}\]\s*: {v}:\s*(\d+(?:\.\d+)?)\s*$", re.MULTILINE)
           for k, v in (("use", r"GPU use \(%\)"), ("used", r"VRAM Total Used Memory \(B\)"),
                        ("total", r"VRAM Total Memory \(B\)"))}
    samples = []
    for stamp, body in zip(parts[1::2], parts[2::2]):
        found = {k: p.findall(body) for k, p in pat.items()}
        if any(len(v) != 1 for v in found.values()):
            raise UnrecognisedReportError(
                f"sample {stamp}: expected one GPU use, VRAM used and VRAM total line for "
                f"GPU[{gpu}], found {', '.join(f'{k} {len(v)}' for k, v in found.items())}")
        _time(stamp)
        holders = []
        for ln in body.splitlines():
            if ln.startswith("GPU[") or not re.match(r"^\s*\d+\s", ln):
                continue
            m = _HOLDER.match(ln)
            if not m:
                raise UnrecognisedReportError(f"sample {stamp}: a process row does not parse: {ln!r}")
            holders.append({"pid": int(m.group(1)), "vram_bytes": int(m.group(2))})
        use = found["use"][0]
        samples.append({"t": stamp, "gpu_use_pct": float(use) if "." in use else int(use),
                        "vram_used_bytes": int(found["used"][0]),
                        "vram_total_bytes": int(found["total"][0]), "holders": holders})
    if _time(end) < _time(start):
        raise TelemetryError(f"window ends ({end}) before it starts ({start})")
    return {"schema_version": TELEMETRY_SCHEMA, "target": target, "device_uuid": device_uuid,
            "target_uuids": list(target_uuids), "launch_mask": launch_mask,
            "run_pids": sorted(set(run_pids)), "usable": True, "complete": bool(complete),
            "window": {"start": start, "end": end}, "samples": samples}


# ----------------------------------------------------------------- the decision

def _int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _check_telemetry(tm, target: Target) -> None:
    if not isinstance(tm, dict):
        raise TelemetryError("telemetry is not an object")
    for key, kind in (("target", str), ("device_uuid", str), ("target_uuids", list),
                      ("run_pids", list), ("window", dict), ("samples", list), ("usable", bool)):
        if not isinstance(tm.get(key), kind):
            raise TelemetryError(f"telemetry.{key} is missing or not a {kind.__name__}")
    if "launch_mask" not in tm or not (tm["launch_mask"] is None or isinstance(tm["launch_mask"], str)):
        raise TelemetryError("telemetry.launch_mask is missing (null when the run had none)")
    if tm["target"] != target.id:
        raise TelemetryError(f"telemetry is for target {tm['target']!r}, not {target.id!r}")
    if not all(_int(p) for p in tm["run_pids"]):
        raise TelemetryError("telemetry.run_pids holds a non-integer")
    for s in tm["samples"]:
        ok = (isinstance(s, dict) and isinstance(s.get("t"), str)
              and isinstance(s.get("gpu_use_pct"), (int, float)) and not isinstance(s.get("gpu_use_pct"), bool)
              and _int(s.get("vram_used_bytes")) and _int(s.get("vram_total_bytes"))
              and isinstance(s.get("holders"), list)
              and all(isinstance(h, dict) and _int(h.get("pid")) and _int(h.get("vram_bytes"))
                      for h in s["holders"]))
        if not ok:
            raise TelemetryError(f"telemetry sample {s!r} is malformed")
    if _time(tm["window"].get("end")) < _time(tm["window"].get("start")):
        raise TelemetryError("telemetry window ends before it starts")


# Every verdict carries one reason_code from this closed list, beside the
# human text: what a reader (the selftest, the verdict) matches on, never the text.
REASON_CODES = (
    "certified",                 # pass
    "no_report", "no_telemetry", "telemetry_incomplete", "telemetry_unusable", "no_run_pids",
    "launch_mask_not_target", "window_too_short", "no_baseline",
    "foreign_vram", "card_busy_before", "unexplained_vram",
    "never_held_card", "no_gpu_signal",            # a device run that did not use the card
    "cpu_only_run",                                # run.json says cpu_only: the run was never on the card
    "device_mismatch", "port_evidence_missing",    # fail, env / port
    "run_stale", "telemetry_unvouched", "telemetry_changed", "telemetry_unreadable",  # the gate's own
)


def _verdict(status, cls, reasons, observed, basis=None, *, code: str) -> dict:
    if code not in REASON_CODES:
        raise ValueError(f"reason_code {code!r} is not in REASON_CODES")
    return {"status": status, "class": cls, "reasons": reasons, "observed": observed,
            "basis": basis, "reason_code": code}


def decide(adapter_report, telemetry, target: Target) -> dict:
    """The provenance verdict. Pure. See the module docstring."""
    if adapter_report is None:
        return _verdict(VOID, HARNESS, ["no provenance report: the adapter wrote none"], {}, code="no_report")
    validate_document(PROVENANCE_REPORT, adapter_report)
    if telemetry is None:
        return _verdict(VOID, HARNESS, ["no telemetry was sampled for the run"], {}, code="no_telemetry")
    _check_telemetry(telemetry, target)
    if telemetry.get("complete") is not True:
        return _verdict(VOID, HARNESS, ["the telemetry is not complete: the wrapper did not finish "
                                        "(killed mid-run?) -- never read as a short clean run"], {}, code="telemetry_incomplete")
    if telemetry["usable"] is not True:
        return _verdict(VOID, HARNESS, [f"the sampler marked the telemetry unusable: "
                                        f"{telemetry.get('unusable_reason', 'no reason given')}"], {}, code="telemetry_unusable")
    run_pids = set(telemetry["run_pids"])
    if not run_pids:
        return _verdict(VOID, HARNESS, ["no wrapper process group recorded: the run's own "
                                        "processes are unknown"], {}, code="no_run_pids")
    selection = ",".join(telemetry["target_uuids"])
    if telemetry["launch_mask"] != selection:
        return _verdict(VOID, ENV, [f"the run was launched under mask {telemetry['launch_mask']!r}, "
                                    f"not the target selection's {selection!r}: the pid list "
                                    f"cannot place a process on a card"], {}, code="launch_mask_not_target")

    start, end = _time(telemetry["window"]["start"]), _time(telemetry["window"]["end"])
    window = [s for s in telemetry["samples"] if start <= _time(s["t"]) <= end]
    base = [s for s in telemetry["samples"] if _time(s["t"]) < start]
    observed = {"window_samples": len(window), "baseline_samples": len(base)}
    if len(window) < MIN_WINDOW_SAMPLES:
        return _verdict(VOID, HARNESS, [f"window too short to observe: {len(window)} sample(s), "
                                        f"at least {MIN_WINDOW_SAMPLES} needed"], observed, code="window_too_short")
    if len(base) < MIN_BASELINE_SAMPLES:
        return _verdict(VOID, HARNESS, [f"no baseline: {len(base)} sample(s) before the window, "
                                        f"at least {MIN_BASELINE_SAMPLES} needed"], observed, code="no_baseline")

    foreign = sorted({h["pid"] for s in window + base for h in s["holders"]
                      if h["pid"] not in run_pids and h["vram_bytes"] > 0})
    if foreign:
        return _verdict(VOID, ENV, [f"another process held VRAM on the card (pids {foreign}): "
                                    f"card-wide telemetry cannot be attributed to this run"], observed, code="foreign_vram")
    base_util = max(s["gpu_use_pct"] for s in base)
    observed["baseline_peak_util_pct"] = base_util
    if base_util >= MIN_UTIL_PCT:
        return _verdict(VOID, ENV, [f"the card was busy before the run (baseline utilisation "
                                    f"{base_util} %): a client the pid list does not show"], observed, code="card_busy_before")
    if not any(h["pid"] in run_pids for s in window for h in s["holders"]):
        return _verdict(VOID, HARNESS, [f"the run's processes {sorted(run_pids)} never held the "
                                        f"card in the window"], observed, code="never_held_card")

    # A per-process VRAM figure above the card's whole VRAM cannot be an
    # allocation on it (2**64 - 4096 is an unset counter: D3's capture 14a);
    # it is unknown, never bytes: counted as none. The memory signal rests on
    # the known own figures; an unknown one is a reason only when they fall
    # short (see the module docstring for why it cannot add to a green).
    own_unknown = any(h["pid"] in run_pids and h["vram_bytes"] > s["vram_total_bytes"]
                      for s in window for h in s["holders"])
    own = [sum(h["vram_bytes"] for h in s["holders"]
               if h["pid"] in run_pids and h["vram_bytes"] <= s["vram_total_bytes"]) for s in window]
    own_peak = max(own)
    baseline = statistics.median(s["vram_used_bytes"] for s in base)
    card_delta = max(s["vram_used_bytes"] for s in window) - baseline
    peak_util = max(s["gpu_use_pct"] for s in window)
    observed.update(peak_util_pct=peak_util, own_vram_peak_bytes=own_peak,
                    card_vram_baseline_bytes=baseline, card_vram_delta_bytes=card_delta)
    if card_delta - own_peak > MAX_UNEXPLAINED_VRAM_BYTES:
        return _verdict(VOID, ENV, [f"card-wide VRAM rose by {card_delta} B, more than the run's own "
                                    f"{own_peak} B account for (limit {MAX_UNEXPLAINED_VRAM_BYTES} B "
                                    f"unexplained): a client the pid list does not show"], observed, code="unexplained_vram")
    util_ok = peak_util >= MIN_UTIL_PCT
    # The run's own memory counts only as far as the sampled card shows it: a
    # figure the card-wide rise does not explain (within the same tolerance)
    # is on another device, or not real.
    on_card = card_delta >= own_peak - MAX_UNEXPLAINED_VRAM_BYTES
    observed["own_vram_unknown"] = own_unknown
    mem_ok = own_peak >= MIN_VRAM_BYTES and on_card
    if not util_ok and not mem_ok:
        return _verdict(VOID, HARNESS, [f"no GPU signal: peak utilisation {peak_util} % and the run's "
                                        f"own VRAM {own_peak} B are both at idle"], observed, code="no_gpu_signal")

    env_reasons, port_reasons = [], []
    uuid = adapter_report["device_uuid"]
    if uuid is None:
        env_reasons.append("the report names no device (device_uuid is null)")
    elif uuid not in telemetry["target_uuids"]:
        env_reasons.append(f"the report's device {uuid} is not a device of target {target.id}")
    elif uuid != telemetry["device_uuid"]:
        # Also covers a sampled device that is not the target's: the report's
        # device is one of the target's here, so the two cannot be equal.
        env_reasons.append(f"the report's device {uuid} is not the device sampled "
                           f"({telemetry['device_uuid']})")
    if adapter_report["executed_on_gpu"] is not True:
        port_reasons.append("the adapter does not claim executed_on_gpu")
    missing = [m["name"] for m in adapter_report["markers"] if m["required"] and not m["observed"]]
    if missing:
        port_reasons.append(f"required marker(s) not observed: {', '.join(missing)}")
    if not util_ok:
        port_reasons.append(f"utilisation: in-window peak {peak_util} % is under {MIN_UTIL_PCT} %")
    if mem_ok:
        pass
    elif own_unknown:
        port_reasons.append(f"memory: the run's own VRAM is unknown (a per-process figure above the "
                            f"card's VRAM total, an unset counter), never counted as bytes; its known "
                            f"own peak {own_peak} B does not certify it")
    elif not on_card:
        port_reasons.append(f"memory: the run's own in-window VRAM peak {own_peak} B does not show on "
                            f"the sampled card (card-wide rise {card_delta} B, tolerance "
                            f"{MAX_UNEXPLAINED_VRAM_BYTES} B)")
    elif not mem_ok:
        port_reasons.append(f"memory: the run's own in-window VRAM peak {own_peak} B is under "
                            f"{MIN_VRAM_BYTES} B")
    observed["markers_observed"] = [m["name"] for m in adapter_report["markers"] if m["observed"]]
    if env_reasons:
        return _verdict(FAIL, ENV, env_reasons + port_reasons, observed, code="device_mismatch")
    if port_reasons:
        return _verdict(FAIL, PORT, port_reasons, observed, code="port_evidence_missing")
    basis = BASIS_TRACE if KERNEL_TRACE_MARKER in observed["markers_observed"] else BASIS_SIGNALS
    return _verdict(PASS, NONE, [], observed, basis, code="certified")


# ----------------------------------------------------------------- the gate
#
#     python3.10 -I CORE/bin/aec amd.provenance --gate ID --target T --root ROOT [--targets-dir DIR]
#
# The gate judges the run of the REFERENCE gate (the target computation on the
# GPU, `reference run`), whose directory is work/runs/<T>/reference/:
#   run.json        written by core.loop.adapter_gate after an exit-0 run:
#                   {target, recipe_hash, pins_hash, started, ended}; absent,
#                   unreadable, for another target, or for another recipe or
#                   pins than the current ones: void, class harness, and the
#                   adapter is not run (a stale run is no provenance of this one);
#   telemetry.json  written by the run's wrapper (the target profile's
#                   run_wrapper, amd.sampler); absent: void. Read and hashed
#                   with run.json BEFORE the adapter runs, and judged as read
#                   (see the module docstring);
#   the adapter     `provenance collect --run-dir <that dir> --target T --out FILE`.
# The mechanics (preamble first, one artifact, one write) are amd.gate_entry's.

GATE_MODULE = "amd.provenance"
RUN_DIRNAME = "work/runs"
JUDGED_GATE = "reference"
RUN_RECORD = "run.json"
TELEMETRY_FILE = "telemetry.json"
REPORT_FILE = "provenance_report.json"


def __getattr__(name):
    # DEFAULT_PREAMBLE is resolved lazily so that importing amd.provenance does
    # not import git-walking code; it IS core.frozen.gate_preamble.
    if name == "DEFAULT_PREAMBLE":
        from amd import gate_entry
        return gate_entry.default_preamble()
    raise AttributeError(name)


def _sha256_text(text: str) -> str:
    import hashlib
    return "sha256:" + hashlib.sha256(text.encode()).hexdigest()


def run_dir(root, target_id: str):
    from pathlib import Path
    return Path(root) / RUN_DIRNAME / target_id / JUDGED_GATE


def _profile(target) -> dict:
    """The target profile the verdict was reached on, as the artifact records it."""
    return {"id": target.id, "arch": target.arch, "wave_size": target.wave_size,
            "captured_host": target.captured.get("host")}


def _read(path) -> bytes | None:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def _stale(ctx: dict, record_path, rec_bytes) -> tuple:
    """(why the judged run is not this recipe's or None, the parsed run.json)."""
    import json
    if rec_bytes is None:
        return f"no {record_path}: the reference gate recorded no successful run", None
    try:
        rec = json.loads(rec_bytes.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        return f"{record_path} is unreadable: {exc}", None
    if not isinstance(rec, dict):
        return f"{record_path} is not an object", None
    for key, want in (("target", ctx["target_id"]), ("recipe_hash", ctx["recipe_hash"]),
                      ("pins_hash", ctx["pins_hash"])):
        if rec.get(key) != want:
            return (f"{record_path} records {key} {rec.get(key)!r}, not the current {want!r}: "
                    f"the run is older than the current recipe and pins"), rec
    return None, rec


def _vouched(ctx: dict, rec: dict, tel_bytes, tel_path) -> str | None:
    """Why the telemetry is not the one the judged run left, or None.

    The bytes are those read BEFORE the adapter ran; run.json's
    telemetry_sha256 (written by the reference gate after the wrapped run)
    must name them, and the telemetry must carry this recipe, these pins and
    a window inside run.json's started..ended."""
    import hashlib
    import json
    if tel_bytes is None:
        return None
    want = rec.get("telemetry_sha256")
    got = "sha256:" + hashlib.sha256(tel_bytes).hexdigest()
    if not isinstance(want, str):
        return f"run.json records no telemetry_sha256: nothing vouches that {tel_path} is the run's"
    if want != got:
        return f"{tel_path} is not the telemetry run.json recorded ({got}, run.json {want})"
    try:
        doc = json.loads(tel_bytes.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None   # unreadable telemetry is decide()'s TelemetryError, not a vouching question
    if not isinstance(doc, dict):
        return None
    for key in ("recipe_hash", "pins_hash"):
        if doc.get(key) != ctx[key]:
            return (f"{tel_path} was sampled under {key} {doc.get(key)!r}, not the current "
                    f"{ctx[key]!r}: telemetry of an earlier run")
    window = doc.get("window")
    if isinstance(window, dict):
        try:
            ws, we = _time(window.get("start")), _time(window.get("end"))
            rs, re_ = _time(rec.get("started")), _time(rec.get("ended"))
        except TelemetryError as exc:
            return f"the telemetry window or run.json's started..ended is unreadable: {exc}"
        if ws < rs or we > re_:
            return (f"the telemetry window {window.get('start')}..{window.get('end')} is not within the "
                    f"run's {rec.get('started')}..{rec.get('ended')} (run.json): telemetry of another run")
    return None


def _evaluate(ctx: dict, run_adapter) -> tuple:
    """(exit code, artifact) for one run; amd.gate_entry records what it raises.

    run.json and telemetry.json are read and hashed BEFORE the project's
    adapter runs, and those bytes are what is judged: the adapter is project
    code and can write into its run directory."""
    import json
    from amd import gate_entry
    from core import adapters

    root, tid = ctx["root"], ctx["target_id"]
    rdir = run_dir(root, tid)
    tel_path = rdir / TELEMETRY_FILE
    rec_bytes, tel_bytes = _read(rdir / RUN_RECORD), _read(tel_path)

    def void(why: str, code: str):
        verdict = _verdict(VOID, HARNESS, [why], {}, code=code)
        return 1, gate_entry.artifact(ctx, cls=HARNESS, status=VOID,
                                      payload={"verdict": verdict, "reason_code": code, "run_dir": str(rdir)})
    stale, rec = _stale(ctx, rdir / RUN_RECORD, rec_bytes)
    if stale:
        return void(stale, "run_stale")
    if isinstance(rec, dict) and rec.get("cpu_only") is True:
        # A7b under --cpu-only runs the adapter without the device wrapper: no telemetry, by design.
        # Read for what it is, never as "telemetry missing" by accident; the adapter is not run.
        return void("the run was CPU-only (run.json cpu_only: true): no device wrapper, no telemetry -- "
                    "no evidence of GPU execution, never certified", "cpu_only_run")
    unvouched = _vouched(ctx, rec, tel_bytes, tel_path)
    if unvouched:
        return void(unvouched, "telemetry_unvouched")
    report = run_adapter(ctx["project"], "provenance",
                         ["collect", "--run-dir", str(rdir), "--target", tid],
                         out=rdir / REPORT_FILE, schema=adapters.PROVENANCE_REPORT, root=root,
                         own_group=True)  # its own group: the gate's deadline stops all of it
    if _read(tel_path) != tel_bytes:
        return void(f"{tel_path} changed while the provenance adapter ran: the bytes read before it "
                    f"are judged, and a file the judged code rewrites is no provenance", "telemetry_changed")
    hashes = [_sha256_text(json.dumps(report, sort_keys=True))]
    telemetry = None
    try:
        if tel_bytes is not None:
            hashes.append("sha256:" + __import__("hashlib").sha256(tel_bytes).hexdigest())
            try:
                telemetry = json.loads(tel_bytes.decode("utf-8"))
            except (UnicodeDecodeError, ValueError) as exc:
                raise TelemetryError(f"{tel_path} is not JSON: {exc}") from None
        verdict = decide(report, telemetry, ctx["target"])
    except TelemetryError as exc:
        return 2, gate_entry.artifact(ctx, cls=HARNESS, status=FAIL,
                                      payload={"reason": f"telemetry unreadable: {exc}",
                                               "reason_code": "telemetry_unreadable"})
    code = 0 if verdict["status"] == PASS else 1
    return code, gate_entry.artifact(ctx, cls=verdict["class"], status=verdict["status"],
                                     input_hashes=hashes,
                                     payload={"verdict": verdict, "basis": verdict["basis"],
                                              "reason_code": verdict["reason_code"],
                                              "target_profile": _profile(ctx["target"]),
                                              "report": report, "run_dir": str(rdir),
                                              "telemetry_file": str(tel_path) if telemetry is not None
                                              else None})


def gate(root, gate_id: str, target_id: str, *, preamble=None, run_adapter=None, write=None,
         targets_dir=None) -> tuple:
    """Run the provenance gate. Returns (exit code, artifact path or None).
    The mechanics -- preamble first, exactly one artifact, one write -- are
    amd.gate_entry's; `run_adapter` defaults to core.adapters.run."""
    from amd import gate_entry
    from core import adapters

    run_adapter = run_adapter or adapters.run
    return gate_entry.entry(root, gate_id, target_id, lambda ctx: _evaluate(ctx, run_adapter),
                            module=GATE_MODULE, preamble=preamble, write=write,
                            targets_dir=targets_dir)


def main(argv=None) -> int:
    """python3.10 -I CORE/bin/aec amd.provenance --gate ID --target T --root ROOT [--targets-dir DIR]"""
    from amd import gate_entry
    return gate_entry.main(argv, gate, GATE_MODULE)


if __name__ == "__main__":
    import sys
    sys.exit(main())
