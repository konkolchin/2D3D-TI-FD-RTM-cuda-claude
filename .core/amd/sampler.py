"""The run wrapper: run a command on the target's device and sample the device
around it, writing telemetry.v1 for the provenance gate (amd.provenance).

    python3.10 -I CORE/bin/aec amd.sampler --target T --out FILE [--interval S] [--targets-dir DIR] -- ARGV...

The target profile's `run_wrapper` names it, and core.loop.adapter_gate (A7)
puts it in front of the adapter run of a gate that touches the device:
["{python}", "-I", "{aec}", "amd.sampler", "--target", "{target}",
"--out", "{telemetry}", "--"]. The project root comes from AEC_PROJECT_ROOT.

What it does, in order:
  1. selects the target's device (amd.host_profile.select, the unmasked
     rocminfo report) and its rocm-smi index (amd.clock_pinning.smi_indices).
     If the target is not on the host the command is NOT run -- it would run
     unmasked or on another card -- and the wrapper exits EXIT_NOT_RUN (125)
     with the telemetry marked unusable;
  2. makes itself a child subreaper (PR_SET_CHILD_SUBREAPER), so a
     descendant whose parent exits (a double fork, a setsid daemon) is
     reparented to the wrapper and stays visible;
  3. takes BASELINE_SAMPLES samples, writes an in-progress telemetry
     (complete false), then runs the command in a FRESH process group of its
     own (pgid = the command's pid; never the group the wrapper inherited, so
     a pipeline sibling such as `| tee` is never the run's nor signalled),
     with ROCR_VISIBLE_DEVICES set to the selection's mask (device_env),
     sampling every --interval seconds while it runs and recording every
     descendant it sees by parentage in /proc (never the wrapper nor its own
     rocm-smi calls) as run_pids;
  4. on EVERY exit path, a normal exit included, cleans the command's group:
     what is left in it is sent SIGTERM (the received signal after an
     interrupt), CLEANUP_WAIT_S later SIGKILL, and recorded as left_over; a
     run with leftovers is not clean (usable false). A descendant alive
     OUTSIDE the group (it called setsid or setpgid) is recorded as escaped
     and makes the telemetry unusable; it is reported, never signalled --
     on a shared host nothing but the command's own group is ever signalled,
     and no pid is ever taken by name or guessed from parentage;
  5. writes the final telemetry.v1 atomically to --out (and the raw sampler
     log beside it, telemetry.samples.txt): target, device, target devices,
     launch_mask, run_pids, left_over, escaped, the window (the command's
     start and end, ISO 8601 UTC), the project's recipe_hash and pins_hash,
     rocm-smi's resolved path and sha256 (tools), usable, complete true, and
     the samples;
  6. exits with the command's exit code untouched (a signal death: 128+N).

EXIT CODES. The command's code passes through. The wrapper's own "could not
run" -- the target absent, bad arguments, no command -- is EXIT_NOT_RUN, 125,
deliberately outside the adapter contract's 0 and 2 (contracts/README.md), so
a caller never reads the wrapper's refusal as the adapter's own "could not
run". A command that itself exits 125 is told apart by the telemetry: the
wrapper's refusal leaves "not run" in unusable_reason.

A sample is `rocm-smi -d <index> --showuse --showmemuse --showmeminfo vram
--showpids`, as Task D1 captured it. Sampling never stops the command: if
rocm-smi fails mid-run, or no project root is given, the command runs to its
end, keeps its exit code, and the telemetry is written with usable false and
the reason -- the provenance verdict is then void, never green.

SIGTERM, SIGINT or SIGHUP to the wrapper is forwarded to the command's group
only; the wrapper waits for the command (KILL_AFTER_S, then SIGKILL to that
group), cleans the group as in 4, writes the telemetry unusable
("interrupted"), and exits 128+N. Sampling runs in a thread of this process,
so no sampling process outlives the wrapper.

THE LIMIT OF A KILLED WRAPPER. SIGKILL to the wrapper cannot be caught: the
command and its group run on unwatched, and the telemetry stays the
in-progress one, complete false. amd.provenance reads a telemetry without
complete true -- or none at all -- as void, never as a short clean run. The
controller's timeout should therefore signal the command's group as well as
the wrapper; the wrapper itself cannot.

Every tool goes through `run(argv, env)` (amd.host_profile's runner shape).
The limit, stated plainly: the run, the adapter and this sampler all execute
as the same user, so an agent that rewrites the telemetry consistently is not
stopped by anything here; see amd.provenance.
"""
from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from amd import clock_pinning, host_profile, provenance, targets
from core import procgroup
from amd.host_profile import HostProfileError
from amd.targets import TargetError, UnrecognisedReportError

DEFAULT_INTERVAL_S = 0.25
BASELINE_SAMPLES = 3
KILL_AFTER_S = 10.0
SAMPLE_ARGS = ("--showuse", "--showmemuse", "--showmeminfo", "vram", "--showpids")
RAW_SUFFIX = ".samples.txt"
EXIT_NOT_RUN = 125   # the wrapper's own could-not-run; never one of the adapter's 0/1/2
CLEANUP_WAIT_S = 2.0


def _now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


# One implementation of the /proc walk, the subreaper and the group signal, shared with
# the bench's clock (core.bench): core.procgroup.
_proc_table = procgroup.proc_table
_descendants = procgroup.descendants
_become_subreaper = procgroup.become_subreaper
_killpg = procgroup.killpg


def _reap() -> None:
    """Reap zombies reparented to the wrapper (it is their subreaper)."""
    while True:
        try:
            pid, _ = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            return
        if pid == 0:
            return


class _Sampler:
    def __init__(self, idx: int, interval: float):
        self.idx, self.interval = idx, interval
        self.raw: list = []
        self.error: str | None = None
        self.own: set = {os.getpid()}
        self.pids: set = set()
        self.escaped: set = set()
        self.cmd_pgid: int | None = None
        self.stop = threading.Event()
        self.lock = threading.Lock()

    def sample(self) -> None:
        argv = ["rocm-smi", "-d", str(self.idx), *SAMPLE_ARGS]
        stamp = _now()
        try:
            proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        except OSError as e:
            raise HostProfileError(f"rocm-smi cannot run: {e}") from None
        with self.lock:
            self.own.add(proc.pid)
        try:
            out, err = proc.communicate(timeout=60)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()
            raise HostProfileError("rocm-smi did not answer within 60 s") from None
        if proc.returncode != 0:
            raise HostProfileError(f"rocm-smi exited {proc.returncode} mid-run: {err.strip()[:200]}")
        with self.lock:
            self.raw.append(f"## sample {stamp}\n{out}")

    def watch(self) -> dict:
        """Record every descendant seen, and the ones outside the command's group."""
        with self.lock:
            desc = _descendants(os.getpid(), _proc_table(), self.own)
            self.pids |= set(desc)
            if self.cmd_pgid is not None:
                self.escaped |= {pid for pid, g in desc.items() if g != self.cmd_pgid}
            return desc

    def loop(self) -> None:
        while not self.stop.is_set():
            self.watch()
            if self.error is None:
                try:
                    self.sample()
                except HostProfileError as e:
                    self.error = str(e)   # the command runs on; the telemetry will say so
            self.watch()
            self.stop.wait(self.interval)


def _project_hashes() -> tuple:
    root = os.environ.get("AEC_PROJECT_ROOT")
    if not root:
        return None, None, "no project root (AEC_PROJECT_ROOT unset): recipe and pins unknown"
    try:
        from core.pins import pins_hash
        from core.project import load_project
        from core.tree import project_recipe_hash
        project = load_project(Path(root))
        return project_recipe_hash(project, Path(root)), pins_hash(Path(root)), None
    except Exception as e:  # noqa: BLE001 - recorded, never raised past the command
        return None, None, f"project at {root} unreadable: {type(e).__name__}: {e}"


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _tools() -> dict:
    """rocm-smi's resolved path and sha256, as preflight records its tools."""
    import hashlib
    import shutil
    path = shutil.which("rocm-smi")
    if path is None:
        return {"rocm-smi": {"path": "unresolved", "sha256": "none"}}
    try:
        digest = "sha256:" + hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except OSError as e:
        digest = f"unreadable: {e}"
    return {"rocm-smi": {"path": path, "sha256": digest}}


def _telemetry(target, selection, idx, raw, run_pids, start, end, recipe, pins, problem, *,
               complete=True, left_over=(), escaped=()) -> dict:
    base = {"schema_version": provenance.TELEMETRY_SCHEMA, "target": target.id,
            "device_uuid": selection["uuids"][0] if selection else "unknown",
            "target_uuids": list(selection["uuids"]) if selection else [],
            "launch_mask": selection["mask"] if selection else None,
            "run_pids": sorted(run_pids), "usable": False, "window": {"start": start, "end": end},
            "samples": []}
    doc = dict(base)
    if raw and selection is not None:
        try:
            doc = provenance.telemetry_from_samples(
                "".join(raw), gpu=idx, target=target.id, device_uuid=selection["uuids"][0],
                target_uuids=selection["uuids"], start=start, end=end, run_pids=run_pids,
                launch_mask=selection["mask"], complete=complete)
        except (UnrecognisedReportError, provenance.TelemetryError) as e:
            doc = dict(base)
            problem = problem or f"the sampler's rocm-smi output is not recognised: {e}"
    if problem:
        doc["usable"] = False
        doc["unusable_reason"] = problem
    doc["recipe_hash"] = recipe
    doc["pins_hash"] = pins
    doc["complete"] = complete
    doc["left_over"] = sorted(left_over)
    doc["escaped"] = sorted(escaped)
    doc["tools"] = _tools()
    return doc


def wrap(target_id: str, out: Path, argv: list, *, interval: float = DEFAULT_INTERVAL_S,
         targets_dir=None, run=None) -> int:
    """Run `argv` under the target's mask, sampling around it. Returns the exit code."""
    out = Path(out)
    start = end = _now()
    recipe, pins, problem = _project_hashes()
    selection = idx = None
    try:
        target = targets.load_target(target_id, targets_dir=targets_dir)
    except TargetError as e:
        print(f"amd.sampler: {e}", file=sys.stderr)
        return EXIT_NOT_RUN
    try:
        selection = host_profile.select(target, run=run)
        product = clock_pinning._call(["rocm-smi", "--showproductname"], run)
        idx = clock_pinning.smi_indices(target, product)[0]
    except (HostProfileError, UnrecognisedReportError) as e:
        doc = _telemetry(target, selection, idx, [], set(), start, end, recipe, pins,
                         f"not run: the target's device could not be selected: {e}")
        _atomic_write(out, json.dumps(doc, indent=2, sort_keys=True) + "\n")
        print(f"amd.sampler: {e}; the command was not run", file=sys.stderr)
        return EXIT_NOT_RUN

    _become_subreaper()
    smp = _Sampler(idx, interval)
    for _ in range(BASELINE_SAMPLES):
        try:
            smp.sample()
        except HostProfileError as e:
            smp.error = str(e)
            break
        time.sleep(interval)

    received: list = []
    child = None

    def forward(signum, frame):
        received.append(signum)
        if child is not None:
            _killpg(child.pid, signum)
    old = {s_: signal.signal(s_, forward) for s_ in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)}

    start = _now()
    # In progress: a wrapper killed by SIGKILL leaves this, complete false -- void.
    _atomic_write(out, json.dumps(_telemetry(target, selection, idx, [], set(), start, start, recipe, pins,
                                             "in progress: the wrapper has not finished", complete=False),
                                  indent=2, sort_keys=True) + "\n")
    # A FRESH process group for the command: never the one the wrapper inherited.
    child = subprocess.Popen(list(argv), env=host_profile.device_env(selection), preexec_fn=os.setpgrp)
    smp.cmd_pgid = child.pid
    thread = threading.Thread(target=smp.loop, daemon=True)
    thread.start()
    deadline = None
    while True:
        try:
            code = child.wait(timeout=0.2)
            break
        except subprocess.TimeoutExpired:
            if received and deadline is None:
                deadline = time.monotonic() + KILL_AFTER_S
            if deadline is not None and time.monotonic() > deadline:
                _killpg(child.pid, signal.SIGKILL)
    end = _now()
    smp.stop.set()
    thread.join(timeout=70)

    # Clean the command's own group on EVERY exit path; record what was left.
    desc = smp.watch()
    left = sorted(pid for pid, g in desc.items() if g == child.pid)
    if left:
        _killpg(child.pid, received[0] if received else signal.SIGTERM)
        stop_by = time.monotonic() + CLEANUP_WAIT_S
        while time.monotonic() < stop_by and any(g == child.pid for g in
                                                 _descendants(os.getpid(), _proc_table(), smp.own).values()):
            _reap()
            time.sleep(0.05)
        _killpg(child.pid, signal.SIGKILL)
    _reap()
    # Escapes: descendants alive OUTSIDE the command's group -- reported, never signalled.
    escaped = sorted(pid for pid, g in _descendants(os.getpid(), _proc_table(), smp.own).items()
                     if g != child.pid)
    for s_, h in old.items():
        signal.signal(s_, h)

    reasons = [r for r in (problem, smp.error and f"rocm-smi failed during the run: {smp.error}",
                           received and f"interrupted by signal {received[0]}",
                           left and f"processes left in the command's group at its exit: {left}",
                           escaped and f"descendants escaped the command's group: {escaped}") if r]
    doc = _telemetry(target, selection, idx, smp.raw, smp.pids, start, end, recipe, pins,
                     "; ".join(reasons) or None, complete=True, left_over=left, escaped=escaped)
    _atomic_write(out, json.dumps(doc, indent=2, sort_keys=True) + "\n")
    _atomic_write(out.with_name(out.stem + RAW_SUFFIX), "".join(smp.raw))
    if received:
        return 128 + received[0]
    return 128 - code if code < 0 else code


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if "--" not in argv:
        print("usage: python3.10 -I CORE/bin/aec amd.sampler --target T --out FILE [--interval S] -- ARGV...",
              file=sys.stderr)
        return EXIT_NOT_RUN
    cut = argv.index("--")
    parser = argparse.ArgumentParser(prog="python3.10 -I CORE/bin/aec amd.sampler")
    parser.add_argument("--target", required=True)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--interval", type=float, default=DEFAULT_INTERVAL_S)
    parser.add_argument("--targets-dir", type=Path, default=None)
    try:
        args = parser.parse_args(argv[:cut])
    except SystemExit:
        return EXIT_NOT_RUN
    command = argv[cut + 1:]
    if not command:
        print("amd.sampler: no command after --", file=sys.stderr)
        return EXIT_NOT_RUN
    return wrap(args.target, args.out, command, interval=args.interval, targets_dir=args.targets_dir)


if __name__ == "__main__":
    sys.exit(main())
