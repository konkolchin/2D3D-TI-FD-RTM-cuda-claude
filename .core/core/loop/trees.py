"""The tree every adapter gate runs on: materialised by the core, from the recipe.

The recipe_hash in a gate's artifact names a pinned commit plus a patch series.
Before this module no gate built that tree: the project's adapters ran with the
project root as cwd, on whatever they found. So the artifact named one tree and
the run exercised another (main session 6's end-to-end run, finding 2).

Every gate that runs project adapters goes through ONE function here, so none
can forget:

  * prepare(project, root) materialises every component -- a local source read
    directly, a remote one through the core's own mirror outside the project
    (mirrors_dir; git there with the core's config, no hooks) -- at the pinned
    commit plus its series (core.tree, whose
    work-directory guard applies) into <project>/work/trees/<component>, every
    time -- a tree left there by an earlier run, stale or hand-edited, is
    replaced -- and returns the Trees: per component its path and record
    (tree_hash, tree_oid, base_sha, the patches), plus a snapshot of every
    source file it holds, kept in this process (never on disk the agent writes);
  * Trees.paths() is what the adapters are given, through the whole-element
    placeholder {tree:<component>} in their argv (core.adapters substitutes it;
    a component the project does not have is refused there);
  * Trees.modified() after an adapter has run: adapters build in-tree, so new
    files are allowed, but a source file the recipe produced that is changed,
    deleted or replaced voids the run (reason_code tree_modified, harness) --
    otherwise a test adapter could "fix" the library in place and the judgement
    would be of something the series does not contain;
  * Trees.record() is payload.trees (beside payload.run, which the evidence
    writer fills with the preamble's block) and the run.json record.

The limit, stated: the gate cannot prove the adapter READ the tree it was given.
An adapter that looks elsewhere runs past it. The template's adapters and the
adapt playbook take the tree only from the placeholder, and the delivery's
isolated run (where nothing else exists) is the check that the port depends on
nothing outside it.
"""
from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import stat
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

TREES_DIR = Path("work") / "trees"


def mirrors_dir() -> Path:
    """The core's own cache of remote sources -- OUTSIDE every project, never under the work/
    an agent writes: $XDG_CACHE_HOME/aec/mirrors (default ~/.cache/aec/mirrors)."""
    base = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return Path(base) / "aec" / "mirrors"


# Every git command the core runs in a mirror: no system or global config, no hooks, no
# fsmonitor -- and the mirror's own config is rewritten by the core first, so a key planted
# there (remote.origin.uploadpack, core.sshCommand, ...) is never read.
_GIT_ENV = {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_TERMINAL_PROMPT": "0"}
_GIT_C = ("-c", "core.hooksPath=" + os.devnull, "-c", "core.fsmonitor=false")
ALLOWED_SCHEMES = frozenset({"file", "git", "http", "https", "ssh"})


def _git_in(repo: Path, *args: str) -> subprocess.CompletedProcess:
    from core.tree import _git_env
    return subprocess.run(["git", *_GIT_C, "-C", str(repo), *args], capture_output=True, text=True,
                          env={**_git_env(), **_GIT_ENV})


def _pin_config(mirror: Path, url: str) -> None:
    """The mirror's config and hooks as the core wrote them, whatever is there now. The config is
    FIXED text: no remote section, no value from the project -- the URL is passed to fetch on its
    command line, after --, never templated into a config file."""
    (mirror / "config").write_text("[core]\n\trepositoryformatversion = 0\n\tbare = true\n")
    hooks = mirror / "hooks"
    if hooks.is_symlink() or hooks.is_file():
        hooks.unlink()
    elif hooks.is_dir():
        shutil.rmtree(hooks)


def ensure_mirror(url: str, sha: str) -> Path:
    """A bare local mirror of the REMOTE source `url` holding `sha`, in the core's cache."""
    from core.tree import MaterialiseError, _refuse_option
    _refuse_option("source", url)
    _refuse_option("pinned commit", sha)
    if not url.isprintable() or any(c in url for c in '"\\'):
        raise MaterialiseError("the source URL holds a control or quoting character")
    scheme = url.split("://", 1)[0].lower() if "://" in url else ""
    if scheme not in ALLOWED_SCHEMES or "::" in url.split("://", 1)[0]:
        raise MaterialiseError(f"the source URL's scheme is not one of {', '.join(sorted(ALLOWED_SCHEMES))}")
    mirror = mirrors_dir() / hashlib.sha256(url.encode()).hexdigest()[:32]
    mirror.parent.mkdir(parents=True, exist_ok=True)
    if not (mirror / "objects").is_dir():
        from core.tree import _git_env  # the core's protocol allowlist (no ext::, no fd::)
        res = subprocess.run(["git", *_GIT_C, "clone", "--bare", "--quiet", "--", url, str(mirror)],
                             capture_output=True, text=True, env={**_git_env(), **_GIT_ENV})
        if res.returncode != 0:
            raise MaterialiseError("mirror clone failed")
    _pin_config(mirror, url)
    if _git_in(mirror, "cat-file", "-e", f"{sha}^{{commit}}").returncode != 0:
        _pin_config(mirror, url)
        if _git_in(mirror, "fetch", "--quiet", "--", url, "+refs/heads/*:refs/heads/*").returncode != 0:
            raise MaterialiseError("mirror fetch failed")
    return mirror


class TreeError(RuntimeError):
    """A tree could not be materialised (harness: the recipe could not be built)."""


def _source(component, root: Path) -> str:
    """A relative local source is relative to the project root, not to the cwd."""
    src = component.source
    if "://" not in src and not Path(src).is_absolute() and (Path(root) / src).exists():
        return str(Path(root) / src)
    return src


def snapshot(top: Path) -> dict[str, str]:
    """{path relative to top: what it is} for every entry outside .git/ -- a file's
    sha256, a symlink's target, a directory's mark. Nothing is followed."""
    top = Path(top)
    out: dict[str, str] = {}
    for dirpath, dirnames, filenames in os.walk(top, followlinks=False):
        rel_dir = Path(dirpath).relative_to(top)
        if rel_dir.parts[:1] == (".git",):
            continue
        if rel_dir == Path("."):
            dirnames[:] = [d for d in dirnames if d != ".git"]
            filenames = [f for f in filenames if f != ".git"]
        for name in dirnames:
            p = Path(dirpath) / name
            if p.is_symlink():
                out[str(rel_dir / name)] = "link:" + os.readlink(p)
        for name in filenames:
            p = Path(dirpath) / name
            st = os.lstat(p)
            if stat.S_ISLNK(st.st_mode):
                out[str(rel_dir / name)] = "link:" + os.readlink(p)
            elif stat.S_ISREG(st.st_mode):
                h = hashlib.sha256()
                with open(p, "rb") as fh:
                    for chunk in iter(lambda: fh.read(1 << 20), b""):
                        h.update(chunk)
                out[str(rel_dir / name)] = "sha256:" + h.hexdigest()
            else:
                out[str(rel_dir / name)] = "special"
    return out


@dataclass
class Trees:
    root: Path
    records: dict[str, dict] = field(default_factory=dict)
    snapshots: dict[str, dict[str, str]] = field(default_factory=dict)

    def paths(self) -> dict[str, str]:
        return {name: rec["path_abs"] for name, rec in self.records.items()}

    def record(self) -> dict:
        """payload.trees: per component what was materialised, path relative to the project."""
        return {name: {k: v for k, v in rec.items() if k != "path_abs"} for name, rec in self.records.items()}

    def modified(self) -> list[str]:
        """'<component>/<path>: changed|deleted' for each source file the recipe produced that
        is no longer what was materialised. New files (build outputs) are allowed."""
        problems = []
        for name, before in self.snapshots.items():
            top = Path(self.records[name]["path_abs"])
            if top.is_symlink() or not top.is_dir():
                problems.append(f"{name}: the tree itself is gone or replaced")
                continue
            after = snapshot(top)
            for rel, what in sorted(before.items()):
                now = after.get(rel)
                if now is None:
                    problems.append(f"{name}/{rel}: deleted")
                elif now != what:
                    problems.append(f"{name}/{rel}: changed")
        return problems


def prepare(project, root: Path, *, baseline: bool = False, dest: Path | None = None) -> Trees:
    """Materialise every component of `project` into <dest>/<name> (default
    <root>/work/trees), from a local mirror at the pinned commit plus its series;
    TreeError when it cannot.

    baseline=True applies NO series (the pinned commit alone) and defaults to
    <root>/work/trees-baseline, never the gates' work/trees (main session 9's
    suggest-surface; it passes its own `dest`, which is honoured).

    A remote source's mirror is the core's own, outside the project (mirrors_dir);
    the core rewrites its config and removes its hooks before every git command it
    runs there, with no system or global config -- an earlier version kept it under
    work/ and ran `git fetch` with whatever config the agent had planted (review
    session 2 reproduced remote.origin.uploadpack running). The tree is never
    cloned locally (a local clone hardlinks objects unverified): it is read over
    file://, so every object is re-hashed by index-pack, and an object whose
    content does not match its name fails the clone.
    """
    from core import tree

    root = Path(root).resolve()
    out = Trees(root=root)
    base = Path(dest) if dest is not None else root / (TREES_DIR.parent / "trees-baseline" if baseline else TREES_DIR)
    # The empty series of a baseline is a fresh directory OUTSIDE work/, created
    # here and gone after: a reused one under work/ would be the agent's to fill.
    with tempfile.TemporaryDirectory(prefix="aec-empty-series-") as empty:
        for component in project.components:
            _one(out, tree, component, root, base, Path(empty) if baseline else root / component.patches,
                 baseline)
    return out


def _one(out: Trees, tree, component, root: Path, base: Path, series: Path, baseline: bool) -> None:
    dest_c = base / component.name
    try:
        src = _source(component, root)
        # A local source is read directly; a remote one through the core's own mirror,
        # outside the project. Either way over file://: every object is re-hashed.
        local = src if "://" not in src else str(ensure_mirror(src, component.sha))
        rec = tree.materialise("file://" + str(Path(local).resolve()), component.sha, str(series), str(dest_c))
    except (tree.MaterialiseError, tree.PatchApplyError, OSError) as exc:
        # The type and the component only: a git error can quote a URL or a path.
        raise TreeError(f"component {component.name}: the tree could not be materialised "
                        f"({type(exc).__name__})") from None
    path = Path(rec["work_path"]).resolve()
    if base.resolve() not in path.parents or dest_c.is_symlink():
        raise TreeError(f"component {component.name}: the materialised tree is not where it was asked for")
    out.records[component.name] = {
        "path": str(path.relative_to(root)), "path_abs": str(path),
        "tree_hash": rec["tree_hash"], "tree_oid": rec["tree_oid"], "base_sha": rec["base_sha"],
        "patches": [p["name"] for p in rec["patches"]], "recipe_hash": rec["recipe_hash"]}
    if baseline and rec["patches"]:
        raise TreeError(f"component {component.name}: a baseline tree came out with patches applied")
    out.snapshots[component.name] = snapshot(path)
