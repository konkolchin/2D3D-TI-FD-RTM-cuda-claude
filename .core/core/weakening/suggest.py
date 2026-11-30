"""Suggest a test surface: what the project's tests actually read (owner's decision of 2026-11-19).

The weakening gate fences only the files matching the project's `test_surface` globs; what a
library's tests depend on outside them -- input decks, model and data files, helper modules,
build files -- the core cannot know, and "anything outside the globs passes" is the fence's
stated limit. The owner: the inventory must be automated. This command runs the project's
TESTS adapter ONCE, on the CPU, on the baseline tree (each component at its pinned commit, no
patches), under a file-access trace (strace -f, trace=%file and execve), and collects every path
INSIDE the component trees that the run opened, stat-ed or executed. From that it PROPOSES
globs, grouped and explained:

  * test sources and runner configuration;
  * build files that list tests;
  * expected-value files;
  * data and input files read;
  * code read outside the test directories (helpers, or the library itself: you decide);

and prints, per group, the files seen, then separately the files the current test_surface
already covers and the ones it does NOT. It also lists static candidates it did NOT see read
(files under directories named like tests or data) as "not observed, consider".

It is an aid, not a gate: it writes no artifact a verdict counts and never writes
project.yaml (the agent edits it, the human confirms at the freeze, which prints the surface).
Exit 0 with a report, 2 when it cannot run. After a freeze the surface is binding: the command
refuses unless asked for a report-only run, which can only show what a NEW freeze should add.

The run cannot touch a GPU: it runs in the delivery sandbox (core.deliver._sandbox_prefix: an
EMPTY root with only the toolchain bound read-only, a fresh /dev with no device node, private
/tmp, /dev/shm and /proc, no network, a new session, its own pid, ipc and uts namespaces),
with an allow-listed environment (PATH, a fresh HOME, the locale) plus the CPU-only one (the amd
provider cpu_only_env), stdin closed. The only writable place is the run directory
<root>/work/suggest-surface/run, which holds the baseline trees and a copy of adapters/; the
project, the core and every home do not exist inside. strace runs OUTSIDE the sandbox and
writes its trace where the traced run cannot reach. Without bwrap or strace it refuses
(exit 2): it is never run unjailed on a shared host.

Honest limits, printed with every report: a file read only on a code path this run did not
take is not seen; a file generated during the run is seen only as a path, not as a source;
files the BUILD reads rather than the tests are not traced here; a path opened relative to a
directory the trace cannot place is dropped.

CLI: python3.10 -I CORE/bin/aec core.weakening.suggest --root R [--report-only] [--json]
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from core.weakening import detect, surface

MODULE = "core.weakening.suggest"
RUN_DIR = "suggest-surface"          # <root>/work/suggest-surface: the trace (outside the sandbox)
SANDBOX_DIR = "run"                  # .../suggest-surface/run: the one writable bind and the cwd: the baseline
                                     # trees at <cwd>/<component> as in a delivery, adapters/ copied, the out
STRACE_PATHS = ("/usr/bin/strace", "/bin/strace")
RUN_TIMEOUT_S = 1800
LIMITS = (
    "a file read only on a code path this run did not take is not seen",
    "a file generated during the run is seen only as a path, not as a source",
    "files the BUILD reads rather than the tests are not traced here",
    "a path opened relative to a directory the trace cannot place is dropped",
)
GROUPS = (
    ("tests", "test sources and runner configuration"),
    ("build", "build files that list tests"),
    ("expected", "expected-value files"),
    ("data", "data and input files read"),
    ("code", "code read outside the test directories - listed, NOT proposed (helpers, or the library itself: "
             "you decide)"),
)
TEST_DIRS = {"test", "tests", "testing", "unittest", "unittests", "t"}
DATA_DIRS = {"data", "testdata", "test_data", "fixtures", "resources", "inputs", "input", "samples",
             "expected", "golden", "reference", "references", "baseline", "baselines"}
RUNNER_CONFIG = {"conftest.py", "pytest.ini", "tox.ini", "setup.cfg", "pyproject.toml", ".coveragerc",
                 "noxfile.py"}
BUILD_FILES = re.compile(r"(?:^|/)(?:CMakeLists\.txt|[^/]*\.cmake|Makefile|GNUmakefile|meson\.build|"
                         r"BUILD(?:\.bazel)?|SConscript|SConstruct)$")
EXPECTED = re.compile(r"(?:^|/)[^/]*(?:expected|golden|reference|baseline|\.ref)[^/]*$", re.IGNORECASE)
CODE = re.compile(r"\.(?:py|pyx|pxd|c|cc|cpp|cxx|h|hh|hpp|cu|hip|f|f90|jl|R|sh)$")
SKIP_PARTS = {".git", "__pycache__", ".pytest_cache", ".mypy_cache"}

# strace -f output: `<pid> <syscall>(<args>) = <result>`; the path is the first quoted argument
# (openat, newfstatat, faccessat, readlinkat take a dirfd first). Failed calls (= -1 ...) are not
# reads. execve's path is what ran.
_LINE = re.compile(r'^(?:\[pid\s+)?(?P<pid>\d+)?\]?\s*(?P<call>\w+)\((?P<args>.*)\)\s*=\s*(?P<ret>-?\d+|\?)')
_UNFINISHED = re.compile(r'^(?:\[pid\s+)?(?P<pid>\d+)?\]?\s*(?P<call>\w+)\((?P<args>.*?)\s*<unfinished \.\.\.>$')
_RESUMED = re.compile(r'^(?:\[pid\s+)?(?P<pid>\d+)?\]?\s*<\.\.\. (?P<call>\w+) resumed>(?P<args>.*)\)\s*=\s*'
                      r'(?P<ret>-?\d+|\?)')
_FORKS = {"clone", "clone3", "fork", "vfork"}
# strace --pidns-translation: a fork inside the sandbox's pid namespace returns the child's pid
# there, followed by the pid strace sees, which is what the child's own lines carry.
_HOST_PID = re.compile(r"/\*\s*(?P<pid>\d+) in strace's PID NS\s*\*/")
_FIRST_PATH = re.compile(r'(?:^|,\s*)"(?P<path>(?:[^"\\]|\\.)*)"')
_DIRFD = re.compile(r'^\s*(?P<fd>AT_FDCWD|\d+)\s*,')
_CHDIR_CALLS = {"chdir"}


class SuggestError(Exception):
    """The suggestion cannot be made: exit 2, with the reason."""


def _events(text: str) -> list[tuple]:
    """(pid, call, args, ret, started) per syscall in trace order; an <unfinished ...> call is
    joined with its <... resumed> line, and `started` marks where it began (for a fork, the
    moment the child is made)."""
    events: list[list] = []
    pending: dict[tuple, int] = {}           # (pid, call) -> index of its unfinished event
    for raw in text.splitlines():
        line = raw.strip()
        host = _HOST_PID.search(line)
        if host:
            line = line[:host.start()].rstrip()
        u = _UNFINISHED.match(line)
        if u:
            key = (u.group("pid") or "0", u.group("call"))
            pending[key] = len(events)
            events.append([key[0], key[1], u.group("args"), None])
            continue
        r = _RESUMED.match(line)
        if r:
            key = (r.group("pid") or "0", r.group("call"))
            k = pending.pop(key, None)
            if k is None:
                events.append([key[0], key[1], r.group("args"), r.group("ret")])
            else:
                events[k][2] += r.group("args")
                events[k][3] = host.group("pid") if host else r.group("ret")
            continue
        m = _LINE.match(line)
        if m:
            events.append([m.group("pid") or "0", m.group("call"), m.group("args"),
                           host.group("pid") if host else m.group("ret")])
    return [tuple(e) for e in events if e[3] is not None and e[3] != "?" and int(e[3]) >= 0]


def _path_of(args: str, here: str) -> str | None:
    p = _FIRST_PATH.search(args)
    if not p:
        return None
    path = p.group("path").encode("latin-1", "backslashreplace").decode("unicode_escape").encode(
        "latin-1", "replace").decode("utf-8", "replace")
    if not path.startswith("/"):
        d = _DIRFD.match(args)
        if d and d.group("fd") != "AT_FDCWD":
            return None                       # relative to another dirfd: cannot be placed
        path = os.path.join(here, path)
    return os.path.normpath(path)


def parse_trace(text: str, cwd: str) -> list[str]:
    """Every absolute path a successful file syscall or execve named, in first-seen order.
    A relative path is placed against the process's cwd: tracked through chdir, and a child
    (clone, fork, vfork) starts in its parent's cwd at the moment of the fork, even when strace
    logs the child's first calls before the parent's fork returns (two passes). A path relative
    to another dirfd cannot be placed and is dropped (a stated limit)."""
    events = _events(text)
    start: dict[str, str] = {}
    for _ in range(2):                         # a child's start may depend on its parent's start
        cwds: dict[str, str] = {}
        for pid, call, args, ret in events:
            here = cwds.get(pid, start.get(pid, cwd))
            if call in _FORKS:
                start.setdefault(ret, here)
            elif call in _CHDIR_CALLS:
                path = _path_of(args, here)
                if path:
                    cwds[pid] = path
    seen: dict[str, None] = {}
    cwds = {}
    for pid, call, args, ret in events:
        here = cwds.get(pid, start.get(pid, cwd))
        if call in _FORKS:
            continue
        path = _path_of(args, here)
        if path is None:
            continue
        if call in _CHDIR_CALLS:
            cwds[pid] = path
            continue
        seen.setdefault(path, None)
    return list(seen)


def observe(paths, trees: dict) -> dict[str, list[str]]:
    """{component: sorted paths relative to its tree} for the paths INSIDE a component tree
    that are files there; everything else (the interpreter, the system, work/, /tmp) is left out."""
    out: dict[str, set] = {name: set() for name in trees}
    roots = {name: os.path.normpath(str(Path(t).resolve())) for name, t in trees.items()}
    for path in paths:
        for name, root in roots.items():
            if path == root or not path.startswith(root + os.sep):
                continue
            rel = PurePosixPath(os.path.relpath(path, root)).as_posix()
            if any(part in SKIP_PARTS for part in rel.split("/")):
                continue
            if os.path.isfile(path):
                out[name].add(rel)
    return {name: sorted(v) for name, v in out.items()}


def group_of(rel: str) -> str:
    parts = rel.split("/")
    name = parts[-1]
    in_tests = any(p.lower() in TEST_DIRS for p in parts[:-1])
    if detect.TEST_FILE.search(rel) or name in RUNNER_CONFIG or (in_tests and CODE.search(name)):
        return "tests"
    if BUILD_FILES.search(rel):
        return "build"
    if EXPECTED.search(name):
        return "expected"
    if CODE.search(name) and not in_tests:
        return "code"
    return "data"


def static_candidates(tree: Path) -> list[str]:
    """Files under directories named like tests or data, relative to `tree`."""
    tree = Path(tree)
    out = []
    for path in sorted(tree.rglob("*")):
        rel = path.relative_to(tree).as_posix()
        parts = rel.split("/")
        if any(p in SKIP_PARTS for p in parts) or path.is_symlink() or not path.is_file():
            continue
        if any(p.lower() in TEST_DIRS | DATA_DIRS for p in parts[:-1]):
            out.append(rel)
    return out


def _globs_for(files: list[str]) -> list[str]:
    """A directory glob where two or more files share a directory, else the file itself."""
    by_dir: dict[str, list[str]] = {}
    for f in files:
        by_dir.setdefault(str(PurePosixPath(f).parent), []).append(f)
    out = []
    for d, fs in sorted(by_dir.items()):
        if len(fs) >= 2 and d != ".":
            out.append(f"{d}/**")
        else:
            out.extend(sorted(fs))
    return out


def propose(observed: dict, candidates: dict, globs) -> dict:
    """The report: per group the proposed globs and the files seen; the files the current
    surface covers and the ones it does not; the static candidates not observed."""
    globs = list(globs or [])
    files = sorted({f for fs in observed.values() for f in fs})
    groups = {}
    for key, title in GROUPS:
        members = [f for f in files if group_of(f) == key]
        if members:
            # the code group is listed as seen, never proposed: the library itself is what ports patch
            groups[key] = {"title": title, "files": members, "globs": [] if key == "code" else _globs_for(members)}
    seen = set(files)
    consider = sorted({f for fs in candidates.values() for f in fs} - seen)
    return {
        "observed": {c: list(v) for c, v in sorted(observed.items())},
        "groups": groups,
        "covered": [f for f in files if surface.in_surface(f, globs)],
        "not_covered": [f for f in files if not surface.in_surface(f, globs)],
        "not_observed_consider": [f for f in consider if not surface.in_surface(f, globs)],
        "current_surface": globs,
        "limits": list(LIMITS),
    }


def _shown(text: str) -> str:
    """A path or glob as printed: as is when every character is printable, else its repr - a file
    name holding a newline or a control character cannot forge a line of the report."""
    return text if text.isprintable() else repr(text)


def render(report: dict) -> str:
    lines = ["suggest-surface: what the tests read on the baseline tree (an aid, not a gate; project.yaml is "
             "not written)", f"the test_runner adapter exited {report.get('tests_exit', '?')}"]
    if report.get("report_only"):
        lines.append("REPORT ONLY: the surface is frozen; this shows what a NEW freeze should add")
    for key, g in report["groups"].items():
        lines.append(f"\n{g['title']}:")
        lines += [f"  propose  {_shown(glob)}" for glob in g["globs"]]
        lines += [f"    seen   {_shown(f)}" for f in g["files"]]
    lines.append("\nalready covered by test_surface:")
    lines += [f"  {_shown(f)}" for f in report["covered"]] or ["  (none)"]
    lines.append("NOT covered by test_surface:")
    lines += [f"  {_shown(f)}" for f in report["not_covered"]] or ["  (none)"]
    lines.append("not observed, consider (under directories named like tests or data):")
    lines += [f"  {_shown(f)}" for f in report["not_observed_consider"]] or ["  (none)"]
    lines.append("limits of this run:")
    lines += [f"  - {x}" for x in report["limits"]]
    return "\n".join(lines) + "\n"


@dataclass
class Tools:
    bwrap: str
    strace: str


def find_tools() -> Tools:
    from core.deliver import sandbox_command
    bwrap = (sandbox_command() or [None])[0]
    strace = next((p for p in STRACE_PATHS if os.access(p, os.X_OK)), None)
    if bwrap is None:
        raise SuggestError("bwrap is not installed: the traced test run is never made outside its jail (a "
                           "shared host's card must be impossible to touch)")
    if strace is None:
        raise SuggestError("strace is not installed: nothing can be traced")
    return Tools(bwrap, strace)


def jail_argv(tools: Tools, *, run_dir: Path, trace: Path, argv: list[str]) -> list[str]:
    """strace (outside, its trace outside the sandbox) around the delivery sandbox: an empty root,
    the toolchain read-only, a fresh /dev with no device node, no network, a new session, own pid,
    ipc and uts namespaces, and `run_dir` the only writable bind and the cwd."""
    from core.deliver import _sandbox_prefix
    run_dir, trace = Path(run_dir), Path(trace)
    if run_dir == trace.parent or run_dir in trace.parents:
        raise SuggestError("the trace must be written outside the sandbox's writable directory")
    return [tools.strace, "-f", "-qq", "--pidns-translation", "-e", "trace=%file,%process", "-o", str(trace),
            *_sandbox_prefix([tools.bwrap], run_dir, run_dir), *argv]


ENV_ALLOW = ("LANG", "LC_ALL", "LC_CTYPE", "TZ", "TERM")


def cpu_env(run_dir: Path | None = None) -> dict:
    """An allow-listed environment (PATH, a fresh HOME in the run directory, the locale) plus the
    CPU-only one: nothing else of the caller's environment (no token, no agent socket) goes in."""
    from core.providers import provider
    hide = provider("cpu_only_env")
    if hide is None:
        raise SuggestError("the amd provider cpu_only_env is missing: the run cannot be held off the card")
    env = {"PATH": "/usr/bin:/bin", "TMPDIR": "/tmp"}
    env.update({k: os.environ[k] for k in ENV_ALLOW if k in os.environ})
    if run_dir is not None:
        env["HOME"] = str(Path(run_dir) / "home")
    env.update(hide())
    return env


def _safe_run_dirs(root: Path, base: Path, run_dir: Path) -> None:
    """Refuse (SuggestError) before anything is removed when work/, the run directory or the
    sandbox directory is a symlink, or when they resolve anywhere but <root>/work/...: a planted
    link must never let the cleanup delete a directory outside the project."""
    from core.tree import UnsafeWorkDirError, _assert_safe_workdir
    work = Path(root) / "work"
    for path in (work, base, run_dir, base / "trace.txt"):
        if path.is_symlink():
            raise SuggestError(f"{path} is a symlink: the run directory is never reached through a link")
    real_work = Path(root).resolve() / "work"
    if os.path.lexists(base) and base.resolve() != real_work / RUN_DIR:
        raise SuggestError(f"{base} resolves to {base.resolve()}, outside {real_work}")
    try:
        _assert_safe_workdir(run_dir)
    except UnsafeWorkDirError as exc:
        raise SuggestError(str(exc)) from None


def materialise_baseline(project, root: Path, run_dir: Path) -> dict:
    """{component: tree} at <run_dir>/<component> (where the test_runner contract finds a tree: the
    cwd's <component>, as in a delivery): each pinned commit, NO patches."""
    from core import tree as coretree
    trees = {}
    empty = Path(root) / "work" / RUN_DIR / "no-patches"
    empty.mkdir(parents=True, exist_ok=True)
    for c in project.components:
        if c.name in ("adapters", "home"):
            raise SuggestError(f"a component named {c.name!r} would collide with the run directory's own")
        dest = Path(run_dir) / c.name
        coretree.materialise(c.source, c.sha, str(empty), str(dest))
        trees[c.name] = dest
    return trees


def _adapter_argv(project, root: Path, run_dir: Path, trees: dict, target: str, out: Path) -> list[str]:
    """The test_runner argv as it runs in the sandbox: adapters/ paths point at the copy in the run
    directory, {tree:<component>} at the baseline tree."""
    adapters = (Path(root) / "adapters").resolve()
    argv = []
    for a in project.adapters["test_runner"]:
        for name, t in trees.items():
            a = a.replace("{tree:" + name + "}", str(t))
        cand = (Path(root) / a).resolve() if not Path(a).is_absolute() else Path(a)
        if cand.exists() and (cand == adapters or adapters in cand.parents):
            a = str(Path(run_dir) / "adapters" / cand.relative_to(adapters))
        argv.append(a)
    return argv + ["--target", target, "--out", str(out)]


def suggest(root: Path, *, report_only: bool = False, targets_dir: Path | None = None, runner=None,
            materialiser=None, frozen=None, tools: Tools | None = None, env: dict | None = None) -> dict:
    """Run the tests once, traced, and build the report. `runner(argv, cwd, env) -> returncode`,
    `materialiser(project, root) -> {component: tree}` and `frozen(root) -> globs | None` are
    injectable (tests); by default the jail, core.tree and the freeze commit's surface."""
    from core.project import load_project
    root = Path(root).resolve()
    project = load_project(root, targets_dir=targets_dir)
    frozen_globs = (frozen or surface.frozen_surface)(root)
    if frozen_globs is not None and not report_only:
        raise SuggestError("the project is frozen: its test surface is binding now. Run with --report-only "
                           "to see what a NEW freeze should add")
    if not project.targets:
        raise SuggestError("project.yaml lists no target")
    if "test_runner" not in project.adapters:
        raise SuggestError("project.yaml has no test_runner adapter")
    tools = tools or find_tools()
    base = root / "work" / RUN_DIR
    run_dir = base / SANDBOX_DIR
    _safe_run_dirs(root, base, run_dir)
    if run_dir.exists():
        shutil.rmtree(run_dir)
    (run_dir / "home").mkdir(parents=True)
    if (root / "adapters").is_dir():
        shutil.copytree(root / "adapters", run_dir / "adapters", symlinks=True)
    env = env if env is not None else cpu_env(run_dir)
    trees = (materialiser or materialise_baseline)(project, root, run_dir)
    trace = base / "trace.txt"
    if trace.exists():
        trace.unlink()
    out = run_dir / "test_run.json"
    argv = jail_argv(tools, run_dir=run_dir, trace=trace,
                     argv=_adapter_argv(project, root, run_dir, trees, project.targets[0], out))
    if runner is None:
        def runner(a, cwd, e):
            return subprocess.run(a, cwd=cwd, env=e, timeout=RUN_TIMEOUT_S, stdin=subprocess.DEVNULL,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode
    code = runner(argv, str(run_dir), env)
    if code != 0:
        raise SuggestError(f"the test_runner adapter exited {code} on the baseline tree (2: it could not run): "
                           f"no proposal is made from a run that did not happen")
    if not trace.is_file():
        raise SuggestError(f"the traced run left no trace (exit {code})")
    paths = parse_trace(trace.read_text(encoding="utf-8", errors="replace"), str(run_dir))
    observed = observe(paths, trees)
    empty = sorted(name for name, files in observed.items() if not files)
    if empty:
        raise SuggestError(f"the traced run read no file in the tree of {', '.join(empty)}: no proposal is made "
                           f"from a run that saw nothing there")
    candidates = {name: static_candidates(t) for name, t in trees.items()}
    globs = surface.fence(project.test_surface, frozen_globs) if frozen_globs is not None else list(project.test_surface)
    report = propose(observed, candidates, globs)
    report["tests_exit"] = code
    report["report_only"] = frozen_globs is not None
    return report


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog=f"python3.10 -I CORE/bin/aec {MODULE}",
                                 description="propose test_surface globs from what the tests read (an aid)")
    ap.add_argument("--root", type=Path, required=True)
    ap.add_argument("--report-only", action="store_true",
                    help="after a freeze: only report what a NEW freeze should add")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--targets-dir", type=Path, default=None)
    args = ap.parse_args(argv)
    try:
        report = suggest(args.root, report_only=args.report_only, targets_dir=args.targets_dir)
    except (SuggestError, ValueError, OSError, subprocess.SubprocessError) as exc:
        print(f"{MODULE}: cannot suggest: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001 - e.g. the project cannot be loaded or materialised
        print(f"{MODULE}: cannot suggest: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    sys.stdout.write(json.dumps(report, indent=2, sort_keys=True) + "\n" if args.json else render(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
