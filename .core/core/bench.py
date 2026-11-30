"""The bench: time the target computation, and compare two timings honestly.

A port is timed by running the reference adapter's `run` verb -- the target
computation on the frozen reference case -- K times. The TIME IS THE CORE'S:
a monotonic clock from the start of the adapter, which runs in a session of
its own, until that WHOLE SESSION has exited: the program has ended and its
result is on disk (the owner's definition). Never until --out first appears,
which the adapter controls. A descendant that escapes the session is reported
and voids the repeat; it is never signalled. The adapter may also report a
solver-only time (`solver_seconds`); it is kept, labelled `adapter_claim`,
and is never the measure.

    run_bench(command, cwd, env, out_dir, repeats, judge, holders, timeout, wrap=None, witness=None)
        K >= 4 repeats (the first apart, 3 later runs for a comparison). Each
        repeat's result is judged (`judge(doc)` returns the problems; empty is
        green): one wrong or missing result fails the bench, class port, naming
        the repeat -- a fast wrong answer is not a measurement. `holders()` is
        sampled before, during and after every repeat; another holder of the
        card makes the bench void, class env. `wrap(i)` is the prefix repeat i
        runs under, and `witness(i)` whether the device did that repeat's work;
        anything but a pass voids the bench. The summary keeps the FIRST run
        apart and gives n, min, median, max and spread of the LATER runs; the
        measure is their median.

    compare(a, b) -> (text, exit code)
        Two bench artifacts, A and B (say the raw port and the optimised one).
        Refused (exit 2) unless both are valid evidence of gate bench, status
        pass, with the same target, device UUID, input hash and frozen
        reference (sums_sha256); a refusal names a side whose target its
        project does not declare. Prints both distributions, the ratio of
        medians B/A and the spreads beside it, and says in words when the
        difference lies inside the larger spread. With fewer than 3 later runs
        a side it claims neither faster nor slower: the sets are too small.
        "faster" and "slower" are never printed without the numbers, and a
        ratio is printed with six significant digits, so a regression is
        never rounded away.

    reference_not_ready(artifacts, target, recipe_hash) -> str | None
        Why the bench may not run: the target's reference cell is not green
        and current for this recipe (core.verdict decides both).

CLI:

    python3.10 -I CORE/bin/aec core.bench compare A.json B.json
    python3.10 -I CORE/bin/aec core.bench --gate bench --target T --root R [--targets-dir D] [--gpu-approved]

compare: exit 0 compared, 2 refused or unreadable.

The gate touches the device (TOUCHES_DEVICE). ONE --gpu-approved covers the
whole set of K runs on the card; without it nothing runs, and the stop
message states "this is K runs of the reference case on <device>, about
<estimate>", so the human approves the set knowing its size. Every repeat
runs under the target's run_wrapper with its own telemetry, judged by the
target layer's repeat_provenance: the timing is bound to evidence that the
device did the work. What that cannot see -- a port that uses the GPU for
something and still returns the frozen answer -- is the selftest's
out_of_tolerance case and the remote reproduction's to catch.
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import signal
import os
import statistics
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Callable

GATE = "bench"
GATE_CPU = "bench_cpu_reference"  # the CPU reference's timing: the reference adapter's run-cpu, no card
CPU_VERB = "run-cpu"
TOUCHES_DEVICE = True
DEFAULT_REPEATS = 5
MIN_REPEATS = 4  # the first is kept apart; a comparison needs MIN_LATER later runs a side
MIN_LATER = 3
POLL_SECONDS = 0.005
HOLDER_INTERVAL = 0.5
CLAIM_KEYS = ("solver_seconds",)
# Before every repeat after the first: the card's busy counter still reads the previous repeat's
# work for about a second after it ends (r213: 2-11 % at 0.7 s on the development card, against the 5 % busy-
# baseline bound). The wait only lets the run's own tail decay; the next baseline is judged as before.
SETTLE_SECONDS = 2.0
LAST_PID = "/proc/sys/kernel/ns_last_pid"


class BenchError(ValueError):
    """A bench cannot be run or compared as asked."""


class OwnPids:
    """Every pid the bench saw descending from it, kept for the whole bench.

    The card's process list (rocm-smi --showpids) is read later than a short process lives: the
    wrapper's rocminfo opens the card for a fraction of a second, and a finished repeat's process
    stays listed for a moment after /proc has dropped it (r213). Such a pid was seen here, by
    time_run's scan every POLL_SECONDS, and is the run's own; any other holder stays foreign.

    Pid reuse is ruled out this way. A pid is never reused while its process lives, and the
    kernel hands pids out cyclically: the next one is the first free id above the counter
    (ns_last_pid), wrapping to the bottom only at pid_max. The counter is read BEFORE each /proc
    scan (`mark`), and a pid p is kept with the highest such mark that was >= p while p was seen
    alive. After that, a new process can get p only if the counter comes back to p, which takes
    a wrap. Every read of the counter (each scan, each holder sample) checks that it never went
    DOWN. Once it does, or cannot be read, `trusted` is false for the rest of the bench and no
    holder is excused: every listed pid is foreign again (strict, never lenient). A pid seen
    only with a mark below it (allocated before an earlier wrap) is never excused.
    What is left is a full wrap between two reads of the counter, with no decrease seen. That
    needs pid_max (4 194 304 here) forks inside one gap. The gaps are POLL_SECONDS during a run,
    HOLDER_INTERVAL between samples, and the settle plus a witness between repeats.
    Pid namespaces: the counter and /proc are this process's own namespace, while the card's
    list names pids of the host's. Inside a nested pid namespace (NSpid in /proc/self/status has
    more than one id) the two do not compare, so the record is never trusted there. A jail that
    mounts a procfs of its own shows one id and is not told apart. foreign_holders, which reads
    the same /proc, already rests on the same assumption: the bench runs in the host's namespace.
    """

    def __init__(self, last_pid: Callable[[], int | None] | None = None,
                 host_ns: Callable[[], bool] | None = None):
        self._read = last_pid or _last_pid
        self._lock = threading.Lock()
        self.pids: dict = {}  # pid -> the highest counter mark, read before a scan that saw it alive
        self._last = self._read()
        self.trusted = self._last is not None and (host_ns or _in_host_pid_ns)()

    def mark(self) -> int | None:
        """Read the pid counter; a wrap (it went down) or an unreadable counter ends the trust. The
        read is under the lock with the comparison: two marks racing (the scan thread and a holder
        sample) would otherwise compare an earlier read after a later one and end the trust for
        nothing (review 15, 7 of 40 trials)."""
        with self._lock:
            now = self._read()
            if now is None or self._last is None or now < self._last:
                self.trusted = False
            if now is not None:
                self._last = now
        return now

    def note(self, pids, mark: int | None) -> None:
        """`pids` were seen alive by a scan that began after `mark` was read."""
        if mark is None:
            return
        with self._lock:
            for pid in pids:
                if mark > self.pids.get(pid, -1):
                    self.pids[pid] = mark

    def excuses(self, pid) -> bool:
        """True iff `pid` is the run's own by this record, judged after a fresh read of the counter."""
        self.mark()
        with self._lock:
            return self.trusted and pid in self.pids and pid <= self.pids[pid]


def _last_pid() -> int | None:
    try:
        with open(LAST_PID, "rb") as fh:
            return int(fh.read().strip())
    except (OSError, ValueError):
        return None


def _in_host_pid_ns(status: str = "/proc/self/status") -> bool:
    """True iff `status` shows this process in the host's pid namespace: exactly one NSpid id. More
    than one (a nested namespace), no NSpid line or an unreadable file are all False."""
    try:
        with open(status, encoding="ascii", errors="replace") as fh:
            for line in fh:
                if line.startswith("NSpid:"):
                    return len(line.split()) == 2
    except OSError:
        return False
    return False


# --- one timed run -----------------------------------------------------------------

def time_run(argv: list[str], *, cwd: Path, env: dict, out: Path, timeout: float,
             clock: Callable[[], float] = time.monotonic, own: OwnPids | None = None) -> dict:
    """Run `argv` in a session of its own; seconds from its start until that WHOLE session has exited.

    `own`, when given, is told every pid this scan sees descending from this process (OwnPids):
    the bench's holder sampler reads the card's list later than a short process lives.

    Never until `out` first exists: the adapter controls that (it can open --out at once and
    write it later, or write it early and compute on). The program has ended and its result
    is on disk -- the owner's definition. This process is made a child subreaper, so a
    descendant that leaves the session (setsid, a double fork) stays visible: it is recorded
    as escaped, never waited for and never signalled. stderr goes to a file, so nothing
    waits on a pipe a fork still holds; the wait for the session is explicit.
    """
    import tempfile

    from core import adapters, procgroup

    out = Path(out)
    out.unlink(missing_ok=True)  # a stale result is never this run's
    procgroup.become_subreaper()
    me = os.getpid()
    with tempfile.TemporaryFile() as err:
        start, started = clock(), time.monotonic()
        proc = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=err, start_new_session=True)
        sid = proc.pid  # start_new_session: the child leads a new session and group
        adapters.OWN_GROUPS.add(sid)
        escaped: set[int] = set()
        timed_out = False
        empty_scans = 0
        try:
            while True:
                # The leader's exit is read BEFORE the scan: every process it forked exists before
                # the scan starts. A scan is not atomic (a child forked by a member while /proc is
                # listed can be missed), so the session is empty only after two such scans in a row.
                exited = proc.poll() is not None
                mark = own.mark() if own is not None else None  # before the scan: see OwnPids
                table = procgroup.proc_table()
                ours = procgroup.descendants(me, table, field=2)
                if own is not None:
                    own.note(ours, mark)
                # Left the session, alive, ours by parentage and not this process's own session
                # (a holder probe the sampler thread runs is in ours): escaped.
                escaped.update(pid for pid, s_ in ours.items() if s_ not in (sid, table.get(me, (0, 0, 0))[2]))
                procgroup.reap_children(lambda pid, pgid, s_: s_ == sid and pid != proc.pid)
                # The session is alive while any live process carries its id, whatever its parent
                # (a zombie parent breaks the parentage chain; the session id does not).
                if exited and not any(rec[2] == sid for rec in table.values()):
                    empty_scans += 1
                    if empty_scans >= 2:
                        break
                    continue
                empty_scans = 0
                if time.monotonic() - started > timeout:  # the deadline is real time, whatever clock measures
                    timed_out = True
                    for sig, wait in ((15, 5.0), (9, 5.0)):
                        procgroup.killpg(sid, sig)  # the session this call started: its group
                        stop = time.monotonic() + wait
                        while time.monotonic() < stop and (proc.poll() is None or any(
                                rec[2] == sid for rec in procgroup.proc_table().values())):
                            procgroup.reap_children(lambda pid, pgid, s_: s_ == sid and pid != proc.pid)
                            time.sleep(0.05)
                    proc.poll()
                    break
                time.sleep(POLL_SECONDS)
            ended = clock()
        finally:
            adapters.OWN_GROUPS.discard(sid)
        err.seek(0)
        stderr = err.read()[-4000:].decode(errors="replace")
    if timed_out:
        return {"seconds": None, "returncode": None, "timed_out": True, "stderr": stderr,
                "escaped": sorted(escaped)}
    return {"seconds": ended - start if out.exists() else None, "returncode": proc.returncode,
            "timed_out": False, "stderr": stderr, "escaped": sorted(escaped)}


def _holder_pid(holder) -> int | None:
    """The pid a holder entry names: an int, or a provider's {"pid": int, ...}; None otherwise."""
    if isinstance(holder, dict):
        holder = holder.get("pid")
    if isinstance(holder, int) and not isinstance(holder, bool):
        return holder
    return None


def _recordable(holder) -> tuple:
    """(key, entry): one holder entry as the record keeps it, and its identity there.

    The provider gives dicts, which a set cannot hold (r213: the TypeError that voided the development card's
    first bench). An entry is kept as it is when it is JSON (the bench record is), else as its repr.
    """
    try:
        return json.dumps(holder, sort_keys=True, allow_nan=False), holder
    except (TypeError, ValueError):
        entry = repr(holder)
        return json.dumps(entry), entry


class _Sampler:
    """Samples holders() in the background while a repeat runs.

    An entry naming a pid in `own` (OwnPids) is the run's own and not another holder; every other
    entry is recorded whole. A probe that raises is recorded with its message, never read as "alone".
    """

    def __init__(self, holders: Callable[[], list], own: OwnPids | None = None):
        self.holders, self.own, self._stop = holders, own, threading.Event()
        self._seen: dict = {}
        self._lock = threading.Lock()
        self._thread = threading.Thread(target=self._loop, daemon=True)

    @property
    def seen(self) -> list:
        with self._lock:
            return list(self._seen.values())

    def _add(self, holder) -> None:
        key, entry = _recordable(holder)
        with self._lock:
            self._seen.setdefault(key, entry)

    def _sample(self) -> None:
        try:
            found = list(self.holders() or [])
        except Exception as exc:  # noqa: BLE001 - an unknown state is recorded, never read as "alone"
            self._add(f"unknown: {type(exc).__name__}: {str(exc)[:200]}")
            return
        for holder in found:
            pid = _holder_pid(holder)
            if pid is None or self.own is None or not self.own.excuses(pid):
                self._add(holder)

    def _loop(self) -> None:
        while not self._stop.wait(HOLDER_INTERVAL):
            self._sample()

    def __enter__(self):
        self._sample()
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self._stop.set()
        self._thread.join()
        self._sample()


# --- the bench -----------------------------------------------------------------------

def _stats(values: list[float]) -> dict:
    if not values:
        return {"n": 0}
    lo, hi, med = min(values), max(values), statistics.median(values)
    return {"n": len(values), "min": lo, "median": med, "max": hi, "spread": hi - lo,
            "spread_rel": (hi - lo) / med if med else None}


def summarize(seconds: list[float]) -> dict:
    """The first run apart; the later runs' distribution is the measure."""
    return {"first": seconds[0] if seconds else None, "later": _stats(seconds[1:]), "all": _stats(seconds),
            "measure": "later.median", "unit": "s"}


def run_bench(*, command: list[str], cwd: Path, env: dict, out_dir: Path, repeats: int,
              judge: Callable[[dict], list[str]], holders: Callable[[], list], timeout: float,
              wrap: Callable[[int], list[str]] | None = None,
              witness: Callable[[int], dict] | None = None,
              clock: Callable[[], float] = time.monotonic, settle: float | None = None,
              sleep: Callable[[float], None] = time.sleep, own: OwnPids | None = None) -> dict:
    """Time `command` K times and judge every repeat.

    wrap(i)    the prefix repeat i runs under (the target's run_wrapper with its own telemetry);
    witness(i) after repeat i: {status, class, reasons}, whether the device did the work
               (the target layer's provenance of that repeat's telemetry). Anything but a pass
               voids the measurement.
    settle     seconds waited before every repeat after the first (None: SETTLE_SECONDS), so the
               card's busy counter no longer reads the previous repeat when the next one's
               baseline is taken.
    own        the bench-wide record of its own pids (OwnPids; one is made when not given). A card
               holder it names is this bench's own process, listed after it left /proc, and is
               no other holder. Every other holder, an unreadable list included, still voids.
    A process that escaped in an earlier repeat (or was alive before the bench began) and is still
    alive in a later one voids that one too, named as left over from where it came, not as a new escape.
    A wrong or missing result fails the bench (class port). A repeat with other holders of
    the card, a descendant that escaped the adapter's session, or no witnessed device work
    voids it: such a timing is not a measurement.
    """
    if repeats < MIN_REPEATS:
        raise BenchError(f"a bench needs at least {MIN_REPEATS} repeats (the first is kept apart and a "
                         f"comparison needs {MIN_LATER} later runs), not {repeats}")
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    # The project's bytecode is never read or written by a timed run (r157's return, core.adapters).
    from core.adapters import fresh_pycache, isolate_bytecode
    cache = fresh_pycache()  # outside the project, one per bench, removed when it ends
    try:
        return _run_bench(command=list(command), cwd=cwd, env=dict(env), out_dir=out_dir, repeats=repeats,
                          judge=judge, holders=holders, timeout=timeout, wrap=wrap, witness=witness,
                          clock=clock, cache=cache, settle=SETTLE_SECONDS if settle is None else settle,
                          sleep=sleep, own=own if own is not None else OwnPids())
    finally:
        shutil.rmtree(cache, ignore_errors=True)


def _run_bench(*, command, cwd, env, out_dir, repeats, judge, holders, timeout, wrap, witness, clock,
               cache, settle, sleep, own) -> dict:
    from core.adapters import EXIT_COULD_NOT_RUN, isolate_bytecode
    command, env = isolate_bytecode(command, env, cache)
    runs, problems, voids, void_classes = [], [], [], set()
    # pid -> the repeat it first escaped in; 0 for a descendant alive before this bench began (an
    # earlier bench of the same process): never counted as an escape of the repeat it is seen in.
    from core import procgroup
    escaped_in: dict = dict.fromkeys(procgroup.descendants(os.getpid(), procgroup.proc_table(), field=2), 0)
    for i in range(1, repeats + 1):
        if i > 1 and settle > 0:
            sleep(settle)
        out = out_dir / f"result-{i}.json"
        prefix = list(wrap(i)) if wrap else []
        with _Sampler(holders, own) as sampler:
            timed = time_run([*prefix, *command, "--out", str(out)], cwd=cwd, env=env, out=out, timeout=timeout,
                             clock=clock, own=own)
        left_over = sorted(p for p in timed["escaped"] if escaped_in.get(p, i) < i)
        fresh = [p for p in timed["escaped"] if p not in left_over]
        for pid in fresh:
            escaped_in.setdefault(pid, i)
        timed = {**timed, "escaped": fresh}
        run = {"repeat": i, "seconds": timed["seconds"], "returncode": timed["returncode"],
               "other_holders": sorted(sampler.seen, key=str), "escaped": fresh}
        if left_over:
            run["left_over"] = {str(p): escaped_in[p] for p in left_over}
        doc = None
        if timed["timed_out"]:
            problems.append(f"repeat {i}: timed out after {timeout} s")
        elif timed["returncode"] == 1 and _env_cause({**timed, "escaped": fresh + left_over}, run) is not None:
            # An exit 1 the ENVIRONMENT caused (core.run_env: no device, the card lost, another holder
            # in THIS repeat, escaped processes): void, env -- never the port's, whatever other repeats say.
            voids.append(f"repeat {i}: the run exited 1 because of its environment "
                         f"({_env_cause({**timed, 'escaped': fresh + left_over}, run)})")
            void_classes.add("env")
        elif timed["returncode"] == 1:
            # The run adapter's exit 1: the target computation STARTED and failed (a crash, an abort, a
            # runtime error) -- the port's result, so the bench fails as port and keeps no timing; its
            # error lines, the project's path shown as <project>, say what failed.
            from core.classify.run import first_errors
            # the same names as the gates' (adapter_gate.names_of): the project, and the home directory
            said = first_errors(timed.get("stderr") or "", limit=3,
                                names={str(Path(cwd).resolve()): "<project>", os.path.expanduser("~"): "~"})
            problems.append(f"repeat {i}: the target computation started and failed (exit 1)"
                            + (": " + " | ".join(said) if said else ""))
        elif timed["returncode"] == EXIT_COULD_NOT_RUN:
            # The contract's exit 2: the adapter COULD NOT RUN (a missing tool, a bad argument, a
            # broken install) -- the computation never started, so it says nothing of the port.
            # Void, harness; its stderr's error lines say why (r215).
            from core.classify.run import first_errors
            said = first_errors(timed.get("stderr") or "", limit=3,
                                names={str(Path(cwd).resolve()): "<project>", os.path.expanduser("~"): "~"})
            voids.append(f"repeat {i}: the adapter could not run (exit 2)"
                         + (": " + " | ".join(said) if said else ""))
            void_classes.add("harness")
        elif (died := _signal_of(timed["returncode"], wrapped=bool(prefix))) in ENV_SIGNALS:
            # Killed from OUTSIDE (SIGKILL: the OOM killer or a person; SIGTERM, SIGHUP: a shutdown, a
            # closed session): no patch fixes that. Void, env, the signal named (review 16 F1); under
            # the run_wrapper the death arrives as exit 128+N (review 16 F7).
            voids.append(f"repeat {i}: the adapter was killed by {_signal_name(died)}"
                         f"{_via_wrapper(timed['returncode'])} from outside the run (the OOM killer, a person "
                         f"or a shutdown)")
            void_classes.add("env")
        elif died is not None:
            # A signal the run raised on itself (SIGSEGV, SIGABRT, SIGBUS, SIGFPE, ...): the port's.
            problems.append(f"repeat {i}: the adapter died of {_signal_name(died)}"
                            f"{_via_wrapper(timed['returncode'])} (the computation crashed)")
        elif timed["returncode"] != 0:
            problems.append(f"repeat {i}: the adapter exited {timed['returncode']}")
        elif timed["seconds"] is None or not out.is_file():
            gone = (f" (descendants escaped the adapter's session: pids {timed['escaped']}; a result they "
                    f"write is not this run's)" if timed["escaped"] else "")
            problems.append(f"repeat {i}: no result document{gone}")
        else:
            try:
                doc = json.loads(out.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                problems.append(f"repeat {i}: the result is not JSON")
        if doc is not None:
            wrong = judge(doc) if isinstance(doc, dict) else ["the result is not a JSON object"]
            run["result_ok"] = not wrong
            problems += [f"repeat {i}: {p}" for p in wrong]
            claim = {k: doc[k] for k in CLAIM_KEYS if isinstance(doc, dict) and k in doc}
            if claim:
                run["adapter_claim"] = claim
        else:
            run["result_ok"] = False
        if run["other_holders"]:
            voids.append(f"repeat {i}: the card had other holders")
            void_classes.add("env")
        if timed["escaped"]:
            voids.append(f"repeat {i}: descendants escaped the adapter's session (pids {timed['escaped']}); "
                         f"reported, not signalled")
            void_classes.add("env")
        if left_over:
            voids.append(f"repeat {i}: processes that escaped in an earlier repeat were still alive in it "
                         + ", ".join(f"pid {p} ({_since(escaped_in[p])})" for p in left_over))
            void_classes.add("env")
        if witness is not None:
            try:
                seen = witness(i) or {}
            except Exception as exc:  # noqa: BLE001 - an unknown witness is no witness
                seen = {"status": "void", "class": "harness", "reasons": [f"the witness failed: {type(exc).__name__}"]}
            run["device_work"] = seen
            if seen.get("status") != "pass":
                reasons = "; ".join(map(str, seen.get("reasons") or ["no reason given"]))
                voids.append(f"repeat {i}: the device did not witness the work ({seen.get('status')}): {reasons}")
                void_classes.add(seen.get("class") if seen.get("class") in ("env", "harness") else "env")
        runs.append(run)
    seconds = [r["seconds"] for r in runs if r["seconds"] is not None]
    if problems:
        status, cls = "fail", "port"
    elif voids:
        status, cls = "void", ("env" if "env" in void_classes else "harness")
        problems = voids
    else:
        status, cls = "pass", "none"
    return {"status": status, "class": cls, "problems": problems, "repeats": runs,
            "summary": summarize(seconds), "own_pids_trusted": own.trusted}


# Signals that end a run from outside it: the run's environment, never its port.
ENV_SIGNALS = frozenset({signal.SIGKILL, signal.SIGTERM, signal.SIGHUP})


def _signal_of(returncode: int, *, wrapped: bool) -> int | None:
    """The signal a repeat's adapter died of, or None. Unwrapped, Popen reports a death by signal N
    as -N. Under the target's run_wrapper (the sampler, contracts/target.schema.json) the wrapper
    exits instead, and its contract is "128+N = signal death" (amd/sampler.py, wrap's last lines):
    129..128+SIGRTMAX is signal N there (review 16 F7). Without a wrapper an exit 137 is the
    adapter's own number, never read as a signal."""
    if returncode < 0:
        return -returncode
    if wrapped and 128 < returncode <= 128 + signal.SIGRTMAX:
        return returncode - 128
    return None


def _via_wrapper(returncode: int) -> str:
    """How the signal was reported, when the run_wrapper reported it (its exit 128+N)."""
    return f" (the run_wrapper's exit {returncode})" if returncode > 0 else ""


def _signal_name(number: int) -> str:
    """'SIGKILL (signal 9)' for a signal number; an unknown one by its number alone."""
    try:
        return f"{signal.Signals(number).name} (signal {number})"
    except ValueError:
        return f"signal {number}"


def _since(repeat: int) -> str:
    return f"repeat {repeat}" if repeat else "before this bench"


def _env_cause(timed: dict, run: dict) -> str | None:
    """core.run_env's cause of an exit-1 repeat: its output, another holder seen in it, escaped processes."""
    from core import run_env
    output = (timed.get("stdout") or "") + "\n" + (timed.get("stderr") or "")
    # Only a holder actually seen (a pid, bare or the provider's {"pid": ...}): an "unknown: ..." entry -
    # the holders could not be read - is no evidence of another process, and the exit 1 stays the port's.
    seen = any(_holder_pid(h) is not None for h in run.get("other_holders") or [])
    return run_env.env_cause(output, foreign=seen, escaped=bool(timed.get("escaped")))


def reference_not_ready(artifacts: list[dict], target: str, recipe_hash: str) -> str | None:
    """None when the target's reference cell is green and current; else why not."""
    from core.verdict import cell_artifact, is_green

    cell = cell_artifact(artifacts, "reference", target, recipe_hash)
    if cell is None:
        return f"cell reference/{target} has no current evidence for this recipe: run the reference gate first"
    if not is_green(cell):
        return f"cell reference/{target} is not green ({cell.get('status')}, {cell.get('class')}): a bench of a " \
               f"wrong result measures nothing"
    return None




# --- the gate ----------------------------------------------------------------------

def _own_tree() -> set[int]:
    """This process and every descendant (Linux /proc): the adapter being timed holds the card
    too, and it is not 'another holder'."""
    parents: dict[int, int] = {}
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            stat = (entry / "stat").read_bytes().decode("utf-8", "replace")  # comm is any bytes a process chose
            parents[int(entry.name)] = int(stat[stat.rindex(")") + 2:].split()[1])
        except (OSError, ValueError, IndexError):
            continue
    mine, grew = {os.getpid()}, True
    while grew:
        grew = False
        for pid, ppid in parents.items():
            if ppid in mine and pid not in mine:
                mine.add(pid)
                grew = True
    return mine


def foreign_holders(holders: list) -> list:
    """The holders that are not this process or its descendants."""
    mine = _own_tree()
    return [h for h in holders if not (isinstance(h, dict) and h.get("pid") in mine)]


def _provider(name: str, providers: dict | None):
    """A target-layer function: from `providers` (tests), else core.providers; None when absent."""
    if providers is not None:
        return providers.get(name)
    try:
        from core.providers import provider
        return provider(name)
    except Exception:  # noqa: BLE001 - no registry here: the target layer is absent
        return None


def _tool(path: str | None) -> dict | None:
    import hashlib
    import shutil

    if not path:
        return None
    found = shutil.which(path) if not os.path.isabs(path) else path
    if not found or not os.path.isfile(found):
        return {"path": path, "sha256": None}
    real = os.path.realpath(found)
    with open(real, "rb") as fh:
        return {"path": real, "sha256": "sha256:" + hashlib.sha256(fh.read()).hexdigest()}


def _approval_question(root: Path, target: str, repeats: int) -> str:
    """What one --gpu-approved covers: K runs of the case on the device, with an estimate from
    the last bench of this target when there is one. Reads files only; touches no device."""
    case = f"the reference case (`run --target {target}`)"
    device, estimate = f"the card of target {target}", "an unknown time (no earlier bench of this target)"
    try:
        last = json.loads((root / "evidence" / f"{GATE}__{target}.json").read_text(encoding="utf-8"))
        pl = last.get("payload") or {}
        m = pl.get("measurements") or {}
        if pl.get("device_name"):
            device = f"{pl['device_name']} ({pl.get('device_uuid')}), the card of target {target}"
        first, median = m.get("first"), (m.get("later") or {}).get("median")
        if isinstance(first, (int, float)) and isinstance(median, (int, float)):
            estimate = f"{_num(first + median * (repeats - 1))} s by the last bench"
    except (OSError, ValueError, AttributeError):
        pass
    return f"this is {repeats} runs of {case} on {device}, about {estimate}"


def host_identity() -> dict:
    """The host a timing ran on: the CPU model, logical CPUs, the CPUs this process may use, and
    the machine as sha256 of /etc/machine-id (never the id itself). compare pairs a CPU time with
    a card time only when `machine` is the same and known."""
    import hashlib

    model = None
    try:
        for line in Path("/proc/cpuinfo").read_text(encoding="utf-8", errors="replace").splitlines():
            if line.startswith("model name"):
                model = line.split(":", 1)[1].strip()
                break
    except OSError:
        pass
    try:
        mid = Path("/etc/machine-id").read_text(encoding="utf-8").strip()
        machine = "sha256:" + hashlib.sha256(mid.encode()).hexdigest() if mid else "unknown"
    except OSError:
        machine = "unknown"
    try:
        usable = len(os.sched_getaffinity(0))
    except (AttributeError, OSError):
        usable = None
    return {"cpu_model": model, "logical_cpus": os.cpu_count(), "usable_cpus": usable, "machine": machine}


def _evaluate_cpu(root: Path, project, target: str, ctx: dict, artifact, *, providers, timeout) -> tuple[int, dict]:
    """bench_cpu_reference: the reference adapter's run-cpu, K times, under the port's rules (the
    same clock, each result judged against the frozen refs/, the first apart), with the CPU
    configuration the project declared set for the run and recorded. No card: no approval is
    asked, no wrapper runs, and the stack's cpu_only_env hides the device from the run -- by
    environment only (the registry marks the gate `adapter` for that reason; core/jail owes the
    construction)."""
    import hashlib

    from core import reference
    from core.verdict import load_evidence

    config = (project.bench or {}).get("cpu_reference")
    if not config:
        return 2, artifact("harness", "fail", {
            "reason": "bench.cpu_reference is not declared in project.yaml: the CPU reference's configuration "
                      "(env, mpi_ranks, as) must be declared -- a CPU-vs-GPU ratio means nothing without what "
                      "the CPU was allowed to use; nothing was run", "reason_code": "cpu_configuration_undeclared"})
    repeats = int((project.bench or {}).get("repeats", DEFAULT_REPEATS))
    if repeats < MIN_REPEATS:
        return 2, artifact("harness", "fail", {"reason": f"bench.repeats {repeats} is under {MIN_REPEATS}"})
    not_ready = reference_not_ready(load_evidence(root / "evidence"), target, ctx["recipe_hash"])
    if not_ready:
        return 2, artifact("harness", "fail", {"reason": not_ready})
    run_dir = root / "work" / "runs" / target / GATE_CPU
    run_dir.mkdir(parents=True, exist_ok=True)
    declared_argv = [*project.adapters["reference"], CPU_VERB, "--target", target]
    # The tree the recipe names, built by the core, as for the port's bench (core.loop.trees): the
    # CPU reference times the same sources; the adapter gets them through {tree:<component>}.
    from core import adapters as _adapters
    from core.loop import trees as _trees
    try:
        built = _trees.prepare(project, root)
        argv = [*_adapters.substitute_trees(list(project.adapters["reference"]), built.paths(),
                                            adapter="reference"), CPU_VERB, "--target", target]
    except (_trees.TreeError, _adapters.AdapterError) as exc:
        return 2, artifact("harness", "fail", {"reason": str(exc), "reason_code": "tree_not_materialised"
                                               if isinstance(exc, _trees.TreeError) else "adapter_argv"})

    def unchanged(i: int) -> dict:
        touched = built.modified()
        if touched:
            return {"status": "void", "class": "harness",
                    "reasons": ["tree_modified: an adapter changed the materialised sources: " + "; ".join(touched[:5])]}
        return {"status": "pass", "class": "none", "reasons": []}
    # FAIL CLOSED: the CPU reference runs only with the device hidden by the stack's cpu_only_env --
    # no provider, a provider that fails or hides nothing, or a device list in this process's env
    # that the hiding does not override, and nothing runs: a "CPU" timing must never reach the card.
    _DEVICE_LIST = re.compile(r"(VISIBLE_DEVICES|DEVICE_ORDINAL)$")
    try:
        if providers is not None:
            hide = providers.get("cpu_only_env")
        else:
            from core.providers import provider
            hide = provider("cpu_only_env")
        hidden = dict(hide()) if hide is not None else {}
        why = None if hide is not None else "no cpu_only_env provider is registered"
    except Exception as exc:  # noqa: BLE001 - a hiding that cannot be had is no hiding
        hidden, why = {}, f"the cpu_only_env provider failed ({type(exc).__name__})"
    if why is None and not hidden:
        why = "the cpu_only_env provider hides nothing"
    left = sorted(k for k in os.environ if _DEVICE_LIST.search(k) and k not in hidden)
    if why is None and left:
        why = f"the environment names device list(s) {left} that the hiding does not override"
    if why is not None:
        return 2, artifact("harness", "fail", {
            "reason": f"the device cannot be hidden from the CPU reference: {why}; nothing was run",
            "reason_code": "cpu_hiding_unavailable"})
    declared = {k: str(v) for k, v in (config.get("env") or {}).items()}
    # A device list in the declared env would hand the run the card: refused by name -- every
    # variable the stack's CPU-only env sets, and any *_VISIBLE_DEVICES / *_DEVICE_ORDINAL.
    device_vars = sorted(k for k in declared if k in hidden or re.search(r"(VISIBLE_DEVICES|DEVICE_ORDINAL)$", k))
    if device_vars:
        return 2, artifact("harness", "fail", {
            "reason": f"bench.cpu_reference.env names device-list variable(s) {device_vars}: the CPU reference "
                      f"runs with the device hidden, and its configuration may not undo that; nothing was run",
            "reason_code": "cpu_configuration_names_device"})
    env = dict(os.environ)
    env.update(declared)
    env.update(hidden)  # last: nothing the project declares can undo the hiding
    record = run_bench(command=argv, cwd=root, env=env, out_dir=run_dir, repeats=repeats,
                       judge=lambda doc: list(reference.judge(root, doc).problems), holders=lambda: [],
                       timeout=timeout, witness=unchanged, settle=0)  # no card: no busy counter to settle
    sums = reference.sums_sha256(root)
    input_hash = "sha256:" + hashlib.sha256(json.dumps({"sums_sha256": sums, "argv": declared_argv},
                                                       sort_keys=True).encode()).hexdigest()
    touched = built.modified()
    payload = {"subject": "cpu_reference", "trees": built.record(),
               "measurements": record["summary"], "repeats": record["repeats"],
               "problems": record["problems"], "cpu_configuration": dict(config), "host": host_identity(),
               "device_hidden_by": sorted(hidden),
               # What the run actually received of what the core set: the declared env and the hiding.
               "run_env": {k: env[k] for k in sorted({*declared, *hidden})},
               "input_hash": input_hash, "sums_sha256": sums, "project_targets": list(project.targets),
               "tools": {k: v for k, v in (("adapter", _tool(project.adapters["reference"][0])),) if v}}
    if touched:
        return 2, artifact("harness", "fail", {**payload, "reason": "an adapter changed the materialised sources; "
                                               "the timing is void", "reason_code": "tree_modified",
                                               "modified": touched[:50]}, [input_hash])
    code = 0 if record["status"] == "pass" else 1
    return code, artifact(record["class"], record["status"], payload, [input_hash])


def gate(root: Path, gate_id: str, target: str, *, targets_dir: Path | None = None, gpu_approved: bool = False,
         providers: dict | None = None, timeout: float = 3600, cpu_only: bool = False) -> tuple[int, Path | None]:
    """Run the bench gate for one target. Returns (exit code, artifact path or None)."""
    import hashlib

    from core import frozen, reference, tree
    from core.evidence.write import build_artifact, write_evidence
    from core.pins import pins_hash
    from core.project import load_project
    from core.verdict import load_evidence

    root = Path(root)
    try:
        if gate_id not in (GATE, GATE_CPU):
            raise ValueError(f"core.bench evaluates {GATE!r} and {GATE_CPU!r}, not {gate_id!r}")
        project = load_project(root, targets_dir=targets_dir)
        declared = {g.id: g.scope for g in project.gates()}
        if declared.get(gate_id) != "per_target":
            raise ValueError(f"gate {gate_id!r} is not declared per_target in {root / 'project.yaml'}")
        if target not in project.targets:
            raise ValueError(f"target {target!r} is not listed in {root / 'project.yaml'}")
        ctx = {"pins_hash": pins_hash(root), "recipe_hash": tree.project_recipe_hash(project, root)}
    except Exception as exc:  # noqa: BLE001 - nothing can be tied to the project
        print(f"core.bench: cannot evaluate, nothing written: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2, None

    def artifact(cls: str, status: str, payload: dict, input_hashes=()) -> dict:
        return build_artifact(gate=gate_id, target=target, block=gate_id, cls=cls, status=status,
                              pins_hash=ctx["pins_hash"], recipe_hash=ctx["recipe_hash"],
                              input_hashes=list(input_hashes), payload=payload)

    def evaluate() -> tuple[int, dict]:
        try:
            frozen.gate_preamble(root, gate=gate_id, target=target, targets_dir=targets_dir)
        except frozen.FrozenError as exc:
            return exc.exit_code, frozen.env_artifact(exc, target=target, block=gate_id,
                                                      pins_hash=ctx["pins_hash"], recipe_hash=ctx["recipe_hash"])
        if gate_id == GATE_CPU:
            return _evaluate_cpu(root, project, target, ctx, artifact, providers=providers, timeout=timeout)
        if cpu_only:
            # K runs that do not use the card are not the measurement the PoC reports: refused, by name,
            # like every device gate, with or without an approval -- nothing is run.
            return 2, artifact("harness", "fail", {
                "reason": "bench times the port on the card and was asked for a CPU-only run: refused, nothing run",
                "reason_code": "cpu_only_device_gate"})
        repeats = int((project.bench or {}).get("repeats", DEFAULT_REPEATS))
        if repeats < MIN_REPEATS:
            return 2, artifact("harness", "fail", {"reason": f"bench.repeats {repeats} is under {MIN_REPEATS}: the "
                                                             f"first run is kept apart and a comparison needs "
                                                             f"{MIN_LATER} later runs"})
        if not gpu_approved:
            # The bench runs the target computation on the card: on a shared host only after the
            # human's yes, which the controller passes as --gpu-approved. ONE approval covers the
            # whole set of K runs, so the question put to the human states its size.
            return 2, artifact("harness", "fail", {"reason": "no GPU approval: " + _approval_question(
                root, target, repeats) + "; the gate was not given --gpu-approved, so nothing ran",
                "gpu_approved": False, "repeats": repeats})
        not_ready = reference_not_ready(load_evidence(root / "evidence"), target, ctx["recipe_hash"])
        if not_ready:
            return 2, artifact("harness", "fail", {"reason": not_ready})
        run_dir = root / "work" / "runs" / target / "bench"
        run_dir.mkdir(parents=True, exist_ok=True)
        # The tree the recipe names, built by the core (core.loop.trees), as for the tests and
        # reference gates: a timing on any other tree would be the wrong number under a
        # right-looking artifact. The adapter gets it through {tree:<component>}.
        from core import adapters as _adapters
        from core.loop import trees as _trees
        try:
            built = _trees.prepare(project, root)
            argv = [*_adapters.substitute_trees(list(project.adapters["reference"]), built.paths(),
                                                adapter="reference"), "run", "--target", target]
        except (_trees.TreeError, _adapters.AdapterError) as exc:
            return 2, artifact("harness", "fail", {"reason": str(exc), "reason_code": "tree_not_materialised"
                                                   if isinstance(exc, _trees.TreeError) else "adapter_argv"})
        # The target's run_wrapper, read from its profile as data, as the reference gate does.
        from core.loop.adapter_gate import target_profile
        from core.project import DEFAULT_TARGETS_DIR
        wrapper = target_profile(Path(targets_dir) if targets_dir else DEFAULT_TARGETS_DIR, target).get("run_wrapper")
        wrap = witness = None
        provenance_fn = _provider("repeat_provenance", providers)
        if wrapper:
            # Every repeat under the wrapper, with telemetry of its own, so each timing is bound
            # to evidence that the device did that run's work.
            from core.loop.gates import substitute_wrapper

            def telemetry(i: int) -> Path:
                return run_dir / f"telemetry-{i}.json"

            def wrap(i: int) -> list[str]:
                telemetry(i).unlink(missing_ok=True)  # a stale telemetry is never this repeat's
                return substitute_wrapper(list(wrapper), python=sys.executable, target=target,
                                          telemetry=str(telemetry(i)))

            if provenance_fn is not None:
                def witness(i: int) -> dict:
                    return provenance_fn(telemetry(i), target, targets_dir=targets_dir)
            else:
                def witness(i: int) -> dict:
                    return {"status": "void", "class": "harness",
                            "reasons": ["no repeat_provenance provider: the device's work cannot be witnessed"]}
        else:
            def witness(i: int) -> dict:
                return {"status": "void", "class": "harness",
                        "reasons": [f"target {target} has no run_wrapper: no telemetry, so the device's work "
                                    f"cannot be witnessed"]}
        holders_fn = _provider("device_holders", providers)
        observed = holders_fn is not None
        holders = (lambda: foreign_holders(holders_fn(target, targets_dir=targets_dir))) if observed \
            else (lambda: ["unknown: the card's holders cannot be observed on this host"])
        def checked(i: int, _witness=witness) -> dict:
            # After every timed repeat: a source the recipe produced that changed voids it.
            touched = built.modified()
            if touched:
                return {"status": "void", "class": "harness",
                        "reasons": ["tree_modified: an adapter changed the materialised sources: "
                                    + "; ".join(touched[:5])]}
            return _witness(i)

        record = run_bench(command=argv, cwd=root, env=dict(os.environ), out_dir=run_dir, repeats=repeats,
                           judge=lambda doc: list(reference.judge(root, doc).problems), holders=holders,
                           timeout=timeout, wrap=wrap, witness=checked)
        touched = built.modified()
        identity_fn = _provider("device_identity", providers)
        identity = (identity_fn(target, targets_dir=targets_dir) if identity_fn else None) or {}
        sums = reference.sums_sha256(root)
        input_hash = "sha256:" + hashlib.sha256(json.dumps(
            {"sums_sha256": sums, "argv": [*project.adapters["reference"], "run", "--target", target]},
            sort_keys=True).encode()).hexdigest()
        payload = {"measurements": record["summary"], "repeats": record["repeats"], "problems": record["problems"],
                   "device_uuid": identity.get("uuid"), "device_name": identity.get("name"),
                   "input_hash": input_hash, "sums_sha256": sums, "project_targets": list(project.targets),
                   "holders_observed": observed, "own_pids_trusted": record["own_pids_trusted"],
                   "gpu_approved": True, "trees": built.record(),
                   "subject": "port", "host": host_identity(),
                   "tools": {k: v for k, v in (("wrapper", _tool(wrapper[0] if wrapper else None)),
                                               ("adapter", _tool(project.adapters["reference"][0]))) if v}}
        if touched:
            return 2, artifact("harness", "fail", {**payload, "reason": "an adapter changed the materialised "
                                                   "sources; the bench is void", "reason_code": "tree_modified",
                                                   "modified": touched[:50]}, [input_hash])
        code = 0 if record["status"] == "pass" else 1
        return code, artifact(record["class"], record["status"], payload, [input_hash])

    try:
        code, art = evaluate()
    except Exception as exc:  # noqa: BLE001 - an unexpected error still leaves its record
        code, art = 2, artifact("harness", "fail", {"reason": f"the bench failed: {type(exc).__name__}"})
    try:
        path = write_evidence(art, f"{gate_id}__{target}", root / "evidence", targets=frozenset(project.targets))
    except Exception as exc:  # noqa: BLE001 - the record is lost: say so, never a verdict
        print(f"core.bench: the artifact could not be written ({type(exc).__name__}); exit 2", file=sys.stderr)
        return 2, None
    return code, path


# --- the comparison -----------------------------------------------------------------

def _num(x) -> str:
    return "-" if x is None else f"{x:.6g}"


def _describe(label: str, art: dict) -> str:
    m = art["payload"]["measurements"]
    later = m["later"]
    named = art["payload"].get("project_targets")
    where = (f"target {art.get('target')} on {art['payload'].get('device_name') or 'an unnamed device'} "
             f"({art['payload'].get('device_uuid')})")
    if named is not None and art.get("target") not in named:
        where += " -- NOT a target named in the project"
    return (f"{label}: {where}; later runs n={later['n']} median {_num(later['median'])} s "
            f"(min {_num(later['min'])}, max {_num(later['max'])}, spread {_num(later['spread'])}); "
            f"first run {_num(m['first'])} s")


def _cpu_words(art: dict) -> str:
    cfg, host = art["payload"].get("cpu_configuration") or {}, art["payload"].get("host") or {}
    env = " ".join(f"{k}={v}" for k, v in sorted((cfg.get("env") or {}).items())) or "no variables set"
    return (f"CPU reference on {host.get('cpu_model') or 'an unnamed CPU'} ({host.get('logical_cpus')} logical "
            f"CPUs, {host.get('usable_cpus')} usable), {env}, {cfg.get('mpi_ranks')} MPI rank(s); "
            f"declared as: {cfg.get('as')}")


def _compare_cpu_gpu(a: dict, b: dict, undeclared: str) -> tuple[str, int]:
    """The CPU reference against the port on the card: the same host, target and frozen reference."""
    pa, pb = a["payload"], b["payload"]
    ma, mb = (pa.get("host") or {}).get("machine"), (pb.get("host") or {}).get("machine")
    if not ma or ma == "unknown" or ma != mb:
        return (f"bench compare: refused, a CPU time and a card time are compared only from the same host "
                f"(machine {ma} vs {mb}): a CPU from one machine against a card in another says nothing"
                f"{undeclared}"), 2
    if a.get("target") != b.get("target"):
        return f"bench compare: refused, A and B are of another target ({a.get('target')} vs {b.get('target')})", 2
    if not pa.get("sums_sha256") or pa.get("sums_sha256") != pb.get("sums_sha256"):
        return "bench compare: refused, A and B ran on another frozen reference", 2
    if not a.get("recipe_hash") or a.get("recipe_hash") != b.get("recipe_hash"):
        return f"bench compare: refused, A and B are of another recipe ({a.get('recipe_hash')} vs {b.get('recipe_hash')})", 2
    if pa.get("trees") != pb.get("trees"):
        return "bench compare: refused, A and B timed other materialised trees", 2
    port = a if a["gate"] == GATE else b
    if not port["payload"].get("device_uuid") or port["payload"].get("gpu_approved") is not True:
        return ("bench compare: refused, the port side names no device or was not run with the human's GPU "
                "approval: it is not a timing on the card"), 2
    la, lb = pa["measurements"]["later"], pb["measurements"]["later"]
    ratio = lb["median"] / la["median"]
    words = {id(a): None, id(b): None}
    for art in (a, b):
        if art["payload"].get("subject") == "cpu_reference":
            words[id(art)] = _cpu_words(art)
        else:
            words[id(art)] = (f"port on the card: {art['payload'].get('device_name') or 'an unnamed device'} "
                              f"({art['payload'].get('device_uuid')})")
    lines = [f"A: {words[id(a)]}; later runs n={la['n']} median {_num(la['median'])} s "
             f"(min {_num(la['min'])}, max {_num(la['max'])}, spread {_num(la['spread'])})",
             f"B: {words[id(b)]}; later runs n={lb['n']} median {_num(lb['median'])} s "
             f"(min {_num(lb['min'])}, max {_num(lb['max'])}, spread {_num(lb['spread'])})",
             f"a CPU-to-card comparison on the same host: ratio of medians B/A = {_num(ratio)}",
             "the ratio holds only for the CPU configuration stated above"]
    if min(la["n"], lb["n"]) < MIN_LATER:
        lines.append(f"the sets are too small to compare: {la['n']} and {lb['n']} later runs; no claim is made")
    elif abs(lb["median"] - la["median"]) <= max(la["spread"], lb["spread"]):
        lines.append("the difference lies inside the spread of the runs: neither side is shown faster")
    return "\n".join(lines) + "\n", 0


def compare(a: dict, b: dict) -> tuple[str, int]:
    from core.evidence.validate import InvalidArtifactError, validate_artifact

    for label, art in (("A", a), ("B", b)):
        try:
            validate_artifact(art)
        except InvalidArtifactError as exc:
            return f"bench compare: {label} is not valid evidence: {exc}", 2
        if art.get("gate") not in (GATE, GATE_CPU) or art.get("status") != "pass":
            return f"bench compare: {label} is not a passing bench ({art.get('gate')}, {art.get('status')})", 2
        later = ((art.get("payload") or {}).get("measurements") or {}).get("later") or {}
        if not later.get("median"):
            return f"bench compare: {label} has no later-run median", 2
    pa, pb = a["payload"], b["payload"]
    # A side whose target its project does not declare (a development host's timing set
    # against the Instinct card's) is named in every refusal, not only on success.
    undeclared = "".join(f"; {label} ({art.get('target')}) is not the declared target"
                         for label, art in (("A", a), ("B", b))
                         if art["payload"].get("project_targets") is not None
                         and art.get("target") not in art["payload"]["project_targets"])
    by_gate = {GATE: "port", GATE_CPU: "cpu_reference"}
    for label, art in (("A", a), ("B", b)):
        if art["payload"].get("subject", by_gate[art["gate"]]) != by_gate[art["gate"]]:
            return (f"bench compare: refused, {label}'s payload names subject {art['payload'].get('subject')!r} but "
                    f"its gate {art['gate']} gives {by_gate[art['gate']]!r}"), 2
    subjects = {by_gate[a["gate"]], by_gate[b["gate"]]}
    if subjects == {"cpu_reference", "port"}:
        return _compare_cpu_gpu(a, b, undeclared)
    if subjects != {"port"}:
        return f"bench compare: refused, two CPU reference timings are not a port comparison{undeclared}", 2
    for key, what in (("target", "target"),):
        if a.get(key) != b.get(key):
            return (f"bench compare: refused, A and B are of another {what} ({a.get(key)} vs {b.get(key)})"
                    f"{undeclared}"), 2
    for key, what in (("device_uuid", "device"), ("input_hash", "input"), ("sums_sha256", "frozen reference")):
        if not pa.get(key) or pa.get(key) != pb.get(key):
            return (f"bench compare: refused, A and B ran on another {what} ({pa.get(key)} vs {pb.get(key)})"
                    f"{undeclared}"), 2
    ma, mb = pa["measurements"]["later"], pb["measurements"]["later"]
    ratio = mb["median"] / ma["median"]
    spread = max(ma["spread"], mb["spread"])
    diff = mb["median"] - ma["median"]
    lines = [_describe("A", a), _describe("B", b),
             f"ratio of medians B/A = {_num(ratio)}; difference {_num(diff)} s; spreads A {_num(ma['spread'])} s, "
             f"B {_num(mb['spread'])} s"]
    if min(ma["n"], mb["n"]) < MIN_LATER:
        lines.append(f"the sets are too small to compare: {ma['n']} and {mb['n']} later runs, at least "
                     f"{MIN_LATER} a side are needed; the spread is unknown, and neither a speed-up nor a "
                     f"regression is claimed")
    elif abs(diff) <= spread:
        lines.append(f"the difference ({_num(abs(diff))} s) lies inside the spread of the runs ({_num(spread)} s): "
                     f"neither a speed-up nor a regression is shown")
    elif ratio < 1:
        lines.append(f"B is faster than A: median {_num(mb['median'])} s against {_num(ma['median'])} s "
                     f"(B/A = {_num(ratio)})")
    else:
        lines.append(f"B is slower than A -- a regression: median {_num(mb['median'])} s against "
                     f"{_num(ma['median'])} s (B/A = {_num(ratio)})")
    return "\n".join(lines) + "\n", 0


def main(argv: list[str]) -> int:
    if argv[:1] != ["compare"]:
        # The common gate arguments, taken and recorded by every gate (core.frozen.gate_parser).
        from core import frozen
        gp = frozen.gate_parser("python3.10 -I CORE/bin/aec core.bench")
        try:
            args = frozen.parse_gate_args(gp, argv)
        except SystemExit as exc:
            return 2 if exc.code else 0
        code, path = gate(args.root, args.gate, args.target, targets_dir=args.targets_dir,
                          gpu_approved=args.gpu_approved, cpu_only=args.cpu_only)
        if path is not None:
            print(path)
        return code
    parser = argparse.ArgumentParser(prog="python3.10 -I CORE/bin/aec core.bench")
    sub = parser.add_subparsers(dest="command", required=True)
    c = sub.add_parser("compare", help="compare two bench artifacts: exit 0 compared, 2 refused")
    c.add_argument("a", type=Path)
    c.add_argument("b", type=Path)
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return 2 if exc.code else 0
    try:
        a = json.loads(args.a.read_text(encoding="utf-8"))
        b = json.loads(args.b.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"bench compare: cannot read: {type(exc).__name__}", file=sys.stderr)
        return 2
    text, code = compare(a, b)
    (sys.stdout if code == 0 else sys.stderr).write(text if text.endswith("\n") else text + "\n")
    return code


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
