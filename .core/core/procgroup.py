"""Process groups and sessions, read from /proc (Linux).

One implementation for every part that must know which processes a run left
behind: the target layer's device wrapper and the bench's clock (core.bench).

    proc_table()                    {pid: (ppid, pgid, sid)} of every live, non-zombie process
    descendants(root, table, exclude=(), field=1)
                                    {pid: table[pid][field]} of every live descendant of `root`
                                    by parentage (field 1: the group, 2: the session)
    become_subreaper()              PR_SET_CHILD_SUBREAPER: an orphaned descendant (a double
                                    fork, a setsid daemon) is reparented to this process, so it
                                    stays a descendant and visible
    killpg(pgid, signum)            signal one group this process started; a gone or foreign
                                    group is not an error
    reap_children(where)            reap zombie children of this process for which where(pid,
                                    pgid, sid) holds -- never waitpid(-1), which would take a
                                    child another thread is waiting for
"""
from __future__ import annotations

import os
from typing import Callable

PR_SET_CHILD_SUBREAPER = 36


PROC = "/proc"


def _read(path: str) -> str:
    """One read of a /proc file (a test replaces it to make an entry vanish mid-scan)."""
    with open(path, "rb") as fh:
        return fh.read().decode("utf-8", "replace")


def _stat(path: str):
    """(state, ppid, pgid, sid) from /proc/<pid>/stat, or None for an entry that went: a read
    that fails (ENOENT, ESRCH -- the process exited between the listing and the read) or comes
    back short is a process that is gone, never an error."""
    try:
        fields = _read(path).rsplit(") ", 1)[1].split()
        return fields[0], int(fields[1]), int(fields[2]), int(fields[3])
    except (OSError, IndexError, ValueError):
        return None


def _stats():
    """(pid, record) of every /proc entry that still reads. The listing is not atomic with the
    reads, so each entry is opened directly: never Path.glob, whose per-entry stat() lets ESRCH
    (ProcessLookupError) of a process exiting mid-scan escape."""
    for name in os.listdir(PROC):
        if name.isdigit():
            rec = _stat(f"{PROC}/{name}/stat")
            if rec:
                yield int(name), rec


def proc_table() -> dict:
    """{pid: (ppid, pgid, sid)} of every live (non-zombie) process, from /proc."""
    return {pid: rec[1:] for pid, rec in _stats() if rec[0] not in ("Z", "X")}


def descendants(root: int, table: dict, exclude=(), field: int = 1) -> dict:
    """{pid: table[pid][field]} of every live process descending from `root` by
    parentage (orphans reparent to a subreaper), minus `exclude`."""
    children: dict = {}
    for pid, rec in table.items():
        children.setdefault(rec[0], []).append(pid)
    out, todo = {}, list(children.get(root, []))
    while todo:
        pid = todo.pop()
        if pid in out:
            continue
        out[pid] = table[pid][field]
        todo.extend(children.get(pid, []))
    return {pid: v for pid, v in out.items() if pid not in exclude}


def become_subreaper() -> bool:
    """PR_SET_CHILD_SUBREAPER on this process; False where it cannot be set."""
    try:
        import ctypes
        libc = ctypes.CDLL(None, use_errno=True)
        return libc.prctl(PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0) == 0
    except (OSError, AttributeError):
        return False


def killpg(pgid: int, signum: int) -> None:
    """Signal one group this process started -- never one found by name or guessed."""
    try:
        os.killpg(pgid, signum)
    except (ProcessLookupError, PermissionError):
        pass


def reap_children(where: Callable[[int, int, int], bool]) -> list:
    """Reap this process's zombie children that match `where(pid, pgid, sid)`; their pids."""
    me, reaped = os.getpid(), []
    for pid, rec in _stats():
        if rec[0] == "Z" and rec[1] == me and where(pid, rec[2], rec[3]):
            try:
                if os.waitpid(pid, os.WNOHANG)[0] == pid:
                    reaped.append(pid)
            except ChildProcessError:
                pass
    return reaped
