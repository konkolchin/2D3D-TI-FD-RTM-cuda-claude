"""The test surface: a fence around everything that decides what is tested and what counts as passing.

A detector that enumerates weakening forms is always one form behind an agent told to make
things green. So the gate is turned round: the project declares its TEST SURFACE as data
(project.yaml `test_surface`, a protected key under the freeze) - globs for test sources,
conftest and runner configuration, the build files' test lists, comparison scripts and their
thresholds, reference inputs and input decks, expected-value files. Every patch of the series is
then judged in one of three outcomes:

  pass                  the series touches nothing in the surface;
  weakening_found       it touches the surface and a recognised weakening rule matches
                        (core.weakening.detect): fail, class port;
  test_surface_touched  it touches the surface in any other way: escalated, class hitl - not
                        green and not a port red. A human decides; only a decision recorded for
                        this exact change (approve_test_surface_change, its answer naming
                        surface_sha256) lets the gate pass, and the pass says who approved it.

Globs match the paths INSIDE the patches, as `git apply -p1` reads them (relative to the
component's source tree, where a port's tests live). `**` spans directories, `*` and `?` stay
within one. A path the detector's own test-file pattern recognises (test_*.py, *_test.cc,
conftest.py, ...) is in the surface whatever the globs say; so is a file whose header cannot be
read. The project's own files (refs/, adapters/, selftest/) are bound by the freeze, not here.

What this gate cannot see, stated: anything outside the globs passes - a data file or a helper
the tests read that the project did not list can be changed by a patch, and the gate says pass
(the freeze prints the surface with that sentence). Equally: a patch OUTSIDE the surface that defeats a test - a
product-code branch that detects the test and returns the expected value. The selftest's
out_of_tolerance case and the remote reproduction are the defences against that.

`decided_by` in the decision log is self-declared: the log records who said they decided, it does
not authenticate them. An AI is refused by core.loop.autonomy (the question is reserved).
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from core.weakening import detect

APPROVE_QUESTION = "approve_test_surface_change"
PASS, WEAKENING_FOUND, TEST_SURFACE_TOUCHED = "pass", "weakening_found", "test_surface_touched"

# What init_project's template offers; a project edits it. Paths are inside the component trees.
DEFAULT_SURFACE = (
    "**/test/**", "**/tests/**", "**/testing/**", "**/unittest/**", "**/unittests/**",
    "**/test_*.py", "**/*_test.py", "**/*_test.cc", "**/*_test.cpp", "**/*_test.cu", "**/*_test.hip",
    "**/conftest.py", "**/pytest.ini", "**/setup.cfg", "**/tox.ini", "**/pyproject.toml",
    "**/CMakeLists.txt", "**/*.cmake", "**/CTestTestfile.cmake", "**/Makefile", "**/*.mk",
    "**/*.deck", "**/*.inp", "**/expected*", "**/reference*", "**/*.ref",
)


def glob_regex(glob: str) -> re.Pattern:
    """A path glob as a regex over a whole relative path: `**/` any directories (or none),
    `**` anything, `*` within one component, `?` one character within one component."""
    out, i = [], 0
    while i < len(glob):
        if glob.startswith("**/", i):
            out.append(r"(?:[^/]+/)*")
            i += 3
        elif glob.startswith("**", i):
            out.append(r".*")
            i += 2
        elif glob[i] == "*":
            out.append(r"[^/]*")
            i += 1
        elif glob[i] == "?":
            out.append(r"[^/]")
            i += 1
        else:
            out.append(re.escape(glob[i]))
            i += 1
    return re.compile("".join(out))


def surface_problems(globs) -> list[str]:
    """Why a declared surface cannot be used (empty, or a glob that is not a plain relative glob)."""
    if not globs:
        return ["project.yaml declares no test_surface: nothing fences what is tested, so no "
                "change to a test could be seen - declare its globs (init_project's template lists "
                "the common ones)"]
    problems = []
    for g in globs:
        if not isinstance(g, str) or not g or g.startswith("/") or ".." in g.split("/") or "\0" in g:
            problems.append(f"test_surface glob {g!r} is not a relative path glob")
    return problems


def _irregular(path: str) -> bool:
    """A path whose spelling another reader could normalise differently: a leading or doubled
    slash, a `.` or `..` component, a trailing slash, a backslash. It is never judged by glob."""
    parts = path.split("/")
    return (path.startswith("/") or "//" in path or path.endswith("/") or "\\" in path
            or any(p in (".", "..") for p in parts))


def in_surface(path: str, globs) -> bool:
    if not path or path == "/dev/null":
        return False
    if "\0" in path or _irregular(path) or detect.TEST_FILE.search(path):
        return True
    return any(glob_regex(g).fullmatch(path) for g in globs)


@dataclass
class Judgement:
    outcome: str
    findings: list[dict] = field(default_factory=list)
    touched: list[dict] = field(default_factory=list)   # {patch, file}
    hunks: list[str] = field(default_factory=list)      # the touched files' diff text, for the human
    surface_sha256: str | None = None


def _frame(part: str) -> bytes:
    """One hashed field, length-prefixed: no text (a NUL in a patch included) can shift a boundary."""
    data = part.encode("utf-8", errors="surrogateescape")
    return len(data).to_bytes(8, "big") + data


def _paths(fd: detect.FileDiff) -> list[str]:
    return [p for p in (fd.old_path, fd.new_path, fd.source, fd.destination, *(fd.header_paths or []))
            if p and p != "/dev/null"]


def judge(series: list[tuple[str, str]], globs) -> Judgement:
    """`series`: (patch name, patch text) in apply order. The outcome, the rule findings, the
    surface files touched and the sha256 over them: everything AHEAD of the patch in the series
    (which fixes its position too), its name, the file and its full diff text, in order - so an
    approval of one series never carries to another, re-ordered or amended, where an earlier
    patch changed what a hunk applies to."""
    findings, touched, hunks = [], [], []
    digest = hashlib.sha256()
    digest.update(_frame(f"series of {len(series)}"))
    before = hashlib.sha256()   # every patch ahead of this one: what its hunks apply on top of
    for name, text in series:
        ahead = before.hexdigest()
        before.update(_frame(name) + _frame(text))
        for fd in detect.parse(text):
            for f in detect.scan_filediff(fd):
                findings.append({"patch": name, "rule": f.rule, "file": f.file, "detail": f.detail})
            paths = _paths(fd)
            if fd.unreadable or not paths or any(in_surface(p, globs) for p in paths):
                file = fd.new_path if fd.new_path and fd.new_path != "/dev/null" else (fd.old_path or "?")
                touched.append({"patch": name, "file": file})
                body = "\n".join(fd.raw)
                hunks.append(f"=== {name}: {file}\n{body}")
                for part in (ahead, name, file, body):
                    digest.update(_frame(part))
    sha = digest.hexdigest() if touched else None
    if findings:
        return Judgement(WEAKENING_FOUND, findings, touched, hunks, sha)
    if touched:
        return Judgement(TEST_SURFACE_TOUCHED, findings, touched, hunks, sha)
    return Judgement(PASS)


def frozen_surface(root: Path, rev: str = "HEAD") -> list[str] | None:
    """test_surface as it stood in the FREEZE commit's project.yaml - united over the first freeze
    and every re-freeze after it - read from git; None when
    `rev` holds no freeze artifact. After a freeze the fence is this surface united with the
    current one: narrowing project.yaml after the freeze fences nothing less (widening is
    honoured). Before any freeze nothing binds the surface: it becomes binding when the person
    sees it printed by the freeze command. A freeze artifact that cannot be read raises."""
    import yaml
    from core import frozen, gitenv
    rel = f"{frozen.EVIDENCE_DIRNAME}/{frozen.ARTIFACT_NAME}.json"
    if gitenv.run(Path(root), "rev-parse", "-q", "--verify", f"{rev}^{{commit}}").returncode != 0:
        return None                                  # no commit yet (a project's first): no freeze either
    if gitenv.read_blob(Path(root), rev, rel) is None:
        sums = f"{frozen.REFS_DIRNAME}/{frozen.SUMS_NAME}"
        ever = gitenv.run(Path(root), "rev-list", "--full-history", "-n", "1", rev, "--", rel, sums)
        if ever.returncode != 0 or ever.stdout.strip():
            # a freeze was made in this history (its artifact or SHA256SUMS was committed once): gone now,
            # the frozen surface cannot be read, so nothing is judged against a narrower one
            raise ValueError(f"the history of {rev} holds a freeze, but {rev} holds no freeze artifact: the "
                             f"frozen surface cannot be read")
        return None
    art, problems = frozen._read_freeze_at(Path(root), rev)
    if art is None:
        raise ValueError("the freeze artifact cannot be read: " + "; ".join(problems))
    forged = frozen._artifact_in_git(Path(root), art["payload"]["refs_commit"], rev=rev, worktree=False)
    if forged:  # committed more than once, or not directly on the freeze commit
        raise ValueError("the freeze artifact does not hold: " + "; ".join(forged))
    # Every freeze of the history, the first and each re-freeze the person decided: a re-freeze
    # never narrows the fence, as narrowing project.yaml after a freeze never does.
    links, _ = frozen.freeze_links(Path(root), rev)
    globs: list[str] = []
    for _, payload in links:
        blob = gitenv.read_blob(Path(root), payload["refs_commit"], "project.yaml")
        if blob is None:
            raise ValueError("the freeze commit holds no project.yaml")
        value = (yaml.safe_load(blob.decode("utf-8")) or {}).get("test_surface") or []
        if not isinstance(value, list):
            raise ValueError("the frozen project.yaml's test_surface is not a list")
        globs += [str(g) for g in value if str(g) not in globs]
    return globs


def fence(current, frozen_globs) -> list[str]:
    """The globs judged: the frozen surface united with the current one (frozen first)."""
    out = []
    for g in list(frozen_globs or []) + list(current or []):
        if g not in out:
            out.append(g)
    return out


def approval_answer(sha: str) -> str:
    return f"approve sha256:{sha}"


def approval(log: Path, sha: str | None) -> dict | None:
    """The recorded human decision approving exactly this surface change, or None.

    Only an entry for APPROVE_QUESTION whose answer names this sha256, decided by someone other
    than "ai", counts; the last such entry wins. An unreadable log approves nothing. Where the
    host has a trust root, only a line the person signed counts (core.decisions)."""
    from core import decisions
    if not sha:
        return None
    try:
        lines = Path(log).read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    found = None
    for line in lines:
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if (isinstance(entry, dict) and entry.get("question") == APPROVE_QUESTION
                and entry.get("answer") == approval_answer(sha)
                and isinstance(entry.get("decided_by"), str)
                and entry["decided_by"].strip().lower() not in ("", "ai")
                and decisions.accepted(log, entry)):   # signed, where the host's trust root requires it
            found = {"by": entry["decided_by"], "at": entry.get("at"), "surface_sha256": sha}
    return found
