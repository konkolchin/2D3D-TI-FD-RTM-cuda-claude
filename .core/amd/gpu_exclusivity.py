"""Who holds the card: nothing unexpected may share it during a measurement.

Ported from the source's tools/gpu_exclusivity.py at 80890ef. A measurement
taken on a shared device is not slow, it is wrong, and it reads as plausible
afterwards. So the question is narrow: not "is any process on the GPU?" -- the
system under test holds it by right -- but "is anything the caller did not
name on it?". The caller passes the pids that belong; every other holder is
reported, and an agent's inference server (ollama, llama.cpp, vLLM, ...) is
reported as such, because on a host the agent shares with the work it is the
likeliest co-tenant.

The core reports who holds the card and stops there. Nothing here stops,
signals or renices a process, whoever owns it; the source's gpu_stop is not
ported.

Occupancy is read from `rocm-smi --showpids` (KFD processes), which lists a
process even at 0% utilisation: resident still means reserved memory and work
that may wake inside the window. An idle card prints "No KFD PIDs currently
running" under the "KFD Processes" banner and parses as no process. A report
that is neither, or that carries the busy marker "KFD process information:"
with no row that parses (a row format change), raises
amd.targets.UnrecognisedReportError: an unreadable report is never an idle
card.

`check()` returns {exclusive, class, allowed_pids, processes, problems}; class
is "env" when another process holds the card, "none" otherwise. The live call
goes through `run(argv, env) -> (code, stdout, stderr)`; a missing rocm-smi
raises ToolAbsentError and a non-zero exit ToolFailedError (both env).

CLI:
    python3.10 -I bin/aec amd.gpu_exclusivity [--allow-pid N]... [--report FILE] [--json]
Exit 0 exclusive to the allowed pids, 1 env (held by another, or rocm-smi
failed), 2 unreadable report or usage.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, Mapping

from amd.host_profile import HostProfileError, ToolAbsentError, ToolFailedError, did_not_run, runner_failed, tool_missing
from amd.targets import UnrecognisedReportError

TIMEOUT_S = 60.0
# Process names that mean an inference server is on the card, matched
# case-insensitively as regular expressions: the executable is often a wrapper
# or a versioned binary.
INFERENCE_MARKERS = (
    "ollama", "llama", "llamacpp", "vllm", "sglang", "tgi", "text-generation",
    "koboldcpp", "exllama", "lmstudio", "triton", "python3.*torch",
)
# A data row: PID, name, GPU count, VRAM bytes, then more columns.
_ROW = re.compile(r"^\s*(\d+)\s+(\S[^\t]*?)\s*\t+\s*(\d+)\s*\t+\s*(\d+)\b")
_PID_LED = re.compile(r"^\s*\d+\s")
_SECTION = "KFD Processes"
_BUSY_MARKER = "KFD process information"
_IDLE_MARKER = "No KFD PIDs currently running"

Run = Callable[[list, Mapping[str, str]], tuple]


@dataclass(frozen=True)
class KfdProcess:
    pid: int
    name: str
    gpus: int
    vram_bytes: int

    @property
    def is_inference(self) -> bool:
        low = self.name.lower()
        return any(re.search(m, low) for m in INFERENCE_MARKERS)


def _run(argv: list, env: Mapping[str, str]) -> tuple:
    proc = subprocess.run(list(argv), capture_output=True, text=True, env=dict(env),
                          timeout=TIMEOUT_S)
    return proc.returncode, proc.stdout, proc.stderr


def read_showpids(run: Run | None = None) -> str:
    """stdout of `rocm-smi --showpids`. Raises ToolAbsentError / ToolFailedError."""
    argv = ["rocm-smi", "--showpids"]
    try:
        code, out, err = (run or _run)(argv, dict(os.environ))
    except FileNotFoundError as e:
        if tool_missing(e, argv):
            raise ToolAbsentError("rocm-smi is not on PATH") from None
        raise runner_failed(argv, e) from None
    except (OSError, subprocess.SubprocessError) as e:
        if did_not_run(e, argv):
            raise ToolFailedError(f"rocm-smi cannot run: {e}") from None
        raise runner_failed(argv, e) from None
    if code != 0:
        raise ToolFailedError(f"rocm-smi --showpids exited {code}: {str(err).strip()[:200]}")
    return out


def kfd_processes(text: str) -> list:
    """The KFD process rows of a `rocm-smi --showpids` report.

    An idle card has the banner and no busy marker, so no row parses and []
    is returned. Raises UnrecognisedReportError when the text is not a KFD
    listing, or carries the busy marker with no row that parses.
    """
    if _SECTION not in text and _BUSY_MARKER not in text:
        raise UnrecognisedReportError(
            f"neither {_SECTION!r} nor {_BUSY_MARKER!r} in the report: not a KFD listing, "
            f"so it is not read as an idle card (an idle one says {_IDLE_MARKER!r})")
    out = []
    for line in text.splitlines():
        # Only a line led by a pid is a row, and every such line must parse:
        # skipping one would read a held card as freer than it is. The header
        # ("PID ... PROCESS NAME ...") and the busy marker are not pid-led, so
        # no name a process carries can make its row look like either.
        if not _PID_LED.match(line):
            continue
        m = _ROW.match(line)
        if not m:
            raise UnrecognisedReportError(
                f"a process row does not parse: {line.strip()[:120]!r}; the row format has "
                f"changed, and a holder is never dropped from the report")
        out.append(KfdProcess(pid=int(m.group(1)), name=m.group(2).strip(),
                              gpus=int(m.group(3)), vram_bytes=int(m.group(4))))
    if not out and _BUSY_MARKER in text:
        raise UnrecognisedReportError(
            f"{_BUSY_MARKER!r} is present but no process row parses: the row format has "
            f"changed, and a busy card is not reported as idle")
    return out


def assess(procs: Iterable, allowed: set) -> tuple:
    """(exclusive, problems). An inference holder is named as such."""
    problems = []
    for p in sorted(procs, key=lambda x: x.pid):
        if p.pid in allowed:
            continue
        kind = "agent inference on the card" if p.is_inference else "competing process"
        problems.append(f"{kind}: pid {p.pid} ({p.name}) holds {p.vram_bytes} bytes of VRAM "
                        f"across {p.gpus} GPU(s)")
    return (not problems), problems


def check(*, allowed: Iterable[int] = (), report: str | None = None,
          run: Run | None = None) -> dict:
    """Who holds the card, against the allowed pids. See the module docstring."""
    allow = set(allowed)
    procs = kfd_processes(read_showpids(run) if report is None else report)
    exclusive, problems = assess(procs, allow)
    return {
        "exclusive": exclusive,
        "class": "none" if exclusive else "env",
        "allowed_pids": sorted(allow),
        "processes": [{"pid": p.pid, "name": p.name, "gpus": p.gpus, "vram_bytes": p.vram_bytes,
                       "inference": p.is_inference} for p in procs],
        "problems": problems,
    }


def main(argv: list | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python3.10 -I bin/aec amd.gpu_exclusivity")
    parser.add_argument("--allow-pid", action="append", default=[], type=int, dest="allow",
                        help="a pid that holds the card by right; repeatable")
    parser.add_argument("--report", type=Path, default=None,
                        help="a captured `rocm-smi --showpids` report to read instead")
    parser.add_argument("--json", action="store_true")
    try:
        args = parser.parse_args(argv)
    except SystemExit as e:
        return 2 if e.code else 0
    try:
        report = None if args.report is None else args.report.read_text(encoding="utf-8")
        rep = check(allowed=args.allow, report=report)
    except (UnrecognisedReportError, OSError, UnicodeDecodeError) as e:
        print(f"amd.gpu_exclusivity: cannot read occupancy -- {e}", file=sys.stderr)
        return 2
    except HostProfileError as e:
        print(f"amd.gpu_exclusivity: {e.failure_class} -- {e}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(rep, indent=2, sort_keys=True))
    if not rep["exclusive"]:
        print("amd.gpu_exclusivity: env -- the card is not exclusive", file=sys.stderr)
        for p in rep["problems"]:
            print(f"  {p}", file=sys.stderr)
        return 1
    if not args.json:
        print(f"amd.gpu_exclusivity: ok -- exclusive to {len(rep['allowed_pids'])} allowed pid(s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
