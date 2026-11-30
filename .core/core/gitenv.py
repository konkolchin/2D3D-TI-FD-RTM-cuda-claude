"""One git environment for every git call that guards the freeze or the tripwire.

Git can be told to show other content under an object's id without any commit
changing: replacement refs (`git replace`), a grafts file, alternates, a
shallow boundary, and environment variables that point the object store
elsewhere. A guard that reads history through such a repository judges a
forgery. So every frozen-related git call goes through run(), which:

  * sets GIT_NO_REPLACE_OBJECTS=1 and core.useReplaceRefs=false, so
    replacement refs are not honoured;
  * drops GIT_OBJECT_DIRECTORY, GIT_ALTERNATE_OBJECT_DIRECTORIES,
    GIT_GRAFT_FILE, GIT_REPLACE_REF_BASE, GIT_COMMON_DIR and GIT_NAMESPACE
    from the environment it passes (git sets none of them in its hooks),
    so the caller's environment cannot redirect the object store;

and substitution_problems() refuses, by name, what an environment variable
cannot switch off -- and a git that resolves the project to another
repository (GIT_DIR, GIT_WORK_TREE; git sets both in its own hooks, so they
are compared, not dropped) -- replacement refs present at all, a grafts file, an
alternates file, and a shallow repository (history cut short hides the
commits a freeze check must see).

Every call has a finite timeout (GIT_TIMEOUT) and reads history from the
commit objects (core.commitGraph=false, core.multiPackIndex=false). A git
that times out or cannot run raises GitError; a guard whose git call fails,
or answers with nothing where an answer is required, reports a problem by
name: every guard fails closed on its own.

What is still not covered, and said where the person and the agent read it
(core/frozen.py, AGENTS.md):
  * objects other than the blobs compared are not re-hashed here: git checks
    a loose object's hash when it reads it, a packed one it does not
    (`git fsck --full` does);
  * a `git` earlier on PATH can answer anything; the core runs whatever git
    the PATH names and cannot stop it.
"""
from __future__ import annotations

import hashlib
import os
import subprocess
from pathlib import Path

# Every guarded call ends: a git that hangs is a refusal, never a hung gate. The
# guards' calls are small (rev-parse, ls-tree, one blob); a caller with a heavy
# one (measuring a push) passes its own `timeout`.
GIT_TIMEOUT = 15.0
# Read history from the commit objects, never from caches an agent can write.
CONFIG = ("-c", "core.useReplaceRefs=false", "-c", "core.commitGraph=false",
          "-c", "core.multiPackIndex=false")

DROPPED = ("GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_GRAFT_FILE",
           "GIT_REPLACE_REF_BASE", "GIT_COMMON_DIR", "GIT_NAMESPACE")


def env() -> dict[str, str]:
    """The environment every guarded git call runs with."""
    out = {k: v for k, v in os.environ.items() if k not in DROPPED}
    out["GIT_NO_REPLACE_OBJECTS"] = "1"
    return out


class GitError(RuntimeError):
    """A guarded git call could not answer (timed out, or could not run). A refusal, by name."""


# A project the agent runs as its OWN OS user (core.agent_user plan): the project directory is the
# person's and .git is the agent's. Git (>= 2.35.2, and Ubuntu's 2.34.1 backport) refuses a repository
# another user owns ("dubious ownership") - rightly: .git/config can run code (core.fsmonitor, hooks,
# a lazy fetch through a transport). So a guarded call in a repository whose git directory is not the
# caller's runs only what reads objects and refs, with every key that can run code overridden on the
# command line (a -c beats the repository's own config, and the includes it names):
FOREIGN_CONFIG = ("-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null",
                  "-c", "core.sshCommand=false", "-c", "core.askPass=false", "-c", "credential.helper=",
                  "-c", "gpg.program=false", "-c", "gpg.ssh.program=false", "-c", "gpg.x509.program=false",
                  "-c", "protocol.allow=never",
                  *(x for p in ("file", "git", "ssh", "http", "https", "ext", "fd") for x in
                    ("-c", f"protocol.{p}.allow=never")))
FOREIGN_ENV = {"GIT_ALLOW_PROTOCOL": "none", "GIT_PROTOCOL_FROM_USER": "0", "GIT_PAGER": "cat",
               "GIT_TERMINAL_PROMPT": "0", "GIT_SSH_COMMAND": "false", "GIT_ASKPASS": "false"}
# What may run there: readers of objects, refs and the index that neither read work-tree content
# through a filter nor write. A diff runs with --no-ext-diff --no-textconv (diff.external and textconv are
# the repository's to set), and only quietly or by name.
READ_ONLY = frozenset({"rev-parse", "rev-list", "cat-file", "ls-tree", "for-each-ref", "merge-base",
                       "diff-tree", "diff", "symbolic-ref", "ls-files", "show-ref"})
# ls-files flags that compare work-tree content (a racy entry is re-hashed through a clean filter).
_LS_FILES_CONTENT = ("-m", "--modified", "-d", "--deleted", "-k", "--killed", "-t", "--debug", "--eol",
                     "-v", "-f")


def _mine(path: Path) -> bool | None:
    """Whether `path` (not followed) is the caller's; None when it does not exist."""
    try:
        return os.lstat(path).st_uid == os.geteuid()
    except (FileNotFoundError, NotADirectoryError):
        return None


def ownership(root: Path) -> tuple[bool, bool]:
    """(the work tree is the caller's, the git directory - and the config and hooks in it - is the
    caller's). A .git that names another directory (a linked worktree) is judged by that directory
    and its common directory."""
    root = Path(root)
    tree_mine = _mine(root) is not False
    gitdir = _own_git_dir(root)
    if gitdir is None:
        return tree_mine, _mine(root / ".git") is not False
    dirs = [gitdir]
    try:
        common = (gitdir / "commondir").read_text(encoding="utf-8").strip()
        dirs.append((gitdir / common).resolve() if common else gitdir)
    except (OSError, UnicodeDecodeError):
        pass
    if (root / ".git").is_symlink() or not (root / ".git").is_dir():
        dirs.append(root / ".git")
    git_mine = all(_mine(p) is not False for d in dirs for p in (d, d / "config", d / "hooks")) and \
        _mine(root / ".git") is not False
    return tree_mine, git_mine


def _foreign_refusal(args: tuple[str, ...]) -> str | None:
    """Why `git ARGS` may not run in a repository whose config is not the caller's, or None."""
    sub = args[0] if args else ""
    if sub not in READ_ONLY:
        return (f"git {sub} is not run in a repository whose git directory is another user's: only "
                f"{', '.join(sorted(READ_ONLY))} read it from there (its config could run code as you)")
    rest = args[1:]
    if any(a.startswith(("--textconv", "--filters", "--ext-diff", "--output", "--exec", "--upload-pack",
                         "--git-dir", "--work-tree", "-c")) for a in rest):
        return f"git {sub} with {' '.join(rest)} is not run in another user's repository"
    if sub == "ls-files" and any(a in _LS_FILES_CONTENT for a in rest):
        return "git ls-files comparing work-tree content is not run in another user's repository"
    if sub == "diff" and not ({"--quiet", "--name-only", "--name-status", "--exit-code"} & set(rest)):
        return "git diff is run in another user's repository only quietly or by name"
    if sub == "symbolic-ref" and len([a for a in rest if not a.startswith("-")]) > 1:
        return "git symbolic-ref writes: not run in another user's repository"
    return None


def command(root: Path, args: tuple[str, ...]) -> tuple[list[str], dict[str, str]] | str:
    """The argv and environment of a guarded `git ARGS` in `root`, or the reason it does not run.

    In a work tree that is not the caller's, or whose git directory is not, `safe.directory` names
    THIS project's resolved path on the command line - never "*", never in a config file. When the
    git directory is not the caller's, only READ_ONLY runs, with FOREIGN_CONFIG and FOREIGN_ENV."""
    tree_mine, git_mine = ownership(root)
    argv, environ = ["git", *CONFIG], env()
    if not (tree_mine and git_mine):
        argv += ["-c", f"safe.directory={Path(root).resolve()}"]
    if not git_mine:
        refused = _foreign_refusal(args)
        if refused is not None:
            return refused
        argv += list(FOREIGN_CONFIG)
        environ.update(FOREIGN_ENV)
        if args[0] in ("diff", "diff-tree"):
            args = (args[0], "--no-ext-diff", "--no-textconv", *args[1:])
    return [*argv, *args], environ


def run(root: Path, *args: str, binary: bool = False, input: bytes | str | None = None,
        timeout: float | None = None) -> subprocess.CompletedProcess:
    """`git ARGS` in `root` with env(); the caller checks returncode. Raises GitError when git
    does not answer within `timeout` (default GIT_TIMEOUT) or cannot be run. In a repository
    whose git directory is another user's, a call outside READ_ONLY is not run: it answers
    returncode 128 with the reason on stderr, as a git that refused."""
    limit = GIT_TIMEOUT if timeout is None else timeout
    built = command(root, args)
    if isinstance(built, str):
        return subprocess.CompletedProcess(["git", *args], 128, b"" if binary else "",
                                           (built + "\n").encode() if binary else built + "\n")
    argv, environ = built
    try:
        return subprocess.run(argv, cwd=root, capture_output=True, text=not binary,
                              env=environ, input=input, timeout=limit)
    except subprocess.TimeoutExpired:
        raise GitError(f"git {' '.join(args[:2])} timed out after {limit:.0f}s; a git that does "
                       f"not answer is a refusal") from None
    except OSError as exc:
        raise GitError(f"git cannot be run: {exc.strerror}") from None


def _own_git_dir(root: Path) -> Path | None:
    """What <root>/.git names: the directory itself, or a linked worktree's `gitdir:` target."""
    dot = root / ".git"
    if dot.is_dir():
        return dot.resolve()
    try:
        text = dot.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return None
    if not text.startswith("gitdir:"):
        return None
    target = Path(text[len("gitdir:"):].strip())
    return (target if target.is_absolute() else root / target).resolve()


def _common_dir(root: Path) -> Path | None:
    proc = run(root, "rev-parse", "--path-format=absolute", "--git-common-dir")
    return Path(proc.stdout.strip()) if proc.returncode == 0 and proc.stdout.strip() else None


def _lines(proc: subprocess.CompletedProcess) -> list[str] | None:
    """The output lines of a call that succeeded; None when it failed."""
    return proc.stdout.split() if proc.returncode == 0 else None


def identity_problems(root: Path) -> list[str]:
    """A git that resolves `root` to another work tree or git dir (GIT_DIR, GIT_WORK_TREE) is named;
    one that cannot resolve it at all is refused."""
    problems = []
    where = run(root, "rev-parse", "--show-toplevel", "--absolute-git-dir")
    lines = where.stdout.split("\n")
    own = _own_git_dir(Path(root))
    if where.returncode != 0 or len(lines) < 2 or own is None:
        problems.append(f"{root} is not resolved by git as its own repository; the freeze is judged "
                        f"in its own repository only")
    elif Path(lines[0]).resolve() != Path(root).resolve() or Path(lines[1]).resolve() != own:
        problems.append(f"git resolves this project to the repository at {lines[1]} (work tree "
                        f"{lines[0]}), not its own {own} (GIT_DIR or GIT_WORK_TREE?); the freeze is "
                        f"judged in its own repository only")
    return problems


def substitution_problems(root: Path) -> list[str]:
    """What makes git show other content than the objects' own: each named, each refused."""
    problems = identity_problems(root)
    replaced = _lines(run(root, "for-each-ref", "--format=%(refname)", "refs/replace/"))
    if replaced is None:
        problems.append("git cannot list replacement refs (for-each-ref refs/replace/ failed); "
                        "a guard that cannot look refuses")
    elif replaced:
        problems.append(f"the repository holds {len(replaced)} replacement ref(s) (git replace): "
                        f"{', '.join(replaced[:3])}; remove them (git replace -d) - a frozen "
                        f"reference is judged on its own objects only")
    common = _common_dir(root)
    if common is None:
        problems.append("git cannot name the repository's common directory (rev-parse "
                        "--git-common-dir failed); grafts and alternates cannot be checked - refused")
    else:
        if (common / "info" / "grafts").exists():
            problems.append(f"{common / 'info' / 'grafts'} exists: grafts rewrite history without "
                            f"a commit; remove it")
        if (common / "objects" / "info" / "alternates").exists():
            problems.append(f"{common / 'objects' / 'info' / 'alternates'} exists: objects come from "
                            f"another repository; repack without it (git repack -a -d) and remove it")
    shallow = run(root, "rev-parse", "--is-shallow-repository")
    if shallow.returncode != 0 or shallow.stdout.strip() not in ("true", "false"):
        problems.append("git cannot tell whether the repository is shallow (rev-parse "
                        "--is-shallow-repository failed); refused")
    elif shallow.stdout.strip() == "true":
        problems.append("the repository is shallow: history before its boundary cannot be checked; "
                        "fetch the full history (git fetch --unshallow)")
    for name in DROPPED:
        if os.environ.get(name):
            problems.append(f"{name} is set in the environment; the guards ignore it, but nothing "
                            f"else in this run should rely on it - unset it")
    return problems


def _object_format(root: Path) -> str:
    out = run(root, "rev-parse", "--show-object-format").stdout.strip()
    return out or "sha1"


def blob_id(root: Path, data: bytes) -> str:
    """The id git gives a blob holding `data`, computed here, not asked of git."""
    h = hashlib.new("sha256" if _object_format(root) == "sha256" else "sha1")
    h.update(b"blob %d\0" % len(data))
    h.update(data)
    return h.hexdigest()


class ObjectError(RuntimeError):
    """A blob's content does not hash to its id: the object store was rewritten."""


def read_blob(root: Path, rev: str, path: str) -> bytes | None:
    """The bytes of `rev:path`, re-hashed against the id the tree names; None when absent.

    Raises ObjectError when the object store returns content that is not that
    object's (an object file rewritten in place).
    """
    oid = run(root, "rev-parse", "-q", "--verify", f"{rev}:{path}")
    if oid.returncode != 0:
        return None
    oid_text = oid.stdout.strip()
    shown = run(root, "cat-file", "blob", oid_text, binary=True)
    if shown.returncode != 0:
        raise ObjectError(f"{rev}:{path} ({oid_text[:12]}) cannot be read from the object store")
    if blob_id(root, shown.stdout) != oid_text:
        raise ObjectError(f"{rev}:{path}: the object store returns content that is not object "
                          f"{oid_text[:12]}; an object file was rewritten (git fsck --full)")
    return shown.stdout


def tree_blobs(root: Path, rev: str, *paths: str) -> dict[str, str]:
    """{path: blob id} of every blob under `paths` in `rev` (symlinks included)."""
    out = run(root, "ls-tree", "-r", "-z", rev, "--", *paths)
    if out.returncode != 0:
        raise GitError(f"git ls-tree {rev} failed: {out.stderr.strip()[:160]}")
    blobs = {}
    for entry in filter(None, out.stdout.split("\0")):
        meta, path = entry.split("\t", 1)
        _, kind, oid = meta.split()
        if kind == "blob":
            blobs[path] = oid
    return blobs
