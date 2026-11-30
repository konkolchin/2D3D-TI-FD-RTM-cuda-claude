"""The frozen reference: verify it, freeze it, and refuse every gate over a broken freeze.

A project's `refs/` is its ground truth -- datasets, expected answers, the
quarantine manifest. A gate that evaluates against a changed reference gives a
confident, wrong answer. Nothing here relies on an agent hook: the freeze is
re-checked inside every gate, and core/githooks/ adds a git-level tripwire.

    verify(refs_dir)        refs/ against its SHA256SUMS (`<sha256>  <relpath>`
                            per file, paths relative to refs/): a changed,
                            missing or unlisted file, any symlink (a linked
                            directory is never entered), an absent, empty or
                            unparseable SHA256SUMS, an entry escaping the tree.
    freeze(root, *, pins_hash, recipe_hash)
                            writes refs/SHA256SUMS and commits refs/ alone
                            (that commit is refs_commit), then writes the
                            evidence artifact `reference_freeze` (gate
                            reference_freeze, target common, payload
                            {refs_commit, sums_sha256, recipe_hash_at_freeze})
                            through core.evidence and commits it alone in a
                            second commit: evidence/ is tracked, so a clone
                            carries the freeze. A second freeze is refused --
                            the artifact on disk or refs/SHA256SUMS in HEAD
                            is enough: changing the reference is the person's
                            decision. With refreeze=True it supersedes the
                            current freeze, only under the person's recorded
                            refreeze_reference for exactly that freeze (see
                            "the person's re-freeze" below).
    assert_frozen(root, *, remote="origin")
                            problems with the freeze; empty means it holds.
    gate_preamble(root, *, gate, remote="origin")
                            called by EVERY gate entry point before it
                            evaluates; raises FrozenError (class env, exit 1).
    env_artifact(error, ...)
                            the evidence artifact a gate entry writes for it.

assert_frozen reports:

  * no reference_freeze artifact, or one that is not valid evidence; one
    that is not committed, differs from the committed one, was changed in
    any commit after the one that added it (a freeze is written once) other
    than by a re-freeze the person decided (freeze_links: each such link
    alone on its own refs_commit, naming the freeze before it and carrying
    the decision), or was not committed alone directly on refs_commit.
    History is walked with --full-history, so a merge cannot hide a commit
    on its other side;
  * refs/ differing from SHA256SUMS, or SHA256SUMS differing from the one
    frozen (sums_sha256);
  * a freeze commit missing from HEAD's history; refs/ at HEAD differing
    from refs/ at the freeze commit; any commit in HEAD's full history that
    touched refs/ and is neither the freeze commit nor older than it;
  * a freeze that is not pushed: refs_commit is not an ancestor of the
    remote-tracking ref `refs/remotes/<remote>/<branch>`. Nothing is fetched,
    so a stale tracking ref reads as "not pushed" -- the conservative side; the
    message says push or fetch;
  * a commit touching patches/ that is not a descendant of the FIRST freeze
    commit: every patch is written against a reference already frozen, and a
    later re-freeze does not unmake that.

The preamble also compares the installed git hooks with the pinned core's
(through git's effective hooks path) and the pinned core with the commit
core.lock names, re-derived in the running core's own repository. It returns
the core-copy state, which every gate artifact records as payload.core_copy:
"verified against <commit>", or "not independently verified" - the checks ran
from a copy of the core that nothing outside the project has confirmed (the
normal case: gates run from the pinned .core/, which is no git checkout).
Plainly: run from .core/, an EDITED pinned core still reads only "not
independently verified" - the copy cannot check itself; verify-core, run from
a trusted checkout, is what settles it (and binds core.lock to the commit the
freeze recorded).
`python3.10 -I <trusted core>/bin/aec core.frozen verify-core --project P`
settles it from a checkout the agent does not control.

The reference_freeze gate (`--gate reference_freeze --target common --root R`)
writes nothing on a pass: its pass artifact is the committed
evidence/reference_freeze.json. A failing run writes
evidence/reference_freeze-env.json (class env); while it is present the cell
is red however old the pass artifact is, and the next passing run removes it
through core.evidence. The env file is git-ignored in a project: it reports
the working tree at one moment, not a fact for history, and every gate run
derives it again.

What these checks do NOT cover (also in AGENTS.md):

  * objects other than the blobs compared are not re-hashed: git checks a
    loose object's hash itself, a packed one it does not (`git fsck --full`);
  * a `git` earlier on PATH can answer anything, and the core cannot stop it;
  * an adapter, a separate program, reads refs/ itself: read_ref() covers
    only what a gate reads through it;
  * "pushed" is read from a local ref: gates use no network, so the anchor is
    the freeze commit the person holds and a remote refusing force-pushes.

The recipe_hash exemption: the freeze precedes every patch, so the recipe_hash
recorded in reference_freeze is by construction the pre-patch one and differs
from the current hash for the rest of the project. reference_freeze is
therefore NOT subject to the verdict's recipe_hash staleness rule; its validity
is exactly what assert_frozen establishes. No other gate is exempt.

A gate entry point, the whole contract:

    try:
        frozen.gate_preamble(root, gate=GATE)
    except frozen.FrozenError as exc:
        write_evidence(frozen.env_artifact(exc, target=..., block=..., pins_hash=...,
                                           recipe_hash=...), name)
        return exc.exit_code        # 1; env failures are never fixed by patching source

CLI:

    python3.10 -I bin/aec core.frozen freeze --root R [--targets-dir D] [--remote NAME] [--refreeze]
    python3.10 -I bin/aec core.frozen approve-refreeze --root R --decided-by NAME --reason TEXT
    python3.10 -I bin/aec core.frozen verify [REFS_DIR]
    python3.10 -I bin/aec core.frozen check [--remote NAME]

Exit 0 intact, 1 problems (each named on stderr), 2 usage. Paths default to
the project root (core.paths.project_root()).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

from core import gitenv
from core.paths import CORE_ROOT, project_root

REFS_DIRNAME = "refs"
SUMS_NAME = "SHA256SUMS"
PATCHES_DIRNAME = "patches"
GATE = "reference_freeze"
ARTIFACT_NAME = "reference_freeze"
EVIDENCE_DIRNAME = "evidence"
COMMON = "common"
FREEZE_MESSAGE = "freeze: refs/ (reference_freeze)"
ENV_ARTIFACT_NAME = "reference_freeze-env"
CORE_COPY = ".core"
CORE_LOCK = "core.lock"
SCOPE_FILE = "scope.yaml"
HOOKS = ("pre-commit", "pre-push")
NOT_VERIFIED = "not independently verified"
PROJECT_FILE = "project.yaml"
PINS_FILE = "pins.yaml"
BUDGETS_FILE = "budgets.yaml"

# The rule, for every key project.yaml has or will have: protected is anything that decides
# WHICH gates run, WHAT they run, or what counts as passing. Classify a new key by it.
# What project.yaml must keep from the freeze on, because it decides whether a cell goes green.
# A change to one of these top-level keys after the freeze leaves the affected cells
# not_verified until a new freeze (orchestrator's ruling); a change to any other key is a
# visible fact, like the budgets. changed_since_freeze names them "project.<key>", and each
# adapter on its own, "project.adapters.<name>" - every adapter is protected.
PROTECTED_PROJECT_KEYS = {
    "delivery": "how the result is delivered and sandboxed (delivery.require_sandbox, .sandbox)",
    "targets": "which hardware the cells are about",
    "adapters": "every adapter: the tests and reference adapters are judged, the provenance adapter "
                "reports where the computation ran, the build adapter makes what is tested and delivered",
    "selftest": "the cases (and their selftest/ patch files) that prove each gate can go red",
    "layers": "which gates make up the ladder: a gate dropped after the freeze would let a cell go "
              "green without it",
    "test_surface": "what the weakening gate fences as the tests: a glob dropped after the freeze would let a "
                    "test change pass unseen",
}
# Freeze-payload fields whose change after the freeze binds the verdict (not_verified):
# what is verified and against which hardware facts. budgets_hash is only a visible fact.
PROTECTED_FIELDS = ("scope_hash", "target_profiles_hash", "targets_dir")
ARTIFACT_MESSAGE = "freeze: evidence/reference_freeze.json"
BUF = 1 << 20

# `<64 hex>`, the sha256sum separator (two spaces, or a space and '*'), the path.
LINE = re.compile(r"^([0-9a-fA-F]{64}) [ *]?(.+)$")
_SHA1 = re.compile(r"^[0-9a-f]{40}$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")


# The closed list of reasons a preamble refuses (payload.reason_code of an env artifact), most
# specific first: the selftest expects one of these, and a reader can act on it.
REASON_CODES = ("sums_mismatch", "not_frozen", "history", "not_pushed", "hooks", "core_copy",
                "targets_dir", "untracked_in_frozen_dir", "freeze_env")


def freeze_reason(problems) -> str | None:
    """The reason code of assert_frozen's problems (None when there are none)."""
    problems = list(problems)
    if not problems:
        return None
    if any(p.startswith("mismatch: ") for p in problems):
        return "sums_mismatch"
    if any("never frozen" in p or "is not frozen" in p or "not a valid" in p or "is not at HEAD" in p
           for p in problems):
        return "not_frozen"
    if any(w in p for p in problems for w in ("was changed", "changed after", "history", "is not the commit "
                                              "right after", "does not exist in this repository",
                                              f"touches {PATCHES_DIRNAME}/", "is not committed")):
        return "history"
    if any("is not pushed" in p or "is detached" in p or "default branch" in p for p in problems):
        return "not_pushed"
    return "freeze_env"


class FrozenError(RuntimeError):
    """The freeze does not hold, or cannot be made. Class env, exit code 1."""

    cls = "env"
    exit_code = 1

    def __init__(self, message: str, problems=(), *, gate: str | None = None,
                 core_copy: str | None = None, run: dict | None = None, reason_code: str | None = None):
        self.problems = tuple(problems)
        self.gate = gate
        self.core_copy = core_copy
        self.run = run
        if reason_code is not None and reason_code not in REASON_CODES:
            raise ValueError(f"reason_code {reason_code!r} is not in REASON_CODES")
        self.reason_code = reason_code or "freeze_env"
        text = message + "".join(f"\n  {p}" for p in self.problems)
        super().__init__(text)


# --- verify ------------------------------------------------------------------

def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(BUF), b""):
            h.update(chunk)
    return h.hexdigest()


def parse_sums(text: str) -> tuple[dict[str, str], list[str]]:
    """({relpath: expected sha256}, [parse problems])."""
    entries: dict[str, str] = {}
    problems: list[str] = []
    for n, raw in enumerate(text.splitlines(), 1):
        if not raw.strip():
            continue
        m = LINE.match(raw)
        if not m:
            problems.append(f"{SUMS_NAME} line {n}: unparseable {raw!r}")
            continue
        expected, rel = m.group(1).lower(), m.group(2).strip()
        if rel in entries:
            problems.append(f"{SUMS_NAME}: duplicate entry for {rel}")
        entries[rel] = expected
    return entries, problems


def verify(refs_dir: Path) -> list[str]:
    """Problems with `refs_dir` against its SHA256SUMS; empty means it matches exactly."""
    refs_dir = Path(refs_dir)
    if refs_dir.is_symlink():
        return [f"{REFS_DIRNAME}/ is a symlink ({refs_dir} -> {os.readlink(refs_dir)}): the frozen "
                f"reference is a plain directory of the project, never a link to one elsewhere"]
    sums_path = refs_dir / SUMS_NAME
    if not sums_path.is_file():
        return [f"{SUMS_NAME} not found under {refs_dir}: the reference is not frozen"]

    entries, problems = parse_sums(sums_path.read_text(encoding="utf-8"))
    if not entries and not problems:
        problems.append(f"{SUMS_NAME} lists no files")

    refs_root = refs_dir.resolve()
    for rel, expected in sorted(entries.items()):
        # An absolute or `..` entry would let a crafted SHA256SUMS hash a file
        # outside the tree; the resolved path is re-checked for symlinks.
        if os.path.isabs(rel) or ".." in Path(rel).parts:
            problems.append(f"unsafe: {rel} escapes the refs tree (absolute or ..)")
            continue
        target = refs_dir / rel
        resolved = target.resolve()
        if resolved != refs_root and refs_root not in resolved.parents:
            problems.append(f"unsafe: {rel} resolves outside the refs tree")
            continue
        if target.is_symlink():
            continue  # reported below, with every other symlink
        if not target.is_file():
            problems.append(f"missing: {rel} is listed but absent")
            continue
        actual = sha256_file(target)
        if actual != expected:
            problems.append(f"mismatch: {rel} ({actual} != {expected})")

    for path in _walk(refs_dir):
        rel = path.relative_to(refs_dir).as_posix()
        if path.is_symlink():
            problems.append(f"symlink: {rel} -- a frozen reference holds plain files only")
        elif not path.is_dir() and not path.is_file():
            problems.append(f"special file: {rel} (a FIFO, device or socket) -- a frozen reference "
                            f"holds plain files only")
        elif path.is_file() and rel != SUMS_NAME and rel not in entries:
            problems.append(f"unlisted: {rel} exists but is not in {SUMS_NAME}")
    return problems


# What the freeze binds lives in these directories, and a clone carries only what git tracks: a
# file there that git does not track, or ignores, is refused at the freeze and stops every gate
# after it (the toy walk, 2026-11-19, wall 12). Bytecode is refused outright under adapters/ and
# selftest/, at any depth, tracked or not (the orchestrator's ruling on r157's return): Python
# imports a cached .pyc whose header matches its source, and an adapter started through another
# launcher (sh, env) that execs python -I reads it whatever the core's own launch flags say. The
# core's own adapter launches keep their cache outside the project (core.adapters.isolate_bytecode),
# so they never create one; one made by a hand run is named, to delete.
FROZEN_DIRS = (REFS_DIRNAME, "adapters", "selftest")
NO_BYTECODE_DIRS = ("adapters", "selftest")
BYTECODE_DIR = "__pycache__"
BYTECODE_SUFFIXES = (".pyc", ".pyo")
BYTECODE_REFUSAL = "delete it; core-run adapters never create one"


def _bytecode_entries(root: Path) -> list[tuple[str, str]]:
    """[(relpath, problem)] for every entry under NO_BYTECODE_DIRS, at any depth, tracked or not,
    that is bytecode or could hold it: anything NAMED __pycache__ whatever its type (a directory, a
    link live or dangling - a dangling one is listed among the files, and its target may appear
    later - or a plain file), and any entry with a bytecode suffix, a link included."""
    root = Path(root)
    out = []
    for d in NO_BYTECODE_DIRS:
        top = root / d
        if not top.is_dir() or top.is_symlink():
            continue
        for dirpath, dirnames, filenames in os.walk(top, followlinks=False):
            here = Path(dirpath)
            for name in sorted(dirnames + filenames):
                rel = (here / name).relative_to(root).as_posix()
                if name == BYTECODE_DIR:
                    out.append((rel, f"{rel}/ is a bytecode cache: {BYTECODE_REFUSAL}"))
                elif name.endswith(BYTECODE_SUFFIXES):
                    out.append((rel, f"{rel} is bytecode: {BYTECODE_REFUSAL}"))
            dirnames[:] = [n for n in dirnames if n != BYTECODE_DIR]
    return sorted(out)


def bytecode_in_frozen_dirs(root: Path) -> list[str]:
    """One problem per bytecode entry under NO_BYTECODE_DIRS (_bytecode_entries)."""
    return [problem for _, problem in _bytecode_entries(root)]


def untracked_in_frozen_dirs(root: Path, *, freezing: bool = False) -> list[str]:
    """One problem per file under FROZEN_DIRS that git does not track (ignored ones included), and
    per bytecode cache or file under NO_BYTECODE_DIRS (bytecode_in_frozen_dirs). `freezing`: the
    freeze commits refs/ itself, so there only a file git ignores (which that commit would leave
    out) is a problem."""
    root = Path(root)
    present = [d for d in FROZEN_DIRS if (root / d).is_dir() and not (root / d).is_symlink()]
    entries = _bytecode_entries(root)
    reported = {rel for rel, _ in entries}

    def named(r: str) -> bool:  # only what the bytecode walk itself reported is left to it
        return r in reported or any(r.startswith(rel + "/") for rel in reported)
    rels = set()
    for d in present:
        extra = ("--ignored", "--exclude-standard") if freezing and d == REFS_DIRNAME else ()
        out = _git(root, "ls-files", "-z", "--others", *extra, "--", d).stdout
        rels.update(r for r in out.split("\0") if r and not named(r))
    return [problem for _, problem in entries] + [
        f"{rel} is not tracked; commit it or remove it - a frozen {rel.split('/', 1)[0]}/ must be "
        f"reproducible from the commit" for rel in sorted(rels)]


def _walk(top: Path) -> list[Path]:
    """Every entry under `top`, sorted; a symlinked directory is listed, never entered."""
    out = []
    for dirpath, dirnames, filenames in os.walk(top, followlinks=False):
        out += [Path(dirpath) / n for n in dirnames + filenames]
    return sorted(out)


def sums_for(refs_dir: Path) -> str:
    """The SHA256SUMS text for every file under refs_dir, sorted by path."""
    lines = []
    for path in _walk(Path(refs_dir)):
        rel = path.relative_to(refs_dir).as_posix()
        if path.is_symlink():
            raise FrozenError(f"refs/{rel} is a symlink; a frozen reference holds plain files only")
        if path.is_file() and rel != SUMS_NAME:
            lines.append(f"{sha256_file(path)}  {rel}\n")
    if not lines:
        raise FrozenError(f"{refs_dir} holds no file to freeze")
    return "".join(lines)


# --- git ---------------------------------------------------------------------

def _git(root: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    """git through core.gitenv: replacement objects are never honoured."""
    proc = gitenv.run(root, *args)
    if check and proc.returncode != 0:
        raise FrozenError(f"git {' '.join(args)} failed in {root}: {proc.stderr.strip()}")
    return proc


def _is_ancestor(root: Path, ancestor: str, descendant: str) -> bool:
    return _git(root, "merge-base", "--is-ancestor", ancestor, descendant, check=False).returncode == 0


# --- freeze ------------------------------------------------------------------

def artifact_path(root: Path) -> Path:
    return Path(root) / EVIDENCE_DIRNAME / f"{ARTIFACT_NAME}.json"


def freeze_identity(artifact: dict) -> str:
    """The identity of one freeze: sha256 of its artifact's canonical JSON. Every freeze and
    re-freeze writes a new artifact (its own refs_commit, at, supersedes), so a gate artifact
    recording the identity in payload.run.freeze_id is current under that freeze only (r205)."""
    text = json.dumps(artifact, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


def current_freeze_id(root: Path) -> str | None:
    """freeze_identity of evidence/reference_freeze.json as it is on disk, or None when it
    cannot be read as a JSON object (no freeze yet: no gate cell can be current)."""
    try:
        art = json.loads(artifact_path(root).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return freeze_identity(art) if isinstance(art, dict) else None


def protected(name: str) -> bool:
    """Whether a changed_since_freeze entry binds the verdict (not_verified) rather than being a
    visible fact: the protected freeze fields and the protected project.yaml keys."""
    if name in PROTECTED_FIELDS:
        return True
    return name.startswith("project.") and name[len("project."):].split(".", 1)[0] in PROTECTED_PROJECT_KEYS


def _canonical(value) -> str:
    return "sha256:" + hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


def _project_file(root: Path, path: Path) -> str | None:
    """A project file as hashed for an adapter: its bytes ("sha256:..."), prefixed by the link
    text when it is a link; a link out of the project is recorded by its text alone. None when
    `path` names no file."""
    root = Path(root).resolve()
    if not (path.is_symlink() or path.is_file()):
        return None
    real = path.resolve()
    link = ("link:" + os.readlink(path) + "|") if path.is_symlink() else ""
    if root in real.parents and real.is_file():
        return link + "sha256:" + sha256_file(real)
    return link + "outside the project" if link else None


def _adapters_tree(root: Path) -> dict[str, str]:
    """{relpath: "sha256:..." | "link:<text>"} of everything under <root>/adapters/."""
    return _project_tree(root, "adapters")


def _project_tree(root: Path, name: str) -> dict[str, str]:
    """{relpath: entry} of everything under <root>/<name>/ (see _project_file)."""
    top = Path(root) / name
    if not top.is_dir() or top.is_symlink():
        return {name: "link:" + os.readlink(top)} if top.is_symlink() else {}
    out = {}
    for path in _walk(top):
        rel = path.relative_to(root).as_posix()
        entry = _project_file(root, path)
        if entry is not None:
            out[rel] = entry
    return out


def project_keys_hash(root: Path) -> dict[str, str]:
    """{key: hash} of project.yaml's top-level keys, each adapter on its own ("adapters.<name>").

    An adapter's hash covers its command AND the whole adapters/ tree of the project (every
    file's bytes, every link's text): what an adapter runs - its program, a module it imports
    with -m, a helper beside it, a link swapped to another target - cannot change unseen. Any
    change there marks every adapter, the protected ones included: conservative by design.
    """
    import yaml
    root = Path(root)
    doc = yaml.safe_load((root / PROJECT_FILE).read_text(encoding="utf-8")) or {}
    tree = _adapters_tree(root)
    out = {}
    for key, value in (doc.items() if isinstance(doc, dict) else []):
        if key == "adapters" and isinstance(value, dict):
            for name, command in value.items():
                programs = {}
                for arg in (command if isinstance(command, list) else []):
                    if isinstance(arg, str) and arg and not arg.startswith("-"):
                        entry = _project_file(root, root / arg)
                        if entry is not None:
                            programs[arg] = entry
                out[f"adapters.{name}"] = _canonical({"command": command, "programs": programs,
                                                      "adapters_tree": tree})
        elif key == "selftest":
            out[str(key)] = _canonical({"value": value, "selftest_tree": _project_tree(root, "selftest")})
        else:
            out[str(key)] = _canonical(value)
    return out


def completeness_problems(root: Path) -> list[str]:
    """The onboarding answers a freeze stands on: none may be unanswered. A freeze is the person
    saying "this is the bar"; it is never made over a questionnaire nobody answered."""
    import yaml
    from core import pins, scope
    root = Path(root)
    problems = []
    try:
        problems += [f"{SCOPE_FILE}: {field} is unanswered" for field in scope.missing(root)]
        problems += [f"{SCOPE_FILE}: {path} is PROVISIONAL -- proposed, not confirmed; the person confirms it "
                     f"by removing it from `provisional`" for path in scope.provisional(root)]
    except Exception as exc:  # noqa: BLE001 - malformed is not answered
        problems.append(f"{SCOPE_FILE}: {type(exc).__name__}: {exc}")
    try:
        budgets = yaml.safe_load((root / BUDGETS_FILE).read_text(encoding="utf-8")) or {}
        default = (budgets.get("per_work_unit") or {}).get("default") if isinstance(budgets, dict) else None
        if not isinstance(default, dict) or "max_iterations" not in default:
            problems.append(f"{BUDGETS_FILE}: per_work_unit.default must set max_iterations")
        else:
            for key, value in default.items():
                if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                    problems.append(f"{BUDGETS_FILE}: per_work_unit.default.{key} is unset "
                                    f"(a cap is a non-negative integer)")
    except (OSError, yaml.YAMLError) as exc:
        problems.append(f"{BUDGETS_FILE}: not readable ({type(exc).__name__})")
    try:
        pins_doc = yaml.safe_load((root / PINS_FILE).read_text(encoding="utf-8"))
        problems += [f"{PINS_FILE}: {p}" for p in pins.validate(pins_doc)]
    except (OSError, yaml.YAMLError) as exc:
        problems.append(f"{PINS_FILE}: not readable ({type(exc).__name__})")
    return problems


def targets_dir_problems(root: Path, tdir: Path) -> list[str]:
    """targets_dir is the pinned core's own amd/targets, or a committed directory inside the
    project with no link anywhere on its way - never a path outside, never a link out."""
    from core.project import DEFAULT_TARGETS_DIR
    root, tdir = Path(root).resolve(), Path(tdir)
    if tdir.resolve() == DEFAULT_TARGETS_DIR.resolve():
        return []
    given = tdir if tdir.is_absolute() else Path.cwd() / tdir
    try:
        parts = Path(os.path.normpath(given)).relative_to(root).parts
    except ValueError:
        return [f"targets_dir {tdir} is neither the core's amd/targets nor inside the project"]
    walk = root
    for part in parts:  # the path as given, before any link is resolved
        walk = walk / part
        if walk.is_symlink():
            return [f"targets_dir {tdir}: {walk} is a link"]
    real = tdir.resolve()
    if real != root and root not in real.parents:
        return [f"targets_dir {tdir} is neither the core's amd/targets nor inside the project"]
    rel = ":(literal)" + real.relative_to(root).as_posix()
    dirty = _git(root, "status", "--porcelain", "--ignored", "--untracked-files=all", "--", rel,
                 check=False).stdout.strip()
    tracked = _git(root, "ls-files", "--", rel, check=False).stdout.strip()
    if dirty or not tracked:
        return [f"targets_dir {rel}/ is not committed as it is (a project's own profiles are committed)"]
    return []


def _under_freeze(root: Path, targets_dir: Path | None) -> dict:
    """What the freeze records beside the reference: the budgets, the scope and the target
    profiles it was made under, each as "sha256:" over the file's bytes. Raises FrozenError
    when one is missing: a project freezes only once onboarding wrote them."""
    from core.project import DEFAULT_TARGETS_DIR, ProjectError, load_project
    from core.state import BudgetsError, budgets_hash

    try:
        budgets = budgets_hash(root)
    except BudgetsError as exc:
        raise FrozenError(f"cannot freeze: {exc}") from None
    scope = root / SCOPE_FILE
    if not scope.is_file() or scope.is_symlink():
        raise FrozenError(f"cannot freeze: {scope} is missing (onboarding writes it)")
    given = DEFAULT_TARGETS_DIR if targets_dir is None else Path(targets_dir)
    tdir = given.resolve()
    unanswered = completeness_problems(root) + targets_dir_problems(root, given)  # as given: links count
    if unanswered:
        raise FrozenError("cannot freeze: the bar is not set", unanswered)
    lock = root / CORE_LOCK
    try:
        core_commit = str(json.loads(lock.read_text(encoding="utf-8"))["commit"])
    except (OSError, ValueError, KeyError, TypeError):
        raise FrozenError(f"cannot freeze: {lock} is missing or not readable (core.init_project "
                          f"writes it)") from None
    if not _SHA1.match(core_commit):
        raise FrozenError(f"cannot freeze: {lock} names {core_commit!r}, not a commit id")
    try:
        project = load_project(root, targets_dir=tdir)
    except ProjectError as exc:
        raise FrozenError(f"cannot freeze: the project does not load: {exc}") from None
    profiles = {t: "sha256:" + sha256_file(tdir / f"{t}.yaml") for t in project.targets}
    from core.evidence.write import stated_targets_dir
    return {"budgets_hash": budgets, "scope_hash": "sha256:" + sha256_file(scope),
            # {kind, path}: the same in every clone, no machine path (core.evidence.write)
            "target_profiles_hash": profiles, "targets_dir": stated_targets_dir(tdir, root),
            "core_commit": core_commit,
            "project_hash": "sha256:" + sha256_file(root / PROJECT_FILE),
            "project_keys_hash": project_keys_hash(root)}


def _refreeze_basis(root: Path) -> dict:
    """payload.supersedes of a re-freeze of `root`'s current freeze, or FrozenError naming why not:
    the freeze history must hold, the artifact on disk must be the committed one, and the decision
    log must hold the PERSON's refreeze_reference for exactly the current freeze."""
    rel = artifact_path(root).relative_to(root).as_posix()
    links, problems = freeze_links(root, "HEAD")
    if not links and not problems:
        raise FrozenError("--refreeze: HEAD holds no committed freeze, so there is nothing to supersede; "
                          "a first freeze is made without --refreeze")
    if problems:
        raise FrozenError("--refreeze: the freeze history does not hold, and a re-freeze supersedes only a "
                          "freeze that holds", problems, reason_code="history")
    try:
        committed = gitenv.read_blob(root, "HEAD", rel)
        on_disk = artifact_path(root).read_bytes()
    except (gitenv.ObjectError, OSError) as exc:
        raise FrozenError(f"--refreeze: the freeze artifact cannot be read ({exc})") from None
    if committed != on_disk:
        raise FrozenError(f"--refreeze: {rel} differs from the committed one; restore it first")
    prev_commit, prev = links[-1]
    decision = refreeze_approval(root / EVIDENCE_DIRNAME / DECISION_LOG, prev["refs_commit"], prev["sums_sha256"])
    if decision is None:
        raise FrozenError(f"REFUSED: no recorded decision {REFREEZE_QUESTION} by a person for the current freeze "
                          f"{prev['refs_commit'][:12]} (sha256:{prev['sums_sha256'][:12]}): a re-freeze is the "
                          f"person's decision, never an agent's. The person runs "
                          f"`{APPROVE_REFREEZE.format(root=shlex.quote(str(root)))}`")
    return {"refs_commit": prev["refs_commit"], "sums_sha256": prev["sums_sha256"], "artifact_commit": prev_commit,
            "generation": len(links) + 1, "decision": decision}


def freeze(root: Path, *, pins_hash: str, recipe_hash: str, targets_dir: Path | None = None,
           refreeze: bool = False) -> dict:
    """Freeze `<root>/refs/`; return the reference_freeze artifact written. Raises FrozenError.

    With `refreeze`, supersede the current freeze instead - only with the person's recorded
    refreeze_reference for exactly that freeze (_refreeze_basis); without it, an existing freeze
    refuses, as it always did."""
    from core.evidence.write import build_artifact, write_evidence

    root = Path(root)
    refs = root / REFS_DIRNAME
    supersedes = _refreeze_basis(root) if refreeze else None
    if supersedes is None and artifact_path(root).exists():
        raise FrozenError(f"{artifact_path(root)} exists: the reference is already frozen, and "
                          f"changing it is the person's decision ({REFREEZE_QUESTION}: approve-refreeze, "
                          f"then freeze --refreeze)")
    if supersedes is None and \
            _git(root, "cat-file", "-e", f"HEAD:{REFS_DIRNAME}/{SUMS_NAME}", check=False).returncode == 0:
        raise FrozenError(f"HEAD already holds {REFS_DIRNAME}/{SUMS_NAME}: the reference is already "
                          f"frozen, and changing it is the person's decision ({REFREEZE_QUESTION})")
    if supersedes is None and _freeze_in_history(root):
        raise FrozenError("the history of HEAD holds a freeze (its artifact or refs/SHA256SUMS was committed "
                          "once), though HEAD no longer does: a freeze is written once, and a second one would "
                          "only stand behind a misleading anchor. Restoring the freeze (reverting the commit that "
                          "removed it) or starting over is the person's decision, not this command's")
    if not refs.is_dir():
        raise FrozenError(f"{refs} is not a directory")
    strays = untracked_in_frozen_dirs(root, freezing=True)
    if strays:
        raise FrozenError("cannot freeze: a clone would not carry what the freeze binds", strays,
                          reason_code="untracked_in_frozen_dir")
    recorded = _under_freeze(root, targets_dir)  # before anything is written or committed
    sums = refs / SUMS_NAME
    sums.write_text(sums_for(refs), encoding="utf-8")
    problems = verify(refs)
    if problems:
        raise FrozenError(f"{refs} does not verify against the SHA256SUMS just written", problems)

    _git(root, "add", "--", REFS_DIRNAME)
    # A pathspec commit: refs/ alone, whatever else is staged stays staged.
    if _git(root, "diff", "--cached", "--quiet", "--", REFS_DIRNAME, check=False).returncode != 0:
        _git(root, "commit", "-q", "-m", FREEZE_MESSAGE, "--", REFS_DIRNAME)
    elif _git(root, "ls-files", "--error-unmatch", f"{REFS_DIRNAME}/{SUMS_NAME}", check=False).returncode != 0:
        raise FrozenError(f"{REFS_DIRNAME}/ could not be committed")
    # A re-freeze over an unchanged refs/ commits nothing there: its refs_commit is HEAD.
    refs_commit = _git(root, "rev-parse", "HEAD").stdout.strip()

    sums_sha256 = sha256_file(sums)
    extra = {"supersedes": supersedes} if supersedes is not None else {}
    artifact = build_artifact(gate=GATE, target=COMMON, block=GATE, cls="none", status="pass",
                              pins_hash=pins_hash, recipe_hash=recipe_hash, input_hashes=[sums_sha256],
                              payload={"refs_commit": refs_commit, "sums_sha256": sums_sha256,
                                       "recipe_hash_at_freeze": recipe_hash, **recorded, **extra})
    path = write_evidence(artifact, ARTIFACT_NAME, root / EVIDENCE_DIRNAME)
    # The artifact is tracked (a clone must carry it) and cannot sit in the
    # commit it names: a second pathspec commit, the artifact alone.
    rel = path.relative_to(root).as_posix()
    _git(root, "add", "--", rel)
    _git(root, "commit", "-q", "-m", ARTIFACT_MESSAGE, "--", rel)
    return artifact


# --- assert_frozen -------------------------------------------------------------

def _read_freeze(root: Path) -> tuple[dict | None, list[str]]:
    from core.evidence.validate import InvalidArtifactError, validate_artifact

    path = artifact_path(root)
    if not path.is_file():
        if _freeze_in_history(root):
            return None, [f"no {ARTIFACT_NAME} artifact at {path}: the freeze artifact is not at HEAD, though "
                          f"a freeze is in the history (removed or squashed away)"]
        return None, [f"no {ARTIFACT_NAME} artifact at {path}: the reference was never frozen"]
    try:
        data = path.read_bytes()
    except OSError as exc:
        return None, [f"{path}: not a valid {ARTIFACT_NAME} artifact ({exc})"]
    return _validate_freeze(data, str(path))


def _validate_freeze(data: bytes, path: str) -> tuple[dict | None, list[str]]:
    from core.evidence.validate import InvalidArtifactError, validate_artifact
    try:
        art = json.loads(data.decode("utf-8"))
        validate_artifact(art)
    except (ValueError, InvalidArtifactError) as exc:
        return None, [f"{path}: not a valid {ARTIFACT_NAME} artifact ({exc})"]
    payload = art.get("payload") or {}
    problems = []
    if art.get("gate") != GATE or art.get("target") != COMMON:
        problems.append(f"{path}: gate {art.get('gate')!r}, target {art.get('target')!r}; "
                        f"expected {GATE!r}, {COMMON!r}")
    if not _SHA1.match(str(payload.get("refs_commit", ""))):
        problems.append(f"{path}: payload.refs_commit is not a commit id")
    if not _SHA256.match(str(payload.get("sums_sha256", ""))):
        problems.append(f"{path}: payload.sums_sha256 is not a sha256")
    return (None if problems else art), problems


_OBJECT_ID = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")


_REMOTE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_BRANCH_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]*$")


def assert_frozen(root: Path, *, remote: str = "origin", at: str | None = None,
                  branch: str | None = None) -> list[str]:
    """Problems with the freeze of `<root>/refs/`; empty means it holds.

    With `at` (a full hex commit id) every check and every blob is read at that commit and HEAD
    is never consulted; the working tree is compared only when `at` is HEAD's commit
    (assert_frozen_at returns the note that says so). A git that does not answer
    (core.gitenv.GitError) is a problem, never a pass or a hang.
    """
    return assert_frozen_at(root, at, remote=remote, branch=branch)[0]


def assert_frozen_at(root: Path, at: str | None, *, remote: str = "origin",
                     branch: str | None = None) -> tuple[list[str], list[str]]:
    """(problems, notes) of the freeze, judged at commit `at` (None: HEAD, resolved once).

    The judge that reads the reference at a pinned commit asks here at that same commit, so the
    freeze it trusts is the freeze that was checked - not the working HEAD of another moment.
    With `at`, the push is judged against ONE trusted branch of `remote`: `branch` when given,
    else the remote's default branch (refs/remotes/<remote>/HEAD, which a clone sets) - never
    any ref of the remote, and never HEAD's branch.
    """
    if not isinstance(remote, str) or not _REMOTE_NAME.fullmatch(remote) or ".." in remote:
        return [f"remote={remote!r} is not a remote name"], []
    if branch is not None and (not isinstance(branch, str) or not _BRANCH_NAME.fullmatch(branch)
                               or ".." in branch or branch.endswith(("/", ".lock"))):
        return [f"branch={branch!r} is not a branch name"], []
    try:
        return _assert_frozen(Path(root), remote=remote, at=at, branch=branch)
    except gitenv.GitError as exc:
        return [f"the freeze cannot be checked: {exc}"], []


def _assert_frozen(root: Path, *, remote: str, at: str | None,
                   branch: str | None = None) -> tuple[list[str], list[str]]:
    root = Path(root)
    refs = root / REFS_DIRNAME
    notes: list[str] = []
    problems = gitenv.substitution_problems(root)
    if at is None:
        head = _git(root, "rev-parse", "-q", "--verify", "HEAD^{commit}", check=False).stdout.strip()
        if not head:
            return problems + ["HEAD names no commit: nothing is frozen"], notes
        rev, worktree = head, True  # resolved ONCE: every check below reads this commit
    else:
        if not isinstance(at, str) or not _OBJECT_ID.fullmatch(at):
            return problems + [f"at={at!r} is not a full hex commit id"], notes
        if _git(root, "cat-file", "-e", f"{at}^{{commit}}", check=False).returncode != 0:
            return problems + [f"at={at[:12]} names no commit in this repository"], notes
        head = _git(root, "rev-parse", "-q", "--verify", "HEAD^{commit}", check=False).stdout.strip()
        rev, worktree = at, head == at
        if not worktree:
            notes.append(f"working tree not compared: at {at} is not HEAD")
    if worktree:
        art, read = _read_freeze(root)
        problems += read + verify(refs)
    else:
        art, read = _read_freeze_at(root, rev)
        problems += read + _verify_at(root, rev)
    if art is None:
        return problems, notes

    payload = art["payload"]
    refs_commit = payload["refs_commit"]
    sums_rel = f"{REFS_DIRNAME}/{SUMS_NAME}"
    if worktree:
        sums = refs / SUMS_NAME
        now = sha256_file(sums) if sums.is_file() else None
    else:
        blob = gitenv.read_blob(root, rev, sums_rel)
        now = hashlib.sha256(blob).hexdigest() if blob is not None else None
    if now is not None and now != payload["sums_sha256"]:
        problems.append(f"{sums_rel} differs from the one frozen (sums_sha256 {payload['sums_sha256']})")

    if _git(root, "cat-file", "-e", f"{refs_commit}^{{commit}}", check=False).returncode != 0:
        return problems + [f"the freeze commit {refs_commit} does not exist in this repository"], notes
    if not _is_ancestor(root, refs_commit, rev):
        where = "HEAD's history" if at is None else f"the history of {rev[:12]}"
        return problems + [f"the freeze commit {refs_commit} is not in {where}"], notes
    problems += _artifact_in_git(root, refs_commit, rev=rev, worktree=worktree)
    if worktree:
        problems += _worktree_against_head(root, rev=rev)
    if _git(root, "diff", "--quiet", refs_commit, rev, "--", REFS_DIRNAME, check=False).returncode != 0:
        problems.append(f"{REFS_DIRNAME}/ was changed in a commit after the freeze {refs_commit[:12]}")
    # Every commit that ever touched refs/ is the freeze commit or older: a change
    # made and undone, or a freeze re-made on a merged-in branch, is reported too.
    for commit in _git(root, "rev-list", "--full-history", rev, "--", REFS_DIRNAME).stdout.split():
        if commit != refs_commit and not _is_ancestor(root, commit, refs_commit):
            problems.append(f"{REFS_DIRNAME}/ was changed in commit {commit[:12]}, which is neither the "
                            f"freeze commit {refs_commit[:12]} nor older than it")

    not_pushed = (f"the freeze {refs_commit[:12]} is not pushed, or the tracking ref is stale - push or "
                  f"fetch (the freeze artifact's commit is pushed with it). This is read from a local ref: "
                  f"gates use no network, so the anchor is the freeze commit the person holds and a remote "
                  f"that refuses force-pushes")
    if at is None and branch is None:
        branch = _git(root, "symbolic-ref", "-q", "--short", "HEAD", check=False).stdout.strip()
        if not branch:
            problems.append(f"HEAD is detached: cannot tell whether the freeze {refs_commit[:12]} is pushed")
    elif branch is None:  # HEAD is not consulted: the remote's own default branch is the trusted one
        default = _git(root, "symbolic-ref", "-q", f"refs/remotes/{remote}/HEAD", check=False).stdout.strip()
        prefix = f"refs/remotes/{remote}/"
        branch = default[len(prefix):] if default.startswith(prefix) else ""
        if not branch:
            holders = sorted(r[len(prefix):] for r in _git(
                root, "for-each-ref", "--contains", refs_commit, "--format=%(refname)", prefix,
                check=False).stdout.split() if r != f"{prefix}HEAD")
            plain = [h for h in holders if _PLAIN_NAME.fullmatch(h) and ".." not in h]
            how = (f"run `git remote set-head {remote} {plain[0]}` (the one {remote} branch holding the freeze)"
                   if len(plain) == 1 else f"run `git remote set-head {remote} <the branch the freeze was "
                   f"pushed to>`" + (f" (held by: {', '.join(plain[:5])})" if plain else ""))
            problems.append(f"{remote} has no default branch here (refs/remotes/{remote}/HEAD is not set: a "
                            f"project made by init and push has none, a clone has one): {how}; cannot tell whether the freeze {refs_commit[:12]} is pushed. Any other "
                            f"ref of {remote} is never trusted in its place")
    if branch:
        tracking = f"refs/remotes/{remote}/{branch}"
        if _git(root, "rev-parse", "-q", "--verify", tracking, check=False).returncode != 0 \
                or not _is_ancestor(root, refs_commit, tracking):
            problems.append(not_pushed.replace("the tracking ref", f"the tracking ref {remote}/{branch}"))

    # Against the FIRST freeze: a patch written after it was written against a frozen reference,
    # and a re-freeze the person decided later does not unmake that.
    links, _ = freeze_links(root, rev)
    first = links[0][1]["refs_commit"] if links else refs_commit
    touching = _git(root, "rev-list", "--full-history", rev, "--", PATCHES_DIRNAME).stdout.split()
    for commit in touching:
        if not _is_ancestor(root, first, commit):
            problems.append(f"commit {commit[:12]} touches {PATCHES_DIRNAME}/ but is not after the "
                            f"freeze {first[:12]}: every patch is written against a frozen reference")
    return problems, notes


def _read_freeze_at(root: Path, rev: str) -> tuple[dict | None, list[str]]:
    """The freeze artifact as committed at `rev` (its blob, re-hashed), validated like the file."""
    rel = artifact_path(root).relative_to(root).as_posix()
    try:
        data = gitenv.read_blob(root, rev, rel)
    except gitenv.ObjectError as exc:
        return None, [str(exc)]
    if data is None:
        return None, [f"no {ARTIFACT_NAME} artifact at {rev[:12]}:{rel}: the reference was never frozen"]
    return _validate_freeze(data, f"{rev[:12]}:{rel}")


def _verify_at(root: Path, rev: str) -> list[str]:
    """verify(), on refs/ as committed at `rev`: every blob re-hashed, links and unlisted named."""
    sums_rel = f"{REFS_DIRNAME}/{SUMS_NAME}"
    listing = gitenv.run(root, "ls-tree", "-r", "-z", rev, "--", REFS_DIRNAME)
    if listing.returncode != 0:
        raise gitenv.GitError(f"git ls-tree {rev[:12]} -- {REFS_DIRNAME} failed")
    tree = {}
    problems = []
    for entry in filter(None, listing.stdout.split("\0")):
        meta, path = entry.split("\t", 1)
        mode = meta.split()[0]
        if mode == "120000":
            problems.append(f"symlink: {path} at {rev[:12]} -- a frozen reference holds plain files only")
        tree[path] = mode
    sums = gitenv.read_blob(root, rev, sums_rel)
    if sums is None:
        return problems + [f"{SUMS_NAME} is not in {REFS_DIRNAME}/ at {rev[:12]}: the reference is not frozen"]
    entries, parse = parse_sums(sums.decode("utf-8", errors="replace"))
    problems += parse
    if not entries and not parse:
        problems.append(f"{SUMS_NAME} lists no files")
    for rel, expected in sorted(entries.items()):
        if os.path.isabs(rel) or ".." in Path(rel).parts:
            problems.append(f"unsafe: {rel} escapes the refs tree (absolute or ..)")
            continue
        data = gitenv.read_blob(root, rev, f"{REFS_DIRNAME}/{rel}")
        if data is None:
            problems.append(f"missing: {rel} is listed but absent at {rev[:12]}")
        elif hashlib.sha256(data).hexdigest() != expected:
            problems.append(f"mismatch: {rel} at {rev[:12]}")
    for path in sorted(tree):
        rel = path[len(REFS_DIRNAME) + 1:]
        if rel != SUMS_NAME and rel not in entries:
            problems.append(f"unlisted: {rel} at {rev[:12]} is not in {SUMS_NAME}")
    return problems


# --- the person's re-freeze (A6d) -----------------------------------------------------
#
# A freeze is written once. The one exception is the PERSON's: the reserved decision
# refreeze_reference, recorded by `core.frozen approve-refreeze`, names the CURRENT freeze
# (its refs_commit and sums_sha256) and the reason. `core.frozen freeze --refreeze` then
# writes a new artifact whose payload.supersedes names the freeze it replaces (its refs_commit,
# sums_sha256, the commit that added its artifact, the new generation) and carries the
# decision as the log holds it - its `at` is the decision's own clock read, never a second one.
# The superseded freeze stays in history: assert_frozen walks every commit that touched the
# artifact as a chain, and any link that is not such a re-freeze is a history problem, as a
# rewritten artifact always was. One decision is one re-freeze: it names a freeze that is no
# longer current once it was used. Said plainly: decided_by is self-declared, as for every
# reserved decision; the anchor is the pushed history and a remote that refuses force-pushes.
REFREEZE_QUESTION = "refreeze_reference"
APPROVE_REFREEZE = ("python3.10 -I <core>/bin/aec core.frozen approve-refreeze --root {root} "
                    "--decided-by <you> --reason <why>")
DECISION_LOG = "autonomous_decisions.jsonl"  # core.loop.autonomy.DECISION_LOG, read without importing the loop
_SUPERSEDES_KEYS = {"refs_commit", "sums_sha256", "artifact_commit", "generation", "decision"}
_DECISION_KEYS = ("question", "answer", "decided_by", "rationale", "at")
_SIGNATURE_KEYS = ("project", "signature")   # core.decisions: carried into payload.supersedes when signed
def _unprintable(text: str) -> bool:
    """A character that is not printable: C0 and C1 controls, line and paragraph separators - any
    of them could forge a line of the freeze or verdict output."""
    return not text.isprintable()


def refreeze_answer(refs_commit: str, sums_sha256: str) -> str:
    """The decision-log answer that approves exactly one re-freeze: of the freeze named."""
    return f"refreeze {refs_commit} sha256:{sums_sha256}"


def _is_person(decided_by) -> bool:
    """Not the agent: "ai" in any spelling, or nobody, never decides a reserved question."""
    return isinstance(decided_by, str) and decided_by.strip().lower() not in ("", "ai")


def _decision_problems(decision, refs_commit: str, sums_sha256: str) -> list[str]:
    """Why `decision` is not the person's refreeze_reference for exactly this freeze (empty: it is)."""
    from datetime import datetime
    if not isinstance(decision, dict):
        return ["no decision is recorded"]
    problems = []
    if decision.get("question") != REFREEZE_QUESTION:
        problems.append(f"the decision is not {REFREEZE_QUESTION}")
    if decision.get("answer") != refreeze_answer(refs_commit, sums_sha256):
        problems.append(f"the decision approves another freeze, not {refs_commit[:12]} sha256:{sums_sha256[:12]}")
    if not _is_person(decision.get("decided_by")):
        problems.append(f"decided_by {decision.get('decided_by')!r} is not a person: the question is reserved")
    if not isinstance(decision.get("rationale"), str) or not decision["rationale"].strip():
        problems.append("the decision gives no reason")
    for key in ("decided_by", "rationale"):
        if isinstance(decision.get(key), str) and _unprintable(decision[key]):
            problems.append(f"the decision's {key} holds a control character (a newline would forge a line "
                            f"of the freeze or verdict output)")
    try:
        at = datetime.fromisoformat(str(decision.get("at")))
        if at.tzinfo is None:
            raise ValueError
    except ValueError:
        problems.append(f"the decision's at {decision.get('at')!r} is not a time with its zone")
    return problems


def refreeze_approval(log: Path, refs_commit: str, sums_sha256: str) -> dict | None:
    """The person's recorded refreeze_reference for exactly this freeze, as the log holds it (the
    fields of _DECISION_KEYS, and its signature where it has one), or None. The last such entry
    counts; "ai" never does; an unreadable log approves nothing; where the host has a trust root,
    only a line the person signed counts (core.decisions)."""
    from core import decisions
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
        if (isinstance(entry, dict) and not _decision_problems(entry, refs_commit, sums_sha256)
                and decisions.accepted(log, entry)):   # signed, where the host's trust root requires it
            found = {k: entry[k] for k in _DECISION_KEYS}
            found.update({k: entry[k] for k in _SIGNATURE_KEYS if k in entry})  # the freeze carries the proof
    return found


def _supersedes_problems(sup, prev_commit: str, prev: dict, generation: int) -> list[str]:
    if not isinstance(sup, dict):
        return ["it names no superseded freeze (payload.supersedes)"]
    problems = []
    if set(sup) != _SUPERSEDES_KEYS:
        problems.append(f"payload.supersedes holds {sorted(sup)}, not {sorted(_SUPERSEDES_KEYS)}")
    if sup.get("refs_commit") != prev["refs_commit"] or sup.get("sums_sha256") != prev["sums_sha256"]:
        problems.append(f"it supersedes another freeze, not {prev['refs_commit'][:12]}, the one before it")
    if sup.get("artifact_commit") != prev_commit:
        problems.append(f"it names the artifact commit {str(sup.get('artifact_commit'))[:12]}, not {prev_commit[:12]}")
    if type(sup.get("generation")) is not int or sup["generation"] != generation:
        problems.append(f"it says generation {sup.get('generation')!r}, but it is freeze {generation}")
    problems += _decision_problems(sup.get("decision"), prev["refs_commit"], prev["sums_sha256"])
    return problems


def freeze_links(root: Path, rev: str = "HEAD", *, verify_decisions: bool = True) -> tuple[list[tuple[str, dict]], list[str]]:
    """([(artifact commit, payload)], problems): every freeze in the history of `rev`, oldest first.

    The first link is the freeze; each later one must be a re-freeze the person decided: its
    commit after the one before, committed alone directly on its own refs_commit, its
    payload.supersedes naming the link before it and carrying the person's decision for exactly
    that freeze. History is walked with --full-history: path-limited history otherwise follows
    one TREESAME parent of a merge and drops the other side, so a forged freeze merged in from a
    side branch would hide the honest one. The walk stops at the first link that does not hold.
    Where the host's trust root requires signing, each re-freeze's decision must be the person's,
    signed (core.decisions.refusal); `verify_decisions` False is core.decisions adopt's own read.
    """
    root = Path(root)
    rel = artifact_path(root).relative_to(root).as_posix()
    touching = _git(root, "rev-list", "--full-history", "--topo-order", "--reverse", rev, "--", rel).stdout.split()
    links: list[tuple[str, dict]] = []
    problems: list[str] = []
    for generation, commit in enumerate(touching, 1):
        where = f"{rel}: the freeze history does not hold at {commit[:12]}"
        if links and not _is_ancestor(root, links[-1][0], commit):
            problems.append(f"{rel}: the {ARTIFACT_NAME} artifact was changed after it was committed, at "
                            f"{commit[:12]}, which is not after the freeze before it ({links[-1][0][:12]}): the "
                            f"freeze history does not hold; a freeze is written once, and only the person's "
                            f"re-freeze supersedes it, in one line of history")
            break
        try:
            blob = gitenv.read_blob(root, commit, rel)
        except gitenv.ObjectError as exc:
            problems.append(f"{where}: {exc}")
            break
        if blob is None:
            problems.append(f"{where}: the {ARTIFACT_NAME} artifact was removed after it was committed; a freeze "
                            f"is written once")
            break
        art, bad = _validate_freeze(blob, f"{commit[:12]}:{rel}")
        if art is None:
            problems += [f"{where}: {b}" for b in bad]
            break
        payload = art["payload"]
        parents = _git(root, "rev-list", "--parents", "-n", "1", commit).stdout.split()[1:]
        changed = _git(root, "diff-tree", "--no-commit-id", "--name-only", "-r", "--root", commit).stdout.split()
        if parents != [payload["refs_commit"]] or changed != [rel]:
            problems.append(f"{rel}: the {ARTIFACT_NAME} artifact's commit {commit[:12]} is not the commit right "
                            f"after the freeze {payload['refs_commit'][:12]} holding the artifact alone")
            break
        sup = payload.get("supersedes")
        if not links:
            if sup is not None:
                problems.append(f"{where}: the first freeze supersedes nothing, but its payload names supersedes")
                break
        else:
            why = _supersedes_problems(sup, *links[-1], generation)
            if not why and verify_decisions:
                from core import decisions   # the decision the re-freeze carries is the person's, signed
                refused = decisions.refusal(root, sup.get("decision"))
                if refused:
                    why = [refused]
            if why:
                problems.append(f"{rel}: the {ARTIFACT_NAME} artifact was changed after it was committed, at "
                                f"{commit[:12]}, and that is no re-freeze the person decided ({'; '.join(why)}); "
                                f"a freeze is written once")
                break
        links.append((commit, payload))
    return links, problems


def refreeze_open(root: Path) -> dict | None:
    """The person's decision to re-freeze the CURRENT freeze (HEAD's), when one is recorded in the
    decision log on disk and the freeze history holds; else None. While it is open the tripwire
    lets a staged refs/ change through: the reference the re-freeze will bind is built and
    committed first."""
    root = Path(root)
    try:
        links, problems = freeze_links(root, "HEAD")
    except (gitenv.GitError, FrozenError):
        return None
    if problems or not links:
        return None
    current = links[-1][1]
    return refreeze_approval(root / EVIDENCE_DIRNAME / DECISION_LOG, current["refs_commit"], current["sums_sha256"])


def _artifact_in_git(root: Path, refs_commit: str, *, rev: str = "HEAD", worktree: bool = True) -> list[str]:
    """The artifact is committed, equal in the working tree, and its history holds
    (freeze_links): the freeze, committed alone directly on its refs_commit, then only the
    person's re-freezes, each alone on its own refs_commit; the last of them is `refs_commit`'s.
    """
    rel = artifact_path(root).relative_to(root).as_posix()
    try:
        committed = gitenv.read_blob(root, rev, rel)
    except gitenv.ObjectError as exc:
        return [str(exc)]
    if committed is None:
        return [f"{rel} is not committed: a clone would carry no freeze - commit it and push"]
    problems = []
    if worktree and committed != artifact_path(root).read_bytes():
        problems.append(f"{rel} differs from the committed one")
    links, chain = freeze_links(root, rev)
    problems += chain
    if not chain and (not links or links[-1][1]["refs_commit"] != refs_commit):
        problems.append(f"{rel}: the {ARTIFACT_NAME} artifact's history does not end at the freeze "
                        f"{refs_commit[:12]}")
    return problems


def _worktree_against_head(root: Path, *, rev: str = "HEAD") -> list[str]:
    """refs/ and the artifact in the working tree, hashed here, against HEAD's blobs.

    Not `git diff`: it trusts the index's stat cache, which a file restamped to
    its old size and time passes. Every file is read and hashed as a blob.
    """
    rel_art = artifact_path(root).relative_to(root).as_posix()
    committed = gitenv.tree_blobs(root, rev, REFS_DIRNAME, rel_art)
    problems = []
    for rel, oid in sorted(committed.items()):
        path = root / rel
        if path.is_symlink() or not path.is_file():
            problems.append(f"{rel}: in HEAD but not a plain file in the working tree")
        elif gitenv.blob_id(root, path.read_bytes()) != oid:
            problems.append(f"{rel} differs from HEAD's ({oid[:12]})")
    refs = root / REFS_DIRNAME
    if refs.is_dir() and not refs.is_symlink():
        for path in _walk(refs):
            rel = path.relative_to(root).as_posix()
            if not path.is_dir() and rel not in committed:
                problems.append(f"{rel} is not in HEAD: refs/ holds only what was frozen")
    return problems


def read_ref(root: Path, rel: str) -> bytes:
    """The bytes of refs/<rel>, read once and hashed against SHA256SUMS. Raises FrozenError.

    A gate reads its reference through this, after the preamble: the preamble
    checked the tree a moment ago, and these are the bytes it uses now - a file
    swapped in between is refused, not used. SHA256SUMS itself must be the one
    committed at HEAD (re-hashed here), so its entries are the frozen ones. A
    directory swapped for a link between the resolve and the open is the one
    race left; refs/ holds no links, and the preamble refuses any. An adapter, a separate program,
    reads refs/ itself and is not covered: what it read is what its gate's
    document names, and the reference gate's comparison is the check.
    """
    root = Path(root)
    refs = root / REFS_DIRNAME
    if refs.is_symlink():
        raise FrozenError(f"{REFS_DIRNAME}/ is a symlink; nothing is read through it")
    if rel in ("", SUMS_NAME):
        raise FrozenError(f"{rel!r} is not a file of the frozen reference")
    sums_bytes = (refs / SUMS_NAME).read_bytes()
    committed = gitenv.tree_blobs(root, "HEAD", f"{REFS_DIRNAME}/{SUMS_NAME}").get(f"{REFS_DIRNAME}/{SUMS_NAME}")
    if committed is None or gitenv.blob_id(root, sums_bytes) != committed:
        raise FrozenError(f"{REFS_DIRNAME}/{SUMS_NAME} is not the one committed at HEAD; nothing is read "
                          f"against it")
    entries, problems = parse_sums(sums_bytes.decode("utf-8", errors="replace"))
    if problems or rel not in entries:
        raise FrozenError(f"{REFS_DIRNAME}/{rel} is not listed in {SUMS_NAME}", problems)
    target = (refs / rel).resolve()
    if refs.resolve() not in target.parents:
        raise FrozenError(f"{REFS_DIRNAME}/{rel} resolves outside {REFS_DIRNAME}/")
    try:
        fd = os.open(refs / rel, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError as exc:
        raise FrozenError(f"{REFS_DIRNAME}/{rel} cannot be read as a plain file ({exc.strerror})") from None
    with os.fdopen(fd, "rb") as fh:
        data = fh.read()
    if hashlib.sha256(data).hexdigest() != entries[rel]:
        raise FrozenError(f"{REFS_DIRNAME}/{rel}: the bytes read are not the frozen ones")
    return data


# --- the gate preamble -----------------------------------------------------------

def hook_problems(root: Path) -> list[str]:
    """The installed hooks against the pinned core's: through git's EFFECTIVE hooks path
    (core.hooksPath included), each a plain executable file with the pinned bytes."""
    root = Path(root)
    where = gitenv.run(root, "rev-parse", "--path-format=absolute", "--git-path", "hooks")
    if where.returncode != 0 or not where.stdout.strip():
        return ["git cannot name the hooks directory (rev-parse --git-path hooks failed); refused"]
    hooks_dir = Path(where.stdout.strip())
    fix = ("run `python3.10 -I .core/bin/aec core.tripwire install` (hooks are never cloned: every clone "
           "installs them)")
    problems = []
    for hook in HOOKS:
        pinned = root / CORE_COPY / "core" / "githooks" / hook
        installed = hooks_dir / hook
        if not pinned.is_file():
            problems.append(f"the pinned core has no core/githooks/{hook}; nothing to compare it with")
        elif installed.is_symlink():
            problems.append(f"{installed} is a symlink; {fix}")
        elif not installed.is_file():
            problems.append(f"{installed} is not installed (hooks path {hooks_dir}); {fix}")
        elif not os.access(installed, os.X_OK):
            problems.append(f"{installed} is not executable; {fix}")
        elif installed.read_bytes() != pinned.read_bytes():
            problems.append(f"{installed} differs from the pinned core's {hook}; {fix}")
    return problems


def _is_checkout(core_root: Path) -> bool:
    """`core_root` is a git checkout of its own: git resolves it to its own work tree AND git dir
    (not one GIT_DIR or GIT_WORK_TREE points at), and nothing substitutes its objects."""
    return (Path(core_root) / ".git").exists() and gitenv.substitution_problems(core_root) == []


class CommitAbsent(FrozenError):
    """The trusted core checkout does not hold the commit core.lock names."""


def verify_core(project: Path, core_root: Path, *, derived: dict | None = None) -> tuple[str, list[str]]:
    """(commit, problems): the project's .core/ against the commit its core.lock names, RE-DERIVED
    from `core_root`'s own repository (git archive) - never against core.lock's manifest, which
    the agent can rewrite along with the copy. Raises CommitAbsent when the commit is absent.
    `derived`, when given, receives {relpath: sha256} of the commit's pinned set as re-derived:
    what a caller binds to is then the commit's content, never a second read of the disk."""
    import io
    import tarfile
    import tempfile

    from core.init_project import PINNED_INCLUDED, files_digest, is_bytecode, pinned, repin_hint

    project, core_root = Path(project), Path(core_root)
    try:
        lock = json.loads((project / CORE_LOCK).read_text(encoding="utf-8"))
        commit = str(lock["commit"])
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return "", [f"{project / CORE_LOCK} is not readable ({type(exc).__name__}); nothing to verify against"]
    if not _SHA1.match(commit):
        return commit, [f"{CORE_LOCK} names {commit!r}, not a commit id"]
    if gitenv.run(core_root, "cat-file", "-e", f"{commit}^{{commit}}").returncode != 0:
        raise CommitAbsent(f"the core checkout at {core_root} does not contain {commit[:12]}, the commit "
                           f"{project / CORE_LOCK} names; verify from a checkout that holds it")
    archive = gitenv.run(core_root, "archive", "--format=tar", commit, binary=True, timeout=120)
    if archive.returncode != 0:
        return commit, [f"git archive {commit[:12]} failed in {core_root}"]
    with tempfile.TemporaryDirectory() as tmp:
        with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as tar:
            for member in tar.getmembers():
                if member.name.startswith("/") or ".." in Path(member.name).parts or not (
                        member.isfile() or member.isdir()):
                    return commit, [f"unexpected entry {member.name!r} (a link, or outside the tree) in the "
                                    f"core's archive of {commit[:12]}; the core holds plain files only"]
            tar.extractall(tmp, members=[m for m in tar.getmembers() if pinned(m.name)], filter="data")
        _, want = files_digest(Path(tmp))
    if derived is not None:
        derived.update(want)
    copy = project / CORE_COPY
    if not copy.is_dir() or copy.is_symlink():
        return commit, [f"{copy} is missing or not a directory"]
    _, got = files_digest(copy)
    bytecode = sorted(rel for rel in got if is_bytecode(rel))
    got = {rel: h for rel, h in got.items() if not is_bytecode(rel)}
    problems = [f"{CORE_COPY}/{rel}: bytecode -- the launcher neither writes nor reads it in a pinned core; "
                f"remove it" for rel in bytecode]
    problems += [f"{CORE_COPY}/{rel}: differs from {commit[:12]}" for rel in sorted(want) if rel in got
                 and got[rel] != want[rel]]
    unpinned = sorted(rel for rel in set(got) - set(want) if not pinned(rel))
    if unpinned:
        problems.append(f"{CORE_COPY}/: pinned by an older core ({len(unpinned)} path(s) outside the pinned set, "
                        f"e.g. {unpinned[0]}); {repin_hint(project)}")
    problems += [f"{CORE_COPY}/{rel}: not in {commit[:12]}" if pinned(rel) else
                 f"{CORE_COPY}/{rel}: not in the pinned set (only {', '.join(PINNED_INCLUDED)} is pinned)"
                 for rel in sorted(set(got) - set(want))]
    problems += [f"{CORE_COPY}/{rel}: missing (in {commit[:12]})" for rel in sorted(set(want) - set(got))]
    return commit, problems


def core_copy_state(root: Path, *, core_root: Path | None = None) -> tuple[list[str], str]:
    """(problems, state) of the project's pinned core.

    When the running core is a git checkout of its own (not the project's .core/), the copy is
    verified against it: state "verified against <commit>", or problems naming each differing
    file. Otherwise state is NOT_VERIFIED: the checks ran from a copy of the core that nothing
    outside the project has confirmed - never a pass, never a red; `verify-core`, run from a
    trusted checkout, settles it.
    """
    root = Path(root)
    core_root = Path(CORE_ROOT if core_root is None else core_root)
    # First, and wherever the gate runs: core.lock names the commit the freeze recorded.
    frozen_commit = _frozen_core_commit(root)
    try:
        locked = str(json.loads((root / CORE_LOCK).read_text(encoding="utf-8"))["commit"])
    except (OSError, ValueError, KeyError, TypeError):
        return [f"{root / CORE_LOCK} is missing or not readable"], NOT_VERIFIED
    if frozen_commit and locked != frozen_commit:
        return [f"{CORE_LOCK} names {locked[:12]}, but the freeze recorded the core at "
                f"{frozen_commit[:12]}: the pinned core changes only by the person's decision"], NOT_VERIFIED
    if core_root.resolve() == (root / CORE_COPY).resolve() or not _is_checkout(core_root):
        return [], NOT_VERIFIED
    try:
        commit, problems = verify_core(root, core_root)
    except CommitAbsent as exc:
        return [], f"{NOT_VERIFIED} ({exc})"
    if problems:
        return problems, NOT_VERIFIED
    if not frozen_commit:  # a freeze that recorded no core commit cannot anchor the lock
        return [], f"{NOT_VERIFIED} (the freeze recorded no core commit)"
    return [], f"verified against {commit}"


def _freeze_in_history(root: Path) -> bool:
    """Whether a freeze was ever made in HEAD's history (the artifact or SHA256SUMS committed once):
    a freeze deleted from the tree is still a freeze, never 'no freeze'. Fail closed."""
    rel = artifact_path(root).relative_to(root).as_posix()
    if gitenv.run(Path(root), "rev-parse", "-q", "--verify", "HEAD^{commit}").returncode != 0:
        return False
    proc = gitenv.run(Path(root), "rev-list", "--full-history", "-n", "1", "HEAD", "--", rel,
                      f"{REFS_DIRNAME}/{SUMS_NAME}")
    return proc.returncode != 0 or bool(proc.stdout.strip())


def _frozen_core_commit(root: Path, *, at_freeze: bool = False) -> str | None:
    """The core commit the committed freeze artifact recorded, if any: read from HEAD's blob, or
    with `at_freeze` from the commit that added the CURRENT freeze - the last link of a freeze
    history that holds (freeze_links); none when it does not hold."""
    rel = artifact_path(root).relative_to(root).as_posix()
    try:
        rev = "HEAD"
        if at_freeze:
            links, problems = freeze_links(Path(root), "HEAD")
            if problems or not links:
                return None
            rev = links[-1][0]
        data = gitenv.read_blob(root, rev, rel)
        return (json.loads(data).get("payload") or {}).get("core_commit") if data else None
    except (gitenv.ObjectError, gitenv.GitError, FrozenError, ValueError):
        return None


def _frozen_payload(root: Path) -> dict:
    """The committed freeze artifact's payload (read from HEAD's blob, re-hashed); {} without one."""
    rel = artifact_path(root).relative_to(root).as_posix()
    try:
        data = gitenv.read_blob(root, "HEAD", rel)
        return (json.loads(data).get("payload") or {}) if data else {}
    except (gitenv.ObjectError, gitenv.GitError, ValueError):
        return {}


def targets_dir_changed(recorded, tdir: Path, root: Path) -> bool:
    """Whether the targets dir differs from the one the freeze recorded: {kind, path} compared as
    that form (the same in every clone); a freeze made before it, which recorded a path string,
    compared as a path, as it always was."""
    if isinstance(recorded, str):
        return str(Path(tdir).resolve()) != recorded
    from core.evidence.write import stated_targets_dir
    return stated_targets_dir(tdir, root) != recorded


def changed_since_freeze(root: Path, *, targets_dir: Path | None = None) -> list[str]:
    """Which of what the freeze recorded differs now, by freeze-payload field name, and for
    project.yaml by key ("project.<key>", "project.adapters.<name>"). protected(name) says
    which bind the verdict; budgets_hash is a visible fact only."""
    from core.project import DEFAULT_TARGETS_DIR
    from core.state import BudgetsError, budgets_hash
    root = Path(root)
    frozen = _frozen_payload(root)
    if not frozen:
        return []
    changed = []
    try:
        now_budgets = budgets_hash(root)
    except BudgetsError:
        now_budgets = None
    if "budgets_hash" in frozen and now_budgets != frozen.get("budgets_hash"):
        changed.append("budgets_hash")
    scope = root / SCOPE_FILE
    now_scope = "sha256:" + sha256_file(scope) if scope.is_file() else None
    if "scope_hash" in frozen and now_scope != frozen.get("scope_hash"):
        changed.append("scope_hash")
    tdir = (DEFAULT_TARGETS_DIR if targets_dir is None else Path(targets_dir)).resolve()
    if "targets_dir" in frozen and targets_dir_changed(frozen.get("targets_dir"), tdir, root):
        changed.append("targets_dir")
    profiles = frozen.get("target_profiles_hash") or {}
    for target, h in profiles.items():
        path = tdir / f"{target}.yaml"
        if not path.is_file() or "sha256:" + sha256_file(path) != h:
            changed.append("target_profiles_hash")
            break
    keys = frozen.get("project_keys_hash")
    if isinstance(keys, dict):
        try:
            now_keys = project_keys_hash(root)
        except Exception:  # noqa: BLE001 - an unreadable project.yaml changed everything
            now_keys = {}
        for key in sorted(set(keys) | set(now_keys)):
            if keys.get(key) != now_keys.get(key):
                changed.append(f"project.{key}")
    return changed


def _scratch_of(root: Path) -> str | None:
    """The outer project whose work/ holds this one (a selftest scratch clone), or None."""
    from core import paths
    finder = getattr(paths, "scratch_of", None)  # core.paths.scratch_of arrives with main 9's row
    if finder is None:
        return None
    outer = finder(Path(root))
    return str(Path(outer).resolve()) if outer else None


def gate_preamble(root: Path, *, gate: str, target: str | None = None, targets_dir: Path | None = None,
                  remote: str = "origin") -> dict:
    """Raise FrozenError (class env, exit 1) unless the freeze holds, the installed hooks are the
    pinned core's, the pinned core matches its commit where that can be checked, and targets_dir
    is the core's own or a committed one of the project. Every gate calls it first.

    Returns the common run block every gate artifact embeds (payload.run, contract rule 6):
    core_copy, budgets_hash (None without budgets.yaml), target_profile_hash (None for a common
    gate), targets_dir, interpreter, changed_since_freeze - the names of what differs from
    the freeze - and scratch_of, the outer project of a selftest scratch clone (None for a real
    project). A change is never a refusal here: budgets are a visible fact; scope, target
    profiles, targets_dir and the protected project.yaml keys (protected()) leave the verdict's
    cells not_verified until a new freeze.
    """
    from core.evidence.write import stated_targets_dir as _stated_targets_dir
    from core.project import DEFAULT_TARGETS_DIR
    from core.state import BudgetsError, budgets_hash
    root = Path(root)
    given = DEFAULT_TARGETS_DIR if targets_dir is None else Path(targets_dir)
    tdir = given.resolve()
    try:
        copy_problems, state = core_copy_state(root)
    except gitenv.GitError as exc:
        copy_problems, state = [f"the core copy cannot be checked: {exc}"], NOT_VERIFIED
    try:
        hooks = hook_problems(root)
    except gitenv.GitError as exc:
        hooks = [f"the hooks cannot be checked: {exc}"]
    try:
        budgets = budgets_hash(root)
    except BudgetsError:
        budgets = None
    profile = tdir / f"{target}.yaml" if target and target != COMMON else None
    run = {"core_copy": state, "budgets_hash": budgets,
           "target_profile_hash": ("sha256:" + sha256_file(profile)) if profile and profile.is_file() else None,
           # {kind, path}: comparable on any host, no machine path (core.evidence.write.stated_targets_dir)
           "targets_dir": _stated_targets_dir(tdir, root), "interpreter": sys.executable,
           "changed_since_freeze": changed_since_freeze(root, targets_dir=tdir),
           "scratch_of": _scratch_of(root),
           # the freeze this run is judged under (r205): a re-freeze makes the cell not current
           "freeze_id": current_freeze_id(root)}
    from core.evidence import write as _write
    _write.register_run_block(root, run)  # every artifact of this gate embeds it (core.evidence.write)
    freeze_problems = assert_frozen(root, remote=remote)
    tdir_problems = targets_dir_problems(root, given)
    try:
        strays = untracked_in_frozen_dirs(root)
    except (gitenv.GitError, FrozenError) as exc:
        strays = [f"the frozen directories cannot be listed: {exc}"]
    problems = freeze_problems + hooks + copy_problems + tdir_problems + strays
    first = freeze_reason(freeze_problems)
    if strays and first == "freeze_env":
        first = None  # a stray under refs/ is what made it unlisted: name the cause
    reason = (first or ("hooks" if hooks else None)
              or ("core_copy" if copy_problems else None) or ("targets_dir" if tdir_problems else None)
              or ("untracked_in_frozen_dir" if strays else None) or ("freeze_env" if freeze_problems else None))
    if problems:
        raise FrozenError(f"gate {gate}: env -- the frozen reference, the hooks or the pinned core do not "
                          f"hold; NOT evaluating. Restore them and re-run: an env failure is never fixed by "
                          f"patching source", problems, gate=gate, core_copy=state, run=run, reason_code=reason)
    print(f"gate {gate}: core copy {state}", file=sys.stderr)
    if run["changed_since_freeze"]:
        print(f"gate {gate}: changed since the freeze: {', '.join(run['changed_since_freeze'])}", file=sys.stderr)
    return run


def env_artifact(error: FrozenError, *, target: str, block: str, pins_hash: str, recipe_hash: str,
                 input_hashes: list[str] | None = None) -> dict:
    """One evidence v2 artifact recording `error` for its gate: class env, status fail. Validated."""
    from core.evidence.validate import validate_artifact
    from core.evidence.write import build_artifact

    if not error.gate:
        raise ValueError("env_artifact needs a FrozenError raised by gate_preamble (it names the gate)")
    artifact = build_artifact(gate=error.gate, target=target, block=block, cls=error.cls, status="fail",
                              pins_hash=pins_hash, recipe_hash=recipe_hash,
                              input_hashes=list(input_hashes or []),
                              payload={"reason": "frozen reference does not hold",
                                       "reason_code": error.reason_code,
                                       "problems": list(error.problems),
                                       "core_copy": error.core_copy or NOT_VERIFIED,
                                       "run": error.run or {"core_copy": error.core_copy or NOT_VERIFIED}})
    validate_artifact(artifact)
    return artifact


def _hashes(root: Path, targets_dir: Path | None) -> tuple[str, str]:
    """(pins_hash, recipe_hash) for an env artifact; "unknown" where they cannot be computed."""
    try:
        from core.pins import pins_hash
        pins = pins_hash(root)
    except Exception:  # noqa: BLE001 - the failure record must still be written
        pins = "unknown"
    try:
        from core.project import load_project
        from core.tree import project_recipe_hash
        recipe = project_recipe_hash(load_project(root, targets_dir=targets_dir), root)
    except Exception:  # noqa: BLE001
        recipe = "unknown"
    return pins, recipe


def gate(root: Path, gate_id: str, target: str, *, targets_dir: Path | None = None) -> tuple[int, Path | None]:
    """The reference_freeze gate. Its pass artifact is the committed evidence/reference_freeze.json,
    written once by freeze(): a passing run writes nothing, removes a stale
    evidence/reference_freeze-env.json through core.evidence, and names the committed artifact.
    A failing run writes evidence/reference_freeze-env.json (class env) and names it; while that
    file is present the cell is red, however old the pass artifact is. Returns (exit, path)."""
    from core.evidence.write import remove_evidence, write_evidence

    root = Path(root)
    if gate_id != GATE:
        print(f"core.frozen: this entry evaluates {GATE}, not {gate_id!r}", file=sys.stderr)
        return 2, None
    if target != COMMON:
        print(f"core.frozen: {GATE} is a common gate: its target is {COMMON!r}, not {target!r}", file=sys.stderr)
        return 2, None
    evidence = root / EVIDENCE_DIRNAME
    try:
        gate_preamble(root, gate=GATE, targets_dir=targets_dir)
    except FrozenError as exc:
        pins, recipe = _hashes(root, targets_dir)
        art = env_artifact(exc, target=COMMON, block=GATE, pins_hash=pins, recipe_hash=recipe)
        try:
            path = write_evidence(art, ENV_ARTIFACT_NAME, evidence)
        except Exception as err:  # noqa: BLE001 - the record is lost: say so, never a verdict
            print(f"core.frozen: the env artifact could not be written ({err}); exit 2", file=sys.stderr)
            return 2, None
        for problem in exc.problems:
            print(f"  {problem}", file=sys.stderr)
        return exc.exit_code, path
    remove_evidence(ENV_ARTIFACT_NAME, evidence)
    return 0, artifact_path(root)


EXPECTED_FILE = "expected.json"
EXPECTED_SCHEMA = "reference_expected.v1"
GENEROUS_REL = 0.01   # a relative tolerance above this is flagged for the person
SHOWN = 20            # quantities listed by name; the rest are counted


def expected_summary(refs: Path) -> tuple[list[str], list[str]]:
    """(lines for the person, refusals) from refs/expected.json (reference_expected.v1, main
    session 10's reference judge: metrics of {name, reference, tolerance, kind abs|rel}).

    The tolerances are the person's to decide: the freeze prints them where the person keeps
    the anchor. A non-finite reference or tolerance is a refusal; a missing tolerance and a
    relative one above GENEROUS_REL are flagged. An absent file, or one of another shape, is
    said, not refused.
    """
    import math
    path = Path(refs) / EXPECTED_FILE
    shown = f"{REFS_DIRNAME}/{EXPECTED_FILE}"
    if not path.is_file():
        return [f"{shown}: absent -- no frozen quantities to show"], []
    try:
        doc = json.loads(path.read_text(encoding="utf-8"),
                         parse_constant=lambda c: (_ for _ in ()).throw(ValueError(f"{c} is not a number")))
    except (OSError, ValueError) as exc:
        return [f"{shown}: not readable as JSON ({exc}) -- not in {EXPECTED_SCHEMA} shape"], []
    metrics = doc.get("metrics") if isinstance(doc, dict) else None
    if not isinstance(doc, dict) or doc.get("schema_version") != EXPECTED_SCHEMA or not isinstance(metrics, list):
        return [f"{shown}: not in {EXPECTED_SCHEMA} shape -- its quantities cannot be shown"], []
    lines = [f"{shown}: {len(metrics)} frozen quantities (a tolerance wider than {GENEROUS_REL} of its "
             f"reference, rel or abs, is flagged); check each tolerance, it is yours to decide:"]
    refusals = []
    names: set[str] = set()

    def number(v) -> bool:
        return isinstance(v, (int, float)) and not isinstance(v, bool)

    for i, m in enumerate(metrics):
        if not isinstance(m, dict):
            refusals.append(f"{shown}: metric {i} is not an object")
            continue
        name, ref, tol, kind = m.get("name"), m.get("reference"), m.get("tolerance"), m.get("kind")
        if not isinstance(name, str) or not name or any(ord(c) < 32 or ord(c) == 127 for c in name):
            refusals.append(f"{shown}: metric {i}: the name must be a non-empty string without control characters")
            continue
        if name in names:
            refusals.append(f"{shown}: metric {name!r} appears more than once")
        names.add(name)
        if kind not in ("abs", "rel"):
            refusals.append(f"{shown}: {name!r}: kind {kind!r} is neither abs nor rel")
        for field, value in (("reference", ref), ("tolerance", tol)):
            if value is None and field == "tolerance":
                continue
            if not number(value):
                refusals.append(f"{shown}: {name!r}: {field} is not a number")
            elif not math.isfinite(value):
                refusals.append(f"{shown}: {name!r}: {field} is not finite ({value!r}); the freeze refuses it")
        if number(tol) and tol < 0:
            refusals.append(f"{shown}: {name!r}: tolerance {tol!r} is negative")
        flag = ""
        if tol is None:
            flag = "  MISSING tolerance"
        elif number(tol) and number(ref) and math.isfinite(tol) and math.isfinite(ref):
            relative = tol if kind == "rel" else (tol / abs(ref) if ref else math.inf if tol else 0.0)
            if relative > GENEROUS_REL:
                flag = f"  GENEROUS (relative width {relative:.3g} above {GENEROUS_REL})"
        if i < SHOWN or flag:
            lines.append(f"  {name!r}: {ref!r} {kind} {tol!r}{flag}")
    if len(metrics) > SHOWN:
        lines.append(f"  ... and {len(metrics) - SHOWN} more (each flagged one is listed above)")
    return lines, refusals


_PLAIN_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]*")


def _print_roles(root: Path, targets_dir: Path | None) -> None:
    """Each target with its role and arch, for the human: the freeze is his approval of what will
    count (only an acceptance target's result does; contracts/README, "Target roles")."""
    import yaml
    from core.project import DEFAULT_TARGETS_DIR, load_project, target_roles
    tdir = DEFAULT_TARGETS_DIR if targets_dir is None else Path(targets_dir)
    try:
        project = load_project(root, targets_dir=tdir)
    except Exception:  # noqa: BLE001 - the freeze itself reported what does not load
        return
    roles, _ = target_roles(project.targets, tdir)
    safe = re.compile(r"[A-Za-z0-9._-]{1,64}")  # nothing a profile writes reaches the terminal unchecked
    for t in project.targets:
        try:
            arch = (yaml.safe_load((tdir / f"{t}.yaml").read_text(encoding="utf-8")) or {}).get("arch")
        except (OSError, yaml.YAMLError, AttributeError):
            arch = None
        arch = arch if isinstance(arch, str) and re.fullmatch(r"gfx[0-9a-f]+", arch) else "arch unknown"
        name = t if isinstance(t, str) and safe.fullmatch(t) else "a target with an unprintable id"
        what = ("acceptance: its result is the one that counts" if roles[t] == "acceptance"
                else "development: a working claim, never the result that counts")
        print(f"frozen: target {name} ({arch}) is {what}")
    if "acceptance" not in roles.values():
        print("frozen: no acceptance target - nothing this project produces is the result that counts")


def refreeze_line(supersedes: dict) -> str:
    """The sentence the person reads at a re-freeze and in the verdict: which freeze this is, which
    it supersedes, who decided it and why."""
    d = supersedes.get("decision") or {}
    g = supersedes.get("generation")
    return (f"re-freeze {g}, superseding freeze {g - 1 if isinstance(g, int) else '?'} "
            f"(refs_commit {supersedes.get('refs_commit')}, sums_sha256 {supersedes.get('sums_sha256')}), "
            f"decided by {d.get('decided_by')} at {d.get('at')}: {d.get('rationale')}")


def approve_refreeze_command(root: Path, *, decided_by: str, reason: str) -> int:
    """`core.frozen approve-refreeze`: record the person's refreeze_reference for exactly the
    current freeze, with the reason. Exit 0 recorded, 1 no freeze to supersede, 2 refused."""
    from core.loop import autonomy

    root = Path(root).resolve()
    if not (root / PROJECT_FILE).is_file():
        print(f"core.frozen approve-refreeze: {root} is not a project (no project.yaml)", file=sys.stderr)
        return 2
    if not isinstance(reason, str) or not reason.strip():
        print("core.frozen approve-refreeze: REFUSED -- --reason is empty: a re-freeze is recorded with the "
              "person's reason, which the next freeze and the verdict print", file=sys.stderr)
        return 2
    if _unprintable(reason) or (isinstance(decided_by, str) and _unprintable(decided_by)):
        print("core.frozen approve-refreeze: REFUSED -- --reason or --decided-by holds a control character (a "
              "newline would forge a line of the freeze or verdict output); nothing recorded", file=sys.stderr)
        return 2
    if not _is_person(decided_by):
        print(f"core.frozen approve-refreeze: REFUSED -- decided_by {decided_by!r}: {REFREEZE_QUESTION} is reserved "
              f"to the person, and the agent's own name never decides it; nothing recorded", file=sys.stderr)
        return 2
    if _git(root, "rev-parse", "-q", "--verify", "HEAD^{commit}", check=False).returncode != 0:
        print("core.frozen approve-refreeze: REFUSED -- the project has no commit yet, so there is no freeze to "
              "supersede. The first commit is the agent's, at the end of onboarding (playbooks/onboarding.md, "
              "step 6), and the first freeze needs no approve-refreeze; nothing recorded", file=sys.stderr)
        return 1
    try:
        links, problems = freeze_links(root, "HEAD")
    except (gitenv.GitError, FrozenError) as exc:
        links, problems = [], [str(exc)]
    if problems or not links:
        print("core.frozen approve-refreeze: REFUSED -- " + ("the freeze history does not hold:" if problems else
              "HEAD holds no committed freeze; nothing to supersede"), file=sys.stderr)
        for line in problems:
            print(f"  {line}", file=sys.stderr)
        return 1
    current = links[-1][1]
    try:
        entry = autonomy.record(REFREEZE_QUESTION, refreeze_answer(current["refs_commit"], current["sums_sha256"]),
                                reason.strip(), decided_by, log_path=root / EVIDENCE_DIRNAME / DECISION_LOG)
    except (OSError, autonomy.ReservedDecisionError, ValueError) as exc:
        print(f"core.frozen approve-refreeze: REFUSED -- {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    print(f"recorded {REFREEZE_QUESTION} by {entry['decided_by']} at {entry['at']} for freeze {len(links)} "
          f"({current['refs_commit'][:12]} sha256:{current['sums_sha256'][:12]}): {entry['rationale']}")
    print(f"while it is open, refs/ may be changed and committed; it is used by exactly one re-freeze:")
    print(f"python3.10 -I <core>/bin/aec core.frozen freeze --root {shlex.quote(str(root))} --refreeze")
    return 0


def freeze_command(root: Path, *, targets_dir: Path | None = None, remote: str = "origin",
                   refreeze: bool = False) -> int:
    """`core.frozen freeze --root R`: freeze a project from the command line. Exit 0 / 1 / 2.

    It computes pins_hash (pins.yaml) and recipe_hash (core.tree) itself - nothing the caller
    passes is recorded as a hash. The reference must be COMMITTED before (built by the
    independent path and committed as built): an edited, staged or untracked file under refs/
    refuses, so the freeze commit adds exactly refs/SHA256SUMS, and a second commit the
    artifact. A freeze that exists refuses: a re-freeze is the person's decision - with `refreeze`
    it supersedes the current freeze, and only under the person's recorded refreeze_reference for
    exactly that freeze (approve-refreeze); it prints which re-freeze it is and why. On success it
    prints the freeze commit, the SHA256SUMS hash and the frozen quantities of refs/expected.json
    with their tolerances (expected_summary), to be reported to the person, and the push command
    as its last line. A non-finite value in refs/expected.json refuses the freeze. Until the push every gate is red (not pushed); no hook refuses a
    patch committed before it.
    """
    from core.pins import pins_hash
    from core.project import DEFAULT_TARGETS_DIR, load_project
    from core.tree import project_recipe_hash

    root = Path(root).resolve()
    if not (root / "project.yaml").is_file():
        print(f"core.frozen freeze: {root} is not a project (no project.yaml)", file=sys.stderr)
        return 2
    if not _PLAIN_NAME.fullmatch(remote) or ".." in remote:
        print(f"core.frozen freeze: --remote {remote!r} is not a plain remote name (it is printed into the "
              f"command the person runs)", file=sys.stderr)
        return 2
    if not gitenv.ownership(root)[1]:
        # A freeze commits, and git commit runs the repository's hooks and config: in a project the
        # agent runs as its own OS user (core.agent_user) that is the agent's code, never run as you.
        print(f"core.frozen freeze: REFUSED -- {root}/.git is another user's: a freeze commits, and the commit "
              f"is the agent's (it re-freezes after your approve-refreeze); nothing written", file=sys.stderr)
        return 2
    branch = _git(root, "symbolic-ref", "-q", "--short", "HEAD", check=False).stdout.strip() or "HEAD"
    if not _PLAIN_NAME.fullmatch(branch) or ".." in branch:
        print(f"core.frozen freeze: the branch {branch!r} is not a plain branch name (it is printed into the "
              f"push command the person runs); switch to a plainly named branch", file=sys.stderr)
        return 2
    exists = artifact_path(root).exists() or \
        _git(root, "cat-file", "-e", f"HEAD:{REFS_DIRNAME}/{SUMS_NAME}", check=False).returncode == 0
    if exists and not refreeze:
        print(f"core.frozen freeze: REFUSED -- a freeze exists; a re-freeze is the person's decision "
              f"({REFREEZE_QUESTION}): the person records `{APPROVE_REFREEZE.format(root=shlex.quote(str(root)))}`, "
              f"then `core.frozen freeze --root {shlex.quote(str(root))} --refreeze` supersedes this freeze",
              file=sys.stderr)
        return 1
    if refreeze and not exists:
        print("core.frozen freeze: REFUSED -- --refreeze, but no freeze exists to supersede; a first freeze is "
              "made without it", file=sys.stderr)
        return 1
    dirty = _git(root, "status", "--porcelain", "--untracked-files=all", "--", REFS_DIRNAME).stdout.splitlines()
    if dirty:
        print("core.frozen freeze: REFUSED -- refs/ is not committed as built; commit the reference "
              "first, then freeze:", file=sys.stderr)
        for line in dirty:
            print(f"  {line[3:]}", file=sys.stderr)
        return 1
    summary, refusals = expected_summary(root / REFS_DIRNAME)
    if refusals:
        print("core.frozen freeze: REFUSED -- the reference holds values no comparison can use:", file=sys.stderr)
        for line in refusals:
            print(f"  {line}", file=sys.stderr)
        return 1
    tdir = (DEFAULT_TARGETS_DIR if targets_dir is None else Path(targets_dir)).resolve()
    try:
        pins = pins_hash(root)
        recipe = project_recipe_hash(load_project(root, targets_dir=tdir), root)
    except Exception as exc:  # noqa: BLE001 - name what is missing, freeze nothing
        print(f"core.frozen freeze: REFUSED -- {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    try:
        art = freeze(root, pins_hash=pins, recipe_hash=recipe, targets_dir=tdir, refreeze=refreeze)
    except FrozenError as exc:
        print(f"core.frozen freeze: REFUSED -- {exc}", file=sys.stderr)
        return 1
    payload = art["payload"]
    if payload.get("supersedes"):
        print(f"frozen: {refreeze_line(payload['supersedes'])}")
        print("frozen: the superseded freeze stays in history; every gate cell produced under it is "
              "now not_verified (stale: another freeze), reference_freeze excepted - the controller "
              "runs those gates again")
    print(f"frozen: refs_commit {payload['refs_commit']}")
    _print_roles(root, targets_dir)
    print(f"frozen: sums_sha256 {payload['sums_sha256']}")
    for line in summary:
        print(line)
    print("not yet bound by this freeze (audit H3b, a follow-up): code a protected adapter runs through "
          "-c, sh -c or a -m module outside adapters/, a program outside the project, and a link under "
          "adapters/ that leaves the project - review those by hand")
    try:
        import yaml
        surface = (yaml.safe_load((root / "project.yaml").read_text(encoding="utf-8")) or {}).get("test_surface")
    except (OSError, ValueError, AttributeError):
        surface = None
    if isinstance(surface, list) and surface:
        print(f"test surface (fenced by the weakening gate; a patch touching it stops for the person), "
              f"binding from this freeze on - narrowing it later fences nothing less: {len(surface)} glob(s)")
        for glob in surface:
            print(f"  {glob}")
        print("  files outside these patterns are not fenced: a data file or a helper the tests read that is "
              "not listed here can be changed by a patch and pass - add it before the first patch")
    else:
        print("test surface: NONE declared in project.yaml - the weakening gate refuses every run until "
              "test_surface is declared")
    print("report all of this to the person now; push before the first patch, then make the pushed "
          "branch the remote's trusted default (the reference judge trusts that branch, never any ref):")
    print(f"git push {shlex.quote(remote)} {shlex.quote(branch)}")
    print(f"git remote set-head {shlex.quote(remote)} {shlex.quote(branch)}")
    return 0


# --- the common gate arguments ----------------------------------------------------------
#
# ONE set that EVERY gate CLI accepts and records in payload.run, whether or not it acts on
# them: a gate never exits 2 on a common argument (the controller passes the same set to
# every gate). A gate adds its own options to gate_parser()'s parser. The A11b replay nonce
# is not an argument: the launcher owns it (AEC_RUN_NONCE_FD).
COMMON_GATE_ARGS = ("gate", "target", "root", "targets_dir", "gpu_approved", "cpu_only", "timeout",
                    "budget_deadline")


def gate_parser(prog: str, description: str | None = None) -> argparse.ArgumentParser:
    """The parser every gate CLI starts from, with the common gate arguments."""
    p = argparse.ArgumentParser(prog=prog, description=description, allow_abbrev=False)
    p.add_argument("--gate", required=True)
    p.add_argument("--target", required=True)
    p.add_argument("--root", required=True, type=Path)
    p.add_argument("--targets-dir", type=Path, default=None,
                   help="target profiles to load instead of the core's amd/targets/")
    p.add_argument("--gpu-approved", action="store_true",
                   help="the human allowed this run to touch the device (recorded by every gate)")
    p.add_argument("--cpu-only", action="store_true",
                   help="the run must not use the device (recorded by every gate)")
    p.add_argument("--timeout", type=float, default=None,
                   help="this gate's own deadline in seconds (recorded by every gate)")
    p.add_argument("--budget-deadline", action="store_true",
                   help="--timeout is the project's remaining wall-clock budget (recorded by every gate)")
    return p


def run_record(args) -> dict:
    """The common gate arguments as payload.run records them. Committed evidence holds no
    absolute path of this machine: the root is ".", and targets_dir is relative to it, or
    "outside the project" (the core's own profiles, or a directory elsewhere)."""
    out = {}
    root = Path(getattr(args, "root", ".") or ".").resolve()
    for name in COMMON_GATE_ARGS:
        value = getattr(args, name, None)
        if name == "root":
            value = "."
        elif isinstance(value, Path):
            try:
                value = value.resolve().relative_to(root).as_posix() or "."
            except ValueError:
                value = "outside the project"
        out[name] = value
    return out


def parse_gate_args(parser: argparse.ArgumentParser, argv: list[str]):
    """parser.parse_args(argv); the common arguments are then recorded in every artifact this
    process builds (payload.run). Raises SystemExit as argparse does."""
    from core.evidence import write
    args = parser.parse_args(argv)
    write._RUN_ARGS = run_record(args)
    write._RUN_ROOT = Path(args.root).resolve()
    write._RUN_BLOCK = None
    return args


def main(argv: list[str]) -> int:
    if argv and argv[0].startswith("--"):  # the gate contract: the common gate arguments
        gp = gate_parser("python3.10 -I bin/aec core.frozen", description="the reference_freeze gate")
        try:
            args = parse_gate_args(gp, argv)
        except SystemExit as exc:
            return 2 if exc.code else 0
        code, path = gate(args.root, args.gate, args.target, targets_dir=args.targets_dir)
        if path is not None:
            print(path)
        return code
    parser = argparse.ArgumentParser(prog="python3.10 -I bin/aec core.frozen",
                                     description="verify the frozen reference of a project")
    sub = parser.add_subparsers(dest="command", required=True)
    v = sub.add_parser("verify", help="refs/ against its SHA256SUMS")
    v.add_argument("refs_dir", nargs="?", type=Path)
    c = sub.add_parser("check", help="the whole freeze, as the gate preamble checks it")
    c.add_argument("--remote", default="origin")
    vc = sub.add_parser("verify-core", help="a project's .core/ against core.lock's commit in THIS core's repository")
    vc.add_argument("--project", required=True, type=Path)
    fz = sub.add_parser("freeze", help="freeze the project's committed refs/ (the hashes are computed, never given)")
    fz.add_argument("--root", required=True, type=Path)
    fz.add_argument("--targets-dir", type=Path, default=None)
    fz.add_argument("--remote", default="origin")
    fz.add_argument("--refreeze", action="store_true",
                    help="supersede the current freeze: only under the person's recorded refreeze_reference")
    ar = sub.add_parser("approve-refreeze", help="the PERSON records refreeze_reference for the current freeze")
    ar.add_argument("--root", required=True, type=Path)
    ar.add_argument("--decided-by", required=True)
    ar.add_argument("--reason", required=True)
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return 2 if exc.code else 0
    if args.command == "freeze":
        return freeze_command(args.root, targets_dir=args.targets_dir, remote=args.remote, refreeze=args.refreeze)
    if args.command == "approve-refreeze":
        return approve_refreeze_command(args.root, decided_by=args.decided_by, reason=args.reason)
    if args.command == "verify-core":
        if not _is_checkout(CORE_ROOT):
            print(f"core.frozen verify-core: {CORE_ROOT} is not a git checkout of the core; run it from a "
                  f"trusted checkout", file=sys.stderr)
            return 2
        # The anchor is checked before it is trusted: the repository's objects, then the freeze.
        try:
            substituted = gitenv.substitution_problems(Path(args.project))
        except gitenv.GitError as exc:
            substituted = [f"the project's repository cannot be checked: {exc}"]
        if substituted:
            print("core.frozen verify-core: UNANCHORED -- the project's git objects cannot be trusted:", file=sys.stderr)
            for p in substituted:
                print(f"  {p}", file=sys.stderr)
            return 1
        has_freeze = _freeze_in_history(Path(args.project))
        if has_freeze:
            held = assert_frozen(Path(args.project))
            if held:
                print("core.frozen verify-core: UNANCHORED -- the project's freeze does not hold, so nothing "
                      "anchors core.lock:", file=sys.stderr)
                for p in held:
                    print(f"  {p}", file=sys.stderr)
                return 1
        try:
            commit, problems = verify_core(args.project, CORE_ROOT)
        except CommitAbsent as exc:
            print(f"core.frozen verify-core: {exc}", file=sys.stderr)
            return 2
        frozen = _frozen_core_commit(args.project, at_freeze=True) if has_freeze else None
        if has_freeze and not frozen:
            problems.insert(0, "the project is frozen, but no core commit can be read from the commit that "
                               "added its freeze artifact: nothing anchors core.lock")
        if frozen and commit != frozen:
            problems.insert(0, f"{CORE_LOCK} names {commit}, but the freeze recorded the core at {frozen}: "
                               f"the pinned core was moved after the freeze")
        if problems:
            print(f"core.frozen verify-core: DIFFERS -- {problems[0]}", file=sys.stderr)
            for p in problems[1:]:
                print(f"  {p}", file=sys.stderr)
            return 1
        anchor = "the commit the freeze recorded" if frozen else "no freeze anchors it"
        print(f"core.frozen verify-core: verified against {commit} ({anchor}) -- {args.project / CORE_COPY}")
        return 0
    try:
        root = project_root()
    except Exception as exc:
        if args.command == "check" or args.refs_dir is None:
            print(f"core.frozen: {exc}", file=sys.stderr)
            return 2
        root = None
    if args.command == "verify":
        refs = args.refs_dir if args.refs_dir else root / REFS_DIRNAME
        problems = verify(refs)
        where = refs
    else:
        try:
            problems = assert_frozen(root, remote=args.remote)
        except FrozenError as exc:
            problems = [str(exc)]
        where = root
    if problems:
        print(f"core.frozen: NOT FROZEN -- {where}", file=sys.stderr)
        for p in problems:
            print(f"  {p}", file=sys.stderr)
        return 1
    print(f"core.frozen: OK -- {where}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
