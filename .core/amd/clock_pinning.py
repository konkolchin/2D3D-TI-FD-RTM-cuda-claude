"""The target's performance level and clocks, read and judged. Record-only.

Ported from the source's tools/clock_pinning.py at 80890ef, **without its
setter**: the source could pin the performance level (`rocm-smi
--setperflevel`, root, restored in a `finally`). By the owner's decision
(2026-11-18) the core writes no device state, so only the reading of the
current clocks and the stability judgement are ported. A run that needs a
pinned level says so in its evidence; it does not set one.

`rocm-smi` lists every card whatever ROCR_VISIBLE_DEVICES says, by its own
index `GPU[N]`, and an integrated GPU's clocks are as readable as the
target's. So parsing is scoped to the indices of the target, and those come
from `rocm-smi --showproductname`: the GPU[N] whose `GFX Version` is exactly
the target's arch (smi_indices). No index is assumed.

A card in runtime suspend is its own diagnosis, not a changed format: rocm-smi
then reports `Performance Level: unknown` for it and drops it from
`--showclocks`, while other indices stay listed. parse_state() tells the two
apart and raises DeviceSuspendedError (class env) for the first,
amd.targets.UnrecognisedReportError for the second; it never returns a None
field. By default read_state() does NOT wake a suspended card: it raises
DeviceSuspendedError (class env). Waking means running `rocminfo`, which
opens HSA on every card of the host, other users' included, and changes
their power state -- a device-state side effect on a shared host (the owner's
ruling, 2026-11-18; the source woke by default). wake=True is an explicit
opt-in for a call site that is about to run work on the card anyway: it
wakes once and reads again.

Every tool call goes through `run(argv, env) -> (code, stdout, stderr)`; the
unit check passes captures. Only read-only subcommands are called:
`--showproductname`, `--showperflevel`, `--showclocks`.

`stability(samples, tolerance_pct)` judges repeated clock samples against the
median; one sample is never stable, and a deviating sample is named.

CLI:
    python3.10 -I bin/aec amd.clock_pinning record ID [--product F --perf F --clocks F]
                                              [--targets-dir DIR] [--wake]
(--wake applies to a live read only) prints {target, devices: [{gpu, perf_level, sclk_mhz, mclk_mhz}]} as JSON.
Exit 0; 1 env (target absent, card asleep, rocm-smi failed); 2 unknown target,
unrecognised report or usage.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Callable, Mapping

from amd import targets
from amd.host_profile import (HostProfileError, RunnerFailedError, TargetAbsentError, ToolAbsentError,
                              ToolFailedError, did_not_run, runner_failed, tool_missing, unmasked_env)
from amd.targets import Target, TargetError, UnrecognisedReportError

SMI = "rocm-smi"
TIMEOUT_S = 60.0
# 2% covers boost jitter on a card held at one level while still catching a
# dropped power state.
DEFAULT_TOLERANCE_PCT = 2.0

_GFX = re.compile(r"^GPU\[(\d+)\][^\n]*GFX Version:\s*(\S+)\s*$", re.MULTILINE)
_PERF_TMPL = r"^GPU\[{idx}\][^\n]*Performance Level:\s*(\S+)"
# `--showclocks` prints "0: (96Mhz)"; `--showgpuclocks` prints "1 (1Mhz)".
_CLOCK_TMPL = r"^GPU\[{idx}\][^\n]*\b{name}\s+clock level:\s*\d+:?\s*\((\d+)Mhz\)"
_ANY_GPU = re.compile(r"^GPU\[(\d+)\]", re.MULTILINE)
# rocm-smi's unreachable-device warning goes to stderr; kept for a caller
# that merges the streams, never relied on (the parser reads stdout).
_SUSPENDED_MARKER = "data is inaccessible"
_UNKNOWN = "unknown"

Run = Callable[[list, Mapping[str, str]], tuple]


class DeviceSuspendedError(HostProfileError):
    """The card is in runtime suspend: the format is fine, the device asleep."""


def _run(argv: list, env: Mapping[str, str]) -> tuple:
    proc = subprocess.run(list(argv), capture_output=True, text=True, env=dict(env),
                          timeout=TIMEOUT_S)
    return proc.returncode, proc.stdout, proc.stderr


def _call(argv: list, run: Run | None) -> str:
    try:
        code, out, err = (run or _run)(argv, dict(os.environ))
    except FileNotFoundError as e:
        if tool_missing(e, argv):
            raise ToolAbsentError(f"{argv[0]} is not on PATH") from None
        raise runner_failed(argv, e) from None
    except (OSError, subprocess.SubprocessError) as e:
        if did_not_run(e, argv):
            raise ToolFailedError(f"{' '.join(argv)} cannot run: {e}") from None
        raise runner_failed(argv, e) from None
    if code != 0:
        raise ToolFailedError(f"{' '.join(argv)} exited {code}: {str(err).strip()[:200]}")
    return out


def smi_indices(target: Target, product_text: str) -> list:
    """The rocm-smi indices whose GFX Version is exactly the target's arch."""
    rows = _GFX.findall(product_text)
    if not rows:
        raise UnrecognisedReportError(
            "no 'GPU[N] ... GFX Version:' line: not a `rocm-smi --showproductname` report")
    found = [int(i) for i, arch in rows if target.matches_arch(arch)]
    if not found:
        seen = ", ".join(f"GPU[{i}] {a}" for i, a in rows)
        raise TargetAbsentError(f"no rocm-smi device is target {target.id} (arch {target.arch}); "
                                f"devices seen: {seen}")
    return found


def is_suspended_report(*texts: str, gpu: int) -> bool:
    """True if these reports describe index `gpu` asleep rather than a new format:
    the stderr warning, `Performance Level: unknown` for it, or it absent while
    other indices are listed (a real format change loses every index at once)."""
    for text in texts:
        if _SUSPENDED_MARKER in text:
            return True
        level = re.search(_PERF_TMPL.format(idx=gpu), text, re.MULTILINE)
        if level and level.group(1).lower() == _UNKNOWN:
            return True
        seen = {int(m) for m in _ANY_GPU.findall(text)}
        if seen and gpu not in seen:
            return True
    return False


def _find(pattern: str, text: str) -> str | None:
    m = re.search(pattern, text, re.MULTILINE | re.IGNORECASE)
    return m.group(1) if m else None


def parse_state(perf_text: str, clock_text: str, gpu: int) -> dict:
    """{gpu, perf_level, sclk_mhz, mclk_mhz} of rocm-smi index `gpu`.

    Raises DeviceSuspendedError for a sleeping card, UnrecognisedReportError
    for any other missing field. "unknown" is not a performance level.
    """
    perf = _find(_PERF_TMPL.format(idx=gpu), perf_text)
    if perf is not None and perf.lower() == _UNKNOWN:
        perf = None
    sclk = _find(_CLOCK_TMPL.format(idx=gpu, name="sclk"), clock_text)
    mclk = _find(_CLOCK_TMPL.format(idx=gpu, name="mclk"), clock_text)
    missing = [n for n, v in (("perf_level", perf), ("sclk", sclk), ("mclk", mclk)) if v is None]
    if missing and is_suspended_report(perf_text, clock_text, gpu=gpu):
        raise DeviceSuspendedError(
            f"GPU[{gpu}] is in runtime suspend, so rocm-smi reports no {', '.join(missing)}; "
            f"the report format is fine -- wake the device (any HSA client, e.g. rocminfo) "
            f"and read again")
    if missing:
        raise UnrecognisedReportError(
            f"rocm-smi report for GPU[{gpu}] lacks {', '.join(missing)}: not the format this "
            f"parser was written against; re-capture it from the live tool")
    return {"gpu": gpu, "perf_level": perf, "sclk_mhz": int(sclk), "mclk_mhz": int(mclk)}


def wake_device(run: Run | None = None) -> bool:
    """Resume a suspended card by running rocminfo (read-only). True if it ran
    and exited 0, False if rocminfo is absent (nothing ran). Any other failure
    is LOUD -- RunnerFailedError: rocminfo may have run and opened every card,
    so the wake may have happened, and that is never reported as "could not
    wake"."""
    argv = ["rocminfo"]
    try:
        code, _, _ = (run or _run)(argv, unmasked_env())
    except FileNotFoundError as e:
        if tool_missing(e, argv):
            return False
        raise RunnerFailedError(f"the wake may have happened: {runner_failed(argv, e)}") from None
    except (OSError, subprocess.SubprocessError) as e:
        raise RunnerFailedError(f"the wake may have happened: rocminfo failed after it may have "
                                f"run: {e}") from None
    return code == 0


def read_state(target: Target, *, run: Run | None = None, wake: bool = False) -> dict:
    """{target, devices: [state per rocm-smi index of the target]}."""
    indices = smi_indices(target, _call([SMI, "--showproductname"], run))

    def once() -> list:
        perf = _call([SMI, "--showperflevel"], run)
        clocks = _call([SMI, "--showclocks"], run)
        return [parse_state(perf, clocks, i) for i in indices]
    try:
        devices = once()
    except DeviceSuspendedError:
        if not wake or not wake_device(run):
            raise
        devices = once()
    return {"target": target.id, "devices": devices}


def stability(samples, tolerance_pct: float = DEFAULT_TOLERANCE_PCT) -> tuple:
    """(stable, problems) of repeated clock samples against their median."""
    values = [float(s) for s in samples if s is not None]
    if len(values) < 2:
        return False, [f"stability needs at least 2 samples, got {len(values)}"]
    median = sorted(values)[len(values) // 2]
    if median == 0:
        return False, ["median clock is 0 MHz -- the device reported no usable clock"]
    problems = []
    for i, v in enumerate(values):
        dev = abs(v - median) / median * 100.0
        if dev > tolerance_pct:
            problems.append(f"sample {i} = {v:.0f} MHz deviates {dev:.1f}% from the median "
                            f"{median:.0f} MHz (tolerance {tolerance_pct}%)")
    return (not problems), problems


def main(argv: list | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python3.10 -I bin/aec amd.clock_pinning")
    sub = parser.add_subparsers(dest="cmd")
    rec = sub.add_parser("record", help="read the target's perf level and clocks")
    rec.add_argument("target_id")
    for name in ("product", "perf", "clocks"):
        rec.add_argument(f"--{name}", type=Path, default=None,
                         help=f"a captured report to read instead of running rocm-smi")
    rec.add_argument("--targets-dir", type=Path, default=None)
    rec.add_argument("--wake", action="store_true",
                     help="wake a suspended card with rocminfo first (opens HSA on every card)")
    try:
        args = parser.parse_args(argv)
    except SystemExit as e:
        return 2 if e.code else 0
    if args.cmd != "record":
        parser.print_usage(sys.stderr)
        return 2
    try:
        target = targets.load_target(args.target_id, targets_dir=args.targets_dir)
        given = {"--showproductname": args.product, "--showperflevel": args.perf,
                 "--showclocks": args.clocks}
        if any(given.values()) and not all(given.values()):
            print("amd.clock_pinning: pass all of --product, --perf and --clocks, or none",
                  file=sys.stderr)
            return 2
        texts = {k: v.read_text(encoding="utf-8") for k, v in given.items() if v is not None}

        def from_captures(cmd, env):
            if cmd[0] == SMI and cmd[1] in texts:
                return 0, texts[cmd[1]], ""
            return 2, "", f"no capture for {cmd}"
        state = read_state(target, run=from_captures if texts else None, wake=args.wake and not texts)
    except (TargetError, UnrecognisedReportError, OSError, UnicodeDecodeError) as e:
        print(f"amd.clock_pinning: {e}", file=sys.stderr)
        return 2
    except HostProfileError as e:
        print(f"amd.clock_pinning: {e.failure_class} -- {e}", file=sys.stderr)
        return 1
    print(json.dumps(state, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
