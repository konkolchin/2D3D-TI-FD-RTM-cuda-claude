"""The git-level tripwire: what core/githooks/pre-commit and pre-push run.

The hooks are plain executables that git runs -- no agent, no agent hook. Each
runs THIS module from the project's pinned core, never from the working tree:
the hook exports .core/ from HEAD (from the index for the project's first
commit) into a fresh temporary directory and runs it there with
`python3.10 -I -B`. A file planted
under .core/, a staged edit of the pinned core, PYTHONPATH or a .pyc cannot
run in its place. No environment variable switches any check off.

pre-commit refuses, naming what and why:

  * a staged change under refs/ once a freeze existed: the artifact
    evidence/reference_freeze.json is on disk, OR HEAD holds
    refs/SHA256SUMS -- either alone, so deleting the artifact does not reopen
    refs/. Before the freeze refs/ is free, and core.frozen.freeze() makes
    both its commits (refs/, then the artifact under evidence/) through it.
    The one opening is the person's: while the decision log on disk holds a
    refreeze_reference for exactly HEAD's current freeze (approve-refreeze;
    decided_by is self-declared), refs/ may change, and the re-freeze that
    binds it uses the decision up;
  * a staged credential file in any directory: `.env`, `.envrc`,
    `.env.<x>` or `<x>.env`; `.env.template` alone, by exact name, passes
    (removing one from the index passes too);
  * once HEAD holds the pinned core, a staged change under .core/ or to
    core.lock (the first commit, which adds them, passes);
  * a staged change to a component's patch series (its patches directory, as
    the STAGED project.yaml names it) that the weakening gate would not pass:
    the staged series is judged by the gate's own code (core.weakening.surface)
    against the staged and HEAD's test_surface and, after a freeze, the FROZEN
    one (each commit is judged by itself; the frozen surface is what spans
    two: narrowing test_surface in one commit and weakening in the next is
    refused at the second) - a weakening rule hit is refused, and a
    test-surface change is refused unless the decision log on disk holds a
    human's approve_test_surface_change for exactly that change (decided_by is
    self-declared). When the series cannot be judged, the commit is refused;
  * a staged file under tests/fixtures/captured/ or evidence/ whose STAGED
    content holds a TOKEN/SECRET/PASSWORD-style assignment with a value, or
    an environment dump (core.secrets). File, line and variable name are
    reported; a value never is. Known limitation: a captured field that is
    no credential but has such a name (next_page_token) is refused too, and
    there is no exemption: the refusal says to put it to the person.

pre-push refuses a non-fast-forward update, or a deletion, of a remote
branch whose history holds a freeze commit (refs/SHA256SUMS), decided from
the remote's old sha on stdin; and it refuses a push whose new objects hold a blob over
push.max_blob_bytes or total over push.max_total_bytes, naming the path and
size. What is new is decided from the remote's old shas git hands the hook,
never from a local tracking ref; the total is one sum over the whole push.
The limits live in the project's budgets.yaml (optional key
`push: {max_blob_bytes, max_total_bytes}`; defaults 8 MiB and 64 MiB) AS THE
REMOTE BRANCH HOLDS IT -- never the working tree, never the commits being
pushed: raising a budget is the person's decision, and a raise binds only
once it is on the remote, pushed on its own. A new branch can only lower the
defaults. A pushed budgets.yaml that is unreadable or malformed refuses the
push, as does a push the hook cannot measure. A NEW remote branch is
measured over its whole history less the remote's old shas of the same push:
nothing local is trusted to say what the remote already has, so a project
holding an allowed large blob pushes a new branch only from history under the
defaults (or the person pushes it with --no-verify).

Both hooks refuse to run a pinned core whose working tree differs from the
index (an edit not staged) or holds untracked files: the code a hook runs is
the code a reviewer sees.

What the tripwire does NOT stop (it is a tripwire, not the authority):

  * `git commit --no-verify` / `git push --no-verify`;
  * core.hooksPath set in git config or on the command line
    (`git -c core.hooksPath=...`), which makes git ignore .git/hooks;
  * .git/hooks/* edited or deleted, or never installed;
  * a push from another clone that has no hooks;
  * `git update-ref` of a local tracking ref, or a history rewrite never
    pushed;
  * a staged change to budgets.yaml: the person owns that file and must be
    able to change it, and a hook cannot tell the person from the agent. A
    raise binds only once it is on the remote; one pushed to a side branch
    binds pushes to that branch.

The gate preamble (core.frozen, inside every gate) re-checks the freeze, and
compares the installed hooks and the pinned core with what they must be;
those checks are local too. The project remote should refuse force-pushes.

CLI (what the hooks call):

    python3.10 -I .core/core/tripwire.py pre-commit --root ROOT
    python3.10 -I .core/core/tripwire.py pre-push --root ROOT [REMOTE [URL]] < git's pre-push lines
    python3.10 -I <core>/bin/aec core.tripwire install [--root ROOT]   (just install-hooks)

Exit 0 pass, 1 refused (each reason on stderr), 2 usage.
"""
from __future__ import annotations

import sys
from pathlib import Path

if __name__ == "__main__":  # run as a file by a hook: the pinned core is this file's grandparent
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import argparse  # noqa: E402
import re  # noqa: E402
import subprocess  # noqa: E402

from core import gitenv, secrets  # noqa: E402
from core.frozen import ARTIFACT_NAME, EVIDENCE_DIRNAME, REFS_DIRNAME, SUMS_NAME  # noqa: E402

EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
ZERO = "0" * 40
SCANNED = ("tests/fixtures/captured/", f"{EVIDENCE_DIRNAME}/")
ENV_TEMPLATE = ".env.template"
BUDGETS_FILE = "budgets.yaml"
PUSH_KEY = "push"
DEFAULT_LIMITS = {"max_blob_bytes": 8 * 1024 * 1024, "max_total_bytes": 64 * 1024 * 1024}
# No budgets.yaml can raise a limit above this, whoever wrote it.
CEILING = {"max_blob_bytes": 100 * 1024 * 1024, "max_total_bytes": 1024 * 1024 * 1024}
_PUSH_HEAD = re.compile(rf"^{PUSH_KEY}\s*:")
_INT = re.compile(r"^[0-9]+$")
CORE_COPY = ".core"
CORE_LOCK = "core.lock"


class TripwireError(RuntimeError):
    """The hook cannot decide; it refuses. The message names what to fix."""


# Measuring a push walks history: longer than a guard's small calls.
MEASURE_TIMEOUT = 300.0


def _git(root: Path, *args: str, check: bool = True, binary: bool = False,
         timeout: float | None = None) -> subprocess.CompletedProcess:
    """git through core.gitenv: replacement objects are never honoured, and every call ends."""
    proc = gitenv.run(root, *args, binary=binary, timeout=timeout)
    if check and proc.returncode != 0:
        err = proc.stderr.decode(errors="replace") if binary else proc.stderr
        raise TripwireError(f"git {' '.join(args)} failed: {err.strip()[:200]}")
    return proc


# --- pre-commit ------------------------------------------------------------------

def staged(root: Path) -> list[tuple[str, str]]:
    """(status, path) of every staged change: A, M, D or T; renames split into D and A."""
    base = "HEAD" if _git(root, "rev-parse", "-q", "--verify", "HEAD", check=False).returncode == 0 \
        else EMPTY_TREE
    out = _git(root, "diff", "--cached", "--name-status", "--no-renames", "-z", base).stdout
    fields = out.split("\0")
    return [(fields[i][:1], fields[i + 1]) for i in range(0, len(fields) - 1, 2) if fields[i]]


def freeze_existed(root: Path) -> bool:
    """The artifact on disk, or refs/SHA256SUMS in HEAD: either alone is a freeze."""
    if (Path(root) / EVIDENCE_DIRNAME / f"{ARTIFACT_NAME}.json").exists():
        return True
    return _git(root, "cat-file", "-e", f"HEAD:{REFS_DIRNAME}/{SUMS_NAME}", check=False).returncode == 0


def is_env_file(path: str) -> bool:
    """.env, .envrc, .env.<x>, .envrc.<x> and <x>.env, in any directory; .env.template alone is allowed."""
    name = path.rsplit("/", 1)[-1]
    if name == ENV_TEMPLATE:
        return False
    return name in (".env", ".envrc") or name.startswith((".env.", ".envrc.")) or name.endswith(".env")


def _index_digest(root: Path) -> str:
    """sha256 over the STAGED .core/ in core.init_project.files_digest's form: the sorted listing of
    `<sha256 of the blob>  <path>` (a link: "symlink:" + sha256 of its target), from the index."""
    import hashlib
    out = _git(root, "ls-files", "-z", "--stage", "--", f"{CORE_COPY}/").stdout
    entries = {}
    for rec in out.split("\0"):
        if not rec:
            continue
        meta, path = rec.split("\t", 1)
        mode, blob = meta.split()[0], meta.split()[1]
        data = _git(root, "cat-file", "blob", blob, binary=True).stdout
        h = hashlib.sha256(data).hexdigest()
        entries[path[len(CORE_COPY) + 1:]] = ("symlink:" + h) if mode == "120000" else h
    listing = "".join(f"{h}  {rel}\n" for rel, h in sorted(entries.items()))
    return hashlib.sha256(listing.encode()).hexdigest()


def _repin_refusal(root: Path) -> str | None:
    """None when the staged .core/ and core.lock are exactly a pin the person approved (the reserved
    decision change_pinned_core, recorded by core.init_project approve-repin); else why not. The staged
    .core/ must hash to the staged core.lock's files_sha256, and the decision log must approve that
    commit and digest: an approval never covers anything else."""
    import json
    from core.init_project import APPROVE_REPIN, repin_approval, repin_answer
    from core.loop.autonomy import DECISION_LOG
    try:
        lock = json.loads(_git(root, "show", f":{CORE_LOCK}").stdout)
        commit, files = str(lock["commit"]), str(lock["files_sha256"])
    except (TripwireError, ValueError, KeyError, TypeError):
        return f"the staged {CORE_LOCK} is not readable as a pin"
    staged_digest = _index_digest(root)
    if staged_digest != files:
        return (f"the staged {CORE_COPY}/ hashes to sha256:{staged_digest[:12]}, not to the staged {CORE_LOCK}'s "
                f"sha256:{files[:12]}: only a whole, consistent re-pin can be approved")
    if repin_approval(root / EVIDENCE_DIRNAME / DECISION_LOG, commit, files) is None:
        return (f"no approval for the pin {commit[:12]} sha256:{files[:12]}; the person reviews it and records "
                f"`{APPROVE_REPIN.format(project=root)}` (answer \"{repin_answer(commit, files)}\")")
    return None


def _refreeze_open(root: Path) -> dict | None:
    """The person's recorded refreeze_reference for the CURRENT freeze (core.frozen.refreeze_open):
    while it is open, refs/ may change, to be bound by the re-freeze that uses it. Any failure
    to read it opens nothing."""
    try:
        from core.frozen import refreeze_open
        return refreeze_open(root)
    except Exception:  # noqa: BLE001 - fail closed: refs/ stays frozen
        return None


def pre_commit(root: Path) -> list[str]:
    """Reasons to refuse the commit being made in `root`; empty means it passes."""
    root = Path(root)
    problems = gitenv.substitution_problems(root)
    entries = staged(root)
    if freeze_existed(root):
        frozen = [p for _, p in entries if p.startswith(f"{REFS_DIRNAME}/")]
        if frozen and _refreeze_open(root) is None:
            problems.append(f"{REFS_DIRNAME}/ is frozen; refused staged change(s): {', '.join(frozen)}. "
                            f"Changing the reference is the person's decision")
    if _git(root, "cat-file", "-e", f"HEAD:{CORE_COPY}", check=False).returncode == 0:
        pinned = [p for _, p in entries if p.startswith(f"{CORE_COPY}/") or p == CORE_LOCK]
        if pinned:
            why = _repin_refusal(root)
            if why:
                problems.append(f"the pinned core is not changed by a commit: refused staged change(s) to "
                                f"{', '.join(pinned[:5])}{' ...' if len(pinned) > 5 else ''}. Changing the "
                                f"pinned core is the person's decision: {why}")
    problems += series_problems(root, entries)
    for status, path in entries:
        if status == "D":
            continue
        if is_env_file(path):
            problems.append(f"{path}: a credential file is never committed; unstage it "
                            f"(git rm --cached) and keep it ignored")
        if path.startswith(SCANNED):
            blob = _git(root, "show", f":{path}", binary=True).stdout
            text = blob.decode("utf-8", errors="replace")
            for number, name in secrets.leaked_names(text):
                problems.append(f"{path}:{number}: {name} is assigned a value; a capture or an "
                                f"artifact never holds a credential. If it is a captured field that is "
                                f"not one (a next_page_token), put the question to the person; never "
                                f"edit the capture")
            dump = secrets.env_dump_names(text)
            if dump:
                problems.append(f"{path}: an environment dump ({len(dump)} variables: {', '.join(dump)}); "
                                f"capture only what the fixture needs")
    return problems


def _project_doc(root: Path, rev: str) -> dict | None:
    """project.yaml at `rev` (":" the index, "HEAD"), parsed; None when absent there."""
    import yaml
    shown = _git(root, "show", f"{rev}:project.yaml", check=False)
    if shown.returncode != 0:
        return None
    doc = yaml.safe_load(shown.stdout)
    if not isinstance(doc, dict):
        raise TripwireError(f"project.yaml at {rev or 'the index'} is not a mapping")
    return doc


def _canonical_dir(value) -> str:
    """A component's patches directory as git names it, or TripwireError: never normalised here."""
    d = str(value or "")
    parts = d.split("/")
    if (not d or d.startswith("/") or d.endswith("/") or "\\" in d
            or any(p in ("", ".", "..") for p in parts) or any(ch in d for ch in "*?[]:!")):
        raise TripwireError(f"a component's patches directory {d!r} is not a plain relative path; "
                            f"the patch series cannot be judged")
    return d


def series_problems(root: Path, entries: list[tuple[str, str]]) -> list[str]:
    """The weakening gate's judgement of the STAGED patch series, when the commit touches it.

    The series is read from the index, never the working tree: what is judged is what is
    committed. The fence is the UNION of HEAD's and the index's test_surface, over the UNION of
    their patches directories: a glob or a directory dropped in the same commit fences nothing
    less. Anything that stops the judgement raises, and main() refuses the commit."""
    from core.loop.autonomy import DECISION_LOG
    from core.weakening import surface

    root = Path(root)
    docs = [d for d in (_project_doc(root, ""), _project_doc(root, "HEAD")) if d is not None]
    if not docs:
        return []                                # no project.yaml yet: no series
    dirs = sorted({_canonical_dir(c.get("patches")) for doc in docs
                   for c in (doc.get("components") or []) if isinstance(c, dict)})
    if not any(path == "project.yaml" or any(path.startswith(d + "/") for d in dirs) for _, path in entries):
        return []                                # neither the series nor what names it changes
    series = []
    for d in dirs:
        listed = _git(root, "ls-files", "-z", "--cached", "--", f":(literal){d}/").stdout.split("\0")
        for path in sorted(p for p in listed if p.endswith(".patch") and "/" not in p[len(d) + 1:]):
            data = _git(root, "show", f":{path}", binary=True).stdout
            series.append((path, data.decode("utf-8", errors="surrogateescape")))
    globs = []
    for doc in docs:
        value = doc.get("test_surface") or []
        if not isinstance(value, list):
            raise TripwireError("project.yaml test_surface is not a list of globs")
        globs += [g for g in value if g not in globs]
    globs = surface.fence(globs, surface.frozen_surface(root, "HEAD"))  # after a freeze: the frozen surface too
    unusable = surface.surface_problems(globs)
    if unusable:
        return [f"the patch series cannot be judged: {p}" for p in unusable]
    judged = surface.judge(series, globs)
    if judged.outcome == surface.WEAKENING_FOUND:
        return [f"{f['patch']}: [{f['rule']}] {f['file']} -- {f['detail']}" for f in judged.findings] + [
            "a patch weakens a test; the test stays as frozen. No route exists yet for a human to accept "
            "a change that matches a weakening rule"]
    if judged.outcome == surface.TEST_SURFACE_TOUCHED and \
            surface.approval(root / EVIDENCE_DIRNAME / DECISION_LOG, judged.surface_sha256) is None:
        return [f"{t['patch']}: {t['file']} is in the test surface" for t in judged.touched] + [
            f"stop: a human decides. The patch series changes the test surface; a human reviews it and, "
            f"to accept it, records approve_test_surface_change answering \"approve sha256:"
            f"{judged.surface_sha256}\""]
    return []


# --- pre-push ---------------------------------------------------------------------

def _human(n: int) -> str:
    return f"{n} B" if n < 1024 else (f"{n / 1024:.1f} KiB" if n < 1024 ** 2 else f"{n / 1024 ** 2:.1f} MiB")


def _strip_comment(line: str) -> str:
    cut = line.find("#")
    return line if cut < 0 else line[:cut]


def _parse_limits(raw: bytes) -> dict[str, int]:
    """The `push` limits from the bytes of a budgets.yaml, read by a small strict reader.

    No YAML library: a host whose hook interpreter lacks one can neither block
    every push nor make the hook skip. The reader knows exactly two forms of
    the one key it reads, and refuses anything else in it:

        push: {max_blob_bytes: 1048576, max_total_bytes: 67108864}

        push:
          max_blob_bytes: 1048576
          max_total_bytes: 67108864

    Other top-level keys (per_work_unit, ...) are not read. Values are plain
    positive integers of bytes, at most the hard ceiling (CEILING).
    """
    where = f"{BUDGETS_FILE}, key {PUSH_KEY}"
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise TripwireError(f"{BUDGETS_FILE} is present but unreadable (not UTF-8)") from None
    lines = text.splitlines()
    significant = [line for line in lines if _strip_comment(line).strip()]
    if significant and significant[0][:1] == "-":
        raise TripwireError(f"{BUDGETS_FILE} is not a mapping")
    heads = [i for i, line in enumerate(lines) if _PUSH_HEAD.match(line)]
    if not heads:
        return dict(DEFAULT_LIMITS)
    if len(heads) > 1:
        raise TripwireError(f"{where}: appears more than once")
    first = heads[0]
    rest = _strip_comment(lines[first].split(":", 1)[1]).strip()
    pairs: list[tuple[str, str]] = []
    if rest.startswith("{") and rest.endswith("}"):
        body = rest[1:-1].strip()
        for item in (body.split(",") if body else []):
            key, sep, value = item.partition(":")
            if not sep:
                raise TripwireError(f"{where}: must be a mapping of max_blob_bytes and max_total_bytes")
            pairs.append((key.strip(), value.strip()))
    elif rest == "":
        for line in lines[first + 1:]:
            content = _strip_comment(line)
            if not content.strip():
                continue
            if line[:1] not in (" ", "\t"):
                break
            if "\t" in line:
                raise TripwireError(f"{where}: indent with spaces, not tabs")
            key, sep, value = content.strip().partition(":")
            if not sep:
                raise TripwireError(f"{where}: must be a mapping of max_blob_bytes and max_total_bytes")
            pairs.append((key.strip(), value.strip()))
    else:
        raise TripwireError(f"{where}: must be a mapping of max_blob_bytes and max_total_bytes")
    limits = dict(DEFAULT_LIMITS)
    seen: set[str] = set()
    for key, value in pairs:
        if key not in DEFAULT_LIMITS:
            raise TripwireError(f"{where}: unknown key {key!r}; known: {', '.join(DEFAULT_LIMITS)}")
        if key in seen:
            raise TripwireError(f"{where}.{key}: appears more than once")
        seen.add(key)
        if not _INT.match(value) or int(value) <= 0:
            raise TripwireError(f"{where}.{key}: must be a positive integer of bytes")
        if int(value) > CEILING[key]:
            raise TripwireError(f"{where}.{key}: {value} is above the hard ceiling {CEILING[key]} "
                                f"({_human(CEILING[key])}), which no budget can raise")
        limits[key] = int(value)
    return limits


def limits_at(root: Path, commit: str) -> dict[str, int]:
    """The push limits of budgets.yaml as committed in `commit`; the defaults when it has none.

    Never the working tree: the limits that bind a push are those a reviewer
    can see in history.
    """
    spec = f"{commit}:{BUDGETS_FILE}"
    if _git(root, "cat-file", "-e", spec, check=False).returncode != 0:
        return dict(DEFAULT_LIMITS)
    return _parse_limits(_git(root, "cat-file", "blob", spec, binary=True).stdout)


def measure(root: Path, include: list[str], exclude: list[str]) -> list[tuple[int, str]]:
    """(size, path) of every blob reachable from `include` and not from `exclude`, largest first.

    `exclude` holds only the remote's own old shas from git's pre-push lines --
    never a local tracking ref, which the pusher can move.
    """
    if not include:
        return []
    args = ["rev-list", "--objects", *include]
    if exclude:
        args += ["--not", *exclude]
    listing = _git(root, *args, timeout=MEASURE_TIMEOUT).stdout
    paths: dict[str, str] = {}
    for line in listing.splitlines():
        oid, _, path = line.partition(" ")
        paths.setdefault(oid, path)
    if not paths:
        return []
    check = gitenv.run(root, "cat-file", "--batch-check", input="\n".join(paths) + "\n",
                       timeout=MEASURE_TIMEOUT)
    if check.returncode != 0:
        raise TripwireError("git cat-file --batch-check failed; the push cannot be measured")
    blobs = []
    for line in check.stdout.splitlines():
        parts = line.split()
        if len(parts) == 3 and parts[1] == "blob":
            blobs.append((int(parts[2]), paths.get(parts[0]) or "<unnamed>"))
    return sorted(blobs, reverse=True)


def history_rewrite(root: Path, local_sha: str, remote_ref: str, remote_sha: str) -> list[str]:
    """A non-fast-forward update or a deletion of a remote branch whose history holds a freeze.

    Decided from the remote's old sha that git hands the hook, never from the
    local tracking ref (which the pusher controls).
    """
    if remote_sha == ZERO:
        return []  # a new remote branch: nothing on the remote to rewrite
    if _git(root, "cat-file", "-e", f"{remote_sha}^{{commit}}", check=False).returncode != 0:
        return [f"{remote_ref}: the remote holds {remote_sha[:12]}, which is not here; fetch first so "
                f"the push can be checked"]
    if local_sha != ZERO and _git(root, "merge-base", "--is-ancestor", remote_sha, local_sha,
                                  check=False).returncode == 0:
        return []  # a fast-forward keeps everything the remote has
    freezes = _git(root, "rev-list", "--full-history", remote_sha, "--",
                   f"{REFS_DIRNAME}/{SUMS_NAME}").stdout.split()
    if not freezes:
        return []
    what = "deleting" if local_sha == ZERO else "a non-fast-forward update of"
    return [f"{what} {remote_ref} would drop the pushed freeze {freezes[-1][:12]} from the remote; "
            f"a frozen reference is never rewritten - only the person changes it"]


def pre_push(root: Path, lines: str) -> list[str]:
    """Reasons to refuse the push git describes in `lines`; empty means it passes.

    Limits per updated ref: budgets.yaml as the remote branch holds it (its
    old sha); for a new branch, the built-in defaults. A pushed tip whose
    budgets.yaml is malformed refuses. The total is one sum over the whole
    push, every ref together. Replacement objects, grafts, alternates or a
    shallow repository refuse the push before anything is measured.
    """
    root = Path(root)
    substituted = gitenv.substitution_problems(root)
    if substituted:
        return substituted
    refs = []
    for line in lines.splitlines():
        parts = line.split()
        if len(parts) == 4:
            refs.append((parts[1], parts[2], parts[3]))  # local sha, remote ref, remote sha
    problems: list[str] = []
    for local_sha, remote_ref, remote_sha in refs:
        problems += history_rewrite(root, local_sha, remote_ref, remote_sha)
    if problems:
        return problems
    olds = [r for _, _, r in refs if r != ZERO]
    updates = [(l, ref, r) for l, ref, r in refs if l != ZERO]
    total_limit = None
    for local_sha, remote_ref, remote_sha in updates:
        tip = limits_at(root, local_sha)  # refuses a malformed budgets.yaml on its way to the remote
        del tip
        limits = limits_at(root, remote_sha) if remote_sha != ZERO else dict(DEFAULT_LIMITS)
        total_limit = limits["max_total_bytes"] if total_limit is None else min(total_limit,
                                                                                 limits["max_total_bytes"])
        for size, path in measure(root, [local_sha], olds):
            if size > limits["max_blob_bytes"]:
                problems.append(f"{remote_ref}: {path} is {_human(size)}, over the "
                                f"{_human(limits['max_blob_bytes'])} limit for one file ({BUDGETS_FILE}, "
                                f"key {PUSH_KEY}.max_blob_bytes, as the remote holds it); once in history "
                                f"a blob cannot be removed - check whether a test wrote it")
    if updates:
        total = sum(size for size, _ in measure(root, [l for l, _, _ in updates], olds))
        if total > total_limit:
            problems.append(f"the push totals {_human(total)}, over the {_human(total_limit)} limit "
                            f"({BUDGETS_FILE}, key {PUSH_KEY}.max_total_bytes, as the remote holds it)")
    return problems


# --- CLI ---------------------------------------------------------------------------------

def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="core.tripwire", description="the core's git tripwire")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("pre-commit", "pre-push", "install"):
        p = sub.add_parser(name)
        p.add_argument("--root", type=Path)
        if name == "pre-push":
            p.add_argument("git_args", nargs="*", help="the remote name and URL git passes")
    args = parser.parse_args(argv)
    try:
        if args.root is None:
            from core.paths import project_root
            args.root = project_root()
        root = args.root.resolve()
        if args.command == "install":
            from core.init_project import InitError, install_hooks
            try:
                installed = install_hooks(root)
            except InitError as exc:
                print(f"install-hooks: {exc}", file=sys.stderr)
                return 1
            print(f"install-hooks: installed {', '.join(installed)} into {root / '.git' / 'hooks'}")
            return 0
        problems = pre_commit(root) if args.command == "pre-commit" else pre_push(root, sys.stdin.read())
    except Exception as exc:  # the hook cannot decide: it refuses, and says why
        problems = [f"cannot check: {exc}"]
    if problems:
        print(f"{args.command}: REFUSED", file=sys.stderr)
        for p in problems:
            print(f"  {p}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
