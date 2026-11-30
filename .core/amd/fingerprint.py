"""Host fingerprint: the host identity an evidence artifact carries.

Ported from the source's tools/evidence/host.py at 80890ef. `collect()`
returns stable identity only, so two consecutive calls are equal:

    kernel         platform release
    rocm_version   <rocm_root>/.info/version
    gpus           every GPU agent of the unmasked rocminfo report,
                   [{arch, uuid, marketing_name, wave_size}] sorted by
                   (arch, uuid) -- never enumeration order
    cpu_model      the first `model name` of /proc/cpuinfo
    free_disk_gib  free space under disk_path, whole GiB (volatile capacity
                   coarsened so it does not make two runs differ)
    absent         the sources that were not there, sorted: any of
                   "cpu_model", "rocm_version", "rocminfo"
    target         only when a target is given: {id, uuids, mask}, the
                   selection of amd.host_profile.select from the same report

An absent tool or file is recorded as the string "absent" in its field and
named in `absent` -- the source degraded the same way off the lab host -- so a
fingerprint is still written on a host without ROCm. It is never a verified
host: `absent` is empty only when every source was read, and B3's preflight
turns a non-empty `absent` into class env. A source that is present but
unreadable is not absence: rocminfo exiting non-zero raises ToolFailedError,
and a rocminfo report, version file or cpuinfo in a format not recognised
raises UnrecognisedReportError. A target that is requested and not present
raises TargetAbsentError (env), and so does an absent rocminfo when a target
is requested: there is then no device to name.

GPU UUIDs come from rocminfo, the same report the selection reads, rather
than from a second tool whose identifiers would have to be matched to it.

`with_timestamp()` adds `timestamp`, the one field allowed to vary.

CLI:
    python3.10 -I bin/aec amd.fingerprint [--target ID] [--report FILE]
                                  [--targets-dir DIR] [--rocm-root DIR]
prints the fingerprint with a timestamp as JSON. Exit 0; 1 env (target absent
or rocminfo failed); 2 unknown target, unrecognised report, or usage.
"""
from __future__ import annotations

import argparse
import datetime as _dt
import json
import platform
import re
import shutil
import sys
from pathlib import Path
from typing import Callable, Mapping

from amd import host_profile, targets
from amd.host_profile import HostProfileError, ToolAbsentError
from amd.targets import Target, TargetError, UnrecognisedReportError

ABSENT = "absent"
DEFAULT_ROCM_ROOT = Path("/opt/rocm")
DEFAULT_CPUINFO = Path("/proc/cpuinfo")
_GIB = 1 << 30
_VERSION = re.compile(r"^\d+\.\d+\.\d+(?:[-.+][0-9A-Za-z.+-]+)?$")
_MODEL = re.compile(r"^model name\s*:\s*(\S.*?)\s*$", re.MULTILINE)


def rocm_version(rocm_root: Path) -> str | None:
    """The full text of <rocm_root>/.info/version (with its build suffix), None when absent.
    Read through amd.toolchain, the one reader of that file."""
    from amd import toolchain
    try:
        return toolchain.rocm_build(rocm_root)
    except toolchain.ToolchainError as exc:
        raise UnrecognisedReportError(str(exc)) from None


def cpu_model(cpuinfo: Path) -> str | None:
    """The first model name in `cpuinfo`, None when the file is absent."""
    path = Path(cpuinfo)
    if not path.is_file():
        return None
    m = _MODEL.search(path.read_text(encoding="utf-8", errors="replace"))
    if not m:
        raise UnrecognisedReportError(f"{path}: no 'model name' line")
    return m.group(1)


def _gpus(text: str) -> list:
    agents = targets.parse_rocminfo(text)
    gpus = [{"arch": a.name, "uuid": a.uuid, "marketing_name": a.marketing_name or "",
             "wave_size": a.wave_size} for a in agents if a.device_type == "GPU"]
    return sorted(gpus, key=lambda g: (g["arch"], g["uuid"]))


def collect(*, target: Target | None = None, run: Callable | None = None,
            base_env: Mapping[str, str] | None = None, rocm_root: Path = DEFAULT_ROCM_ROOT,
            cpuinfo: Path = DEFAULT_CPUINFO, disk_path: Path | None = None,
            report: str | None = None) -> dict:
    """The stable host identity (no timestamp). See the module docstring."""
    absent: list[str] = []

    if report is None:
        try:
            report = host_profile.read_rocminfo(run, base_env)
        except ToolAbsentError:
            if target is not None:
                raise
            report = None
            absent.append("rocminfo")
    gpus = ABSENT if report is None else _gpus(report)

    version = rocm_version(rocm_root)
    if version is None:
        absent.append("rocm_version")
    model = cpu_model(cpuinfo)
    if model is None:
        absent.append("cpu_model")

    out = {
        "kernel": platform.release() or "unknown",
        "rocm_version": version or ABSENT,
        "gpus": gpus,
        "cpu_model": model or ABSENT,
        "free_disk_gib": int(shutil.disk_usage(disk_path or Path.cwd()).free // _GIB),
        "absent": sorted(absent),
    }
    if target is not None:
        # run and base_env are passed through: a report of None here must never
        # fall back to the live runner.
        sel = host_profile.select(target, report=report, run=run, base_env=base_env)
        out["target"] = {"id": sel["target"], "uuids": sel["uuids"], "mask": sel["mask"]}
    return out


def with_timestamp(fingerprint: dict) -> dict:
    out = dict(fingerprint)
    out["timestamp"] = _dt.datetime.now(_dt.timezone.utc).replace(microsecond=0).isoformat()
    return out


def main(argv: list | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python3.10 -I bin/aec amd.fingerprint")
    parser.add_argument("--target", default=None, help="a target id to record the selection of")
    parser.add_argument("--report", type=Path, default=None,
                        help="an unmasked rocminfo report to read instead of running rocminfo")
    parser.add_argument("--targets-dir", type=Path, default=None)
    parser.add_argument("--rocm-root", type=Path, default=DEFAULT_ROCM_ROOT)
    try:
        args = parser.parse_args(argv)
    except SystemExit as e:
        return 2 if e.code else 0
    try:
        target = None if args.target is None else targets.load_target(args.target, args.targets_dir)
        report = None if args.report is None else args.report.read_text(encoding="utf-8")
        fp = collect(target=target, report=report, rocm_root=args.rocm_root)
    except (TargetError, UnrecognisedReportError, OSError, UnicodeDecodeError) as e:
        print(f"amd.fingerprint: {e}", file=sys.stderr)
        return 2
    except HostProfileError as e:
        print(f"amd.fingerprint: {e.failure_class} -- {e}", file=sys.stderr)
        return 1
    print(json.dumps(with_timestamp(fp), indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
