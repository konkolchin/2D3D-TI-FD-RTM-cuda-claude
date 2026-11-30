"""Tree materialisation: a clean checkout of a pinned commit plus a patch series.

This is the reproducibility primitive. Every build regenerates its source tree
from `pinned sha + ordered patch series`; the only source-modification surface
is `patches/<component>/NNNN-*.patch`, and editing a materialised tree in
place is never the way. So this module always re-checks-out; it never edits.

`materialise(source, sha, patches_dir, work_dir)`:
  1. clones `source` (a local path or a URL) into a sibling staging directory
     and detaches at `sha` (hard reset + clean: pristine by construction);
  2. applies every `*.patch` in `patches_dir` in lexical (NNNN-) order with
     `git apply` (strict, no fuzz); a patch that does not apply raises
     PatchApplyError naming it -- never a silent skip;
  3. records `tree_oid` (git write-tree over the result) and a `tree_hash` that
     folds in the ORDERED recipe:
        sha256( sha \\n  name:sha256(bytes) \\n ...  tree:tree_oid );
  4. only then replaces `work_dir` with the staging tree. Nothing destructive
     runs before the last step that can fail, so a failed materialise leaves
     the existing tree exactly as it was.

Why the hash includes order and not just content: `git apply` is strict, so an
order-dependent reorder fails to apply. The reorders that still apply are of
independent patches, which commute to identical content -- yet they are two
different series, and the recorded hash must tell them apart. `tree_oid`
remains available for callers that want pure content identity.

`recipe_hash(sha, patches_dir)` is the identity of the recipe alone, computable
without a tree; `project_recipe_hash(project, root)` folds the recipe hashes of
all of a project's components, in component order, into the `recipe_hash`
carried by every evidence v2 artifact.

The work dir guard refuses the filesystem root, a symlink, the core checkout,
anything inside it or above it, and the project root or anything above it: the
materialiser replaces whatever is at `work_dir`.

CLI:  python3.10 -I bin/aec core.tree --source S --sha SHA --patches DIR --work DIR
      Exit 0 materialised (a marker is left beside the tree), 1 on failure,
      2 usage (a --sha that is not a full 40-hex commit id).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

from core.evidence.write import atomic_write_text
from core import redact
from core.paths import PROJECT_FILE, enclosing_project_reason, CORE_ROOT, ProjectNotFoundError, project_root

# Allow-list of git transports. Excludes helper transports like `ext::`, which
# execute arbitrary commands, so no ambient ~/.gitconfig (`protocol.ext.allow=
# always`) can re-enable them through a hostile `source`. GIT_ALLOW_PROTOCOL
# wins over config, unconditionally.
_ALLOWED_PROTOCOLS = "file:git:http:https:ssh"



class MaterialiseError(RuntimeError):
    """Checkout of the pinned source/sha failed, or the recipe is not readable."""


class PatchApplyError(RuntimeError):
    """A patch in the series did not apply cleanly; the message names it."""


class UnsafeWorkDirError(MaterialiseError):
    """Refused to replace a work_dir that is a symlink or resolves somewhere unsafe."""


# Every message that may carry `source` (git echoes it) goes through the
# core's one redactor, core.redact: userinfo, query, fragment and an scp-like
# user never reach a log or an evidence artifact.
_redact = redact.text


def _git_env() -> dict:
    env = dict(os.environ)
    env["GIT_ALLOW_PROTOCOL"] = _ALLOWED_PROTOCOLS
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def _protected() -> list[tuple[str, Path]]:
    out = [("the core checkout", CORE_ROOT)]
    try:
        out.append(("the project root", project_root()))
    except ProjectNotFoundError:
        pass
    return out


def _assert_safe_workdir(work: Path) -> Path:
    """Refuse to (re)materialise into a symlink or an unsafe location.

    The materialiser replaces work_dir, so it must never be a symlink (which
    could be followed), the filesystem root, the core checkout or anything
    inside or above it, nor the project root or anything above it. Inside a
    project it may only be a path under <project>/work/ (audit M8): refs/,
    .core/, .git/, evidence/ and the rest of the project are never replaced.
    """
    work = Path(work)
    if work.is_symlink():
        raise UnsafeWorkDirError(f"refusing to materialise into a symlink: {work}")
    resolved = work.resolve()
    if resolved == Path(resolved.anchor):
        raise UnsafeWorkDirError(f"refusing to replace the filesystem root: {resolved}")
    for label, guarded in _protected():
        if resolved == guarded or resolved in guarded.parents:
            raise UnsafeWorkDirError(f"refusing to replace {label} or a directory above it: {resolved}")
    if CORE_ROOT in resolved.parents:
        raise UnsafeWorkDirError(f"refusing to materialise inside the core checkout: {resolved}")
    projects = set(_enclosing_projects(resolved))
    try:
        projects.add(project_root().resolve())
    except ProjectNotFoundError:
        pass
    # EVERY enclosing project must agree (audit M8b): a project.yaml planted lower
    # down, e.g. <project>/refs/x/project.yaml, does not make refs/x/work/ safe.
    for proj in sorted(projects):
        if resolved == proj:
            raise UnsafeWorkDirError(f"refusing to replace the project root: {resolved}")
        if proj not in resolved.parents:
            continue
        first = resolved.relative_to(proj).parts[0]
        if first in _NEVER_REPLACED:
            raise UnsafeWorkDirError(f"refusing to materialise under {proj / first}/: {resolved} "
                                     f"({', '.join(sorted(_NEVER_REPLACED))} of a project are never replaced)")
        if (proj / "work") not in resolved.parents:
            raise UnsafeWorkDirError(f"refusing to materialise inside the project outside {proj / 'work'}/: "
                                     f"{resolved} (only paths under <project>/work/ may be replaced)")
    return resolved


_NEVER_REPLACED = frozenset({".core", ".git", "refs", "evidence"})


def _enclosing_projects(resolved: Path) -> list[Path]:
    """Every directory at or above `resolved` that holds a project.yaml.

    The guard must not depend on AEC_PROJECT_ROOT or the cwd naming the project
    (review of M8), nor on the nearest project.yaml only (audit M8b).
    """
    return [d for d in (resolved, *resolved.parents) if enclosing_project_reason(d) is not None]


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True,
                          env=_git_env())


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _ordered_patches(patches_dir: Path) -> list[Path]:
    """The series in application order (NNNN- prefixes make lexical order it).

    Only `*.patch` files are the series: a placeholder or a README beside them is
    ignored. Anything NAMED `*.patch` that is not a regular file (a symlink,
    dangling or not, a directory, a FIFO) is refused, never skipped.

    Every caller (materialise, the recipe hash, the touched paths, the weakening
    gate) reads a missing series as the empty one, by this one rule: before its first patch a series has
    no directory in git, so a fresh clone of a project frozen then has none and
    must compute the recipe the freezing tree computed, and the controller's
    first run builds the unpatched pinned tree (the baseline) from it. That is
    never silent: materialise records `series: empty` and the empty-series
    recipe hash. A path that exists and is not a directory is refused.
    """
    patches_dir = Path(patches_dir)
    if not patches_dir.exists() and not patches_dir.is_symlink():
        return []
    if not patches_dir.is_dir():
        raise MaterialiseError(f"patches directory {patches_dir} is not a directory")
    named = sorted(patches_dir.glob("*.patch"))
    odd = [p.name for p in named if p.is_symlink() or not p.is_file()]
    if odd:
        raise MaterialiseError(f"{patches_dir}: named as a patch but not a regular file (a symlink, a "
                               f"directory or a special file): {', '.join(odd)}; a patch that is silently "
                               f"skipped makes the recipe and the tree disagree")
    return named


def recipe_hash(sha: str, patches_dir: Path) -> str:
    """Identity of the recipe alone: pinned sha + the ordered patch series.

    Computable without a tree, which is what makes materialisation skippable:
    `git apply` is strict and deterministic, so the recipe determines the content.
    """
    h = hashlib.sha256()
    h.update(sha.encode())
    h.update(b"\n")
    for patch in _ordered_patches(patches_dir):
        h.update(f"{patch.name}:{_sha256_bytes(patch.read_bytes())}\n".encode())
    return h.hexdigest()


def project_recipe_hash(project, root: Path) -> str:
    """sha256 over each component's recipe_hash, in component order.

    `project` is a core.project.Project; each component's `patches` is relative
    to the project root `root`. This is the `recipe_hash` of evidence v2: one
    patch added, removed, changed or reordered in any component changes it.
    """
    h = hashlib.sha256()
    for component in project.components:
        h.update(f"{recipe_hash(component.sha, Path(root) / component.patches)}\n".encode())
    return h.hexdigest()


def patched_paths(patches_dir: Path) -> list[str]:
    """The repository-relative files the series touches, read from its +++ lines."""
    out: list[str] = []
    for patch in _ordered_patches(patches_dir):
        for line in patch.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.startswith("+++ b/"):
                rel = line[len("+++ b/"):].strip()
                if rel and rel not in out:
                    out.append(rel)
    return out


LOG_DIR = "logs"
WORK_DIR = "work"


def _log_target(tree_dir: Path) -> tuple[Path, str] | str:
    """(the project's work/, log name) where git's raw output for `tree_dir`
    may be kept, or the reason it may not.

    The only place is project_root()/work/logs: the project's own
    git-ignored work/ directory, found from the project root and nothing
    else, never an ancestor that merely happens to be named work. The tree
    must lie under it. With no project (the core used on its own) the output
    is not kept at all."""
    from core.paths import ProjectNotFoundError, project_root
    tree_dir = Path(tree_dir).absolute()
    start = next((a for a in (tree_dir, *tree_dir.parents) if a.is_dir()), Path("/"))
    try:
        root = project_root(start)
    except ProjectNotFoundError:
        return "there is no enablement project"
    work = root / WORK_DIR
    if work.is_symlink() or not work.is_dir():
        return f"{work} is not a real directory"
    try:
        Path(os.path.realpath(tree_dir)).relative_to(os.path.realpath(work))
    except ValueError:
        return f"the tree is not under the project's {WORK_DIR}/"
    return work, tree_dir.name


def _keep_log(work: Path, name: str, data: str) -> Path:
    """Write `data` to work/logs/<name>, mode 0600 in a 0700 directory, with
    no link followed anywhere: work/ and logs/ are opened O_DIRECTORY|
    O_NOFOLLOW and the file is created through the directory's descriptor
    (O_CREAT|O_EXCL|O_NOFOLLOW); a regular file there is replaced, anything
    else refused. Raises OSError when it cannot be written that way."""
    dirflags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    wfd = os.open(work, dirflags)
    try:
        try:
            os.mkdir(LOG_DIR, 0o700, dir_fd=wfd)
        except FileExistsError:
            pass
        lfd = os.open(LOG_DIR, dirflags, dir_fd=wfd)
    finally:
        os.close(wfd)
    try:
        os.fchmod(lfd, 0o700)
        try:
            st = os.stat(name, dir_fd=lfd, follow_symlinks=False)
        except FileNotFoundError:
            st = None
        if st is not None:
            import stat as _stat
            if not _stat.S_ISREG(st.st_mode):
                raise OSError(f"{name} exists and is not a regular file")
            os.unlink(name, dir_fd=lfd)
        fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=lfd)
    finally:
        os.close(lfd)
    with os.fdopen(fd, "w", encoding="utf-8", errors="replace") as fh:
        fh.write(data)
    return work / LOG_DIR / name


def _git_failure(what: str, tree_dir: Path, op: str, source: str,
                 res: subprocess.CompletedProcess) -> str:
    """A git failure on a call that carries `source`, said in our own words.

    git, and curl under it, echo the remote, and a credential in it may come
    back in any shape. So the raw output never reaches a message: it is kept
    only in the project's work/logs/ (see _log_target and _keep_log), or
    discarded, and the message gives the exit code, the tree by its name,
    the remote by its host only (redact.url) and where the output went."""
    target = _log_target(tree_dir)
    if isinstance(target, str):
        where = f"git's output is not kept: discarded, since {target}"
    else:
        work, name = target
        try:
            where = f"git's output is in {_keep_log(work, f'{name}.git-{op}.log', res.stderr or '')}"
        except OSError:
            where = f"git's output is not kept: discarded, since {work / LOG_DIR} could not be written safely"
    return (f"{what} of tree {Path(tree_dir).name!r} from {redact.url(source)} failed with exit "
            f"{res.returncode}; {where}")


def _refuse_option(what: str, value: str) -> None:
    """A user value that starts with "-" would reach git as an OPTION
    (`--upload-pack=<cmd>` runs a command): refuse it before git runs."""
    if str(value).startswith("-"):
        raise MaterialiseError(f"the {what} starts with '-' and would reach git as an option; refused")


def ensure_mirror(repo: str, sha: str, mirror: Path) -> Path:
    """A local clone of `repo` containing `sha`, created once and reused.

    Materialising straight from a URL would put a network fetch on every
    iteration. The mirror is fetched only when it lacks the pinned commit.
    """
    _refuse_option("source", repo)
    _refuse_option("pinned commit", sha)
    mirror.parent.mkdir(parents=True, exist_ok=True)
    if not (mirror / ".git").is_dir():
        res = subprocess.run(["git", "clone", "--quiet", "--", repo, str(mirror)],
                             capture_output=True, text=True, env=_git_env())
        if res.returncode != 0:
            raise MaterialiseError(
                _git_failure("mirror clone", mirror, "clone", repo, res))
    if _git(mirror, "cat-file", "-e", f"{sha}^{{commit}}").returncode != 0:
        res = _git(mirror, "fetch", "--quiet", "origin")
        if res.returncode != 0:
            raise MaterialiseError(
                _git_failure(f"mirror fetch (and {sha} is absent)", mirror, "fetch", repo, res))
    return mirror


def marker_path(work: Path) -> Path:
    """The marker lives BESIDE the tree, never inside it: a file under the tree
    would be swept into `git add -A` and change the very tree_oid it describes."""
    work = Path(work)
    return work.parent / f".{work.name}.materialised.json"


def read_marker(marker: Path) -> dict:
    try:
        doc = json.loads(Path(marker).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return doc if isinstance(doc, dict) else {}


# There is no "is this tree current?" check (audit M9). One existed: it compared
# only the files the patches touch against this marker, which lives in work/
# where the agent can rewrite it, so an in-place edit of an unpatched source
# file read as current. Comparing the whole tree against a hash taken at
# materialise time does not work either: a build adds outputs, so the tree
# "changes" on every run. Nothing called it; a build that wants a known tree
# re-materialises it, which is what the recipe is for. The marker remains as a
# record of what was materialised (reproduce names a moved tree hash from it),
# never as a gate.


def write_marker(marker: Path, record: dict, work: Path, patches_dir: Path, sha: str) -> None:
    record = dict(record)
    record["recipe_hash"] = recipe_hash(sha, patches_dir)
    record["patched_files"] = {
        rel: _sha256_bytes((Path(work) / rel).read_bytes())
        for rel in patched_paths(patches_dir) if (Path(work) / rel).is_file()}
    atomic_write_text(Path(marker), json.dumps(record, indent=2, sort_keys=True) + "\n")


def materialise(source: str, sha: str, patches_dir: str, work_dir: str) -> dict:
    """Materialise `source@sha + patches_dir/*` into `work_dir`; return the record."""
    work_final = Path(work_dir)
    patches = Path(patches_dir)

    # Refuse an unsafe target, an option-looking value and an unreadable
    # recipe BEFORE anything destructive. From here on only the resolved path is
    # used, so a symlinked component of the given path cannot redirect the
    # staging, the rmtree or the rename.
    _refuse_option("source", source)
    _refuse_option("pinned commit", sha)
    work_final = _assert_safe_workdir(work_final)
    _ordered_patches(patches)
    work_final.parent.mkdir(parents=True, exist_ok=True)

    # The clone lands in a sibling staging directory and replaces the target only
    # once everything has succeeded. A sibling, not /tmp: a rename across
    # filesystems is a copy, and a large copy is not an atomic swap.
    staging = work_final.parent / f".{work_final.name}.materialising"
    if staging.exists():
        shutil.rmtree(staging)
    clone = subprocess.run(["git", "clone", "--quiet", "--no-single-branch", "--", source, str(staging)],
                           capture_output=True, text=True, env=_git_env())
    if clone.returncode != 0:
        shutil.rmtree(staging, ignore_errors=True)
        raise MaterialiseError(
            _git_failure("clone", work_final, "clone", source, clone))
    try:
        return _finish(staging, work_final, sha, patches, source)
    except BaseException:
        # A patch that does not apply, a bad sha, an interrupt: the staging tree
        # goes, the real one stays.
        shutil.rmtree(staging, ignore_errors=True)
        raise


def _finish(work: Path, work_final: Path, sha: str, patches: Path, source: str) -> dict:
    checkout = _git(work, "checkout", "--quiet", "--detach", sha)
    if checkout.returncode != 0:
        raise MaterialiseError(f"checkout of {sha!r} failed: {_redact(checkout.stderr.strip())}")
    _git(work, "reset", "--hard", "--quiet", sha)
    _git(work, "clean", "-ffdxq")

    applied: list[dict] = []
    for patch in _ordered_patches(patches):
        data = patch.read_bytes()
        res = _git(work, "apply", "--whitespace=nowarn", str(patch.resolve()))
        if res.returncode != 0:
            raise PatchApplyError(f"patch does not apply: {patch.name}\n{_redact(res.stderr.strip())}")
        applied.append({"name": patch.name, "sha256": _sha256_bytes(data)})

    _git(work, "add", "-A")
    wt = _git(work, "write-tree")
    if wt.returncode != 0:
        raise MaterialiseError(f"write-tree failed: {_redact(wt.stderr.strip())}")
    tree_oid = wt.stdout.strip()

    h = hashlib.sha256()
    h.update(sha.encode())
    h.update(b"\n")
    for entry in applied:
        h.update(f"{entry['name']}:{entry['sha256']}\n".encode())
    h.update(f"tree:{tree_oid}\n".encode())

    # Everything that can fail has succeeded; only now is the old tree replaced.
    # The guard runs again right before the destructive step: a component of
    # the path swapped for a symlink since the first check is refused here.
    # (Residual: no dir_fd/O_NOFOLLOW, so a swap between this check and the
    # rmtree is not excluded; it needs a concurrent writer in the work tree.)
    if _assert_safe_workdir(work_final) != work_final:
        raise UnsafeWorkDirError(f"{work_final} changed under the materialiser; refusing to replace it")
    if work_final.exists():
        shutil.rmtree(work_final)
    work.rename(work_final)
    return {"tree_hash": h.hexdigest(), "tree_oid": tree_oid, "base_sha": sha,
            "patches": applied, "series": "applied" if applied else "empty",
            "recipe_hash": recipe_hash(sha, patches), "work_path": str(work_final)}


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description="materialise a pinned tree + patch series")
    ap.add_argument("--source", required=True, help="git repository (local path or URL)")
    ap.add_argument("--sha", required=True, help="pinned commit to check out")
    ap.add_argument("--patches", required=True, help="directory of NNNN-*.patch files")
    ap.add_argument("--work", required=True, help="work dir to (re)materialise into")
    args = ap.parse_args(argv)
    if not re.fullmatch(r"[0-9a-f]{40}", args.sha):
        print(f"tree: USAGE -- --sha must be a full commit id, 40 lowercase hex digits (got {args.sha!r})",
              file=sys.stderr)
        return 2

    try:
        rec = materialise(args.source, args.sha, args.patches, args.work)
    except (PatchApplyError, MaterialiseError) as exc:
        print(f"tree: FAILED -- {exc}", file=sys.stderr)
        return 1

    # Always leave a marker: reproduce has to name which component's tree hash
    # moved, and it cannot name what was never written down.
    work = Path(args.work)
    try:
        write_marker(marker_path(work), rec, work, Path(args.patches), args.sha)
    except OSError as exc:
        print(f"tree: WARNING -- could not write {marker_path(work)}: {exc}", file=sys.stderr)

    print(f"tree: OK -- {len(rec['patches'])} patch(es)")
    print(f"tree_hash={rec['tree_hash']}")
    print(f"tree_oid={rec['tree_oid']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
