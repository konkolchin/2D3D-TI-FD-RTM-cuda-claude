"""The remote verification pass: the bundle, the receiving side, the ssh run, the evidence landed.

A project is verified on an AMD Instinct machine by sending it there as it is
committed, re-running it, and comparing what comes back with the local
verdict. Nothing here rents, chooses or logs in to a machine: that is the
person's, and so is the credential for it, which the core never reads.

    bundle(root, out) -> Path
        A git bundle of the project's current branch at its committed state,
        and a manifest beside it (`<out>.manifest.json`). A bundle carries git
        objects and refs and nothing else: no working-tree file, no `.git/`
        config, no hook. So `.env`, `work/`, evidence written but not
        committed, and anything untracked cannot ride along. Refused (BundleError) when:
          * the repository's own config sets a key that makes git run a
            program on the tree (EXEC_CONFIG: a filter driver, a textconv or
            external diff, fsmonitor); checked before anything reads the tree;
          * the working tree is dirty: a modified, staged or untracked file
            that is not ignored (the bundle would not be what the person sees);
          * the freeze does not hold, `core.frozen.assert_frozen`: no freeze,
            a changed reference, a freeze that is not pushed;
          * the pinned core `.core/` differs from `core.lock`;
          * any path in the bundled history is named like a credential (the
            git tripwire's env-file rule, plus KEY_NAMES, case-insensitive): a
            file deleted later still travels in the history;
          * any blob in the bundled history (every path, its NUL bytes read
            as line ends, so a NUL-separated environment dump is seen) holds a
            credential-like assignment with a value or an environment dump
            (core.secrets), or is too large to scan -- under captures,
            evidence and intake always; elsewhere a blob over the limit that
            is binary (a NUL in its first 8000 bytes) is not scanned, a text
            one is refused. The one exemption: a blob
            under `.core/` whose sha256 is the one that commit's own core.lock
            manifest names for its path -- the pinned core's own files, whose
            tests spell sentinel secrets. Limit, stated: a key planted in
            `.core/` together with a core.lock rewritten to match passes this
            scan; the pinned tripwire refuses such a commit, and the core
            commit in the manifest is the person's anchor on the other side;
          * a tracked symlink at HEAD whose target is absolute, holds a `..`
            component, or runs through another tracked symlink (its own path
            or any prefix of its target being one): each link is judged on
            its own text, so a chain of links cannot climb out of the tree;
          * after `git bundle create`, any ref the bundle carries
            (`git bundle list-heads`) is not the commit every check above
            read: the output is deleted and the bundle refused. The refs are
            named, so a commit made during the checks would otherwise ship
            unchecked.
        The manifest is the anchor the person compares on the other side:
        project commit and branch, freeze commit, the sha256 of
        refs/SHA256SUMS, the pinned core's commit, the bundle's sha256.

    dry_receive(bundle, *, target) -> int
        The receiving side's checks, here, in a temporary directory, before
        any remote machine exists (a machine bills while it exists). Exit 0
        when the remote would accept the bundle, 1 with each problem named.

    unpack(bundle, dest) -> Path
        A fresh clone of the bundle into `dest`, which must not exist, with no
        template and no hooks. The receiving side's first step.

    receive(bundle, manifest, project, *, target) -> int
        The receiving side, run by the remote machine from the project's own
        pinned core, inside the unpacked clone:
          1. the bundle's sha256 equals the manifest's, and `git bundle verify`
             accepts it;
          2. the clone is that bundle: HEAD is the manifest's project commit,
             the working tree is clean;
          3. the freeze commit and the SHA256SUMS hash are the manifest's;
          4. `.core/` matches `core.lock`, and core.lock's commit is the
             manifest's;
          5. the freeze holds (`assert_frozen`);
          6. reproduce the verdict for `target`: core.reproduce.replay, with
             --first-on-target when asked (the first pass on a target no
             committed evidence names), --gpu-approved when the person said so
             on the sending side. The fresh verdict is written to
             <project>/verdict.json and the replay's report to replay.json.
        Exit 0 reproduced (or established); 1 a check failed, or the replay
        differs; 2 unreadable input or the replay cannot run; 20 the replay
        stopped before a device gate for the person's GPU approval.

        What it cannot prove: it runs from the pinned core it is checking, so
        a deliberately forged bundle can carry a forged checker. The
        anchor against that is the person comparing the manifest's ids with
        the ones they hold, and the bundle hash `run` checks on the sending
        side.

    run(host, bundle, target, *, local_verdict, out, ssh="ssh") -> int
        Over ssh, with fixed options (SSH_OPTIONS): strict host-key checking,
        batch mode, no agent, X11 or port forwarding, no local command. It
        never passes a key, a password or a config file: the person's own ssh
        setup authenticates, and the core reads none of it. What is sent is
        the bundle and the manifest, each on stdin, and nothing else. Steps:
        make a fresh directory on the remote, send both, check the bundle's
        sha256 on the remote against the manifest (here, on the trusted
        side), unpack, run `receive`. When `receive` exits 0, fetch the
        remote's evidence/, verdict.json and replay.json into `out` (a fresh
        directory, never the project's evidence/), compare the verdict with
        `local_verdict` (verdict_diff; first_on_target_diff for a first
        pass), and LAND the target's artifacts into the project's evidence/
        (land). Exit 0 reproduced and landed; 1 a check failed, the verdict
        differs, or an artifact was refused (then nothing is landed); 2
        usage or a transport failure; 20 the replay asks for GPU approval.

    land(root, results, *, target, targets_dir=None) -> list[Path]
        Validate every artifact the remote returned for `target` and write
        them into <root>/evidence/ -- all of them, or none. Each must be a
        valid evidence.v2 artifact of a target the project lists, in its own
        cell's file (<gate>__<target>.json), carry the project's CURRENT
        recipe hash, and, where it records a device (core.verdict
        observed_device), a device of the target profile's arch; and at
        least one of them must record such a device, or nothing ties the
        results to the card. Common cells are never landed: the local ones
        stand. The person commits what landed.

CLI:

    python3.10 -I CORE/bin/aec core.remote bundle [ROOT] OUT
    python3.10 -I CORE/bin/aec core.remote dry-receive BUNDLE --target T
    python3.10 -I CORE/bin/aec core.remote receive --bundle B --manifest M --project P --target T
                                                   [--targets-dir D] [--gpu-approved] [--first-on-target]
    python3.10 -I CORE/bin/aec core.remote run HOST BUNDLE --target T --local-verdict V --out DIR
                                               [--root R] [--targets-dir D] [--gpu-approved] [--first-on-target]
    python3.10 -I CORE/bin/aec core.remote land RESULTS --target T [--root R] [--targets-dir D]

Exit 0 green, 1 refused or failed (each problem named on stderr), 2 usage
or unreadable input, 20 the GPU question (a judgement for the person).
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import posixpath
import re
import selectors
import shlex
import subprocess
import sys
import tarfile
import time
from pathlib import Path

from core import frozen, gitenv, secrets, tripwire
from core.init_project import CORE_COPY, LOCK_FILE, verify_core_copy

MANIFEST_VERSION = "remote_manifest.v1"
MANIFEST_SUFFIX = ".manifest.json"
REMOTE_PARENT = "aec-remote"
NOT_YET = "NOT YET AVAILABLE"

# A path names a credential when the git tripwire's own rule says it is an env
# file (core.tripwire.is_env_file: .env, .envrc, .env.<x>, .envrc.<x>, <x>.env;
# .env.template alone passes) -- one rule for both -- or when its basename,
# lowercased, matches one of these key and credential-store patterns.
KEY_NAMES = (
    re.compile(r"^id_(rsa|dsa|ecdsa|ed25519)(\.pub)?$"),
    re.compile(r".+\.(pem|key|p12|pfx|keystore|jks|ppk)$"),
    re.compile(r"^\.(netrc|pgpass|git-credentials|npmrc|pypirc)$"),
    re.compile(r"^credentials(\.json)?$"),
)
# Blobs under these prefixes, in the whole bundled history, are scanned for a
# TOKEN/SECRET/PASSWORD-style assignment with a value or an environment dump
# (core.secrets), as the tripwire scans what is staged there: captured tool
# output is where an environment leaks. intake/ holds a project's captures.
CONTENT_SCANNED = (*tripwire.SCANNED, "intake/")   # kept for readers; every text blob is scanned now
MAX_SCANNED_BLOB = tripwire.DEFAULT_LIMITS["max_blob_bytes"]
BINARY_PROBE = 8000   # a NUL byte in a blob's first bytes: binary, not text (git's own rule)
MAX_SYMLINK_DEPTH = 40
# What the remote may send back: a plain tar of evidence/ and verdict.json.
MAX_RESULT_BYTES = 256 * 1024 * 1024
MAX_RESULT_MEMBERS = 10_000
STDERR_KEEP = 64 * 1024
SSH_OPTIONS = (
    "-T",
    "-o", "BatchMode=yes",
    "-o", "StrictHostKeyChecking=yes",
    "-o", "UpdateHostKeys=no",
    "-o", "ForwardAgent=no",
    "-o", "ForwardX11=no",
    "-o", "ClearAllForwardings=yes",
    "-o", "PermitLocalCommand=no",
)
SSH_TIMEOUT = 600.0
RECEIVE_TIMEOUT = 6 * 3600.0
_HOST = re.compile(r"^(?:[A-Za-z0-9._-]+@)?[A-Za-z0-9][A-Za-z0-9.-]*$")
_TARGET = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_REMOTE_DIR = re.compile(rf"^/[A-Za-z0-9._/-]+/{REMOTE_PARENT}/run\.[A-Za-z0-9]{{8}}$")
_SHA1 = re.compile(r"^[0-9a-f]{40}$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
BUF = 1 << 20


class BundleError(RuntimeError):
    """The project cannot be bundled; `problems` names every reason."""

    def __init__(self, message: str, problems: list[str] | None = None):
        super().__init__(message)
        self.problems = list(problems or [])


class RemoteError(RuntimeError):
    """Usage, unreadable input or a transport failure: exit 2."""


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(BUF), b""):
            h.update(chunk)
    return h.hexdigest()


def manifest_path(bundle_path: Path) -> Path:
    bundle_path = Path(bundle_path)
    return bundle_path.with_name(bundle_path.name + MANIFEST_SUFFIX)


def _git(root: Path, *args: str, binary: bool = False, timeout: float | None = None) -> str:
    proc = gitenv.run(root, *args, binary=binary, timeout=timeout)
    if proc.returncode != 0:
        err = proc.stderr.decode(errors="replace") if binary else proc.stderr
        raise RemoteError(f"git {' '.join(args[:3])} failed in {root}: {err.strip()}")
    return proc.stdout


def _secret_named(path: str) -> bool:
    if tripwire.is_env_file(path) or tripwire.is_env_file(path.lower()):
        return True
    name = posixpath.basename(path).lower()
    return any(p.match(name) for p in KEY_NAMES)


def _lock_manifest(root: Path, commit: str, listing: dict[str, str]) -> dict[str, str]:
    """The core.lock manifest {path under .core/: sha256} of one commit, or {} when it has none."""
    obj = listing.get(LOCK_FILE)
    if obj is None:
        return {}
    try:
        lock = json.loads(_git(root, "cat-file", "blob", obj))
    except (ValueError, RemoteError):
        return {}
    manifest = lock.get("manifest") if isinstance(lock, dict) else None
    return manifest if isinstance(manifest, dict) else {}


def _history_blobs(root: Path, rev: str) -> dict[str, str]:
    """{blob id: one path} for every non-link blob in the history of rev, but the pinned core's own
    files: a blob under .core/ whose sha256 is what its commit's core.lock names for that path."""
    blobs: dict[str, str] = {}
    exempt: set[str] = set()
    sha_of: dict[str, str] = {}
    for commit in _git(root, "rev-list", rev, timeout=120.0).split():
        listing = _git(root, "ls-tree", "-r", "-z", commit, timeout=120.0)
        entries = {}
        for entry in (e for e in listing.split("\0") if e):
            meta, path = entry.split("\t", 1)
            mode, kind, obj = meta.split()
            if kind == "blob" and mode != "120000":
                entries[path] = obj
        manifest = _lock_manifest(root, commit, entries)
        for path, obj in entries.items():
            if obj in blobs:
                # One blob, several paths: it is scanned once, under a captured path when it has one
                # (evidence/, captures, intake), so the inline alarm cannot be dodged by also
                # committing the same content under src/ (an automated review of e4f9b32).
                if path.startswith(CONTENT_SCANNED) and not blobs[obj].startswith(CONTENT_SCANNED):
                    blobs[obj] = path
                continue
            if obj in exempt:
                continue
            core_rel = path[len(CORE_COPY) + 1:] if path.startswith(CORE_COPY + "/") else None
            if core_rel is not None and core_rel in manifest:
                if obj not in sha_of:
                    sha_of[obj] = hashlib.sha256(_git(root, "cat-file", "blob", obj, binary=True)).hexdigest()
                if sha_of[obj] == manifest[core_rel]:
                    exempt.add(obj)
                    continue
            blobs[obj] = path
    return blobs


def _leaked_content(root: Path, rev: str) -> list[str]:
    problems = []
    for obj, path in sorted(_history_blobs(root, rev).items(), key=lambda kv: kv[1]):
        size = int(_git(root, "cat-file", "-s", obj).strip())
        captured = path.startswith(CONTENT_SCANNED)
        if size > MAX_SCANNED_BLOB and not captured:
            head = _git(root, "cat-file", "blob", obj, binary=True)[:BINARY_PROBE]
            if b"\0" in head:
                continue   # a large binary blob outside captures, evidence and intake: not scanned
            problems.append(f"{path} (blob {obj[:12]}): {size} bytes, over the {MAX_SCANNED_BLOB}-byte "
                            f"limit to scan for credentials; it is not sent unscanned")
            continue
        data = _git(root, "cat-file", "blob", obj, binary=True)
        # Every blob is scanned, a binary one too, with its NUL bytes read as line ends: an
        # environment dump (/proc/<pid>/environ) is NUL-separated KEY=VALUE.
        text = data.replace(b"\0", b"\n").decode("utf-8", errors="replace")
        # inline KEY=value alarms for what the core writes or captures only; a library's own source and
        # history get the line-start forms and the token shapes (secrets.leaked_names)
        names = [name for _, name in secrets.leaked_names(text, inline=captured)] + secrets.env_dump_names(text)
        if names:
            problems.append(f"{path} (blob {obj[:12]}): holds a credential-like assignment or an "
                            f"environment dump ({', '.join(sorted(set(names)))}); it would travel with "
                            f"the bundle even if changed since")
    return problems


# Repository config keys that make git run a program while it reads the working tree or
# its history: a filter driver runs on status and checkout, a textconv or external diff on
# diff, fsmonitor on status. The bundle check refuses a repository whose own config sets one.
EXEC_CONFIG = re.compile(r"^(filter\..+\.(clean|smudge|process)|diff\..+\.(textconv|command)"
                         r"|diff\.external|core\.fsmonitor)$", re.I)


# Config that pulls in other config files: what it brings is not in .git/config, so
# its presence is refused outright rather than followed.
INCLUDE_CONFIG = re.compile(r"^(include\.path|includeif\..+\.path)$|^extensions\.worktreeconfig$", re.I)


def _exec_config(root: Path) -> list[str]:
    """Keys of the repository's own config (local and worktree scope, includes followed)
    that make git run a program, or pull in config from elsewhere. The listing is
    NUL-separated scope and name pairs (no values), so nothing can masquerade as a key."""
    proc = gitenv.run(root, "config", "--includes", "--show-scope", "--null", "--name-only", "--list")
    if proc.returncode != 0:
        return [f"the repository config cannot be read: {proc.stderr.strip()}"]
    problems = []
    fields = proc.stdout.split("\0")
    if fields and fields[-1] == "":
        fields.pop()
    if len(fields) % 2:
        return ["the repository config listing is not scope and name pairs; refusing to guess"]
    pairs = list(zip(fields[0::2], fields[1::2]))
    if not any(scope == "local" for scope, _ in pairs):
        return ["the repository config lists no local entry; it cannot be checked, so it is refused"]
    for scope, name in pairs:
        if scope in ("global", "system"):
            continue                  # the person's own global and system config is theirs
        if scope not in ("local", "worktree", "command"):
            problems.append(f"config scope {scope!r} ({name}) is not one this check knows; refused")
            continue
        # command scope: config given to git through the environment (GIT_CONFIG_COUNT,
        # GIT_CONFIG_PARAMETERS); it applies to every git call here, so it is checked too.
        if EXEC_CONFIG.match(name):
            problems.append(f"git config ({scope} scope) sets {name}, which makes git run a program on "
                            f"this tree; remove it before bundling")
        elif INCLUDE_CONFIG.match(name):
            problems.append(f"git config ({scope} scope) sets {name}, which pulls in config from "
                            f"another file; remove it before bundling")
    return problems


def _dirty(root: Path) -> list[str]:
    # A repository's own config must not run a program during this check (core.fsmonitor
    # names a command git would execute for status), nor change what counts as untracked.
    out = _git(root, "-c", "core.fsmonitor=false", "-c", "core.untrackedCache=false", "status",
               "--porcelain=v1", "-z", "--untracked-files=all")
    entries = [e for e in out.split("\0") if e]
    return [f"the working tree is not clean: {e[3:]} ({e[:2].strip() or '?'})" for e in entries]


def _history_paths(root: Path, rev: str) -> set[str]:
    """Every path of every tree reachable from rev: what the bundle carries."""
    paths: set[str] = set()
    for commit in _git(root, "rev-list", rev, timeout=120.0).split():
        listing = _git(root, "ls-tree", "-r", "-z", "--name-only", commit, timeout=120.0)
        paths.update(p for p in listing.split("\0") if p)
    return paths


def _escaping_symlinks(root: Path, rev: str) -> list[str]:
    """Every tracked symlink at rev whose target is absolute, holds a `..` component, or runs through
    another tracked symlink. Judging each link lexically on its own was not sound (b/c -> "." and
    a -> "b/c/../.." each look inside; on disk a climbs out): refusing `..` and any path through a
    link needs no resolution at all, so no chain of links can escape."""
    problems = []
    listing = _git(root, "ls-tree", "-r", "-z", rev)
    links: dict[str, str] = {}
    for entry in (e for e in listing.split("\0") if e):
        meta, path = entry.split("\t", 1)
        mode, _, obj = meta.split()
        if mode == "120000":
            links[path] = _git(root, "cat-file", "blob", obj)

    def through_link(rel: str) -> str | None:
        parts = [p for p in rel.split("/") if p not in ("", ".")]
        for i in range(1, len(parts) + 1):
            prefix = "/".join(parts[:i])
            if prefix in links:
                return prefix
        return None

    for path, target in sorted(links.items()):
        parts = target.split("/")
        if target.startswith("/"):
            problems.append(f"{path}: a tracked symlink with an absolute target ({target})")
        elif ".." in parts:
            problems.append(f"{path}: a tracked symlink whose target climbs with '..' ({target}); a link must "
                            f"name a path below its own directory")
        else:
            parent = posixpath.dirname(path)
            via = through_link(posixpath.join(parent, target) if parent else target)
            if via is not None and via != path:
                problems.append(f"{path}: a tracked symlink whose target runs through another tracked symlink "
                                f"({via}); links are not chained")
    return problems


def _freeze_ids(root: Path) -> tuple[str | None, str | None]:
    art, problems = frozen._read_freeze(root)
    if art is None or problems:
        return None, None
    payload = art.get("payload") or {}
    return payload.get("refs_commit"), payload.get("sums_sha256")


def _core_commit(root: Path) -> str | None:
    try:
        lock = json.loads((Path(root) / LOCK_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    commit = lock.get("commit") if isinstance(lock, dict) else None
    return commit if isinstance(commit, str) and _SHA1.match(commit) else None


def bundle(root: Path, out: Path) -> Path:
    """Bundle the committed project into `out`, write the manifest beside it; return `out`."""
    root, out = Path(root).resolve(), Path(out)
    if out.exists() or manifest_path(out).exists():
        raise BundleError(f"{out} or its manifest exists: a bundle is written once, to a new path")
    try:
        root_in_out = out.resolve().is_relative_to(root)
    except OSError:
        root_in_out = False
    if root_in_out:
        raise BundleError(f"{out} lies inside the project: write the bundle outside it")
    problems = gitenv.substitution_problems(root) + _exec_config(root)
    if problems:      # nothing below reads the tree under a config that runs programs
        raise BundleError(f"{root} cannot be bundled", problems)
    branch = _git(root, "symbolic-ref", "-q", "--short", "HEAD").strip()
    head = _git(root, "rev-parse", "HEAD").strip()
    problems += _dirty(root)
    problems += frozen.assert_frozen(root)
    problems += verify_core_copy(root)
    core_commit = _core_commit(root)
    if core_commit is None:
        problems.append(f"{LOCK_FILE}: no core commit recorded")
    problems += [f"{p}: a path in the bundled history is named like a secret; it would travel "
                 f"with the bundle even if deleted since" for p in sorted(_history_paths(root, head))
                 if _secret_named(p)]
    problems += _leaked_content(root, head)
    problems += _escaping_symlinks(root, head)
    refs_commit, sums_sha256 = _freeze_ids(root)
    if problems:
        raise BundleError(f"{root} cannot be bundled", problems)

    out.parent.mkdir(parents=True, exist_ok=True)
    # HEAD rides along so the receiving clone checks the branch out. The refs are named, so the
    # bundle is checked AFTER it is made: every ref it carries must be the commit every check above
    # read (`head`), or the output is deleted and nothing ships (a commit made meanwhile would
    # otherwise travel unchecked).
    _git(root, "bundle", "create", "-q", str(out.resolve()), "HEAD", f"refs/heads/{branch}", timeout=600.0)
    heads = [line.split() for line in _git(root, "bundle", "list-heads", str(out.resolve())).splitlines() if line]
    moved = [f"{ref} is {sha}" for sha, ref in heads if sha != head] if heads else ["the bundle carries no ref"]
    if moved:
        out.unlink(missing_ok=True)
        raise BundleError(f"{root} changed while it was checked: refused", [
            f"the bundle's {m}, not the checked commit {head}; commit nothing while bundling" for m in moved])
    manifest = {
        "schema_version": MANIFEST_VERSION,
        "project_commit": head,
        "branch": branch,
        "freeze_commit": refs_commit,
        "sums_sha256": sums_sha256,
        "core_commit": core_commit,
        "bundle_name": out.name,
        "bundle_sha256": sha256_file(out),
    }
    manifest_path(out).write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return out


def read_manifest(path: Path) -> dict:
    try:
        doc = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RemoteError(f"{path}: unreadable manifest ({exc})") from None
    if not isinstance(doc, dict) or doc.get("schema_version") != MANIFEST_VERSION:
        raise RemoteError(f"{path}: not a {MANIFEST_VERSION} manifest")
    for key, pattern in (("project_commit", _SHA1), ("freeze_commit", _SHA1), ("core_commit", _SHA1),
                         ("sums_sha256", _SHA256), ("bundle_sha256", _SHA256)):
        if not isinstance(doc.get(key), str) or not pattern.match(doc[key]):
            raise RemoteError(f"{path}: {key} is missing or malformed")
    if not isinstance(doc.get("branch"), str) or not doc["branch"]:
        raise RemoteError(f"{path}: branch is missing")
    return doc


def unpack(bundle_path: Path, dest: Path) -> Path:
    """A fresh clone of the bundle into `dest` (which must not exist): no template, no hooks."""
    dest = Path(dest)
    if dest.exists():
        raise RemoteError(f"{dest} exists: the project is unpacked into a fresh directory")
    dest.parent.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "clone", "-q", "--template=",
                           str(Path(bundle_path).resolve()), str(dest)],
                          capture_output=True, text=True, env=gitenv.env(), timeout=600.0)
    if proc.returncode != 0:
        raise RemoteError(f"git clone of {bundle_path} failed: {proc.stderr.strip()}")
    return dest


def check_received(bundle_path: Path, manifest: dict, project: Path) -> list[str]:
    """Steps 1 to 5 of the receiving side; empty means the received project is the one sent."""
    project = Path(project)
    problems = []
    got = sha256_file(bundle_path)
    if got != manifest["bundle_sha256"]:
        problems.append(f"the bundle's sha256 is {got}, the manifest says {manifest['bundle_sha256']}")
    verify = subprocess.run(["git", "bundle", "verify", "-q", str(Path(bundle_path).resolve())],
                            cwd=project, capture_output=True, text=True, env=gitenv.env(), timeout=600.0)
    if verify.returncode != 0:
        problems.append(f"git bundle verify refuses the bundle: {verify.stderr.strip()}")
    head = _git(project, "rev-parse", "HEAD").strip()
    if head != manifest["project_commit"]:
        problems.append(f"HEAD is {head}, the manifest's project commit is {manifest['project_commit']}")
    problems += _dirty(project)
    refs_commit, sums_sha256 = _freeze_ids(project)
    if refs_commit != manifest["freeze_commit"]:
        problems.append(f"the freeze commit is {refs_commit}, the manifest says {manifest['freeze_commit']}")
    if sums_sha256 != manifest["sums_sha256"]:
        problems.append(f"the SHA256SUMS hash is {sums_sha256}, the manifest says {manifest['sums_sha256']}")
    problems += verify_core_copy(project)
    core_commit = _core_commit(project)
    if core_commit != manifest["core_commit"]:
        problems.append(f"core.lock names core {core_commit}, the manifest says {manifest['core_commit']}")
    problems += frozen.assert_frozen(project)
    return problems


def _project_relative(project: Path, rel: str | None) -> Path | None:
    """A --targets-dir given on the sending side, as a path INSIDE the received project."""
    if rel is None:
        return None
    parts = Path(rel).parts
    if Path(rel).is_absolute() or ".." in parts or not parts:
        raise RemoteError(f"--targets-dir {rel!r} must be a path inside the project, relative to it")
    return Path(project) / rel


def receive(bundle_path: Path, manifest_file: Path, project: Path, *, target: str, targets_dir: str | None = None,
            gpu_approved: bool = False, first_on_target: bool = False, replay=None) -> int:
    """The receiving side; see the module docstring. Prints what it checked and where it stopped."""
    from core import reproduce
    if not _TARGET.match(target or ""):
        raise RemoteError(f"target {target!r} is not a target id")
    manifest = read_manifest(manifest_file)
    # Absolute: the replay hands --root to every gate it starts, and each gate runs with the project as
    # its cwd -- a relative root (the ssh run passes `project`) would name project/project there.
    project = Path(project).resolve()
    tdir = _project_relative(project, targets_dir)
    problems = check_received(Path(bundle_path), manifest, project)
    if problems:
        for p in problems:
            print(f"remote receive: {p}", file=sys.stderr)
        print(f"remote receive: REFUSED, {len(problems)} problem(s); nothing was run", file=sys.stderr)
        return 1
    print(f"remote receive: the project is the one sent (commit {manifest['project_commit']}, "
          f"freeze {manifest['freeze_commit']}, core {manifest['core_commit']})")
    # Hooks are never cloned, and every gate's preamble refuses a project without the pinned ones:
    # the receiving clone installs them from its own (checked) pinned core, as every clone does.
    from core.init_project import InitError, install_hooks
    try:
        install_hooks(project)
    except (InitError, OSError) as exc:
        print(f"remote receive: the pinned hooks cannot be installed in the clone: {exc}", file=sys.stderr)
        return 2
    try:
        # The remote pass replays ONE target on that target's machine: its common gates run on that
        # card, judged against its series and masked to it (core.loop.gpu_series.card_target) - in a
        # multi-target project too, never a GPU question for the missing card name.
        rep = (replay or reproduce.replay)(project, target=target, targets_dir=tdir, gpu_approved=gpu_approved,
                                          first_on_target=first_on_target, common_card=target)
    except Exception as exc:  # noqa: BLE001 -- the replay cannot run here: say why, exit 2
        print(f"remote receive: the replay cannot run: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    report = {k: rep.get(k) for k in ("differences", "not_regenerated", "not_replayable", "optional", "ran",
                                      "first_on_target", "gpu_question", "clean_replay")}
    (project / "replay.json").write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    if rep.get("gpu_question"):
        print(json.dumps(rep["gpu_question"], sort_keys=True))
        print(f"remote receive: the replay stops before {rep['gpu_question'].get('gate')}/{target} for the "
              f"person's GPU approval ({rep.get('gpu_why')}); run again with --gpu-approved once they say yes",
              file=sys.stderr)
        return 20
    (project / "verdict.json").write_text(json.dumps(rep["fresh"], indent=2, sort_keys=True) + "\n",
                                          encoding="utf-8")
    for line in rep["differences"]:
        print(f"remote receive: {line}")
    for (gate, cell), why in rep["not_regenerated"] + rep["not_replayable"]:
        print(f"remote receive: {gate}/{cell}: {why}")
    code = reproduce.replay_exit(rep)
    what = "ESTABLISHED (first on target)" if first_on_target else "reproduced"
    print(f"remote receive: target {target} {what if code == 0 else 'did NOT reproduce'}",
          file=sys.stdout if code == 0 else sys.stderr)
    return code


def dry_receive(bundle_path: Path, *, target: str) -> int:
    """The receiving side's checks, run here into a fresh temporary directory, before any
    remote machine exists: unpack, then steps 1 to 5. Exit 0 when the bundle would be
    accepted there; 1 with each problem named. Nothing is kept."""
    import tempfile

    if not _TARGET.match(target or ""):
        raise RemoteError(f"target {target!r} is not a target id")
    manifest = read_manifest(manifest_path(bundle_path))
    with tempfile.TemporaryDirectory(prefix="aec_dry_receive_") as td:
        project = unpack(Path(bundle_path), Path(td) / "project")
        problems = check_received(Path(bundle_path), manifest, project)
    if problems:
        for p in problems:
            print(f"remote dry-receive: {p}", file=sys.stderr)
        print(f"remote dry-receive: the remote would REFUSE this bundle ({len(problems)} problem(s))",
              file=sys.stderr)
        return 1
    print(f"remote dry-receive: the bundle unpacks and passes every receiving check here "
          f"(commit {manifest['project_commit']}); the remote would go on to replay {target}")
    return 0


# --- the ssh run ------------------------------------------------------------------

def _ssh(ssh: str, host: str, command: str, *, stdin: bytes | None = None,
         timeout: float = SSH_TIMEOUT) -> subprocess.CompletedProcess:
    argv = [ssh, *SSH_OPTIONS, "--", host, command]
    try:
        return subprocess.run(argv, input=stdin if stdin is not None else b"", capture_output=True,
                              timeout=timeout)
    except subprocess.TimeoutExpired:
        raise RemoteError(f"ssh to {host} timed out after {timeout:.0f}s") from None
    except OSError as exc:
        raise RemoteError(f"ssh cannot be run ({ssh}): {exc.strerror}") from None


def _checked(proc: subprocess.CompletedProcess, what: str) -> bytes:
    if proc.returncode != 0:
        err = proc.stderr.decode(errors="replace").strip()
        raise RemoteError(f"{what} failed (exit {proc.returncode}): {err}")
    return proc.stdout


def _safe_extract(data: bytes, out: Path) -> list[Path]:
    """Extract an uncompressed tar: regular files and directories only, nothing outside `out`,
    within MAX_RESULT_MEMBERS and MAX_RESULT_BYTES. Every member is checked before one is written."""
    written = []
    try:
        tar = tarfile.open(fileobj=io.BytesIO(data), mode="r:")   # plain tar only, never decompressed
    except tarfile.TarError as exc:
        raise RemoteError(f"the returned results are not a plain tar archive ({exc})") from None
    with tar:
        members = []
        total = 0
        for m in tar:
            members.append(m)
            if len(members) > MAX_RESULT_MEMBERS:
                raise RemoteError(f"the returned archive holds more than {MAX_RESULT_MEMBERS} entries: "
                                  f"nothing was written")
            parts = Path(m.name).parts
            if m.name.startswith("/") or ".." in parts or not (m.isfile() or m.isdir()):
                raise RemoteError(f"the returned archive holds {m.name!r}, which is not a plain "
                                  f"file inside the result directory: nothing was written")
            total += m.size if m.isfile() else 0
            if total > MAX_RESULT_BYTES:
                raise RemoteError(f"the returned archive unpacks to more than {MAX_RESULT_BYTES} bytes: "
                                  f"nothing was written")
        # Names, as they will land: every one once, a file never also a directory or the parent of
        # another entry -- checked here, before the first write (a name first a file and then a
        # directory used to fail half-way, after a partial write).
        kinds: dict[str, str] = {}
        for m in members:
            name = posixpath.normpath(m.name)
            if name in (".", ""):
                continue
            kind = "dir" if m.isdir() else "file"
            if name in kinds and not (kind == kinds[name] == "dir"):
                raise RemoteError(f"the returned archive names {m.name!r} twice ({kinds[name]}, then {kind}): "
                                  f"nothing was written")
            kinds[name] = kind
        for name, kind in kinds.items():
            parent = posixpath.dirname(name)
            while parent:
                if kinds.get(parent) == "file":
                    raise RemoteError(f"the returned archive holds {name!r} below the file {parent!r}: "
                                      f"nothing was written")
                parent = posixpath.dirname(parent)
        for m in members:
            target = out / m.name
            if m.isdir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            src = tar.extractfile(m)
            with open(target, "wb") as fh:
                remaining = m.size
                while src is not None and remaining > 0:
                    chunk = src.read(min(BUF, remaining))
                    if not chunk:
                        break
                    fh.write(chunk)
                    remaining -= len(chunk)
            written.append(target)
    return written


def _ssh_capped(ssh: str, host: str, command: str, cap: int, *, timeout: float = SSH_TIMEOUT) -> bytes:
    """stdout of an ssh command, refusing (and stopping the transfer) past `cap` bytes."""
    argv = [ssh, *SSH_OPTIONS, "--", host, command]
    try:
        proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE)
    except OSError as exc:
        raise RemoteError(f"ssh cannot be run ({ssh}): {exc.strerror}") from None
    # One deadline over both streams, read together so neither can block the other; stderr is
    # kept only up to STDERR_KEEP bytes, stdout refused past `cap`.
    deadline = time.monotonic() + timeout
    chunks, size, err = [], 0, bytearray()
    sel = selectors.DefaultSelector()
    sel.register(proc.stdout, selectors.EVENT_READ, "out")
    sel.register(proc.stderr, selectors.EVENT_READ, "err")
    try:
        while sel.get_map():
            left = deadline - time.monotonic()
            if left <= 0:
                raise RemoteError(f"fetching the results from {host} took longer than {timeout:.0f}s: "
                                  f"stopped, nothing written")
            for key, _ in sel.select(timeout=left):
                chunk = os.read(key.fileobj.fileno(), BUF)
                if not chunk:
                    sel.unregister(key.fileobj)
                    continue
                if key.data == "err":
                    err += chunk[:max(0, STDERR_KEEP - len(err))]
                    continue
                size += len(chunk)
                if size > cap:
                    raise RemoteError(f"the remote sent more than {cap} bytes of results: stopped, "
                                      f"nothing written")
                chunks.append(chunk)
        try:
            rc = proc.wait(timeout=max(0.1, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            raise RemoteError(f"ssh to {host} did not exit before its deadline: stopped") from None
    finally:
        sel.close()
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        proc.stdout.close()
        proc.stderr.close()
    if rc != 0:
        raise RemoteError(f"fetching the results failed (exit {rc}): {bytes(err).decode(errors='replace').strip()}")
    return b"".join(chunks)


def fetch_results(host: str, remote_dir: str, out: Path, *, ssh: str = "ssh") -> Path:
    """Copy the remote's evidence/ and verdict.json into the fresh directory `out`; return its verdict path."""
    _check_host(host)
    if not _REMOTE_DIR.match(remote_dir):
        raise RemoteError(f"{remote_dir!r} is not a directory this pass created")
    out = Path(out)
    if out.exists():
        raise RemoteError(f"{out} exists: results are fetched into a fresh directory")
    project = shlex.quote(f"{remote_dir}/project")
    # A plain tar (no compression flag): what comes back is never decompressed here.
    data = _ssh_capped(ssh, host, f"tar -C {project} -cf - evidence verdict.json replay.json",
                       MAX_RESULT_BYTES + MAX_RESULT_MEMBERS * 1024)
    out.mkdir(parents=True)
    _safe_extract(data, out)
    verdict = out / "verdict.json"
    if not verdict.is_file():
        raise RemoteError(f"the remote returned no verdict.json")
    return verdict


def compare_verdicts(local_verdict: Path, fetched_verdict: Path) -> list[str]:
    from core.reproduce import verdict_diff

    try:
        docs = [json.loads(Path(p).read_text(encoding="utf-8")) for p in (local_verdict, fetched_verdict)]
        return verdict_diff(*docs)
    except (OSError, ValueError) as exc:
        raise RemoteError(f"a verdict is unreadable: {exc}") from None


def land(root: Path, results: Path, *, target: str, targets_dir: Path | None = None) -> list[Path]:
    """Land the target's returned artifacts into <root>/evidence/: all or none (see the module doc)."""
    from core.evidence.validate import InvalidArtifactError, validate_artifact
    from core.evidence.write import write_evidence
    from core.loop.adapter_gate import target_profile
    from core.project import DEFAULT_TARGETS_DIR, load_project
    from core.tree import project_recipe_hash
    from core.verdict import observed_device

    root, results = Path(root).resolve(), Path(results)
    project = load_project(root, targets_dir=targets_dir)
    if target not in project.targets:
        raise RemoteError(f"target {target!r} is not one of the project's ({', '.join(project.targets)})")
    recipe = project_recipe_hash(project, root)
    arch = str(target_profile(Path(targets_dir) if targets_dir else DEFAULT_TARGETS_DIR, target).get("arch", ""))
    evidence = results / "evidence"
    if evidence.is_symlink() or not evidence.is_dir():
        raise RemoteError(f"{evidence}: the returned results hold no evidence directory")
    accepted, problems, tied = [], [], False
    for path in sorted(evidence.iterdir()):
        if path.is_symlink() or not path.is_file() or not path.name.endswith(".json"):
            continue
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            problems.append(f"{path.name}: unreadable ({exc})")
            continue
        if not isinstance(doc, dict) or doc.get("target") != target:
            continue   # a common cell or another target's: the local one stands
        if path.name != f"{doc.get('gate')}__{target}.json":
            problems.append(f"{path.name}: not the file of its own cell ({doc.get('gate')}/{target})")
            continue
        try:
            validate_artifact(doc, targets=frozenset(project.targets))
        except InvalidArtifactError as exc:
            problems.append(f"{path.name}: not a valid artifact ({exc})")
            continue
        if doc.get("recipe_hash") != recipe:
            problems.append(f"{path.name}: recipe hash {doc.get('recipe_hash')} is not the project's {recipe}")
            continue
        seen = observed_device(doc)
        if seen is not None and seen["arch"] != arch:
            problems.append(f"{path.name}: produced on a {seen['arch']} device, the profile of {target} is {arch}")
            continue
        tied = tied or (seen is not None and seen["arch"] == arch)
        accepted.append((path.name[:-len(".json")], doc))
    if not accepted:
        problems.append(f"no artifact for {target} came back")
    elif not tied:
        problems.append(f"no returned artifact records a {arch} device: nothing ties the results to the card")
    if problems:
        raise BundleError(f"the results for {target} are refused; nothing was landed", problems)
    return [write_evidence(doc, name, root=root, targets=frozenset(project.targets)) for name, doc in accepted]


def _check_host(host: str) -> None:
    if not isinstance(host, str) or not _HOST.match(host):
        raise RemoteError(f"host {host!r} is not [user@]hostname (use an ssh config alias for a port "
                          f"or options; options are never passed through)")


def run(host: str, bundle_path: Path, target: str, *, local_verdict: Path, out: Path,
        ssh: str = "ssh", root: Path | None = None, targets_dir: str | None = None, gpu_approved: bool = False,
        first_on_target: bool = False) -> int:
    """The ssh run; see the module docstring."""
    _check_host(host)
    if not _TARGET.match(target or ""):
        raise RemoteError(f"target {target!r} is not a target id")
    bundle_path = Path(bundle_path)
    manifest_file = manifest_path(bundle_path)
    manifest = read_manifest(manifest_file)
    if sha256_file(bundle_path) != manifest["bundle_sha256"]:
        print("remote run: the bundle does not match its manifest here; nothing was sent", file=sys.stderr)
        return 1
    if Path(out).exists():
        raise RemoteError(f"{out} exists: results are fetched into a fresh directory")

    made = _checked(_ssh(ssh, host, f"umask 077 && mkdir -p ~/{REMOTE_PARENT} && "
                                    f"mktemp -d ~/{REMOTE_PARENT}/run.XXXXXXXX"),
                    "making the remote directory").decode(errors="replace").strip()
    if not _REMOTE_DIR.match(made):
        raise RemoteError(f"the remote answered {made!r} for its new directory")
    rd = shlex.quote(made)
    _checked(_ssh(ssh, host, f"cat > {rd}/project.bundle", stdin=bundle_path.read_bytes()),
             "sending the bundle")
    _checked(_ssh(ssh, host, f"cat > {rd}/manifest.json", stdin=manifest_file.read_bytes()),
             "sending the manifest")
    remote_sum = _checked(_ssh(ssh, host, f"sha256sum {rd}/project.bundle"),
                          "hashing the bundle on the remote").decode(errors="replace").split()
    if not remote_sum or remote_sum[0] != manifest["bundle_sha256"]:
        print(f"remote run: the bundle on {host} hashes to {remote_sum[:1]}, the manifest says "
              f"{manifest['bundle_sha256']}; nothing was run", file=sys.stderr)
        return 1

    t = shlex.quote(target)
    flags = ""
    if targets_dir is not None:
        _project_relative(Path("project"), targets_dir)   # refused here, before anything is sent
        flags += f" --targets-dir {shlex.quote(targets_dir)}"
    flags += " --gpu-approved" if gpu_approved else ""
    flags += " --first-on-target" if first_on_target else ""
    receive_cmd = (f"cd {rd} && git -c core.hooksPath=/dev/null clone -q --template= project.bundle project "
                   # -B: running the pinned core must not write __pycache__ into .core/, which
                   # receive then checks against core.lock.
                   f"&& python3.10 -I -B project/{CORE_COPY}/bin/aec core.remote receive "
                   f"--bundle project.bundle --manifest manifest.json --project project --target {t}{flags}")
    proc = _ssh(ssh, host, receive_cmd, timeout=RECEIVE_TIMEOUT)
    sys.stdout.write(proc.stdout.decode(errors="replace"))
    sys.stderr.write(proc.stderr.decode(errors="replace"))
    if proc.returncode != 0:
        print(f"remote run: receive on {host} exited {proc.returncode}; the remote directory "
              f"{made} is left for the person to inspect", file=sys.stderr)
        return {1: 1, 20: 20}.get(proc.returncode, 2)

    fetched = fetch_results(host, made, out, ssh=ssh)
    from core.reproduce import MalformedVerdictError, _check, first_on_target_diff, only_targets, verdict_diff
    try:
        docs = [json.loads(Path(p).read_text(encoding="utf-8")) for p in (local_verdict, fetched)]
        for doc, label in zip(docs, ("local", "fetched")):
            _check(doc, label)
    except (OSError, ValueError, MalformedVerdictError) as exc:
        raise RemoteError(f"a verdict is unreadable: {exc}") from None
    # The remote replay ran for `target` alone: the local whole-project verdict is narrowed the same.
    local_doc = only_targets(docs[0], {target})
    fetched_doc = only_targets(docs[1], {target})
    # The anchors are not compared here: the local verdict is the CLI's (it computes the `now` side of
    # each anchor), the fetched one the replay's (which does not); the remote replay compared the
    # anchors of the committed evidence with its fresh ones by one renderer, and said so.
    for doc in (local_doc, fetched_doc):
        doc.pop("anchors", None)
    diff = (first_on_target_diff(local_doc, fetched_doc, target) if first_on_target
            else verdict_diff(local_doc, fetched_doc))
    for line in diff:
        print(line)
    if diff:
        print(f"remote run: the verdict did NOT reproduce on {host} ({len(diff)} difference(s)); nothing landed",
              file=sys.stderr)
        return 1
    from core.paths import project_root
    landed = land(Path(root) if root is not None else project_root(), Path(out), target=target,
                  targets_dir=_project_relative(Path(root) if root is not None else project_root(), targets_dir))
    for path in landed:
        print(f"remote run: landed {path}")
    print(f"remote run: the verdict {'was established' if first_on_target else 'reproduced'} on {host} for target "
          f"{target}; {len(landed)} artifact(s) landed in evidence/ -- commit them")
    return 0


# --- CLI ----------------------------------------------------------------------------

def main(argv: list[str]) -> int:
    from core.paths import project_root

    ap = argparse.ArgumentParser(prog="python3.10 -I CORE/bin/aec core.remote",
                                 description="the remote verification pass: bundle, receive, run")
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("bundle", help="bundle the committed project and write its manifest")
    b.add_argument("paths", nargs="+", type=Path, metavar="[ROOT] OUT")
    d = sub.add_parser("dry-receive", help="the receiving checks, here, before any machine exists")
    d.add_argument("bundle", type=Path)
    d.add_argument("--target", required=True)
    r = sub.add_parser("receive", help="the receiving side, run on the remote machine")
    r.add_argument("--bundle", required=True, type=Path)
    r.add_argument("--manifest", required=True, type=Path)
    r.add_argument("--project", required=True, type=Path)
    r.add_argument("--target", required=True)
    r.add_argument("--targets-dir", default=None)
    r.add_argument("--gpu-approved", action="store_true")
    r.add_argument("--first-on-target", action="store_true")
    s = sub.add_parser("run", help="send the bundle over ssh, receive it there, compare the verdict")
    s.add_argument("host")
    s.add_argument("bundle", type=Path)
    s.add_argument("--target", required=True)
    s.add_argument("--local-verdict", required=True, type=Path)
    s.add_argument("--out", required=True, type=Path)
    s.add_argument("--root", type=Path, default=None)
    s.add_argument("--targets-dir", default=None)
    s.add_argument("--gpu-approved", action="store_true")
    s.add_argument("--first-on-target", action="store_true")
    la = sub.add_parser("land", help="validate the target's returned artifacts and write them into evidence/")
    la.add_argument("results", type=Path)
    la.add_argument("--target", required=True)
    la.add_argument("--root", type=Path, default=None)
    la.add_argument("--targets-dir", default=None)
    args = ap.parse_args(argv)
    try:
        if args.cmd == "bundle":
            if len(args.paths) > 2:
                ap.error("bundle takes [ROOT] OUT")
            root = args.paths[0] if len(args.paths) == 2 else project_root()
            out = bundle(root, args.paths[-1])
            m = read_manifest(manifest_path(out))
            print(f"{out}\n{manifest_path(out)}")
            print(f"remote bundle: compare on the other side -- project {m['project_commit']}, "
                  f"freeze {m['freeze_commit']}, SHA256SUMS {m['sums_sha256']}, core {m['core_commit']}, "
                  f"bundle {m['bundle_sha256']}", file=sys.stderr)
            return 0
        if args.cmd == "dry-receive":
            return dry_receive(args.bundle, target=args.target)
        if args.cmd == "receive":
            return receive(args.bundle, args.manifest, args.project, target=args.target, targets_dir=args.targets_dir,
                           gpu_approved=args.gpu_approved, first_on_target=args.first_on_target)
        if args.cmd == "land":
            root = args.root if args.root is not None else project_root()
            for path in land(root, args.results, target=args.target,
                             targets_dir=_project_relative(root, args.targets_dir)):
                print(f"remote land: {path}")
            return 0
        return run(args.host, args.bundle, args.target, local_verdict=args.local_verdict, out=args.out,
                   root=args.root, targets_dir=args.targets_dir, gpu_approved=args.gpu_approved,
                   first_on_target=args.first_on_target)
    except BundleError as exc:
        for p in exc.problems:
            print(f"remote bundle: {p}", file=sys.stderr)
        print(f"remote bundle: REFUSED -- {exc}", file=sys.stderr)
        return 1
    except (RemoteError, gitenv.GitError) as exc:
        print(f"remote: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
