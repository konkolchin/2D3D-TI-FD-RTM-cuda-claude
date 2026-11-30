"""Create a new enablement project from templates/project/.

    create(name, parent) -> <parent>/<name>-amd-enablement

The new project holds:

  * the template, with `{{name}}` replaced by `name` in every file, including
    budgets.yaml and pins.yaml with every value unset (the scope check names
    them until the person fills them). No patches/ directory: no commit before
    the freeze may touch patches/, and a component's series directory appears
    with its first patch (the README explains the layout);
  * `.core/`: a copy of the core's committed tree (`git archive HEAD`, so
    uncommitted edits in the core never travel) -- the PINNED SET only, the
    tracked files minus PINNED_EXCLUDED (tests/: the core's own fixtures,
    fakes, forging helpers and toy are no part of the product a project
    runs) -- and `core.lock` recording the core's commit, its tree, and a
    digest of every copied file. The copy is tracked by the project, so a
    clone of the project carries its core. pinned() is the one rule;
    verify_core_copy and core.frozen's verify-core apply the same;
  * a git repository (`git init`), with no commit: the first commit is the
    agent's;
  * the git hooks of the pinned core (core/githooks/pre-commit and
    pre-push, Task A6) installed executable into `.git/hooks/`. A pinned core
    missing either hook is an InitError: a project is never created without
    its tripwire.

verify_core_copy(project_dir) re-derives the digest and names every file of
`.core/` that was changed, added or removed since core.lock was written.

create() refuses an existing destination (leaving it untouched), a name that
is not a plain lower-case identifier, and a destination inside the core: the
core never writes into its own tree.

CLI:

    python3.10 -I bin/aec core.init_project NAME [--parent DIR]

Exit 0 prints the new project's path; 2 on any refusal.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

from core.paths import CORE_ROOT

TEMPLATE_DIR = CORE_ROOT / "templates" / "project"
SUFFIX = "-amd-enablement"
CORE_COPY = ".core"
LOCK_FILE = "core.lock"
LOCK_VERSION = "core_lock.v1"
HOOKS = ("pre-commit", "pre-push")
_NAME = re.compile(r"^[a-z0-9][a-z0-9._-]*$")
_PLACEHOLDER = "{{name}}"
# The pinned set is an ALLOW-LIST: the product a project runs and reads -- the core's packages,
# its launcher, its contracts, the templates and playbooks an agent follows, and the agents'
# instructions. Never the core's own tests/, its agent configuration (.claude/), the fleet's
# posts (.flotilla/), its plans (docs/) or its own justfile. One rule, used by the copy, by
# verify_core_copy and by core.frozen's verify-core (not a git export attribute: the pre-commit
# hook treats an export rule that drops a file as tampering).
PINNED_INCLUDED = ("core/", "amd/", "bin/", "contracts/", "templates/", "playbooks/", "AGENTS.md", "README.md")
# Bytecode is never part of a pinned copy: the launcher neither writes it nor reads it there.
BYTECODE_DIR, BYTECODE_SUFFIXES = "__pycache__", (".pyc", ".pyo")
REPIN = "python3.10 -I <core checkout>/bin/aec core.init_project repin --project {project}"
APPROVE_REPIN = ("python3.10 -I <core checkout>/bin/aec core.init_project approve-repin --project {project} "
                 "--decided-by <your name>")
REPIN_QUESTION = "change_pinned_core"


def repin_answer(commit: str, files_sha256: str) -> str:
    """The decision-log answer that approves exactly one pin."""
    return f"approve {commit} sha256:{files_sha256}"


def repin_approval(log: Path, commit: str, files_sha256: str) -> dict | None:
    """The person's recorded change_pinned_core for exactly this pin, or None. "ai" never counts;
    an unreadable log approves nothing; where the host has a trust root, only a line signed by the
    person counts (core.decisions), else decided_by is self-declared."""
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
        if (isinstance(entry, dict) and entry.get("question") == REPIN_QUESTION
                and entry.get("answer") == repin_answer(commit, files_sha256)
                and isinstance(entry.get("decided_by"), str)
                and entry["decided_by"].strip().lower() not in ("", "ai")
                and decisions.accepted(log, entry)):   # signed, where the host's trust root requires it
            found = {"by": entry["decided_by"], "at": entry.get("at")}
    return found
REPIN_COST = ("re-pinning changes .core/ and core.lock, which the freeze records: after a freeze it costs "
              "a new freeze")


def pinned(rel: str) -> bool:
    """Whether the core path `rel` belongs in a project's pinned .core/."""
    rel = rel[2:] if rel.startswith("./") else rel
    if is_bytecode(rel):
        return False
    return any(rel == p.rstrip("/") if p.endswith("/") else rel == p for p in PINNED_INCLUDED) or \
        any(p.endswith("/") and rel.startswith(p) for p in PINNED_INCLUDED)


def is_bytecode(rel: str) -> bool:
    parts = rel.split("/")
    return BYTECODE_DIR in parts or rel.endswith(BYTECODE_SUFFIXES)


def repin_hint(project) -> str:
    return f"re-pin with `{REPIN.format(project=project)}`; {REPIN_COST}"


class InitError(RuntimeError):
    """The project cannot be created; the message says why."""


def _git(*args: str, cwd: Path, binary: bool = False) -> subprocess.CompletedProcess:
    proc = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=not binary)
    if proc.returncode != 0:
        err = proc.stderr.decode(errors="replace") if binary else proc.stderr
        raise InitError(f"git {' '.join(args)} failed in {cwd}: {err.strip()}")
    return proc


def files_digest(root: Path) -> tuple[str, dict[str, str]]:
    """(sha256 over the sorted listing, {relpath: sha256}) of every file under root.

    Symlinks are hashed by their target text, never followed.
    """
    entries: dict[str, str] = {}
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        if path.is_symlink():
            entries[rel] = "symlink:" + hashlib.sha256(os.readlink(path).encode()).hexdigest()
        elif path.is_file():
            entries[rel] = hashlib.sha256(path.read_bytes()).hexdigest()
    listing = "".join(f"{h}  {rel}\n" for rel, h in sorted(entries.items()))
    return hashlib.sha256(listing.encode()).hexdigest(), entries


def _copy_core(dest: Path) -> dict:
    """Extract the core's HEAD tree into dest; return the core.lock record."""
    commit, tree = _git("rev-parse", "HEAD", "HEAD^{tree}", cwd=CORE_ROOT).stdout.split()
    archive = _git("archive", "--format=tar", "HEAD", cwd=CORE_ROOT, binary=True).stdout
    dest.mkdir()
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        members = tar.getmembers()
        for member in members:
            parts = Path(member.name).parts
            if member.name.startswith("/") or ".." in parts or not (member.isfile() or member.isdir()
                                                                       or member.issym()):
                raise InitError(f"unexpected entry {member.name!r} in the core archive")
        tar.extractall(dest, members=[m for m in members if pinned(m.name)])
    digest, entries = files_digest(dest)
    return {"schema_version": LOCK_VERSION, "commit": commit, "tree": tree,
            "files": len(entries), "files_sha256": digest, "manifest": entries}


def verify_core_copy(project_dir: Path) -> list[str]:
    """Problems with `<project>/.core/` against core.lock; empty means intact."""
    project_dir = Path(project_dir)
    try:
        lock = json.loads((project_dir / LOCK_FILE).read_text())
    except (OSError, ValueError) as exc:
        return [f"{LOCK_FILE}: unreadable ({exc})"]
    if not isinstance(lock, dict) or lock.get("schema_version") != LOCK_VERSION:
        return [f"{LOCK_FILE}: not a {LOCK_VERSION} record"]
    copy = project_dir / CORE_COPY
    if not copy.is_dir():
        return [f"{CORE_COPY}/ is missing"]
    digest, entries = files_digest(copy)
    recorded = lock.get("manifest") or {}
    problems = []
    older = sorted(rel for rel in recorded if not pinned(rel))
    if older:
        # The lock agrees with itself, but it pins what the core no longer ships (the old init's
        # tests/): never silently verified, and never the commit stamped on evidence.
        problems.append(f"{CORE_COPY}/: pinned by an older core: {LOCK_FILE} lists {len(older)} path(s) outside "
                        f"the pinned set (e.g. {older[0]}); {repin_hint(project_dir)}")
    bytecode = sorted(rel for rel in entries if is_bytecode(rel))
    problems += [f"{CORE_COPY}/{rel}: bytecode -- the launcher neither writes nor reads it in a pinned core; "
                 f"remove it (`find {CORE_COPY} -name __pycache__ -prune -exec rm -rf {{}} +`)" for rel in bytecode]
    entries = {rel: h for rel, h in entries.items() if not is_bytecode(rel)}
    if not problems and digest == lock.get("files_sha256"):
        return []
    if older:
        return problems
    problems += [f"{CORE_COPY}/{rel}: changed" for rel in sorted(entries)
                 if rel in recorded and entries[rel] != recorded[rel]]
    problems += [f"{CORE_COPY}/{rel}: added" if pinned(rel) else
                 f"{CORE_COPY}/{rel}: not in the pinned set (only {', '.join(PINNED_INCLUDED)} is pinned)"
                 for rel in sorted(set(entries) - set(recorded))]
    problems += [f"{CORE_COPY}/{rel}: removed" for rel in sorted(set(recorded) - set(entries))]
    return problems or [f"{CORE_COPY}/: digest differs from {LOCK_FILE}"]


def install_hooks(project_dir: Path) -> list[str]:
    """Install the pinned core's git hooks into `<project>/.git/hooks/`.

    Returns the names installed. Hooks come from the project's own pinned copy
    (`.core/core/githooks/`), never from the live core. Raises InitError when
    the pinned core lacks a hook or the project is not a git repository; then
    nothing is installed.
    """
    source = Path(project_dir) / CORE_COPY / "core" / "githooks"
    target = Path(project_dir) / ".git" / "hooks"
    missing = [h for h in HOOKS if not (source / h).is_file()]
    if missing:
        raise InitError(f"the pinned core at {source.parent.parent} has no core/githooks/"
                        f"{', '.join(missing)}; the git tripwire cannot be installed")
    if not (Path(project_dir) / ".git").is_dir():
        raise InitError(f"{project_dir} is not a git repository; nowhere to install the hooks")
    installed = []
    for hook in HOOKS:
        target.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source / hook, target / hook)
        mode = (target / hook).stat().st_mode
        (target / hook).chmod(mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        installed.append(hook)
    return installed


def _render_template(dest: Path, name: str) -> None:
    shutil.copytree(TEMPLATE_DIR, dest, dirs_exist_ok=True)  # dest was just created empty by create()
    for path in dest.rglob("*"):
        if path.is_file() and not path.is_symlink():
            text = path.read_text(encoding="utf-8")
            if _PLACEHOLDER in text:
                path.write_text(text.replace(_PLACEHOLDER, name), encoding="utf-8")


def create(name: str, parent: Path) -> Path:
    """Create `<parent>/<name>-amd-enablement`; return its path. Raises InitError."""
    if not isinstance(name, str) or not _NAME.match(name):
        raise InitError(f"project name {name!r} must be lower-case letters, digits, '.', '_' "
                        f"or '-', starting with a letter or digit")
    parent = Path(parent).resolve()
    dest = (parent / f"{name}{SUFFIX}").resolve()
    if dest.parent != parent:
        raise InitError(f"project name {name!r} would place the project outside {parent}")
    if dest == CORE_ROOT or CORE_ROOT in dest.parents:
        raise InitError(f"{dest} is inside the core ({CORE_ROOT}); the core never writes into its own tree")
    if not parent.is_dir():
        raise InitError(f"parent directory {parent} does not exist")
    if dest.exists() or dest.is_symlink():
        raise InitError(f"{dest} already exists; refusing to touch it")
    if not TEMPLATE_DIR.is_dir():
        raise InitError(f"template {TEMPLATE_DIR} is missing")

    try:
        dest.mkdir()  # atomic: whoever created dest first owns it, and only ours is ever removed
    except FileExistsError:
        raise InitError(f"{dest} already exists; refusing to touch it") from None
    try:
        _render_template(dest, name)
        lock = _copy_core(dest / CORE_COPY)
        (dest / LOCK_FILE).write_text(json.dumps(lock, indent=2, sort_keys=True) + "\n")
        _git("init", "-q", cwd=dest)
        install_hooks(dest)
    except BaseException:
        shutil.rmtree(dest, ignore_errors=True)  # a half-made project is never left behind
        raise
    return dest


def next_steps(dest: Path) -> str:
    """What the creator is told after create(): the project has no commit, who makes the first one
    and when, and what does not work before it (r204's follow-up: approve-refreeze on a project
    with no commit failed with git's "bad revision 'HEAD'")."""
    return (f"next: {dest} is a git repository with NO COMMIT yet.\n"
            f"  1. The agent asks the scope, one question at a time (playbooks/onboarding.md), and writes the\n"
            f"     answers into scope.yaml; `python3.10 -I {dest}/.core/bin/aec core.scope check {dest}` exits 1\n"
            f"     until every question is answered.\n"
            f"  2. The first commit is the agent's, at the end of onboarding (onboarding.md, step 6), once the scope\n"
            f"     check exits 0: scope.yaml, budgets.yaml, pins.yaml, .env.template, notes/, .core/ and core.lock\n"
            f"     (never .env). The pinned core's pre-commit hook checks it.\n"
            f"  3. Before that commit nothing that reads the project's history runs: no freeze, no controller,\n"
            f"     no approve-refreeze. The controller runs only after intake and adapt have filled project.yaml\n"
            f"     and the reference is frozen.")


def repin(project_dir: Path) -> dict:
    """Replace `<project>/.core/` with THIS core's pinned set at its HEAD, rewrite core.lock, and
    reinstall the hooks. Run from a git checkout of the core. Returns the new lock."""
    project_dir = Path(project_dir).resolve()
    if not (project_dir / "project.yaml").is_file() or not (project_dir / LOCK_FILE).is_file():
        raise InitError(f"{project_dir} is not a project with a {LOCK_FILE}: nothing to re-pin")
    if _git("rev-parse", "--show-toplevel", cwd=CORE_ROOT).stdout.strip() != str(CORE_ROOT):
        raise InitError(f"{CORE_ROOT} is not a git checkout of the core: re-pin from one")
    # Staged in a fresh private directory of the caller's (mkdtemp: created, never followed, mode
    # 0700): in a project the agent runs as its own OS user (core.agent_user) a fixed name beside
    # .core could be a link the agent planted to a file the person can write. rename(2) follows
    # neither side, so what lands in the project is what was staged here.
    stage = Path(tempfile.mkdtemp(prefix=".core.repin-", dir=project_dir))
    kept = False                       # the stage holds the only copy of the old core
    try:
        fresh, old = stage / "core", stage / "old"
        lock = _copy_core(fresh)
        os.replace(project_dir / CORE_COPY, old)
        try:
            os.replace(fresh, project_dir / CORE_COPY)
        except OSError as exc:
            # Something took the name in the gap (only the project's owner or the agent could):
            # the old copy goes back if it can, and nothing is half re-pinned.
            try:
                os.replace(old, project_dir / CORE_COPY)
            except OSError:
                kept = True
                raise InitError(f"re-pin failed: {exc}; {project_dir / CORE_COPY} is taken and the old copy is "
                                f"kept at {old}") from None
            raise InitError(f"re-pin failed: {exc}; the old {CORE_COPY}/ is back") from None
        fd, staged = tempfile.mkstemp(prefix="lock-", dir=stage)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(lock, indent=2, sort_keys=True) + "\n")
        os.chmod(staged, 0o644)
        os.replace(staged, project_dir / LOCK_FILE)
    finally:
        if not kept:
            shutil.rmtree(stage)
    if (project_dir / ".git").is_dir():
        from core import gitenv
        if gitenv.ownership(project_dir)[1]:
            install_hooks(project_dir)
        else:
            # Another user's .git (the agent's): its hooks are its own, and writing them as the person
            # would be both refused and pointless. The agent reinstalls them from the new pin.
            print(f"init_project: {project_dir}/.git is another user's: the hooks are not installed from here. "
                  f"As the agent: python3.10 -I {project_dir}/{CORE_COPY}/bin/aec core.tripwire install "
                  f"--root {project_dir}", file=sys.stderr)
    return lock


def main(argv: list[str]) -> int:
    if argv[:1] == ["approve-repin"]:
        ap = argparse.ArgumentParser(prog="python3.10 -I <core checkout>/bin/aec core.init_project approve-repin",
                                     description="record the person's approval of the project's staged pin")
        ap.add_argument("--project", type=Path, required=True)
        ap.add_argument("--decided-by", required=True)
        ap.add_argument("--rationale", default="re-pin the project's core")
        args = ap.parse_args(argv[1:])
        from core import frozen
        from core.loop import autonomy
        try:
            lock = json.loads((args.project / LOCK_FILE).read_text(encoding="utf-8"))
            commit, files = str(lock["commit"]), str(lock["files_sha256"])
            # From this trusted checkout: the project's .core/ must BE the commit core.lock names,
            # re-derived from this core's own repository -- never core.lock's word for it. Only
            # then does an approval mean "this .core/ is commit X".
            if CORE_ROOT.resolve() == (args.project / CORE_COPY).resolve() or not frozen._is_checkout(CORE_ROOT):
                print(f"init_project: approve-repin refused: {CORE_ROOT} is not a git checkout of the core of its "
                      f"own (or is the project's {CORE_COPY}/): run it from a trusted core checkout", file=sys.stderr)
                return 2
            derived: dict = {}
            _, differs = frozen.verify_core(args.project, CORE_ROOT, derived=derived)
            # The digest the approval names is the COMMIT's pinned set as re-derived from this core's
            # own repository -- never core.lock's word, never a second read of .core/ (which could change
            # between the check and the hash): the tripwire then passes only a staged .core/ that hashes
            # to the commit's true content. It must also be core.lock's, or the tripwire would judge another.
            computed = hashlib.sha256("".join(f"{h}  {rel}\n"
                                              for rel, h in sorted(derived.items())).encode()).hexdigest()
            if not differs and computed != files:
                differs = [f"{LOCK_FILE} names files sha256:{files[:12]}, but commit {commit[:12]}'s pinned set "
                           f"hashes to sha256:{computed[:12]}"]
            files = computed
            if differs:
                print(f"init_project: approve-repin refused: {CORE_COPY}/ is not commit {commit[:12]} as this core "
                      f"holds it; nothing recorded:", file=sys.stderr)
                for problem in differs[:20]:
                    print(f"  {problem}", file=sys.stderr)
                return 2
            entry = autonomy.record(REPIN_QUESTION, repin_answer(commit, files), args.rationale, args.decided_by,
                                    log_path=args.project / "evidence" / autonomy.DECISION_LOG)
        except (OSError, ValueError, KeyError, TypeError, autonomy.ReservedDecisionError,
                frozen.CommitAbsent) as exc:
            print(f"init_project: approve-repin refused: {type(exc).__name__}: {exc}", file=sys.stderr)
            return 2
        print(f"recorded {REPIN_QUESTION} by {entry['decided_by']} for {commit[:12]} sha256:{files[:12]}; "
              f"the commit of exactly this .core/ and core.lock now passes the tripwire")
        return 0
    if argv[:1] == ["repin"]:
        rp = argparse.ArgumentParser(prog="python3.10 -I <core checkout>/bin/aec core.init_project repin",
                                     description="re-pin a project's .core/ and core.lock to this core's HEAD")
        rp.add_argument("--project", type=Path, required=True)
        args = rp.parse_args(argv[1:])
        try:
            lock = repin(args.project)
        except InitError as exc:
            print(f"init_project: {exc}", file=sys.stderr)
            return 2
        print(f"re-pinned {args.project} to {lock['commit']} ({lock['files']} files); {REPIN_COST}.\n"
              f"Committing it is the person's decision: they review it, then record it with\n"
              f"  {APPROVE_REPIN.format(project=args.project)}\n"
              f"and the commit of exactly this .core/ and core.lock passes the tripwire. A project whose "
              f"HEAD pins an older core runs THAT core's tripwire, which may predate this route.")
        return 0
    parser = argparse.ArgumentParser(prog="python3.10 -I bin/aec core.init_project",
                                     description="create <parent>/<name>-amd-enablement")
    parser.add_argument("name")
    parser.add_argument("--parent", type=Path, default=Path.cwd())
    args = parser.parse_args(argv)
    try:
        dest = create(args.name, args.parent)
    except InitError as exc:
        print(f"init_project: {exc}", file=sys.stderr)
        return 2
    print(dest)  # stdout is the path alone; what comes next goes to stderr
    print(next_steps(dest), file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
