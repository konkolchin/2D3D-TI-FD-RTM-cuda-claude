"""Which device on this host is a target, and the mask that hides every other.

A host may carry more than one AMD GPU -- a discrete card and the integrated
part of the CPU, say. Work scheduled onto the wrong one is not an error
anybody sees: the run succeeds and every number it produces is about another
device. So the device is chosen from the target profile (amd.targets) and
named by **UUID**, never by index. Indices are enumeration order: they shift
when a device appears, is reset or is masked, so `ROCR_VISIBLE_DEVICES=0`
names whichever card enumerated first. A UUID names one physical card.

`select(target)` reads rocminfo with ROCR_VISIBLE_DEVICES and the index
filters (INDEX_VARS) removed from its environment -- a mask already in force
would hide the very devices it must choose from -- and returns

    {"target": id, "arch": arch, "uuids": [uuid, ...],
     "var": "ROCR_VISIBLE_DEVICES", "mask": "uuid[,uuid...]"}

Every GPU agent with exactly the target's arch is selected, in report order;
choose(target, agents) makes that choice over parsed agents.

Refusals, each with `failure_class = "env"` (the host is not what the target
needs; no patch to the library fixes it):
  * TargetAbsentError -- no GPU agent has exactly the target's arch. There is
    no empty mask: an empty ROCR_VISIBLE_DEVICES is every device visible;
  * UnselectableDeviceError -- a matching device has no real UUID (rocminfo
    prints the placeholder `GPU-XX` for some integrated parts), so it cannot
    be named, and an index will not stand in for it;
  * ToolFailedError -- rocminfo is not on PATH, cannot run, or exits non-zero.

A report this module cannot read raises amd.targets.UnrecognisedReportError,
never an empty answer: "the probe broke" and "the card is gone" must not look
alike.

Every live call goes through one `run(argv, env) -> (code, stdout, stderr)`
function; the unit checks pass one that returns captured text, so the unit
tier runs no tool.

`probe_gpus()` is the GPU section of core.probe_host: it never raises, and
reports `status` not_probed by default (it runs nothing unless query_devices=True),
or ok (with `devices`), absent or unrecognised.

CLI:
    python3.10 -I bin/aec amd.host_profile select ID [--report FILE] [--emit-export]
                                             [--targets-dir DIR]
prints `ROCR_VISIBLE_DEVICES=<mask>`. Exit 0 selected, 1 env (no selectable
device, or rocminfo failed), 2 unknown target, unreadable report or usage.
"""
from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Callable, Mapping

from amd import targets
from amd.targets import Target, TargetError, UnrecognisedReportError

MASK_VAR = "ROCR_VISIBLE_DEVICES"
# HIP_VISIBLE_DEVICES, CUDA_VISIBLE_DEVICES (HIP honours it too) and
# GPU_DEVICE_ORDINAL filter by index among the devices ROCR leaves visible:
# they are removed, never passed through, so an index cannot re-enter by them.
INDEX_VARS = ("HIP_VISIBLE_DEVICES", "CUDA_VISIBLE_DEVICES", "GPU_DEVICE_ORDINAL")
UUID_RE = re.compile(r"^GPU-[0-9a-fA-F]{12,32}$")
TIMEOUT_S = 120.0

Run = Callable[[list, Mapping[str, str]], tuple]

__all__ = ["MASK_VAR", "UUID_RE", "HostProfileError", "TargetAbsentError",
           "UnselectableDeviceError", "ToolFailedError", "ToolAbsentError", "UnrecognisedReportError",
           "read_rocminfo", "read_rocminfo_masked", "choose", "select", "cpu_only_env",
           "CPU_ONLY_ENTRIES", "CPU_ONLY_LIMITS", "assert_sole_agent", "device_env", "probe_gpus"]


class HostProfileError(RuntimeError):
    """The host cannot serve the target. Class env."""
    failure_class = "env"


class TargetAbsentError(HostProfileError):
    """No GPU agent on this host is the target."""


class UnselectableDeviceError(HostProfileError):
    """A device is the target but has no UUID to be selected by."""


class ToolFailedError(HostProfileError):
    """rocminfo is absent, cannot run, or exits non-zero."""


class ToolAbsentError(ToolFailedError):
    """rocminfo is not on PATH."""


def _run(argv: list, env: Mapping[str, str]) -> tuple:
    proc = subprocess.run(list(argv), capture_output=True, text=True, env=dict(env),
                          timeout=TIMEOUT_S)
    return proc.returncode, proc.stdout, proc.stderr


def unmasked_env(base: Mapping[str, str] | None = None) -> dict:
    """`base` (default os.environ) without any device-visibility variable."""
    env = dict(os.environ if base is None else base)
    for var in (MASK_VAR, *INDEX_VARS):
        env.pop(var, None)
    return env


def read_rocminfo(run: Run | None = None, base_env: Mapping[str, str] | None = None) -> str:
    """The unmasked rocminfo report. Raises ToolFailedError."""
    return _rocminfo(run, unmasked_env(base_env))


def read_rocminfo_masked(selection: Mapping, run: Run | None = None,
                         base_env: Mapping[str, str] | None = None) -> str:
    """The rocminfo report under the selection's mask (device_env over an
    unmasked base), as the work will see the devices. Raises ToolFailedError."""
    return _rocminfo(run, device_env(selection, unmasked_env(base_env)))


def tool_missing(exc: FileNotFoundError, argv) -> bool:
    """True iff `exc` says the TOOL argv[0] could not be executed. subprocess
    names the executable in exc.filename; a runner that fails on a file of
    its own (a capture directory, a log) names that file, and is a runner
    failure, never an absent tool (the first live preflight run, 2026-11-18,
    read such a failure as "rocminfo is not on PATH"). A FileNotFoundError
    naming no file comes from the runner, not from the exec."""
    return exc.filename is not None and str(exc.filename) == str(argv[0])


def did_not_run(exc: BaseException, argv) -> bool:
    """True iff `exc` is the exec of argv[0] itself failing (an OSError naming
    the tool): the tool did not run. Any other error -- an OSError naming
    another file, a timeout after the launch -- came from around a tool that
    may have run."""
    return (isinstance(exc, OSError) and exc.filename is not None
            and str(exc.filename) == str(argv[0]))


class RunnerFailedError(ToolFailedError):
    """The runner failed around a tool it may already have launched: the
    device may have been queried. device_queried is "unknown", never "no"."""
    device_queried = "unknown"


def runner_failed(argv, exc) -> "RunnerFailedError":
    return RunnerFailedError(f"the runner failed around {argv[0]}, which may have run -- a device "
                             f"query may have happened: {exc}")


def _rocminfo(run: Run | None, env: Mapping[str, str]) -> str:
    argv = ["rocminfo"]
    try:
        code, out, err = (run or _run)(argv, env)
    except FileNotFoundError as e:
        if tool_missing(e, argv):
            raise ToolAbsentError("rocminfo is not on PATH") from None
        raise runner_failed(argv, e) from None
    except (OSError, subprocess.SubprocessError) as e:
        if did_not_run(e, argv):
            raise ToolFailedError(f"rocminfo cannot run: {e}") from None
        raise runner_failed(argv, e) from None
    if code != 0:
        raise ToolFailedError(f"rocminfo exited {code}: {str(err).strip()[:200]}")
    return out


def _gpus_seen(agents) -> str:
    return ", ".join(f"{a.name} ({a.uuid})" for a in agents if a.device_type == "GPU") or "none"


def choose(target: Target, agents) -> dict:
    """The selection of `target` among parsed rocminfo agents.

    Every GPU agent with exactly the target's arch is selected, in report
    order, and the mask joins all their UUIDs with commas: a host with two
    cards of the target runs on both, never on whichever enumerated first.
    """
    found = target.devices(agents)
    if not found:
        raise TargetAbsentError(
            f"no GPU agent on this host is target {target.id} (arch {target.arch}); "
            f"GPU agents seen: {_gpus_seen(agents)}")
    bad = [a for a in found if not UUID_RE.match(a.uuid)]
    if bad:
        raise UnselectableDeviceError(
            f"target {target.id}: device(s) {', '.join(f'{a.name} ({a.uuid})' for a in bad)} "
            f"report no UUID, so they cannot be selected; masking by index is refused")
    uuids = [a.uuid for a in found]
    return {"target": target.id, "arch": target.arch, "uuids": uuids,
            "var": MASK_VAR, "mask": ",".join(uuids)}


def select(target: Target, report: str | None = None, *, run: Run | None = None,
           base_env: Mapping[str, str] | None = None) -> dict:
    """The device(s) of `target` on this host and the mask selecting them.

    `report` is an unmasked rocminfo report; when None, rocminfo is run with
    the visibility variables removed. Every matching device is selected
    (see choose()).
    """
    text = read_rocminfo(run, base_env) if report is None else report
    return choose(target, targets.parse_rocminfo(text))


def assert_sole_agent(report: str, target: Target) -> tuple:
    """(ok, message): the (masked) report shows exactly one GPU agent, and it
    is `target`. Raises UnrecognisedReportError on a report it cannot read."""
    gpus = [a for a in targets.parse_rocminfo(report) if a.device_type == "GPU"]
    if len(gpus) != 1:
        return False, (f"expected exactly one GPU agent, the report shows {len(gpus)}: "
                       f"{_gpus_seen(gpus)}; more than one means the mask did not hold")
    if not target.matches_arch(gpus[0].name):
        return False, (f"the sole GPU agent is {gpus[0].name} ({gpus[0].uuid}), "
                       f"not target {target.id} (arch {target.arch})")
    return True, f"exactly one GPU agent, {gpus[0].name} ({gpus[0].uuid}), target {target.id}"


def device_uuid_form(uuid) -> bool:
    """Whether `uuid` has the form of ONE device UUID as rocminfo reports it (GPU- and 12 to 32
    hex digits): what a human names a card by when approving a GPU series. fullmatch, so a
    trailing newline or a second UUID after a comma is no UUID."""
    return isinstance(uuid, str) and UUID_RE.fullmatch(uuid) is not None


def mask_env(uuid, base: Mapping[str, str] | None = None) -> dict:
    """`base` masked to exactly ONE card, named by its UUID (a common gate's whole process tree,
    under the series of that card): never an index, which can name an iGPU or another user's card.
    The environment only, not isolation: a child that resets it or opens the device nodes itself
    sees every card. ValueError for anything but one UUID."""
    if not isinstance(uuid, str) or not UUID_RE.match(uuid):
        raise ValueError(f"refusing mask {uuid!r}: a common gate is masked to exactly one card, by its UUID")
    return device_env({"mask": uuid}, base)


def device_env(selection: Mapping, base: Mapping[str, str] | None = None) -> dict:
    """`base` (default os.environ) with the selection's mask set and the
    index-based variables removed. Refuses a mask that is empty or not UUIDs."""
    mask = selection.get("mask")
    parts = mask.split(",") if isinstance(mask, str) and mask else []
    if not parts or not all(UUID_RE.match(p) for p in parts):
        raise ValueError(f"refusing mask {mask!r}: it must be one or more device UUIDs")
    env = dict(os.environ if base is None else base)
    for var in INDEX_VARS:
        env.pop(var, None)
    env[MASK_VAR] = mask
    return env


# The environment of a CPU-only run, as data: (variable, value, who reads it,
# how that is known). One place; cpu_only_env() is built from it alone.
CPU_ONLY_ENTRIES = (
    ("HWLOC_COMPONENTS", "-opencl,-gl",
     "hwloc, loaded by Open MPI's mpirun to read the topology: its OpenCL and GL components",
     "observed on this host, the owner's trace run 2026-11-18: mpirun opened /dev/kfd through "
     "hwloc_opencl.so -> libOpenCL -> amdocl64 ICD -> libamdocl64 -> libhsa-runtime64; with this "
     "value 0 opens of /dev/kfd and /dev/dri. The owner's hygiene decision; it changes no computation"),
    ("ROCR_VISIBLE_DEVICES", "",
     "the ROCr runtime (HSA), under every HIP and OpenCL program on Linux",
     "ROCm documentation, GPU isolation: the list of device indices or UUIDs exposed to "
     "applications. That an EMPTY list exposes none is not stated there: unverified on this stack, "
     "the live check (tests/smoke/gpu/check_cpu_only_env_live.py, both spellings) decides"),
    ("HIP_VISIBLE_DEVICES", "",
     "the HIP runtime",
     "ROCm documentation, environment variables: only devices whose index is in the sequence are "
     "visible to HIP; an empty sequence names none. Unverified on this stack: the live check decides"),
    ("GPU_DEVICE_ORDINAL", "",
     "HIP and OpenCL programs, the older name of the device-index list",
     "ROCm documentation, GPU isolation. Unverified on this stack: the live check decides"),
    ("CUDA_VISIBLE_DEVICES", "",
     "the HIP runtime itself, and ports that still read the CUDA name in their own code",
     "libamdhip64.so of ROCm 7.0.2 on this host carries the string beside HIP_VISIBLE_DEVICES and "
     "GPU_DEVICE_ORDINAL (`strings`, review session 4); the CUDA documentation: an empty value makes "
     "no device visible. Unverified on this stack: the live check decides"),
    ("OCL_ICD_VENDORS", "/nonexistent/amd-cpu-only/opencl-vendors",
     "the OpenCL ICD loader (ocl-icd, and the Khronos loader), in any program linking libOpenCL",
     "both loaders take the vendor directory from it instead of /etc/OpenCL/vendors; a directory "
     "that does not exist holds no vendor library, so no AMD OpenCL platform is loaded. Unverified "
     "on this stack: the live check decides"),
    ("OCL_ICD_FILENAMES", "",
     "the same OpenCL ICD loaders",
     "an explicit list of vendor libraries to load in addition; empty names none"),
)

CPU_ONLY_LIMITS = """
What these variables cannot guarantee. They are requests the child's runtime
honours, not a barrier: a child can unset or overwrite them before it starts
a runtime, and a runtime may open /dev/kfd (ROCr enumerates through it) even
when it exposes no device. The ROCm documentation itself says the visibility
variables must not be relied on to isolate code. The hard guarantee is a
fresh /dev without the device nodes (/dev/kfd, /dev/dri), as the isolated
delivery gate's sandbox builds it (r63): a process that cannot open the node
cannot use the card. Proposed, not built here: a CPU-only adapter run that
must be provably off the card -- the cpu_only selftest case and a CPU
reference build -- runs inside that sandbox, with these variables kept as a
second line; where the host has no usable sandbox the run is recorded as
"hidden by environment only", never as proven.
"""


def cpu_only_env() -> dict:
    """The environment a CPU-only run gets, so that the device is unreachable
    to it and not merely unrequested: every runtime's device list names no
    device, and hwloc loads no OpenCL or GL component (the owner's hygiene
    rule, 2026-11-18). Built from CPU_ONLY_ENTRIES alone, one entry per
    variable with who reads it and how that is known. Pure: it reads no
    device and runs nothing; a fresh dict each call.

    The core (core.providers, A7) applies it to CPU-only adapter runs only;
    no amd code applies it, and never to a device run. What it cannot
    guarantee -- a child can unset it; the hard guarantee is a sandbox whose
    /dev holds no /dev/kfd or /dev/dri -- is CPU_ONLY_LIMITS.
    """
    return {name: value for name, value, _, _ in CPU_ONLY_ENTRIES}


NOT_PROBED_REASON = ("GPUs not probed: listing them runs rocminfo, which opens HSA on every card "
                     "of the host, other users' included; pass query_devices=True once the human "
                     "has allowed it")


def probe_gpus(*, run: Run | None = None, base_env: Mapping[str, str] | None = None,
               query_devices: bool = False) -> dict:
    """The GPU section of core.probe_host. Never raises, never holds None.

    By default it runs NOTHING and returns {"status": "not_probed", "reason"}:
    rocminfo opens HSA on every card of the host and changes their power
    state, a device side effect on a shared host (audit M7; the same ruling
    as amd.clock_pinning's wake). Never a device list, so it cannot read as
    "no GPU". query_devices=True -- the caller's explicit opt-in, after the
    human allowed it -- reads the unmasked report, so every GPU is listed:
    {"status": "ok", "source": "rocminfo", "devices": [{arch, uuid,
    marketing_name, wave_size, selectable}]} | {"status": "absent", "reason"}
    | {"status": "unrecognised", "detail"}.
    """
    if not query_devices:
        return {"status": "not_probed", "reason": NOT_PROBED_REASON}
    try:
        text = read_rocminfo(run, base_env)
    except ToolAbsentError as e:
        return {"status": "absent", "reason": str(e)}
    except ToolFailedError as e:
        return {"status": "unrecognised", "detail": str(e)}
    try:
        agents = targets.parse_rocminfo(text)
    except UnrecognisedReportError as e:
        return {"status": "unrecognised", "detail": str(e)}
    devices = [{"arch": a.name, "uuid": a.uuid, "marketing_name": a.marketing_name or "",
                "wave_size": a.wave_size, "selectable": bool(UUID_RE.match(a.uuid))}
               for a in agents if a.device_type == "GPU"]
    return {"status": "ok", "source": "rocminfo", "devices": devices}


def main(argv: list | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python3.10 -I bin/aec amd.host_profile")
    sub = parser.add_subparsers(dest="cmd")
    sel = sub.add_parser("select", help="print the mask selecting a target's device")
    sel.add_argument("target_id")
    sel.add_argument("--report", type=Path, default=None,
                     help="an unmasked rocminfo report to read instead of running rocminfo")
    sel.add_argument("--emit-export", action="store_true", help="print a shell export line")
    sel.add_argument("--targets-dir", type=Path, default=None)
    try:
        args = parser.parse_args(argv)
    except SystemExit as e:
        return 2 if e.code else 0
    if args.cmd != "select":
        parser.print_usage(sys.stderr)
        return 2
    try:
        target = targets.load_target(args.target_id, targets_dir=args.targets_dir)
        report = None if args.report is None else args.report.read_text(encoding="utf-8")
        selection = select(target, report=report)
    except (TargetError, UnrecognisedReportError, OSError, UnicodeDecodeError) as e:
        print(f"amd.host_profile: {e}", file=sys.stderr)
        return 2
    except HostProfileError as e:
        print(f"amd.host_profile: {e.failure_class} -- {e}", file=sys.stderr)
        return 1
    line = f"{selection['var']}={selection['mask']}"
    print(f"export {line}" if args.emit_export else line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
