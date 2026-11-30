"""Validate a pins file: every pin names something immutable.

A pin is valid only if it is immutable: a toolchain version with no floating
token, a 40-hex git commit (never a branch or tag), a container image addressed
by @sha256: digest (never a tag), a dataset with a 64-hex sha256. Every
violation is collected and reported. Pure and deterministic: no network.

pins.v1, the core's own format:

    schema_version: pins.v1
    sources:                 # >= 1: the upstream components, git-pinned
      <name>: {repo: <url or path>, sha: <40 hex>}
    toolchain:               # what the port builds with and the gates run on
      <name>: {version: <exact>}
    images:                  # optional; when present, digest-pinned
      <name>: {ref: <registry/name>@sha256:<64 hex>}
    datasets:                # optional; when present, hash-pinned
      - {name: <name>, url: <url>, sha256: <64 hex>}

The toolchain must pin python, jsonschema and yaml: the core's gates run on
them, and `just test` does not start without them. That list is fixed HERE,
not read from a project file, so the party the contract constrains cannot
widen it by editing data. Library-specific requirements (a compiler floor,
a ROCm version) belong to the project and its adapters, not to the core.

CLI:  python3.10 -I bin/aec core.pins [FILE]      (default: <project root>/pins.yaml)
      A relative FILE resolves from the project root.
      Exit 0 fully pinned, 1 a violation, 2 missing or unparsable file / no project.

      python3.10 -I bin/aec core.pins observe [--root R] [--overwrite]
      Records the toolchain observed on this host into pins.yaml. See observe().
      Exit 0 written or nothing to change, 1 refused (a filled value differs
      without --overwrite, or the reference is frozen), 2 cannot observe.
"""
from __future__ import annotations

import hashlib
import os
import re
import subprocess
import sys
from pathlib import Path

import yaml

from core.messages import shown_key, yaml_problem
from core.paths import ProjectNotFoundError, project_root

SCHEMA_VERSION = "pins.v1"
PINS_FILE = "pins.yaml"
HEX40 = re.compile(r"^[0-9a-f]{40}$")
HEX64 = re.compile(r"^[0-9a-f]{64}$")
DIGEST_IN_REF = re.compile(r"@sha256:[0-9a-f]{64}$")
FLOATING_TOKENS = {"latest", "main", "master", "head", "stable", "edge", "nightly", ""}
REQUIRED_TOOLCHAIN = ("python", "jsonschema", "yaml")


def _is_floating_version(value: object) -> bool:
    if not isinstance(value, str):
        return True
    v = value.strip()
    return v.lower() in FLOATING_TOKENS or "*" in v or v.endswith("-")


def _mapping(doc: dict, key: str, problems: list[str]) -> dict:
    value = doc.get(key) or {}
    if not isinstance(value, dict):
        problems.append(f"{key} must be a mapping")
        return {}
    return value


class PinsMissingError(FileNotFoundError):
    """<root>/pins.yaml does not exist, or holds no content: there is nothing to hash."""


def _has_content(data: bytes) -> bool:
    """True iff some line is neither blank nor a YAML comment."""
    return any(ln.strip() and not ln.strip().startswith(b"#") for ln in data.splitlines())


def pins_hash(root) -> str:
    """The evidence v2 `pins_hash`: "sha256:<hex>" over the bytes of
    <root>/pins.yaml. Raises PinsMissingError when the file is absent, or
    holds nothing but blank lines and comments (an empty file would hash to
    the sha256 of nothing) -- a gate refuses to write evidence it cannot tie
    to pins."""
    path = Path(root) / PINS_FILE
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        raise PinsMissingError(f"{path} does not exist: evidence needs the project's pins") from None
    if not _has_content(data):
        raise PinsMissingError(f"{path} holds no pins (empty, or only blank lines and comments): "
                               f"evidence needs the project's pins")
    return "sha256:" + hashlib.sha256(data).hexdigest()


_VERSION_SHAPE = re.compile(r"^[<>=!~^]*[0-9][0-9A-Za-z.*+\-]{0,30}$")


def _shown_version(version) -> str:
    """A version is repeated only when it looks like one (`7.*`); anything else may be anything."""
    return repr(version) if isinstance(version, str) and _VERSION_SHAPE.match(version) else "(not shown)"


def validate(doc: object) -> list[str]:
    """Return the problems found; empty means fully pinned."""
    if not isinstance(doc, dict):
        return ["top level is not a mapping"]
    problems: list[str] = []
    if doc.get("schema_version") != SCHEMA_VERSION:
        problems.append(f"schema_version must be {SCHEMA_VERSION!r}")

    sources = _mapping(doc, "sources", problems)
    if not sources:
        problems.append("sources: at least one git-pinned component is required")
    for key, entry in sources.items():
        name = shown_key(key)
        if not isinstance(entry, dict):
            problems.append(f"sources.{name} is not a mapping")
            continue
        if not entry.get("repo"):
            problems.append(f"sources.{name} missing a repo")
        sha = entry.get("sha")
        if not isinstance(sha, str) or not HEX40.match(sha):
            problems.append(f"sources.{name} is not pinned to a 40-hex commit sha "
                            f"-- a branch or tag is floating")

    toolchain = _mapping(doc, "toolchain", problems)
    for name in REQUIRED_TOOLCHAIN:
        if name not in toolchain:
            problems.append(f"toolchain.{name} is required (the core's gates run on it)")
    for key, entry in toolchain.items():
        name = shown_key(key)
        if not isinstance(entry, dict) or "version" not in entry:
            problems.append(f"toolchain.{name} missing a version")
            continue
        if _is_floating_version(entry["version"]):
            problems.append(f"toolchain.{name} version {_shown_version(entry['version'])} is floating")

    for key, entry in _mapping(doc, "images", problems).items():
        ref = entry.get("ref") if isinstance(entry, dict) else None
        if not isinstance(ref, str) or not DIGEST_IN_REF.search(ref):
            problems.append(f"images.{shown_key(key)} ref is not pinned by @sha256: digest -- a tag is floating")

    datasets = doc.get("datasets") or []
    if not isinstance(datasets, list):
        problems.append("datasets must be a list")
        datasets = []
    for i, ds in enumerate(datasets):
        if not isinstance(ds, dict):
            problems.append(f"datasets[{i}] is not a mapping")
            continue
        name = ds.get("name")
        who = name if name and shown_key(name) == name else f"[{i}]"
        if not ds.get("url"):
            problems.append(f"datasets.{who} missing a url")
        sha256 = ds.get("sha256")
        if not isinstance(sha256, str) or not HEX64.match(sha256):
            problems.append(f"datasets.{who} missing a 64-hex sha256")
    return problems


# ------------------------------------------------------------------ observe

TOOLCHAIN_PROVIDER = "toolchain_probe"
# Where a tool is looked up: these directories, in order, and the vendor directories a provider
# names -- never the caller's PATH, which the project can put anything first on.
SYSTEM_DIRS = ("/usr/bin", "/usr/local/bin", "/bin")
# The tools the core itself records beside the interpreter: what its gates run.
CORE_TOOLS = ("git",)
_VERSION_IN_TEXT = re.compile(r"(\d+\.\d+(?:\.\d+)*)")
_OBSERVE_TIMEOUT_S = 60


# Interpreters that run a program they look up, rather than interpret the script themselves.
_PROGRAM_RUNNERS = frozenset({"env", "busybox", "coreutils", "toybox"})


class UntrustedToolError(ValueError):
    """A tool or interpreter resolves where the project can reach it: never recorded."""


def _default_lookup():
    """The amd/ layer's toolchain facts (a ROCm version, say), through the provider registry.

    The core names no amd module: a provider registered as `toolchain_probe` answers
    fn() -> {name: {version, ...}} from versions alone, with no device query. On a core
    without the registry there are no such facts, and that is not an error.
    """
    try:
        from core.providers import provider
    except ImportError:
        return None
    return provider(TOOLCHAIN_PROVIDER)


def _trusted_path(name: str, candidate: Path, root: Path) -> Path:
    """`candidate` after following every link, or UntrustedToolError. The final file must lie outside
    the project (and its work/); neither it nor ANY ancestor directory may be writable by this user
    -- the project runs as this user, and a writable ancestor lets a sealed directory be renamed
    away and replaced. A sticky ancestor (/tmp) is accepted only when the next component is root's."""
    real = Path(os.path.realpath(candidate))
    project = Path(os.path.realpath(root))
    if real == project or project in real.parents:
        raise UntrustedToolError(f"{name}: {candidate} resolves to {real}, inside the project: never recorded")
    if os.access(real, os.W_OK):
        raise UntrustedToolError(f"{name}: {real} is writable by the project's user: never recorded")
    below = real
    for ancestor in real.parents:
        if os.access(ancestor, os.W_OK):
            sticky = bool(os.stat(ancestor).st_mode & 0o1000)
            if not (sticky and os.lstat(below).st_uid == 0):
                raise UntrustedToolError(f"{name}: {real} has an ancestor writable by the project's user "
                                         f"({ancestor}): never recorded")
        below = ancestor
    return real


_SHEBANG_DEPTH = 4  # the kernel's limit on #! interpreters that are themselves scripts


def _check_script_interpreter(name: str, real: Path, root: Path, *, trust=None, depth: int = 0) -> None:
    """A script runs its #! interpreter, so that interpreter must pass the trust rule too -- and, if it
    is itself a script, its own interpreter, down the chain to the kernel's depth (a loop or a deeper
    chain is refused). A runner of programs (env, a multi-call binary) at any level is a PATH lookup
    and is refused, judged after links. (An ELF's dynamic loader and libraries are not checked here;
    the tool runs from / with PATH set to SYSTEM_DIRS and no LD_* variables.)"""
    trust = _trusted_path if trust is None else trust
    with open(real, "rb") as fh:
        head = fh.read(256)
    if not head.startswith(b"#!"):
        return
    if depth >= _SHEBANG_DEPTH:
        raise UntrustedToolError(f"{name}: the #! chain from {real} is deeper than {_SHEBANG_DEPTH} (or loops): "
                                 f"never recorded")
    words = head[2:].split(b"\n", 1)[0].split()
    if not words:
        raise UntrustedToolError(f"{name}: {real} has an empty #! line: never recorded")
    interp = trust(f"{name} (its #! interpreter)", Path(os.fsdecode(words[0])), root)
    # Judged after every link is followed: env (or a multi-call binary that can be env) under any
    # name is a PATH lookup of the program it is handed.
    if interp.name in _PROGRAM_RUNNERS:
        raise UntrustedToolError(f"{name}: {real} names its interpreter through {interp.name}, which runs a "
                                 f"program it looks up: never recorded")
    _check_script_interpreter(name, interp, root, trust=trust, depth=depth + 1)


def _trusted(name: str, candidate: Path, root: Path) -> dict:
    """{path, sha256} of a trusted file (_trusted_path)."""
    real = _trusted_path(name, candidate, root)
    return {"path": str(real), "sha256": "sha256:" + hashlib.sha256(real.read_bytes()).hexdigest()}


def _interpreter(root: Path, executable: str | None) -> dict:
    """python, jsonschema and yaml as the interpreter running the core has them: read in this
    process (sys.executable; never a program by name), the interpreter recorded by path and sha256."""
    import platform

    import jsonschema
    record = _trusted("python", Path(executable or sys.executable), root)
    return {"python": {"version": platform.python_version(), **record},
            "jsonschema": {"version": jsonschema.__version__},
            "yaml": {"version": yaml.__version__}}


def _tool(name: str, dirs, root: Path) -> tuple[dict, str | None]:
    """A core tool from the fixed directories: (entry, a note). Not found is recorded as such."""
    for d in dirs:
        candidate = Path(d) / name
        if not (candidate.exists() or candidate.is_symlink()):
            continue
        real = _trusted_path(name, candidate, root)
        _check_script_interpreter(name, real, root)
        # Hashed and run from ONE open file: the bytes recorded are the bytes that ran, whatever
        # happens to the path between the two.
        fd = os.open(real, os.O_RDONLY | os.O_CLOEXEC)
        try:
            with os.fdopen(os.dup(fd), "rb") as fh:
                record = {"path": str(real), "sha256": "sha256:" + hashlib.sha256(fh.read()).hexdigest()}
            try:
                # A trusted PATH (an empty one means the working directory to some lookups), and a
                # working directory nobody here can write.
                proc = subprocess.run([f"/proc/self/fd/{fd}", "--version"], capture_output=True, text=True,
                                      timeout=_OBSERVE_TIMEOUT_S, cwd="/", pass_fds=(fd,),
                                      env={"PATH": os.pathsep.join(SYSTEM_DIRS), "LC_ALL": "C"})
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise ValueError(f"{name}: {real} could not be run ({type(exc).__name__})") from None
        finally:
            os.close(fd)
        found = _VERSION_IN_TEXT.search(proc.stdout or "")
        if proc.returncode != 0 or not found:
            raise ValueError(f"{name}: {real} did not report a version (exit {proc.returncode})")
        return {"version": found.group(1), **record}, None
    return {"version": None, "found": False}, f"{name}: not found in {', '.join(map(str, dirs))}"


def _provider_entries(lookup) -> tuple[dict, bool]:
    """(the provider's extra toolchain entries, validated; whether one is registered). Raises ValueError."""
    try:
        fn = lookup()
    except Exception as exc:  # noqa: BLE001 - a provider that fails to load is reported, never skipped
        raise ValueError(f"the {TOOLCHAIN_PROVIDER} provider failed to load ({type(exc).__name__})") from None
    if fn is None:
        return {}, False
    try:
        facts = fn()
    except Exception as exc:  # noqa: BLE001
        raise ValueError(f"the {TOOLCHAIN_PROVIDER} provider failed ({type(exc).__name__})") from None
    if not isinstance(facts, dict):
        raise ValueError(f"the {TOOLCHAIN_PROVIDER} provider did not return a mapping")
    out = {}
    for name, entry in facts.items():
        shown = shown_key(name)
        if name in REQUIRED_TOOLCHAIN or name in ("sources", "schema_version"):
            raise ValueError(f"the {TOOLCHAIN_PROVIDER} provider may not answer {shown}: the core observes "
                             f"it itself, or it is not a toolchain entry")
        if not isinstance(entry, dict) or _is_floating_version(entry.get("version")):
            raise ValueError(f"the {TOOLCHAIN_PROVIDER} provider's {shown} has no exact version")
        out[name] = dict(entry)
    return out, True


def _freeze_problem(root: Path) -> str | None:
    """Why pins.yaml may not be written: the reference is frozen, or git cannot be trusted to say.

    The tripwire's own test (its artifact on disk, or refs/SHA256SUMS in HEAD), through the
    guarded git of core.gitenv. Where git would show other content than the objects' own (a
    replacement ref, a redirected GIT_DIR), or does not answer, the answer is a refusal: a
    guard that cannot look refuses, never reads "not frozen".
    """
    from core import gitenv, tripwire

    if (root / ".git").exists():
        try:
            problems = gitenv.substitution_problems(root)
        except gitenv.GitError as exc:
            problems = [str(exc)]
        if problems:
            return "git cannot be trusted to tell whether the reference is frozen: " + "; ".join(problems)
    try:
        if tripwire.freeze_existed(root):
            return f"the reference is frozen and {PINS_FILE} is under the freeze; changing it is the person's decision"
    except (gitenv.GitError, OSError) as exc:
        return f"whether the reference is frozen cannot be read ({exc})"
    return None


def _shown(value) -> str:
    return "null" if value is None else repr(value)


def observe(root, *, overwrite: bool = False, system_dirs=None, lookup=_default_lookup,
            executable: str | None = None) -> tuple[int, str]:
    """Record the toolchain observed on this host into <root>/pins.yaml; (exit code, report).

    Nothing is resolved through the caller's PATH. python, jsonschema and yaml are what the
    interpreter running the core has (sys.executable, read in this process); the core's
    tools (git) are looked up in SYSTEM_DIRS only (`system_dirs` replaces them, for a test).
    A candidate whose final target lies inside the project or its work/, or that the
    project's user can write -- the file or any ancestor directory -- is refused by name and
    nothing is written; a script tool's #! interpreter is held to the same rule (an env
    shebang -- env or a multi-call binary, judged after links -- is refused; an ELF's loader and
    libraries are not checked; the tool runs from / with the system PATH); a tool is hashed and
    run from one open file, so the recorded bytes are the bytes that ran; a tool not found
    there is recorded as not found, never guessed. Other entries (ROCm, from the amd/
    layer) come from the toolchain provider, versions only and no device query; while none
    is registered the report says "ROCm: no provider". `executable` replaces sys.executable
    for a test of the rule. Only `toolchain` is written: the
    sources are the pinned commits of the library, the person's or the intake's. A filled
    value that differs is changed only with `overwrite`; without it the diff is printed
    and nothing is written. Once the reference is frozen, pins are under the freeze and
    nothing is written at all. Comments in pins.yaml other than its leading block are not
    kept: the file is rewritten from its data.
    """
    root = Path(root)
    target = root / PINS_FILE
    problem = _freeze_problem(root)
    if problem:
        return 1, f"pins observe: REFUSED -- {problem}"
    if target.is_symlink() or not target.is_file():
        return 2, f"pins observe: {target} is missing or not a regular file (core.init_project ships it)"
    text = target.read_text(encoding="utf-8")
    try:
        doc = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        return 2, f"pins observe: {target}: {yaml_problem(exc)}"
    if not isinstance(doc, dict) or not isinstance(doc.get("toolchain") or {}, dict):
        return 2, f"pins observe: {target}: not a pins mapping with a toolchain mapping"
    dirs = list(SYSTEM_DIRS if system_dirs is None else system_dirs)
    notes = []
    try:
        wanted = _interpreter(root, executable)
        for name in CORE_TOOLS:
            wanted[name], note = _tool(name, dirs, root)
            if note:
                notes.append(note)
    except UntrustedToolError as exc:
        return 1, f"pins observe: REFUSED -- {exc}"
    except ValueError as exc:
        return 2, f"pins observe: {exc}"
    try:
        extra, registered = _provider_entries(lookup)
    except ValueError as exc:
        return 2, f"pins observe: {exc}"
    if not registered:
        notes.append("ROCm: no provider -- the amd/ layer registers no toolchain_probe; no ROCm version observed")
    wanted.update(extra)
    tail = ("\n" + "\n".join(notes)) if notes else ""
    toolchain = dict(doc.get("toolchain") or {})
    lines, conflicts = [], 0
    for name, entry in wanted.items():
        now = toolchain.get(name) if isinstance(toolchain.get(name), dict) else {}
        for field, value in entry.items():
            old = now.get(field)
            if old == value:
                continue
            filled = old is not None
            conflicts += filled
            lines.append(f"  toolchain.{name}.{field}: {_shown(old)} -> {_shown(value)}"
                         + ("   (filled: needs --overwrite)" if filled and not overwrite else ""))
    if not lines:
        return 0, "pins observe: nothing to change -- the toolchain is what this host has" + tail
    if conflicts and not overwrite:
        return 1, ("pins observe: REFUSED -- " + f"{conflicts} filled value(s) differ from this host; nothing "
                   "written. Pass --overwrite to record what this host has:\n" + "\n".join(lines) + tail)
    for name, entry in wanted.items():
        now = toolchain.get(name) if isinstance(toolchain.get(name), dict) else {}
        toolchain[name] = {**now, **entry}
    doc["toolchain"] = toolchain
    head = []
    for line in text.splitlines(keepends=True):
        if not line.startswith("#"):
            break
        head.append(line)
    target.write_text("".join(head) + yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    return 0, "pins observe: recorded in " + str(target) + "\n" + "\n".join(lines) + tail


def _observe_main(argv: list[str]) -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="python3.10 -I bin/aec core.pins observe",
                                 description="record the toolchain observed on this host into pins.yaml")
    ap.add_argument("--root", type=Path, help="the project root (default: the one core.paths finds)")
    ap.add_argument("--overwrite", action="store_true", help="change filled values that differ from this host")
    args = ap.parse_args(argv)
    try:
        root = args.root if args.root is not None else project_root()
    except ProjectNotFoundError as exc:
        print(f"pins observe: {exc}", file=sys.stderr)
        return 2
    code, report = observe(root, overwrite=args.overwrite)
    print(report, file=sys.stdout if code == 0 else sys.stderr)
    return code


def main(argv: list[str]) -> int:
    if argv and argv[0] == "observe":
        return _observe_main(argv[1:])
    # `just validate-pins` with no argument passes file="" -> argv == [""]:
    # an empty argument means "no argument", not the cwd.
    try:
        if argv and argv[0]:
            path = Path(argv[0])
            path = path if path.is_absolute() else project_root() / path
        else:
            path = project_root() / PINS_FILE
    except ProjectNotFoundError as exc:
        print(f"validate-pins: {exc}", file=sys.stderr)
        return 2
    try:
        with path.open(encoding="utf-8") as fh:
            doc = yaml.safe_load(fh)
    except OSError as exc:
        print(f"validate-pins: cannot load {path}: {exc.strerror or type(exc).__name__}", file=sys.stderr)
        return 2
    except yaml.YAMLError as exc:
        print(f"validate-pins: cannot load {path}: {yaml_problem(exc)}", file=sys.stderr)
        return 2

    problems = validate(doc)
    if problems:
        print(f"validate-pins: INVALID -- {path}", file=sys.stderr)
        for p in problems:
            print(f"  {p}", file=sys.stderr)
        return 1
    print(f"validate-pins: OK -- {path} fully pinned")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
