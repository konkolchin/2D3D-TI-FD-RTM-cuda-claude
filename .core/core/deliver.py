"""Delivery: build what ships, and prove it stands on its own.

The delivery is the one thing that reaches the customer: each component at
its pinned commit with the patch series applied, nothing else. It must not
depend on the core, on the enablement project that produced it, or on the
tools used to build the core. Two gates hold that:

    build(project, root, out) -> dict
        Materialises each component into OUT/<component> through core.tree
        (clean checkout of the pinned commit + the ordered patches), removes
        every .git, and records each component's tree hash and one
        `delivery_hash` over the files of OUT (path, executable bit, content
        or link target). OUT is replaced as a whole.

    check_structure(out, forbidden) -> list[str]          gate delivery_structure, common
        Every line of every file, and every path, is searched for the
        forbidden markers (default_forbidden(root)): the core's name and its
        pinned copy (`amd-enablement-core`, `.core/`, `core.lock`), its
        variables (`AEC_`), the tools that build the core
        (`flotilla`, `hyperloom`), the project directory's name, and the
        absolute paths of the project root and of the core. Matching ignores
        case; a marker that starts with a letter must not follow a letter,
        digit, `_` or `.`, so `self.core.lock_file` is not a hit. A symlink
        that is absolute or leads out of OUT is a hit too (escaping_links).
        Each hit is `<relpath>:<line>: forbidden marker '<marker>'` (a path
        hit has no line). Empty means clean.

        Imports are PARSED, not matched as text (scan_imports, details at the
        "imports of the core" section): an import of FORBIDDEN_MODULES (core,
        amd, flotilla, hyperloom) the delivery cannot satisfy by itself fails
        the gate; one the delivery provides itself at its import root is the
        port's OWN package, allowed and recorded (payload.imports.own), and a
        relative import is always its own -- but a delivered file whose bytes
        equal a file of the core's own parts (CORE_OWN_PARTS), above
        COPY_FLOOR_BYTES (512), is red as a copy of the core, whatever its
        name or place. Unparsable Python files are listed
        (payload.imports.unparsable) and get the whole text net; entry points,
        strings, shell, Make, CMake and pyproject files are scanned; archives
        are listed and scanned one level. The resolution is static and
        approximate: delivery_isolated runs the port where OUR core is not
        importable, which shows the port does not need it -- not that it
        imports nothing by that name -- and on this host the core stays on
        disk, so a computed name or path passes both gates. Only a run on a
        machine where the core was never present proves that.

        Known limits -- a marker in these forms is not found:
          * split across strings or computed (`"AEC" + "_"`, a path joined at run time);
          * in a file that is not UTF-8 text (UTF-16, compressed, binary);
          * inside an archive in the delivery (a .tar, .zip or wheel is not opened);
          * written outside the delivery, e.g. a .pth a project adapter puts into the venv.

    check_isolated(out, project, target, *, root) -> dict  gate delivery_isolated, per target
        Copies OUT, the project's adapters/ and refs/ to a fresh directory
        outside the project and the core (one with no project.yaml above it),
        creates a venv there (`python -m venv`: pip comes from the
        interpreter's bundled wheels, no index), and from the copy runs, in an
        allow-listed environment (ALLOWED_ENV: locale, terminal, time zone,
        GPU masking; no token, no agent socket, no index setting) with a fresh
        HOME and TMPDIR in the run directory, the venv first on PATH, and
        each call ending after adapter_timeout(root) seconds (budgets.yaml
        delivery.adapter_timeout_s, default DEFAULT_ADAPTER_TIMEOUT):

            build install --prefix VENV --target T       cwd = the delivery copy
            test_runner --target T --out FILE
            reference run --out FILE --target T

        An adapter declared as `python...` runs as `VENV/bin/python -I`; an
        argument naming a file under the project's adapters/ is pointed at
        the copy. A symlink that is absolute or leads out of the delivery,
        adapters/ or refs/ fails the run before anything is copied. The test
        run is judged by core.adapters; what `reference run` measured
        (reference_measured.v1, nothing else) is judged in-process by
        core.reference.judge against refs/expected.json frozen at the
        project's HEAD, as the reference gate judges it. The adapter's
        `reference compare` is never called. Green iff both are green;
        otherwise status fail, class port -- class env when the frozen
        expectations cannot be read at all. A build that does not
        install is the same finding. An adapter that breaks its contract
        raises core.adapters.AdapterError (the gate's exit 2). An adapter's
        raw stderr never goes into the tracked evidence: it is kept in the
        project's 0600 work/logs/ (core.tree's log helpers) and the evidence
        names the file. The copy is removed afterwards.

        THE SANDBOX, detected, never assumed (sandbox_command: bwrap from
        the fixed BWRAP_PATHS, never PATH, and a trial run of the very sandbox
        that must exit 0). Every adapter call runs inside it, built from an
        EMPTY root: only SANDBOX_BINDS (system programs and libraries, the
        loader's files, the user and group names; one place, a reason per
        entry) are bound, read-only, plus a toolchain the target layer names
        (extra_ro) and, for a run that touches the device, the device nodes it
        names (devices). Nothing from /run, /var, /home, /root, /mnt, /media
        or /srv exists there: no host socket (a container runtime's, the
        system bus), no user's home, the project and the core included. /tmp,
        /dev/shm, /dev and /proc are private, the network is not shared, and
        the run directory is the one writable bind.

        THE CARD, only under the person's GPU approval (--gpu-approved, which
        the controller passes for a gate an approved series covers) and never
        under --cpu-only: the run gets the target's ROCm tree read-only (the
        target layer's build_toolchain provider), the device nodes and the
        read-only sysfs the delivery_device provider lists for the target's
        one card, and ROCR_VISIBLE_DEVICES set to that card's UUID (gpu_binds).
        The binds come from the target layer under the core root, never from
        the project; the core still refuses a node that is not /dev/kfd or a
        render node, and sysfs outside SYS_RO_ALLOWED. A provider absent,
        failing or naming nothing is exit 2 with nothing run. Without the
        approval nothing of this is bound, as before. The network stays off.

        THE HUMAN'S SETTING (project.yaml `delivery`, sandbox_choice):
        require_sandbox (default true) makes a missing or unusable sandbox
        exit 2 naming the cause, never a weaker pass; with require_sandbox
        false a host without one runs path-only, and sandbox: false runs
        path-only always.

        What a pass proves: the gate's artifact carries `isolation`
        ("sandboxed" | "path-only") and `isolation_detail` {mode, enforced,
        not_enforced, bound, bwrap: {path, sha256}}. The verdict renders a
        path-only pass not_verified, never green: path-only means the project
        and the core stayed readable at their absolute paths. The artifact also
        states `adapter_timeout_s` (budgets.yaml delivery.adapter_timeout_s,
        default DEFAULT_ADAPTER_TIMEOUT) and `reference_judged_by`: the
        core's frozen-reference judge (core.reference.judge); `reference`
        carries its fields (judged_at, sums_sha256, per-metric rows) and
        problems.
        The strong form is a run on a machine where the project never existed
        (the remote verification pass).

    run_delivery(out, project, target, *, root, run_dir) -> dict
        The same evaluation, from a run directory the caller names: check_isolated
        is run_delivery from a fresh directory. Run from a directory inside
        the project, it shows what isolation changes.

Gate CLI (contracts/README.md, "Gate entry points"):

    python3.10 -I CORE/bin/aec core.deliver --gate delivery_structure --target common --root ROOT [--targets-dir DIR]
    python3.10 -I CORE/bin/aec core.deliver --gate delivery_isolated  --target T      --root ROOT [--targets-dir DIR]

Each builds the delivery afresh into ROOT/work/delivery/<target> and writes
exactly one evidence v2 artifact, evidence/<gate>__<target>.json, whose path is
the last stdout line. Exit 0 pass, 1 fail (class port; env when the frozen
reference does not hold, checked first, before anything is built), 2 the gate
could not evaluate (class harness). When nothing can be tied to the project --
an invalid project.yaml, no pins, a gate this module does not evaluate or the
project does not declare with the same scope, a target that does not fit the
gate -- it is exit 2 with nothing written, said on stderr.
"""
from __future__ import annotations

import argparse
import hashlib
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

from core.paths import CORE_ROOT, PROJECT_FILE

COMMON = "common"
GATES = {"delivery_structure": "common", "delivery_isolated": "per_target"}
MODULE = "core.deliver"
VENV_TIMEOUT = 600

# Fixed markers; the project's own name and paths are added by default_forbidden().
# Imports of the core are not text markers: scan_imports parses them and tells the port's own
# package of that name from ours.
MARKERS = ("amd-enablement-core", ".core/", "core.lock", "AEC_", "flotilla", "hyperloom")
_PYTHON = re.compile(r"^python(\d+(\.\d+)*)?$")


# The caller's variables an adapter may still see; everything else -- tokens, agent sockets,
# HOME, package-index settings -- stays out of the isolated run.
ALLOWED_ENV = ("LANG", "LC_ALL", "LC_CTYPE", "TERM", "TZ", "ROCR_VISIBLE_DEVICES", "HIP_VISIBLE_DEVICES",
               "HSA_OVERRIDE_GFX_VERSION")
# Each adapter call of the isolated run ends after this many seconds unless the project's
# budgets.yaml says `delivery: {adapter_timeout_s: N}`: a delivery smoke run, not the test loop.
DEFAULT_ADAPTER_TIMEOUT = 300
# Who judges the isolated run's measurement (the artifact's reference_judged_by): the core.
REFERENCE_JUDGED_BY = ("the core's frozen-reference judge (core.reference.judge) over refs/expected.json frozen "
                       "at the project's HEAD; the adapter's `reference run` only measures (reference_measured.v1)")


def adapter_timeout(root: Path) -> float:
    """budgets.yaml delivery.adapter_timeout_s, else DEFAULT_ADAPTER_TIMEOUT. A bad value is an IsolationError."""
    import yaml

    path = Path(root) / "budgets.yaml"
    if not path.is_file():
        return DEFAULT_ADAPTER_TIMEOUT
    try:
        with path.open(encoding="utf-8") as fh:
            doc = yaml.safe_load(fh) or {}
    except (OSError, yaml.YAMLError):
        raise IsolationError(f"{path} cannot be read") from None
    value = ((doc.get("delivery") or {}) if isinstance(doc, dict) else {}).get("adapter_timeout_s")
    if value is None:
        return DEFAULT_ADAPTER_TIMEOUT
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        raise IsolationError(f"{path}: delivery.adapter_timeout_s must be a positive number of seconds")
    return value
SANDBOX_PROBE_TIMEOUT = 20

# What the isolated run enforces, and what it does not; recorded in every result.
ISOLATION = {
    "enforced": [
        "the delivery, adapters/ and refs/ are copied to a fresh directory outside the project and the core, "
        "with no project.yaml above it",
        "a symlink that is absolute or leads out of the delivery, adapters/ or refs/ fails the run",
        "a fresh venv; adapters declared as python run under its python -I",
        "an allow-listed environment (ALLOWED_ENV): no tokens, no agent socket, no index settings; a fresh "
        "HOME and TMPDIR in the run directory; the venv first on PATH",
        "every adapter call ends after adapter_timeout_s seconds (the project budgets, default 300)",
        "cwd is the copy of the delivery",
    ],
    "not_enforced": [
        "the project and the core stay on disk and readable at their absolute paths on this host: "
        "a delivery that computes such a path at run time passes",
        "the network and the rest of the filesystem are reachable",
    ],
}


class IsolationError(RuntimeError):
    """The isolated run could not be set up (the gate's exit 2, class harness)."""


# --- build -------------------------------------------------------------------

def _source(component, root: Path) -> str:
    """A relative local source is relative to the project root, not to the cwd."""
    src = component.source
    if "://" not in src and not Path(src).is_absolute() and (Path(root) / src).exists():
        return str(Path(root) / src)
    return src


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def delivery_hash(out: Path) -> str:
    """sha256 over every entry of OUT: relative path, kind, executable bit, content or link target."""
    out = Path(out)
    h = hashlib.sha256()
    for path in sorted(out.rglob("*"), key=lambda p: p.relative_to(out).as_posix()):
        rel = path.relative_to(out).as_posix()
        if path.is_symlink():
            h.update(f"link\0{rel}\0{os.readlink(path)}\n".encode())
        elif path.is_file():
            mode = "x" if path.stat().st_mode & stat.S_IXUSR else "-"
            h.update(f"file\0{rel}\0{mode}\0{_sha256(path.read_bytes())}\n".encode())
        elif path.is_dir():
            h.update(f"dir\0{rel}\n".encode())
    return "sha256:" + h.hexdigest()


def build(project, root: Path, out: Path) -> dict:
    """Materialise every component into OUT/<name>, with no .git; return the record."""
    from core import tree

    root, out = Path(root), Path(out)
    if out.exists() or out.is_symlink():
        tree._assert_safe_workdir(out)
        shutil.rmtree(out)
    out.mkdir(parents=True)
    components = {}
    for component in project.components:
        rec = tree.materialise(_source(component, root), component.sha,
                               str(root / component.patches), str(out / component.name))
        for git_dir in sorted((out / component.name).rglob(".git"), reverse=True):
            if git_dir.is_dir() and not git_dir.is_symlink():
                shutil.rmtree(git_dir)
            else:
                git_dir.unlink()
        components[component.name] = {"tree_hash": rec["tree_hash"], "tree_oid": rec["tree_oid"],
                                      "base_sha": rec["base_sha"], "patches": rec["patches"]}
    return {"out": str(out), "components": components, "delivery_hash": delivery_hash(out)}


# --- symlinks -------------------------------------------------------------------

def escaping_links(top: Path, label: str = "") -> list[str]:
    """Every symlink under TOP that is absolute or resolves outside TOP, named by its path.

    Copied as a symlink, such a link still reaches whatever it pointed at -- the
    project, the core -- from any copy of the tree; a link inside the tree is
    harmless and is copied as a link.
    """
    top = Path(top)
    real_top = top.resolve()
    out: list[str] = []
    if not top.is_dir():
        return out
    for path in sorted(top.rglob("*"), key=lambda p: p.relative_to(top).as_posix()):
        if not path.is_symlink():
            continue
        rel = (Path(label) / path.relative_to(top)).as_posix() if label else path.relative_to(top).as_posix()
        target = os.readlink(path)
        resolved = (path.parent / target).resolve()
        if os.path.isabs(target):
            out.append(f"{rel}: absolute symlink ({target}) -- a copy of the tree still reaches it")
        elif resolved != real_top and real_top not in resolved.parents:
            out.append(f"{rel}: symlink leads out of the tree ({target})")
    return out


# --- structure -----------------------------------------------------------------

def default_forbidden(root: Path) -> tuple[str, ...]:
    """The fixed markers plus the project directory's name and the project and core paths."""
    root = Path(root)
    extra = [root.resolve().name, str(root.resolve()), str(root.absolute()), str(CORE_ROOT)]
    out: list[str] = []
    for marker in (*MARKERS, *extra):
        if marker and marker not in out:
            out.append(marker)
    return tuple(out)


def _pattern(marker: str) -> re.Pattern:
    lead = r"(?<![A-Za-z0-9_.])" if marker[:1].isalnum() else ""
    return re.compile(lead + re.escape(marker), re.IGNORECASE)


# --- imports of the core -----------------------------------------------------------
#
# A delivered port must not import OUR core or the tools that build it. Every Python
# source of the delivery is PARSED (ast): an Import or ImportFrom whose top-level module
# is one of FORBIDDEN_MODULES -- bare, `as`, comma lists, dotted, inside a function or a
# try block -- is a hit, UNLESS the delivery itself provides a module or package of that
# name at the importing component's import root (the component directory, or its src/):
# then it is the port's OWN package, allowed, and recorded with the path it resolved to.
# A relative import is always the port's own. A text net catches what the parse cannot:
# importlib.import_module / __import__ with such a name, strings that run it (an argv
# with -m), entry points naming it (setup.py, setup.cfg, pyproject: `x = core.cli:main`),
# the same names in shell scripts, Makefiles and CMake files, and dependencies on them in
# pyproject.toml. A Python file that does not parse (Python 2, a template, a broken
# fixture) is LISTED with the parser's error and gets the whole text net; it is red only
# when the net finds a forbidden reference in it. A non-UTF-8 coding declaration is red:
# Python would read other text than the gate. Compiled Python is red (its imports cannot
# be read). An archive in the delivery (wheel, zip, egg, tar) is listed and its members
# are scanned one level deep, within MAX_ARCHIVE_* limits; a nested archive, or one past
# the limits or unreadable, is red as an unscanned archive.
#
# The limit: this resolution is static and approximate (namespace packages, sys.path
# manipulation, a module name computed at run time are not followed). delivery_isolated
# runs the port where OUR core is not importable, which shows the port does not need it;
# it does not show the port imports nothing by that name, and here, on this host, the
# core stays on disk: a computed path to it passes both gates. Only a run on a machine
# where the core was never present (the remote verification pass) proves that.
FORBIDDEN_MODULES = ("core", "amd", "flotilla", "hyperloom")
_MODS = "|".join(FORBIDDEN_MODULES)
_M = r"(?P<mod>" + _MODS + r")"
_DYNAMIC_IMPORT = re.compile(r"(?:import_module|__import__|run_module)\s*\(\s*(?:\w+\s*=\s*)?[rbuf]?['\"]"
                             + _M + r"(?:\.|['\"])")
_RUN_M = re.compile(r"(?<![\w.-])-m\s+" + _M + r"(?:\.|\s|$|['\"])")
_IMPORT_TEXT = re.compile(r"\bimport\s+(?:[\w.]+\s*(?:as\s+\w+\s*)?,\s*)*" + _M + r"\b")
_FROM_TEXT = re.compile(r"\bfrom\s+" + _M + r"(?:\.\w+)*\s+import\b")
# An entry point or script value: `name = core.cli:main` (setup.py, setup.cfg, pyproject).
_ENTRY_POINT = re.compile(r"=\s*['\"]?" + _M + r"(?:\.\w+)*\s*:\s*\w")
_DEPENDENCY = re.compile(r"['\"]" + _M + r"\s*(?:[<>=!~;\[]|['\"])")
_MODULE_PATH = re.compile(_M + r"(?:\.\w+)+")
_PY_SHEBANG = re.compile(rb"^#!.*\bpython")
_SOURCE_ENCODINGS = ("utf-8", "utf-8-sig", "ascii")
_ARCHIVE_SUFFIXES = (".whl", ".zip", ".egg", ".jar", ".tar", ".tgz", ".tbz2", ".txz", ".tar.gz", ".tar.bz2",
                     ".tar.xz")
MAX_ARCHIVE_MEMBERS = 10000
MAX_ARCHIVE_MEMBER_BYTES = 50 * 1024 * 1024
MAX_ARCHIVE_TOTAL_BYTES = 200 * 1024 * 1024


# Calls that import or run a module named by their first argument (or name=/mod_name=), read from
# a Python source's AST. A name computed at run time is beyond a static check: delivery_isolated,
# which runs the port where our core is absent, is the defence for that.
_DYNAMIC_CALLS = ("import_module", "__import__", "run_module")


def _called_name(func) -> str | None:
    import ast
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


def _is_python_name(name: str, head: bytes) -> bool:
    return name.lower().endswith((".py", ".pyw")) or bool(_PY_SHEBANG.match(head[:200]))


def _is_pyc(name: str, data: bytes) -> bool:
    # By name, and by content: a CPython pyc header (a magic number whose high byte is \r, then \r\n).
    return (name.lower().endswith((".pyc", ".pyo")) or "__pycache__" in name.split("/")
            or (len(data) >= 16 and data[1:4] == b"\r\r\n"))


def _is_archive(name: str, data: bytes) -> bool:
    """By name, by magic number, and by CONTENT whatever the name: a zip is read from its end, so
    a zipapp (a shebang, then a zip) under a .py name is an archive too (fix/deliver-scan-evasions)."""
    import io
    import tarfile
    import zipfile

    lower = name.lower()
    if (lower.endswith(_ARCHIVE_SUFFIXES) or data[:4] == b"PK\x03\x04" or data[:2] == b"\x1f\x8b"
            or data[:3] == b"BZh" or data[:6] == b"\xfd7zXZ\x00" or data[257:262] == b"ustar"):
        return True
    if zipfile.is_zipfile(io.BytesIO(data)):
        return True
    try:
        with tarfile.open(fileobj=io.BytesIO(data)) as tf:
            return tf.next() is not None
    except Exception:  # noqa: BLE001 - not a tar
        return False


def _text_items(text: str, name: str, *, python_parsed: bool) -> list[tuple[int, str, str]]:
    """(line, module, why) from the text net; a parsed Python file needs only the dynamic-import line."""
    items = []
    for lineno, line in enumerate(text.splitlines(), 1):
        # a parsed Python source has its dynamic imports read from the AST (_python_items); the
        # regex stays as a backstop for it too (an f-string or concatenation the AST check does not
        # fold), and is the whole net for other files and for Python that does not parse
        checks = [(_DYNAMIC_IMPORT, "imports it by name (importlib or __import__)")]
        if not python_parsed:
            checks += [(_RUN_M, "runs it"), (_IMPORT_TEXT, "imports it"), (_FROM_TEXT, "imports from it")]
        checks.append((_ENTRY_POINT, "names it as an entry point"))
        if name == "pyproject.toml":
            checks.append((_DEPENDENCY, "depends on it"))
        for pattern, why in checks:
            m = pattern.search(line)
            if m:
                items.append((lineno, m.group("mod"), why))
                break
    return items


# Cost bounds of the AST pass (review of r111): a Python file larger than MAX_PARSE_BYTES is not
# parsed (an 18 MB generated module cost 2.3 GB to parse); once the scan has spent
# PARSE_TIME_BOUND_SECONDS parsing, the files left are not parsed either. Such a file is LISTED
# (unparsable, with the reason) and gets the whole text net, as a file that does not parse.
MAX_PARSE_BYTES = 2 * 1024 * 1024
PARSE_TIME_BOUND_SECONDS = 120.0


def _python_items(rel: str, data: bytes, *, deadline: float | None = None
                  ) -> tuple[list[tuple[int, str | None, str]], str | None, object]:
    """(items, parser error or None, tree or None) for a Python source, parsed ONCE; a module
    None is always a hit. Past MAX_PARSE_BYTES or the deadline it is not parsed."""
    import ast
    import io
    import time
    import tokenize

    if len(data) > MAX_PARSE_BYTES:
        return [], f"larger than {MAX_PARSE_BYTES} bytes: not parsed (listed, text-scanned)", None
    if deadline is not None and time.monotonic() > deadline:
        return [], (f"the scan's parse time bound ({PARSE_TIME_BOUND_SECONDS:.0f} s) was reached: not parsed "
                    f"(listed, text-scanned)"), None

    try:
        encoding = tokenize.detect_encoding(io.BytesIO(data).readline)[0]
    except SyntaxError:
        return [(1, None, "its coding declaration cannot be read")], None, None
    if encoding not in _SOURCE_ENCODINGS:
        # Python honours the cookie; a gate reading UTF-8 would see other text than runs.
        return [(1, None, f"declares the source encoding {encoding!r}: only UTF-8 sources are delivered")], None, None
    try:
        tree = ast.parse(data, filename=rel)
    except SyntaxError as exc:
        return [], f"line {exc.lineno or 0}: {exc.msg}", None
    except ValueError as exc:
        return [], str(exc), None
    items = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, (str, bytes)):
            value = node.value if isinstance(node.value, str) else node.value.decode("latin-1")
            for pattern in (_RUN_M, _IMPORT_TEXT, _FROM_TEXT, _ENTRY_POINT):
                m = pattern.search(value)
                if m:
                    items.append((node.lineno, m.group("mod"), "a string that runs, imports or names it"))
                    break
            else:
                m = _MODULE_PATH.fullmatch(value.strip())
                if m:
                    items.append((node.lineno, m.group("mod"), "a string that names it"))
        elif isinstance(node, ast.Call):
            called = _called_name(node.func)
            if called in _DYNAMIC_CALLS:
                arg = node.args[0] if node.args else next(
                    (k.value for k in node.keywords if k.arg in ("name", "mod_name")), None)
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                    items.append((node.lineno, arg.value.strip(), f"{called}() names it"))
        elif isinstance(node, (ast.List, ast.Tuple)):
            elts = node.elts
            for a, b in zip(elts, elts[1:]):
                if (isinstance(a, ast.Constant) and a.value == "-m" and isinstance(b, ast.Constant)
                        and isinstance(b.value, str)):
                    items.append((node.lineno, b.value.strip(), "an argv that runs it with -m"))
        elif isinstance(node, ast.Import):
            for alias in node.names:
                items.append((node.lineno, alias.name, "imports it"))
        elif isinstance(node, ast.ImportFrom) and not node.level:  # a relative import is the port's own
            items.append((node.lineno, node.module or "", "imports from it"))
    return [i for i in items if i[1].split(".")[0] in FORBIDDEN_MODULES], None, tree


# A delivered file whose bytes equal a file of the core's own tree is a copy of the core,
# whatever its name or place: an own core/ package may not carry OUR modules. Files at or
# below this many bytes (an empty __init__.py, a one-line stub) are too common to tell.
COPY_FLOOR_BYTES = 512
# What is the core's own (its code, contracts, templates and playbooks); tests and docs hold
# captured third-party text a library may legitimately ship too.
CORE_OWN_PARTS = ("core", "amd", "bin", "contracts", "templates", "playbooks")
_CORE_HASHES: dict[str, str] | None = None


def _core_hashes() -> dict[str, str]:
    """sha256 -> relative path for every file of the core's own parts (CORE_OWN_PARTS) above
    COPY_FLOOR_BYTES (computed once; caches excluded)."""
    global _CORE_HASHES
    if _CORE_HASHES is None:
        out: dict[str, str] = {}
        paths = [p for part in CORE_OWN_PARTS for p in sorted((CORE_ROOT / part).rglob("*"))]
        for path in paths:
            rel = path.relative_to(CORE_ROOT)
            if path.is_symlink() or not path.is_file() or "__pycache__" in rel.parts:
                continue
            try:
                data = path.read_bytes()
            except OSError:
                continue
            if len(data) > COPY_FLOOR_BYTES:
                out.setdefault(hashlib.sha256(data).hexdigest(), rel.as_posix())
        _CORE_HASHES = out
    return _CORE_HASHES


_CORE_NORMAL: dict[str, str] | None = None


def _normal_form(data: bytes) -> str | None:
    """A Python source's normalised form: its AST dump, so comments, blank lines, spacing and
    quoting do not count. None for what does not parse."""
    import ast
    import warnings
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            return ast.dump(ast.parse(data))
    except (SyntaxError, ValueError):
        return None


def _core_normal_hashes() -> dict[str, str]:
    """sha256 of the normal form -> relative path, for the core's Python files in _core_hashes."""
    global _CORE_NORMAL
    if _CORE_NORMAL is None:
        out: dict[str, str] = {}
        for rel in _core_hashes().values():
            if not rel.endswith(".py"):
                continue
            try:
                form = _normal_form((CORE_ROOT / rel).read_bytes())
            except OSError:
                continue
            if form is not None and len(form) > COPY_FLOOR_BYTES:
                out.setdefault(hashlib.sha256(form.encode()).hexdigest(), rel)
        _CORE_NORMAL = out
    return _CORE_NORMAL


def _copy_of_core(data: bytes, tree=None) -> str | None:
    """How `data` copies a core file: "a byte-for-byte copy of the core's X", or, for Python
    already parsed (`tree`, never parsed again here), "a copy of the core's X in which only
    comments or whitespace differ". A REWRITTEN copy (renamed, reordered, split) is beyond a
    static check: delivery_isolated, run where our core is absent, is the defence."""
    import ast
    if len(data) <= COPY_FLOOR_BYTES:
        return None
    raw = _core_hashes().get(hashlib.sha256(data).hexdigest())
    if raw:
        return f"a byte-for-byte copy of the core's {raw}"
    if tree is None:
        return None
    form = ast.dump(tree)
    if len(form) <= COPY_FLOOR_BYTES:
        return None
    hit = _core_normal_hashes().get(hashlib.sha256(form.encode()).hexdigest())
    return f"a copy of the core's {hit} in which only comments or whitespace differ" if hit else None


def _regular_file(path: Path) -> bool:
    return path.is_file() and not path.is_symlink()


def _own_modules(roots: list[Path]) -> dict[str, str]:
    """FORBIDDEN_MODULES names the delivery provides itself at these import roots: name -> path.
    Only a regular package (name/__init__.py, a regular file) or a module (name.py) counts: a bare
    directory could be a namespace portion that the interpreter completes from elsewhere."""
    own = {}
    for root in roots:
        for name in FORBIDDEN_MODULES:
            if name in own:
                continue
            package, module = root / name, root / f"{name}.py"
            if _regular_file(module):
                own[name] = str(module)
            elif package.is_dir() and not package.is_symlink() and _regular_file(package / "__init__.py"):
                own[name] = str(package)
    return own


def _own_provides(resolved: str, dotted: str) -> bool:
    """Whether the own package at `resolved` provides the submodule `dotted` names (core.paths ->
    core/paths.py or core/paths/__init__.py). A name the package does not have is not its own."""
    parts = dotted.split(".")[1:]
    if not parts:
        return True
    base = Path(resolved)
    if base.is_file():
        return False  # a module has no submodules
    for i, part in enumerate(parts):
        here = base / part
        if _regular_file(here / "__init__.py"):
            base = here
            continue
        return i == len(parts) - 1 and _regular_file(base / f"{part}.py")
    return True


def _scan_file(rel: str, name: str, data: bytes, own: dict, result: dict) -> None:
    """Scan one file's bytes (a delivery file or an archive member) into `result`."""
    if _is_pyc(name, data):
        copied = _copy_of_core(data)
        if copied:
            result["hits"].append(f"{rel}: {copied}")
        result["hits"].append(f"{rel}: compiled Python: what it imports cannot be read from source")
        return
    text = data.decode("utf-8", errors="replace")
    items: list[tuple[int, str | None, str]] = []
    parsed = False
    tree = None
    if _is_python_name(name, data):
        items, error, tree = _python_items(rel, data, deadline=result.get("_deadline"))
        if error is None:
            parsed = True
        else:
            result["unparsable"].append({"file": rel, "error": error})
            if b"\x00" in data:
                # NUL bytes in a Python source: not a template or Python 2 file, a hiding place
                result["hits"].append(f"{rel}: a Python file with NUL bytes cannot be read as source: red, "
                                      f"not merely listed")
    copied = _copy_of_core(data, tree)
    if copied:
        result["hits"].append(f"{rel}: {copied}")
    if not parsed:
        text = re.sub(r"\\\r?\n", " ", text)  # a line continued with a backslash is one line to the net
    items += _text_items(text, Path(name).name, python_parsed=parsed)
    for line, dotted, why in items:
        module = dotted.split(".")[0] if dotted else None
        if module is not None and module in own and (
                _archive_provides(own[module], dotted) if isinstance(own[module], _ArchiveOwn)
                else _own_provides(own[module], dotted)):
            result["own"].append({"file": rel, "line": line, "module": dotted, "resolved": own[module]})
        else:
            shown = f" {module!r}" if module else ""
            result["hits"].append(f"{rel}:{line}:{shown} {why}: a delivered port must not use the core or "
                                  f"the tools that build it")


def _scan_archive(rel: str, path: Path, own: dict, result: dict) -> None:
    import tarfile
    import zipfile

    entry = {"file": rel, "members": 0, "status": "scanned"}
    result["archives"].append(entry)
    try:
        if zipfile.is_zipfile(path):
            with zipfile.ZipFile(path) as zf:
                infos = [i for i in zf.infolist() if not i.is_dir()]
                members = [(i.filename, i.file_size, (lambda i=i: zf.read(i))) for i in infos]
                inner_own = dict(own)
                inner_own.update(_archive_own({n for n, _, _ in members}))
                _scan_members(rel, members, inner_own, result, entry)
        elif tarfile.is_tarfile(path):
            with tarfile.open(path) as tf:
                infos = [m for m in tf.getmembers() if m.isfile()]
                members = [(m.name, m.size, (lambda m=m: tf.extractfile(m).read())) for m in infos]
                inner_own = dict(own)
                inner_own.update(_archive_own({n for n, _, _ in members}))
                _scan_members(rel, members, inner_own, result, entry)
        else:
            raise ValueError("not a zip or tar archive")
    except Exception as exc:  # noqa: BLE001 - an archive that cannot be read is not clean
        entry["status"] = "unreadable"
        result["hits"].append(f"{rel}: unscanned archive: it cannot be read ({type(exc).__name__})")


class _ArchiveOwn(str):
    """An own package inside an archive: shown as "(in the archive) <name>", and carrying the
    archive's member names so that the submodule rule applies as on disk."""
    names: frozenset = frozenset()


def _archive_own(names: set) -> dict:
    """Own packages inside an archive: a regular package member (name/__init__.py) or name.py."""
    out = {}
    for m in FORBIDDEN_MODULES:
        if f"{m}/__init__.py" in names or f"{m}.py" in names:
            own = _ArchiveOwn(f"(in the archive) {m}")
            own.names = frozenset(names)
            out[m] = own
    return out


def _archive_provides(own: "_ArchiveOwn", dotted: str) -> bool:
    """_own_provides for an archive's own package: core.paths needs core/paths.py or
    core/paths/__init__.py among the members (and every package on the way)."""
    parts = dotted.split(".")
    if len(parts) == 1:
        return True
    if f"{parts[0]}.py" in own.names and f"{parts[0]}/__init__.py" not in own.names:
        return False  # a module has no submodules
    for i in range(2, len(parts) + 1):
        path = "/".join(parts[:i])
        if f"{path}/__init__.py" in own.names:
            continue
        return i == len(parts) and f"{path}.py" in own.names
    return True


def _scan_members(rel: str, members: list, own: dict, result: dict, entry: dict) -> None:
    if len(members) > MAX_ARCHIVE_MEMBERS or sum(size for _, size, _ in members) > MAX_ARCHIVE_TOTAL_BYTES:
        entry["status"] = "past the limits"
        result["hits"].append(f"{rel}: unscanned archive: more than {MAX_ARCHIVE_MEMBERS} members or "
                              f"{MAX_ARCHIVE_TOTAL_BYTES} bytes")
        return
    for name, size, read in members:
        inner = f"{rel}!{name}"
        if size > MAX_ARCHIVE_MEMBER_BYTES:
            entry["status"] = "past the limits"
            result["hits"].append(f"{inner}: unscanned archive member: larger than {MAX_ARCHIVE_MEMBER_BYTES} bytes")
            continue
        data = read()
        entry["members"] += 1
        if _is_archive(name, data):
            result["hits"].append(f"{inner}: unscanned archive: an archive inside an archive is not opened")
            continue
        _scan_file(inner, name, data, own, result)


def scan_imports(out: Path) -> dict:
    """{hits, own, unparsable, archives} for the delivery OUT; empty hits means clean."""
    import time

    out = Path(out)
    result = {"hits": [], "own": [], "unparsable": [], "archives": [],
              "_deadline": time.monotonic() + PARSE_TIME_BOUND_SECONDS}
    owns: dict[str, dict] = {}
    for path in sorted(out.rglob("*"), key=lambda p: p.relative_to(out).as_posix()):
        if path.is_symlink() or not path.is_file():
            continue
        rel = path.relative_to(out).as_posix()
        component = rel.split("/")[0]
        if component not in owns:
            owns[component] = _own_modules([out / component, out / component / "src"])
        data = path.read_bytes()
        if _is_archive(path.name, data):
            _scan_archive(rel, path, owns[component], result)
            if path.name.lower().endswith(_ARCHIVE_SUFFIXES) and not _is_python_name(path.name, data):
                continue
            # an archive found by its content (a zipapp, a polyglot) is scanned as text as well
        _scan_file(rel, rel, data, owns[component], result)
    result.pop("_deadline", None)
    return result


def check_imports(out: Path) -> list[str]:
    """The hits of scan_imports: every use of FORBIDDEN_MODULES the delivery cannot satisfy itself."""
    return scan_imports(out)["hits"]


def check_structure(out: Path, forbidden: tuple[str, ...]) -> list[str]:
    """Every hit of a forbidden marker in OUT, as `<relpath>[:<line>]: ...`; empty means clean."""
    out = Path(out)
    patterns = [(m, _pattern(m)) for m in forbidden]
    hits: list[str] = list(escaping_links(out))
    for path in sorted(out.rglob("*"), key=lambda p: p.relative_to(out).as_posix()):
        rel = path.relative_to(out).as_posix()
        shown = rel + ("/" if path.is_dir() and not path.is_symlink() else "")
        for marker, pat in patterns:
            if pat.search(shown):
                hits.append(f"{rel}: forbidden marker {marker!r} in the path")
        if path.is_symlink():
            continue
        if not path.is_file():
            continue
        text = path.read_bytes().decode("utf-8", errors="replace")
        for lineno, line in enumerate(text.splitlines(), 1):
            for marker, pat in patterns:
                if pat.search(line):
                    hits.append(f"{rel}:{lineno}: forbidden marker {marker!r}")
    return hits + check_imports(out)


# --- isolation -----------------------------------------------------------------

def _clean_env(venv: Path, run_dir: Path | None = None) -> dict:
    """An allow-listed environment: locale, terminal, time zone and GPU masking from the caller,
    nothing else; a fresh HOME and TMPDIR inside the run directory; the venv first on PATH."""
    env = {k: os.environ[k] for k in ALLOWED_ENV if k in os.environ}
    env["VIRTUAL_ENV"] = str(venv)
    env["PATH"] = os.pathsep.join([str(venv / "bin"), "/usr/local/bin", "/usr/bin", "/bin"])
    env["PYTHONNOUSERSITE"] = "1"
    if run_dir is not None:
        env["HOME"] = str(run_dir / "home")
        env["TMPDIR"] = str(run_dir / "tmp")
    return env


# --- the sandbox ------------------------------------------------------------------
#
# The sandbox starts from an EMPTY root (bwrap's own tmpfs) and shows, read-only,
# only what a delivered port needs to run. Each entry is bound when it exists on
# the host, and says why it is there. Nothing from /run, /var, /home, /root, /mnt,
# /media or /srv is ever bound: their sockets (a container runtime's, the system
# bus) and other users' files do not exist inside. /tmp, /dev/shm, /dev and /proc
# are fresh. The run directory is the one writable bind.
SANDBOX_BINDS = (
    ("/usr", "programs, libraries and the interpreter the venv links to"),
    ("/bin", "the base commands (often a link into /usr)"),
    ("/sbin", "system commands some build tools call"),
    ("/lib", "shared libraries and the dynamic loader"),
    ("/lib64", "the 64-bit dynamic loader"),
    ("/lib32", "32-bit libraries, when present"),
    ("/etc/ld.so.cache", "the dynamic loader's cache"),
    ("/etc/ld.so.conf", "the dynamic loader's search path"),
    ("/etc/ld.so.conf.d", "the dynamic loader's search path (fragments)"),
    ("/etc/passwd", "a name for the uid the run has"),
    ("/etc/group", "names for its groups"),
    ("/etc/nsswitch.conf", "how those names are looked up"),
    ("/etc/alternatives", "the targets of /usr/bin links such as python3 or cc"),
    ("/etc/OpenCL", "OpenCL ICD files, when present"),
    ("/etc/vulkan", "Vulkan ICD files, when present"),
)
# Never bound, whatever an extra bind asks for.
NEVER_BOUND = ("/run", "/var", "/home", "/root", "/mnt", "/media", "/srv", "/dev/shm", "/proc", "/sys")
# What a GPU-approved isolated run may be given beyond that, and only from the target layer
# (gpu_binds): the compute device and render nodes, and the sysfs the GPU runtime reads, read-only.
# Everything else of /dev stays bwrap's private one and everything else of /sys absent.
DEVICE_NODE_RE = re.compile(r"/dev/kfd|/dev/dri/renderD(12[89]|1[3-9][0-9]|2[0-4][0-9]|25[0-5])")
SYS_RO_ALLOWED = ("/sys/module/amdgpu", "/sys/devices/virtual/kfd", "/sys/devices/system/cpu",
                  "/sys/devices/system/node", "/sys/dev/char")
SYS_RO_PCI_RE = re.compile(r"/sys/devices/pci[0-9a-f]{4}:[0-9a-f]{2}")
PEER_PCI_RE = re.compile(r"[0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-7]")
# The host's OTHER GPUs (peers): the KFD driver attaches every GPU to a process, so the run gets
# their render nodes beside the card's (amd/delivery_device.py) and the runtime is masked to the
# card by its UUID -- cooperative: a jailed program that drops the mask can open a peer.
#   "named"  (option D, the default): a peer is bound only when the person's series for the
#            target names it by PCI address (core.loop.gpu_series approve --peers); a host peer
#            the newest live series does not name refuses the run (exit 2, nothing run), and a
#            bare --gpu-approved with no series covers no peer.
#   "masked" (option A): the peers are bound under any GPU approval, masked only.
# The owner's answer decides; only this value flips.
PEER_POLICY = "named"
# bwrap is taken from these fixed paths only, never from PATH (which a project can steer).
BWRAP_PATHS_DEFAULT = ("/usr/bin/bwrap", "/bin/bwrap")
BWRAP_PATHS = BWRAP_PATHS_DEFAULT
SANDBOX_CHOICES = ("required", "auto", "off")


def _bwrap_path() -> str | None:
    for path in BWRAP_PATHS:
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    return None


def _ro_binds(extra_ro=()) -> list[str]:
    """The read-only sources, as they exist: SANDBOX_BINDS, the interpreter's prefix, `extra_ro`."""
    out = [path for path, _ in SANDBOX_BINDS if os.path.lexists(path)]
    base = os.path.realpath(sys.base_prefix)
    if not any(base == p or base.startswith(p.rstrip("/") + "/") for p in out):
        out.append(base)  # an interpreter outside /usr must stay visible
    for path in extra_ro:
        path = os.path.normpath(str(path))
        if not os.path.isabs(path) or path == "/" or any(path == n or path.startswith(n + "/") for n in NEVER_BOUND):
            raise IsolationError(f"refusing to bind {path!r} into the sandbox: only toolchain paths outside "
                                 f"{', '.join(NEVER_BOUND)} may be added")
        out.append(path)
    return out


def sandbox_command() -> list[str] | None:
    """[bwrap] when an unprivileged sandbox works on this host, else None.

    Detected, never assumed: bwrap from BWRAP_PATHS, and a trial run of the very
    sandbox the adapters get (an empty root with SANDBOX_BINDS) that must exit 0."""
    bwrap = _bwrap_path()
    if bwrap is None:
        return None
    probe_dir = Path(tempfile.mkdtemp(prefix="sandbox-probe-"))
    try:
        argv = _sandbox_prefix([bwrap], probe_dir, probe_dir) + ["/bin/sh", "-c", "exit 0"]
        proc = subprocess.run(argv, capture_output=True, timeout=SANDBOX_PROBE_TIMEOUT, env={"PATH": "/usr/bin:/bin"})
    except (OSError, subprocess.SubprocessError, IsolationError):
        return None
    finally:
        shutil.rmtree(probe_dir, ignore_errors=True)
    return [bwrap] if proc.returncode == 0 else None


def bwrap_identity(bwrap: list[str]) -> dict:
    """What the artifact records of the bwrap that ran: its resolved path and sha256."""
    path = os.path.realpath(bwrap[0])
    return {"path": path, "sha256": "sha256:" + _sha256(Path(path).read_bytes())}


def _device_form(devices=(), sys_ro=()) -> tuple[list[str], list[str]]:
    """The device nodes and sysfs paths as given, each checked against DEVICE_NODE_RE and
    SYS_RO_ALLOWED / SYS_RO_PCI_RE by its exact spelling (no `..`, no trailing slash); IsolationError
    names the first one that is not allowed."""
    nodes, sys_paths = [str(n) for n in devices], [str(p) for p in sys_ro]
    for node in nodes:
        if not DEVICE_NODE_RE.fullmatch(node):
            raise IsolationError(f"refusing to bind device {node!r}: only /dev/kfd and /dev/dri/renderD<n> "
                                 f"may be given to the isolated run")
    for path in sys_paths:
        if path not in SYS_RO_ALLOWED and not SYS_RO_PCI_RE.fullmatch(path):
            raise IsolationError(f"refusing to bind {path!r}: only {', '.join(SYS_RO_ALLOWED)} and a "
                                 f"/sys/devices/pci<domain>:<bus> root may be given, read-only")
    if len(set(nodes)) != len(nodes) or len(set(sys_paths)) != len(sys_paths):
        raise IsolationError("refusing a device or sysfs bind named twice")
    return nodes, sys_paths


def _sandbox_prefix(bwrap: list[str], run_dir: Path, delivery: Path, *, extra_ro=(), devices=(), ro_dirs=(),
                    hide=(), sys_ro=()) -> list[str]:
    """`ro_dirs` are bound read-only after the private /tmp is made (a project under /tmp stays
    visible) and before the writable `run_dir`, which may lie inside one of them; `hide` are
    paths of the private /proc covered by an empty tmpfs (the build jail hides /proc/bus);
    `devices` and `sys_ro` are what gpu_binds returned (their form is checked here again)."""
    nodes, sys_paths = _device_form(devices, sys_ro)
    argv = [*bwrap, "--die-with-parent", "--new-session", "--unshare-net", "--unshare-ipc", "--unshare-pid",
            "--unshare-uts"]
    for path in _ro_binds(extra_ro):
        argv += ["--ro-bind", path, path]
    argv += ["--dev", "/dev"]
    for node in nodes:  # only for a run that touches the device, exactly the nodes it is given
        argv += ["--dev-bind", node, node]
    for path in sys_paths:
        argv += ["--ro-bind", path, path]
    argv += ["--proc", "/proc"]
    for path in hide:
        argv += ["--tmpfs", str(path)]
    argv += ["--tmpfs", "/tmp", "--tmpfs", "/dev/shm"]
    for path in ro_dirs:
        argv += ["--ro-bind", str(path), str(path)]
    argv += ["--bind", str(run_dir), str(run_dir), "--chdir", str(delivery), "--"]
    return argv


def sandbox_choice(project) -> str:
    """The human's setting (project.yaml `delivery`): required (the default), auto or off.

    require_sandbox (default true): a missing or unusable sandbox is exit 2, never a
    fallback. sandbox: false (allowed only with require_sandbox false) runs path-only."""
    settings = getattr(project, "delivery", None) or {}
    required = settings.get("require_sandbox", True)
    use = settings.get("sandbox", True)
    if required and not use:
        raise IsolationError("project.yaml delivery: sandbox false contradicts require_sandbox true")
    if required:
        return "required"
    return "auto" if use else "off"


def _isolation(mode: str, bound: list[str], bwrap: list[str] | None) -> dict:
    record = {"mode": mode, "enforced": list(ISOLATION["enforced"]), "not_enforced": [], "bound": list(bound)}
    if mode == "sandboxed":
        record["bwrap"] = bwrap_identity(bwrap)
        record["enforced"] += [
            "the adapters run in a bwrap sandbox built from an empty root: only SANDBOX_BINDS are visible, "
            "read-only; the project, the core, every home, /run and /var do not exist there; /tmp, /dev/shm, "
            "/dev and /proc are private; the network is not shared",
        ]
        record["not_enforced"] = [
            "GPU device access under the sandbox is unverified: no device node is bound in this check",
            "what the read-only system directories hold is readable",
        ]
    else:
        record["not_enforced"] = list(ISOLATION["not_enforced"])
    return record


def gpu_binds(target: str, targets_dir: Path | None = None, *, lookup=None) -> dict:
    """What a GPU-approved isolated run binds, from the target layer only:
    {"extra_ro": the ROCm tree (provider build_toolchain), "devices", "sys_ro", "uuid" (provider
    delivery_device, for TARGET's one card), "peers"}.

    The providers are resolved under the core root (core.providers), never from the project or
    the cwd. A provider absent, raising, or returning nothing usable, a node that is not a
    character device on this host, a sysfs path that is not a directory: IsolationError, and
    nothing is run (the gate's exit 2)."""
    from core.providers import provider
    lookup = provider if lookup is None else lookup
    try:
        toolchain_fn, device_fn = lookup("build_toolchain"), lookup("delivery_device")
    except Exception as exc:  # noqa: BLE001 - a provider that cannot load is no provider
        raise IsolationError(f"the target layer's providers cannot be loaded ({type(exc).__name__})") from None
    missing = [n for n, fn in (("build_toolchain", toolchain_fn), ("delivery_device", device_fn)) if fn is None]
    if missing:
        raise IsolationError(f"a GPU-approved isolated run needs the target layer's {', '.join(missing)} "
                             f"provider (contracts/gates.yaml): absent, nothing run")
    try:
        toolchain = toolchain_fn()
        device = device_fn(target, targets_dir=targets_dir)
    except Exception as exc:  # noqa: BLE001 - the target layer's refusal, named
        raise IsolationError(f"the target layer cannot name the card's binds for {target}: "
                             f"{type(exc).__name__}: {str(exc)[:500]}") from None
    if not isinstance(toolchain, dict) or not isinstance(device, dict):
        raise IsolationError("the target layer returned no bind description")
    extra_ro = toolchain.get("binds")
    devices, sys_ro, uuid = device.get("devices"), device.get("sys_ro"), device.get("uuid")
    if not (isinstance(extra_ro, list) and extra_ro and all(isinstance(p, str) for p in extra_ro)):
        raise IsolationError("the target layer names no ROCm tree to bind (build_toolchain binds empty)")
    if not (isinstance(devices, list) and isinstance(sys_ro, list) and "/dev/kfd" in devices
            and any(str(d).startswith("/dev/dri/") for d in devices)):
        raise IsolationError("the target layer names no device nodes for the card (/dev/kfd and a render node)")
    if not (isinstance(uuid, str) and uuid and re.fullmatch(r"[A-Za-z0-9-]+", uuid)):
        raise IsolationError("the target layer names no card UUID to mask the run to")
    nodes, sys_paths = _device_form(devices, sys_ro)
    for node in nodes:
        try:
            mode = os.lstat(node).st_mode
        except OSError:
            mode = 0
        if not stat.S_ISCHR(mode):
            raise IsolationError(f"refusing to bind {node}: not a character device on this host")
    for path in sys_paths:
        try:
            mode = os.lstat(path).st_mode
        except OSError:
            mode = 0
        if not stat.S_ISDIR(mode):
            raise IsolationError(f"refusing to bind {path}: not a directory on this host")
    _ro_binds(extra_ro)  # the toolchain's own refusals (nothing under NEVER_BOUND), before anything runs
    peers, peer_pci = device.get("peers") or [], device.get("peer_pci") or []
    renders = [n for n in nodes if n.startswith("/dev/dri/")]
    if not (isinstance(peers, list) and isinstance(peer_pci, list)
            and all(isinstance(p, str) and PEER_PCI_RE.fullmatch(p) for p in peer_pci)
            and peers == renders[1:] and len(peer_pci) == len(peers)):
        raise IsolationError("the target layer does not name each peer render node it binds by one PCI address "
                             "(peers, peer_pci)")
    return {"extra_ro": list(extra_ro), "devices": nodes, "sys_ro": sys_paths, "uuid": uuid,
            "peers": list(peers), "peer_pci": list(peer_pci)}


def peers_refusal(root: Path, gate_id: str, target: str, binds: dict, *, policy: str | None = None,
                  now=None) -> str | None:
    """Why the run may not see the host's peers (PEER_POLICY "named"), or None. The peers are the
    ones the target layer read on this host (binds["peer_pci"]); they must all be named by the
    newest live series for TARGET on this card that lists GATE_ID (core.loop.gpu_series.approved_peers).
    The refusal names the command that approves them."""
    from core.loop import gpu_series as S
    policy = PEER_POLICY if policy is None else policy
    host = list(binds.get("peer_pci") or [])
    if policy == "masked" or not host:
        return None
    if policy != "named":
        return f"PEER_POLICY {policy!r} is neither named nor masked: no peer is bound"
    approved, why = S.approved_peers(root, target=target, device_uuid=binds.get("uuid"), gate_id=gate_id, now=now)
    missing = [p for p in host if p not in approved]
    if not missing:
        return None
    newest = S.latest(root, target)
    gates = ",".join(newest.gates) if newest is not None else "<the gates the controller's stop names>"
    said = why or "the newest series names " + (", ".join(approved) or "no peer")
    return (f"this host's KFD attaches GPU(s) {', '.join(missing)} beside the card {binds.get('uuid')}, and the run "
            f"needs their render nodes; no live series names them ({said}). "
            f"To let the run see them (masked to the card by its UUID, cooperative), the person approves a series "
            f"naming them: python3.10 -I {CORE_ROOT / 'bin' / 'aec'} core.loop.gpu_series approve --target {target} "
            f"--gates {gates} --device-uuid {binds.get('uuid')} --peers {','.join(host)} --decided-by <name>")



def _command(argv: tuple[str, ...], root: Path, run_dir: Path, python: Path) -> list[str]:
    """The declared argv, run from RUN_DIR: python -> the venv's `python -I`, adapters/ -> the copy."""
    adapters = (Path(root) / "adapters").resolve()
    out: list[str] = []
    for i, arg in enumerate(argv):
        if i == 0 and _PYTHON.match(Path(arg).name):
            # -B and the cache prefix hold under -I: no bytecode of the copy is read or written
            # (r157's return); the prefix is inside the run directory the sandbox binds.
            out += [str(python), "-I", "-B", "-X", f"pycache_prefix={run_dir / 'pycache'}"]
            continue
        candidate = (Path(root) / arg).resolve() if not Path(arg).is_absolute() else Path(arg).resolve()
        if candidate.exists() and (candidate == adapters or adapters in candidate.parents):
            out.append(str(run_dir / "adapters" / candidate.relative_to(adapters)))
        else:
            out.append(arg)
    return out


def _guard_outside(run_dir: Path, root: Path) -> None:
    resolved = Path(run_dir).resolve()
    for label, guarded in (("the project", Path(root).resolve()), ("the core", CORE_ROOT)):
        if resolved == guarded or guarded in resolved.parents:
            raise IsolationError(f"the isolated run directory {resolved} is inside {label}")
    for parent in (resolved, *resolved.parents):
        if (parent / PROJECT_FILE).exists():
            raise IsolationError(f"the isolated run directory {resolved} has a {PROJECT_FILE} above it "
                                 f"({parent}): it would still be inside a project")


def run_delivery(out: Path, project, target: str, *, root: Path, run_dir: Path,
                 timeout: float | None = None, sandbox: str = "auto", extra_ro=(), devices=(), sys_ro=(),
                 mask: str | None = None) -> dict:
    """Copy OUT, adapters/ and refs/ into RUN_DIR, make a venv there, install, test, measure, judge.

    sandbox: "required" (no usable sandbox is an IsolationError: the gate's exit 2),
    "auto" (path-only when none is usable) or "off" (path-only). extra_ro, devices, sys_ro
    and mask are what the target layer names (gpu_binds): a toolchain to bind read-only,
    device nodes and read-only sysfs for a run that touches the device, and the one card's
    UUID the run is masked to (ROCR_VISIBLE_DEVICES). Device binds need the sandbox.
    """
    from core import adapters as ad

    root, run_dir = Path(root), Path(run_dir)
    if sandbox not in SANDBOX_CHOICES:
        raise IsolationError(f"sandbox must be one of {SANDBOX_CHOICES}, not {sandbox!r}")
    timeout = adapter_timeout(root) if timeout is None else timeout
    bwrap = sandbox_command() if sandbox != "off" else None
    if sandbox == "required" and bwrap is None:
        where = _bwrap_path()
        raise IsolationError(f"the sandbox is required (project.yaml delivery.require_sandbox) and is not usable "
                             f"here: {'no bwrap at ' + ', '.join(BWRAP_PATHS) if where is None else where + ' fails its trial run (user namespaces?)'}")
    if (devices or sys_ro) and bwrap is None:
        raise IsolationError("the card's device nodes are bound only inside the sandbox, and none is in use")
    _device_form(devices, sys_ro)
    bound = _ro_binds(extra_ro) if bwrap else []
    isolation = _isolation("sandboxed" if bwrap else "path-only", bound, bwrap)
    if devices:
        isolation["devices"], isolation["sys_ro"], isolation["mask"] = list(map(str, devices)), list(sys_ro), mask
        isolation["not_enforced"] = [
            "the GPU device nodes in `devices` are bound (the person's GPU approval); the run is masked to "
            "the card `mask` by ROCR_VISIBLE_DEVICES; a node of another GPU the KFD driver attaches to every "
            "process is bound unselected, since no unprivileged sandbox can hide it",
            "the read-only sysfs in `sys_ro` and the read-only system directories are readable",
        ]
    record = {"run_dir": str(run_dir), "target": target, "isolation": isolation, "adapter_timeout_s": timeout}
    links = (escaping_links(out) + escaping_links(root / "adapters", "adapters")
             + escaping_links(root / "refs", "refs"))
    if links:
        record.update(status="fail", problems=[f"symlink out of the tree it is copied with: {p}" for p in links])
        return record
    if run_dir.exists():
        shutil.rmtree(run_dir)
    run_dir.mkdir(parents=True)
    delivery = run_dir / "delivery"
    shutil.copytree(out, delivery, symlinks=True)
    if (root / "adapters").is_dir():
        # Bytecode is not copied: the isolated run re-derives its own (and reads none of the project's).
        shutil.copytree(root / "adapters", run_dir / "adapters", symlinks=True,
                        ignore=shutil.ignore_patterns("__pycache__"))
    refs = run_dir / "refs"
    if (root / "refs").is_dir():
        shutil.copytree(root / "refs", refs, symlinks=True)
    else:
        refs.mkdir()
    results = run_dir / "results"
    results.mkdir()
    (run_dir / "home").mkdir()
    (run_dir / "tmp").mkdir()

    venv = run_dir / "venv"
    proc = subprocess.run([sys.executable, "-I", "-m", "venv", str(venv)], capture_output=True, text=True,
                          env=_clean_env(venv), cwd=run_dir, timeout=VENV_TIMEOUT)
    python = venv / "bin" / "python"
    if proc.returncode != 0 or not python.exists():
        raise IsolationError(f"venv creation failed (exit {proc.returncode}): {proc.stderr.strip()[-2000:]}")
    env = _clean_env(venv, run_dir)
    if devices:
        held = env.get("ROCR_VISIBLE_DEVICES")
        if not mask or (held is not None and held != mask):
            raise IsolationError(f"the device run is masked to its one card: the caller's mask {held!r} is not "
                                 f"the card {mask!r}" if mask else "a device run needs the card to mask it to")
        env["ROCR_VISIBLE_DEVICES"] = mask
    prefix = _sandbox_prefix(bwrap, run_dir, delivery, extra_ro=extra_ro, devices=devices,
                             sys_ro=sys_ro) if bwrap else []

    # {tree:<component>}, as every gate hands it (the contract's one way in, the toy walk's wall 6):
    # each component inside the delivery copy, which the sandbox binds.
    trees = {c.name: str(delivery / c.name) for c in project.components}

    def command(name: str) -> list[str]:
        if name not in project.adapters:
            raise ad.AdapterError(f"the project declares no adapter {name!r}", adapter=name)
        return [*prefix, *_command(project.adapters[name], root, run_dir, python)]

    problems: list[str] = []
    try:
        ad.run(project, "build", ["install", "--prefix", str(venv), "--target", target], out=None,
               schema=None, root=delivery, timeout=timeout, env=env, command=command("build"), trees=trees)
    except ad.AdapterError as exc:
        if exc.payload.get("placeholder"):
            raise  # the core could not hand the adapter its tree: harness (the gate's record), never port
        where = keep_output(root, f"delivery_isolated__{target}.build", exc.payload.get("stderr", ""))
        problems.append(f"the delivery does not install on its own: {exc} (adapter output: {where})")
        record.update(status="fail", problems=problems)
        return record

    test_doc = ad.run(project, "test_runner", ["--target", target], out=results / "test_run.json",
                      schema=ad.TEST_RUN, root=delivery, timeout=timeout, env=env, command=command("test_runner"),
                      trees=trees)
    record["tests"] = test_doc
    verdict = ad.judge(ad.TEST_RUN, test_doc)
    problems += [f"tests: {p}" for p in verdict.problems]
    for t in test_doc["tests"]:
        if t["outcome"] in ("failed", "error") and t["message"]:
            problems.append(f"tests: {t['id']}: {t['message'][-1000:]}")

    measured = _measured(ad, project, ["run", "--target", target], results / "measured.json",
                         delivery, timeout, env, command("reference"), trees)
    # The core judges, never the adapter: core.reference.judge reads refs/expected.json frozen at
    # the project's HEAD (the copied refs/ are the adapter's inputs, never the judge's), as the
    # reference gate does. The adapter's `reference compare` is not called.
    from core import reference
    decision = reference.judge(root, measured)
    record["reference"] = {**decision.fields, "problems": list(decision.problems)}
    problems += [f"reference: {p}" for p in decision.problems]
    if not decision.green and "metrics" not in decision.fields:
        # The frozen expectations themselves could not be read: no measurement is judged, and no
        # patch fixes that -- class env, as the reference gate's.
        record["class"] = "env"
    record.update(status="pass" if not problems else "fail", problems=problems)
    return record


def _measured(ad, project, args, out_file: Path, cwd, timeout, env, command, trees=None) -> dict:
    """`reference run` writes what it measured (reference_measured.v1): run it, require and read
    the file. A missing, unreadable or wrongly shaped document is the adapter breaking its
    contract (AdapterError, the gate's exit 2), never a measurement."""
    out_file.unlink(missing_ok=True)  # a stale result is never this run's
    ad.run(project, "reference", [*args, "--out", str(out_file)], out=None, schema=None,
           root=cwd, timeout=timeout, env=env, command=command, trees=trees)
    if not out_file.is_file():
        raise ad.AdapterError(f"adapter 'reference' run exited 0 but wrote no result at {out_file}",
                              adapter="reference")
    from core import reference
    try:
        doc = ad.loads(out_file.read_text(encoding="utf-8", errors="replace"))
    except ValueError as exc:
        raise ad.AdapterError(f"reference run wrote a document that is not JSON: {exc}",
                              adapter="reference") from None
    shape = reference._schema_problems(doc, reference.MEASURED)
    if shape:
        raise ad.AdapterError("reference run wrote a document that is not reference_measured.v1 "
                              "(measured values only; a reference or tolerance is never the adapter's): "
                              + "; ".join(shape), adapter="reference")
    return doc


def keep_output(root: Path, name: str, data: str) -> str:
    """Keep an adapter's raw output in the project's 0600 work/logs/<name>.log (core.tree's
    helpers) and return where; it never goes into tracked evidence."""
    from core import tree

    target = tree._log_target(Path(root) / "work" / "delivery")
    if isinstance(target, str):
        return f"not kept: {target}"
    work, _ = target
    try:
        return str(tree._keep_log(work, f"{name}.log", data or ""))
    except OSError as exc:
        return f"not kept: {exc.strerror or type(exc).__name__}"


def check_isolated(out: Path, project, target: str, *, root: Path | None = None,
                   timeout: float | None = None, sandbox: str = "auto", extra_ro=(), devices=(), sys_ro=(),
                   mask: str | None = None) -> dict:
    """run_delivery from a fresh directory outside the project and the core; class port on failure."""
    from core.paths import project_root

    root = project_root() if root is None else Path(root)
    fresh = Path(tempfile.mkdtemp(prefix="delivery-isolated-"))
    try:
        _guard_outside(fresh, root)
        record = run_delivery(out, project, target, root=root, run_dir=fresh / "run", timeout=timeout,
                              sandbox=sandbox, extra_ro=extra_ro, devices=devices, sys_ro=sys_ro, mask=mask)
    finally:
        shutil.rmtree(fresh, ignore_errors=True)
    record["class"] = "none" if record["status"] == "pass" else record.get("class", "port")
    return record


# --- the gate ------------------------------------------------------------------

def _context(root: Path, gate: str, target: str, targets_dir: Path | None) -> dict:
    from core.pins import pins_hash
    from core.project import load_project
    from core.tree import project_recipe_hash

    if gate not in GATES:
        raise ValueError(f"{MODULE} evaluates {', '.join(GATES)}, not {gate!r}")
    project = load_project(root, targets_dir=targets_dir)
    declared = {g.id: g.scope for g in project.gates()}
    if declared.get(gate) != GATES[gate]:
        raise ValueError(f"gate {gate!r} is not declared in {root / PROJECT_FILE} with scope "
                         f"{GATES[gate]} (declared: {declared.get(gate)})")
    if GATES[gate] == COMMON and target != COMMON:
        raise ValueError(f"{gate} is a common gate: its target is {COMMON!r}, not {target!r}")
    if GATES[gate] != COMMON and target not in project.targets:
        raise ValueError(f"target {target!r} is not listed in {root / PROJECT_FILE} "
                         f"(targets: {', '.join(project.targets)})")
    return {"root": root, "project": project, "gate": gate, "target": target, "targets_dir": targets_dir,
            "pins_hash": pins_hash(root), "recipe_hash": project_recipe_hash(project, root)}


def _artifact(ctx: dict, *, cls: str, status: str, payload: dict, input_hashes=()) -> dict:
    from core.evidence.write import build_artifact
    return build_artifact(gate=ctx["gate"], target=ctx["target"], block=ctx["gate"], cls=cls,
                          status=status, pins_hash=ctx["pins_hash"], recipe_hash=ctx["recipe_hash"],
                          input_hashes=list(input_hashes), payload=payload)


def _evaluate(ctx: dict) -> tuple[int, dict]:
    from core import adapters, frozen

    root = ctx["root"]
    try:
        frozen.gate_preamble(root, gate=ctx["gate"], target=ctx["target"], targets_dir=ctx["targets_dir"])
    except frozen.FrozenError as exc:
        return exc.exit_code, frozen.env_artifact(exc, target=ctx["target"], block=ctx["gate"],
                                                  pins_hash=ctx["pins_hash"], recipe_hash=ctx["recipe_hash"])
    # A handoff over PROVISIONAL answers is the same mistake as a freeze over them: the person
    # confirms each first. Nothing is built.
    from core import scope
    try:
        proposed = scope.provisional(root)
    except scope.ScopeError as exc:
        proposed = [f"(scope.yaml cannot be read: {exc})"]
    if proposed:
        return 1, _artifact(ctx, cls="hitl", status="escalated",
                            payload={"reason_code": "provisional_scope",
                                     "problems": [f"PROVISIONAL: {p} -- proposed, not confirmed by the person"
                                                  for p in proposed]})
    try:
        rec = build(ctx["project"], root, root / "work" / "delivery" / ctx["target"])
        payload = {"delivery_hash": rec["delivery_hash"], "components": rec["components"]}
        isolated_cls = None  # delivery_isolated's own class for a fail: env when the freeze cannot be read
        if ctx["gate"] == "delivery_structure":
            problems = check_structure(Path(rec["out"]), default_forbidden(root))
            status = "pass" if not problems else "fail"
            scan = scan_imports(Path(rec["out"]))
            # What the import scan allowed or could not parse: the port's own packages (with the
            # path each resolved to), unparsable files, archives scanned.
            payload["imports"] = {k: scan[k] for k in ("own", "unparsable", "archives")}
        else:
            # The card only under the person's GPU approval, never under --cpu-only; without it
            # nothing of the device is bound, as before.
            binds = {}
            if ctx.get("gpu_approved") is True and not ctx.get("cpu_only"):
                binds = gpu_binds(ctx["target"], ctx["targets_dir"])
                refusal = peers_refusal(root, ctx["gate"], ctx["target"], binds)
                if refusal:
                    raise IsolationError(refusal)
            res = check_isolated(Path(rec["out"]), ctx["project"], ctx["target"], root=root,
                                 sandbox=sandbox_choice(ctx["project"]), extra_ro=binds.get("extra_ro", ()),
                                 devices=binds.get("devices", ()), sys_ro=binds.get("sys_ro", ()),
                                 mask=binds.get("uuid"))
            problems, status = res["problems"], res["status"]
            isolated_cls = res.get("class")
            # isolation is "sandboxed" or "path-only": the verdict renders a path-only cell
            # not_verified, never pass.
            payload.update(run_dir=res["run_dir"], isolation=res["isolation"]["mode"],
                           isolation_detail=res["isolation"], adapter_timeout_s=res["adapter_timeout_s"],
                           reference_judged_by=REFERENCE_JUDGED_BY, tests=res.get("tests"),
                           reference=res.get("reference"))
        payload["problems"] = problems
        cls = "none" if status == "pass" else ("env" if isolated_cls == "env" else "port")
        return (0 if status == "pass" else 1), _artifact(ctx, cls=cls, status=status, payload=payload,
                                                          input_hashes=[rec["delivery_hash"]])
    except adapters.AdapterError as exc:
        # The adapter's stderr stays out of the tracked evidence: it is kept in work/logs.
        where = keep_output(root, f"{ctx['gate']}__{ctx['target']}.adapter", exc.payload.get("stderr", ""))
        return 2, _artifact(ctx, cls="harness", status="fail",
                            payload={"reason": str(exc), "adapter": exc.payload.get("adapter"),
                                     "returncode": exc.payload.get("returncode"), "output": where})
    except IsolationError as exc:
        # The core's own message, with no input value in it: a missing sandbox, a refused bind.
        return 2, _artifact(ctx, cls="harness", status="fail",
                            payload={"reason": f"the isolated run cannot be set up: {exc}"})
    except Exception as exc:  # noqa: BLE001 - an unexpected error still leaves its record
        import traceback
        where = keep_output(root, f"{ctx['gate']}__{ctx['target']}.error", traceback.format_exc())
        return 2, _artifact(ctx, cls="harness", status="fail",
                            payload={"reason": f"the gate failed: {type(exc).__name__}", "output": where})


def gate(root: Path, gate_id: str, target: str, *, targets_dir: Path | None = None, gpu_approved: bool = False,
         cpu_only: bool = False) -> tuple[int, Path | None]:
    """Run one delivery gate. Returns (exit code, artifact path or None). gpu_approved (and not
    cpu_only) gives delivery_isolated the card's binds (gpu_binds)."""
    from core.evidence.write import write_evidence

    root = Path(root)
    try:
        ctx = _context(root, gate_id, target, targets_dir)
        ctx.update(gpu_approved=gpu_approved is True, cpu_only=bool(cpu_only))
    except Exception as exc:  # noqa: BLE001 - no artifact can be tied to the project
        print(f"{MODULE}: cannot evaluate, nothing written: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2, None
    code, art = _evaluate(ctx)
    try:
        path = write_evidence(art, f"{gate_id}__{target}", root / "evidence",
                              targets=frozenset(ctx["project"].targets))
    except Exception as exc:  # noqa: BLE001 - the record is lost: say so, never a verdict
        print(f"{MODULE}: the artifact could not be written ({type(exc).__name__}: {exc}); "
              f"exit 2, nothing claimed", file=sys.stderr)
        return 2, None
    if code != 0:
        for problem in art.get("payload", {}).get("problems", []) or [art.get("payload", {}).get("reason", "")]:
            print(f"  {problem}", file=sys.stderr)
    return code, path


def main(argv: list[str]) -> int:
    from core import frozen
    parser = frozen.gate_parser(f"python3.10 -m {MODULE}",
                                description="the delivery gates: delivery_structure, delivery_isolated")
    try:
        # --gpu-approved and --cpu-only are recorded (payload.run) and honoured: the card's binds
        # for delivery_isolated only with the approval and without --cpu-only (gpu_binds).
        args = frozen.parse_gate_args(parser, argv)
    except SystemExit as exc:
        return 2 if exc.code else 0
    code, path = gate(args.root, args.gate, args.target, targets_dir=args.targets_dir,
                      gpu_approved=args.gpu_approved, cpu_only=args.cpu_only)
    if path is not None:
        print(path)
    return code


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
