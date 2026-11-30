"""The build jail: where the build gate runs a project's build adapter, with the card out of reach.

The registry says the build gate touches the device `never`, so on a shared host the loop runs it
with no GPU approval. That is a claim about a PROJECT's adapter, which the core does not write (a
build adapter could run what it built). This module makes the claim true by construction, not by
request: the adapter runs in the delivery sandbox (core.deliver._sandbox_prefix, bwrap from fixed
paths, detected by a trial run):

  * an empty root with only the system's read-only directories and the toolchain the target layer
    names (the `build_toolchain` provider: the ROCm tree), the project root read-only, and
    <root>/work the one writable bind -- the materialised trees, the run directory and the
    dependencies an adapter installs under work/ live there; evidence/, refs/, adapters/ and the
    project's files are read-only, the core and every home do not exist;
  * a fresh /dev with no device node: no /dev/kfd, no /dev/dri; no /sys; /proc/bus hidden, so
    lspci (rocm_agent_enumerator's fallback) cannot read the host's PCI headers either;
  * no network, a new session, its own pid, ipc and uts namespaces, private /tmp and /dev/shm;
  * an allow-listed environment: PATH (the toolchain's bin, /usr/bin, /bin), HOME and TMPDIR in
    the jail's private /tmp,
    the locale, the CPU-only masks (the `cpu_only_env` provider), and ROCM_TARGET_LST naming a
    list that holds only SENTINEL. hipcc given no --offload-arch asks rocm_agent_enumerator,
    which reads that list first: the compile then fails on an invalid target ID that the build
    pack names (port/build-offload-arch-missing) instead of guessing the build host's card.
    clang called directly guesses nothing and defaults to gfx906; the build gate's architecture
    check of the outputs catches that one (build-wrong-offload-arch).

THE ARCHITECTURE WITNESS (scan, list_compressed). The outputs say what they were built for: an
uncompressed offload bundle (marked __CLANG_OFFLOAD_BUNDLE__) names its bundle ids in plain bytes;
a COMPRESSED one (clang --offload-compress, a CCOB header, zstd or zlib) hides them, and Python
reads neither format. Each CCOB blob is cut out by its header's size and listed with the
toolchain's clang-offload-bundler (--list, which reads no device), run IN THIS JAIL from the
core's own listing directory. FAIL CLOSED: a file carrying a bundle marker whose architectures
could not all be read (no id in a plain bundle, a CCOB the bundler did not list, no jail to list
it in, no bundler) is unreadable, and the gate is never green on it.

Nothing the core writes for the jail lies where an agent can plant a link: the target list is
written into a fresh directory the core makes outside the project (Jail.listing_dir), bound
read-only at the same path, and removed after the run; HOME lives in the private /tmp.

With no usable sandbox, or no cpu_only_env provider, the gate does not run the adapter at all
(BuildJailError -> class harness, reason_code build_jail_unavailable): a build is never run
unjailed on the strength of a claim.
"""
from __future__ import annotations

import mmap
import os
import re
import shutil
import struct
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

SENTINEL = "gfx9999"
HIDDEN = ("/proc/bus",)
JAIL_HOME = "/tmp/home"
SYSTEM_PATH = ("/usr/bin", "/bin")
LOCALE = ("LANG", "LC_ALL", "LC_CTYPE", "TZ")
TARGET_LIST = "target.lst"
# Device code in an object, archive or executable: the offload bundle's id, e.g.
# hipv4-amdgcn-amd-amdhsa--gfx942 (clang-offload-bundler); a feature suffix follows the arch.
OFFLOAD_ID = re.compile(rb"amdgcn-amd-amdhsa-[a-z0-9_]*-(gfx[0-9a-f]+)")
BUNDLE_MARK = b"__CLANG_OFFLOAD_BUNDLE__"
CCOB_MAGIC = b"CCOB"
CCOB_VERSIONS = (1, 2, 3)
CCOB_METHODS = (0, 1)        # zlib, zstd (llvm::compression::Format)
CCOB_MAX_BYTES = 256 << 20
CCOB_MAX_PER_FILE = 64
SCAN_MAX_BLOB_BYTES = 1 << 30   # all blobs cut out in one scan, together
LIST_TIMEOUT = 120.0
LIST_BUDGET = 900.0             # all the bundler listings of one build, together
# Device code that names its architecture in no bundle id: a raw AMDGPU ELF (e_machine EM_AMDGPU,
# 224) and an LLVM offload binary (magic 0x10FF10AD). A file holding either and no readable id is
# unreadable, never skipped.
EM_AMDGPU = 224
OFFLOAD_BINARY_MAGIC = bytes.fromhex("10ff10ad")


class BuildJailError(RuntimeError):
    """No jail can be built here: the build adapter is not run."""


def toolchain() -> dict:
    """{"binds", "path", "bundler"} from the target layer (provider build_toolchain); none -> empty."""
    from core.providers import provider
    make = provider("build_toolchain")
    if make is None:
        return {"binds": [], "path": [], "bundler": None}
    found = make() or {}
    return {"binds": [str(p) for p in found.get("binds", [])], "path": [str(p) for p in found.get("path", [])],
            "bundler": str(found["bundler"]) if found.get("bundler") else None}


@dataclass
class Jail:
    """One build's jail: the argv prefix, the environment, and the core's own listing directory."""
    argv: list[str]
    env: dict
    listing_dir: Path | None = None
    hidden: list[str] = field(default_factory=lambda: ["/dev/kfd", "/dev/dri", "/sys", *HIDDEN, "network"])

    def close(self) -> None:
        if self.listing_dir is not None:
            shutil.rmtree(self.listing_dir, ignore_errors=True)


def make(root: Path, run_dir: Path) -> Jail:
    """The jail for one build (BuildJailError when none can be built). Close it after the run."""
    hide = _cpu_only()
    listing_dir = Path(tempfile.mkdtemp(prefix="aec-build-jail-"))
    try:
        listing = listing_dir / TARGET_LIST
        listing.write_text(SENTINEL + "\n", encoding="utf-8")
        argv = prefix(root, run_dir, ro_extra=(str(listing_dir),))
        return Jail(argv=argv, env=env(listing, hide), listing_dir=listing_dir)
    except BaseException:
        shutil.rmtree(listing_dir, ignore_errors=True)
        raise


def prefix(root: Path, run_dir: Path, ro_extra=()) -> list[str]:
    """The bwrap argv prefix the build adapter runs under; BuildJailError when none can be built."""
    from core import deliver
    try:
        bwrap = deliver.sandbox_command()
    except Exception as exc:  # noqa: BLE001 -- a detection that fails is no sandbox
        raise BuildJailError(f"the sandbox detection failed ({type(exc).__name__})") from None
    if not bwrap:
        raise BuildJailError("no usable sandbox on this host (bwrap with user namespaces)")
    root = Path(root).resolve()
    try:
        return deliver._sandbox_prefix(list(bwrap), root / "work", root, extra_ro=toolchain()["binds"],
                                       ro_dirs=(root, *ro_extra), hide=HIDDEN)
    except deliver.IsolationError as exc:
        raise BuildJailError(str(exc)) from None


def _cpu_only():
    from core.providers import provider
    hide = provider("cpu_only_env")
    if hide is None:
        raise BuildJailError("the target layer's cpu_only_env provider is missing: the build cannot be held "
                             "off the card")
    return hide


def env(listing: Path, hide) -> dict:
    """The adapter's whole environment: nothing else of the caller's goes in."""
    out = {"PATH": ":".join([*toolchain()["path"], *SYSTEM_PATH]), "HOME": JAIL_HOME, "TMPDIR": "/tmp"}
    out.update({k: os.environ[k] for k in LOCALE if k in os.environ})
    out.update(dict(hide()))
    out["ROCM_TARGET_LST"] = str(listing)
    return out


# The witness walk's bounds (state them: a libEMM build is far below both). Past either, the gate
# fails closed (build-offload-unbounded) rather than hang on a build that floods work/.
WITNESS_MAX_FILES = 200_000
WITNESS_MAX_BYTES = 8 << 30


class WalkBudget:
    """What one witness walk may still visit and hash; `exceeded` once either bound is passed."""

    def __init__(self, files: int | None = None, data: int | None = None):
        self.files = WITNESS_MAX_FILES if files is None else files
        self.bytes = WITNESS_MAX_BYTES if data is None else data
        self.exceeded = False

    def take(self, size: int) -> bool:
        self.files -= 1
        self.bytes -= max(0, size)
        if self.files < 0 or self.bytes < 0:
            self.exceeded = True
        return not self.exceeded


def walk_files(top: Path, budget: "WalkBudget | None" = None) -> tuple[dict[str, str], list[str]]:
    """({path relative to top: "sha256:..." | "link:..." | "special"}, [what could not be read]) for
    EVERYTHING under top -- .git/ included, no link followed. A directory the walk cannot list or a
    file it cannot hash is named in the second list, never skipped: the build gate fails closed on
    it (a build that chmods a directory to 000 does not hide what it holds)."""
    import hashlib
    import stat
    top = Path(top)
    out: dict[str, str] = {}
    unreadable: list[str] = []

    def failed(err: OSError) -> None:
        name = getattr(err, "filename", None) or str(top)
        unreadable.append(os.path.relpath(name, top))

    for dirpath, dirnames, filenames in os.walk(top, followlinks=False, onerror=failed):
        if budget is not None and budget.exceeded:
            break
        for name in [*dirnames, *filenames]:
            p = Path(dirpath) / name
            rel = os.path.relpath(p, top)
            try:
                st = os.lstat(p)
            except OSError:
                unreadable.append(rel)
                continue
            if budget is not None and not budget.take(st.st_size if stat.S_ISREG(st.st_mode) else 0):
                break
            if stat.S_ISLNK(st.st_mode):
                out[rel] = "link:" + os.readlink(p)
            elif stat.S_ISREG(st.st_mode):
                h = hashlib.sha256()
                try:
                    with open(p, "rb") as fh:
                        for chunk in iter(lambda: fh.read(1 << 20), b""):
                            h.update(chunk)
                except OSError:
                    unreadable.append(rel)
                    continue
                out[rel] = "sha256:" + h.hexdigest()
            elif not stat.S_ISDIR(st.st_mode):
                out[rel] = "special"
    return out, sorted(set(unreadable))


def deliverables(work: Path, places, before: dict[str, str], budget: "WalkBudget") -> tuple[set[Path], list[str], list[str]]:
    """What the witness reads after a build: (regular files, links that leave work/ or resolve to
    nothing, what could not be read).

      * EVERYTHING under each of `places` (the prefix, the trees' tops), whatever its age;
      * everything else under work/ that the build created or changed (`before`: walk_files of
        work/ before the build) -- only an optimisation for the rest of work/;
      * a link among those is RESOLVED: its target is read when it stays inside work/ (a directory
        wholly), and a link that leaves work/, dangles or loops is named in the second list.
    Bounded by `budget` (its `exceeded`): the caller fails closed on it."""
    work = Path(work)
    work_real = os.path.realpath(work)
    now, unreadable = walk_files(work, budget)
    places = [Path(p) for p in places]
    inside = [os.path.relpath(p, work) for p in places]
    files: set[Path] = set()
    escapes: list[str] = []
    seen_dirs: set[str] = set()

    def under_place(rel: str) -> bool:
        return any(rel == pl or rel.startswith(pl + os.sep) for pl in inside)

    def take_target(link: Path, rel: str, depth: int = 0) -> None:
        real = os.path.realpath(link)
        if real != work_real and not real.startswith(work_real + os.sep):
            escapes.append(f"work/{rel} -> {os.readlink(link)}: leaves work/")
            return
        if not os.path.exists(real):
            escapes.append(f"work/{rel} -> {os.readlink(link)}: dangles or loops")
            return
        if os.path.isdir(real):
            if real in seen_dirs:
                return   # already walked in full
            if depth > MAX_LINK_DEPTH:
                escapes.append(f"work/{rel} -> {os.readlink(link)}: a chain of linked directories deeper than "
                               f"{MAX_LINK_DEPTH}")
                return
            seen_dirs.add(real)
            sub, bad = walk_files(Path(real), budget)
            unreadable.extend(f"{rel}/{b}" for b in bad)
            for srel, digest in sub.items():
                p = Path(real) / srel
                if digest.startswith("sha256:"):
                    files.add(p)
                elif digest.startswith("link:"):
                    take_target(p, f"{rel}/{srel}", depth + 1)
        else:
            files.add(Path(real))

    for rel, digest in sorted(now.items()):
        if budget.exceeded:
            break
        wanted = under_place(rel) or before.get(rel) != digest
        if not wanted:
            continue
        if digest.startswith("sha256:"):
            files.add(work / rel)
        elif digest.startswith("link:"):
            take_target(work / rel, rel)
    return files, escapes, unreadable


MAX_LINK_DEPTH = 40


def _ccob_blobs(data, budget: int | None = None) -> list[bytes] | None:
    """Every CCOB blob in `data`, cut out by its header's total size; None when one cannot be cut.

    Fail closed: the magic followed by a version or method this reader does not know, a header
    cut short, a size past the file or past CCOB_MAX_BYTES, or more than CCOB_MAX_PER_FILE blobs
    is None (unreadable) -- never skipped as "not a bundle". `budget` (bytes, default
    SCAN_MAX_BLOB_BYTES) is checked BEFORE each blob is copied: past it, None, and nothing more is
    copied."""
    left = SCAN_MAX_BLOB_BYTES if budget is None else budget
    blobs, at = [], data.find(CCOB_MAGIC)
    while at != -1:
        if at + 8 > len(data):
            return None
        version, method = struct.unpack_from("<HH", data, at + 4)
        if version not in CCOB_VERSIONS or method not in CCOB_METHODS:
            return None
        if version == 1:
            end = len(data)          # v1 names no total size: the rest of the file
        else:
            fmt, width = ("<I", 4) if version == 2 else ("<Q", 8)
            if at + 8 + width > len(data):
                return None
            total = struct.unpack_from(fmt, data, at + 8)[0]
            end = at + total
            if total < 16 or end > len(data):
                return None
        if end - at > CCOB_MAX_BYTES or len(blobs) >= CCOB_MAX_PER_FILE or end - at > left:
            return None
        left -= end - at
        blobs.append(bytes(data[at:end]))
        at = data.find(CCOB_MAGIC, end)  # past the blob: never rescanned inside it
    return blobs


def scan(paths) -> list[dict]:
    """One record per regular file under `paths` that carries a bundle marker:
    {"path", "plain": set of archs read in plain bytes, "plain_marked": bool, "blobs": [bytes] or
    None (a CCOB that could not be cut out)}. Files without a marker are not listed."""
    out = []
    budget = SCAN_MAX_BLOB_BYTES
    for top in paths:
        top = Path(top)
        files = [top] if top.is_file() else (sorted(top.rglob("*")) if top.is_dir() else [])
        for path in files:
            try:
                if path.is_symlink() or not path.is_file() or path.stat().st_size == 0:
                    continue
                with path.open("rb") as fh, mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ) as data:
                    # Any bundle id is counted, marker or not (the floor the first scan held).
                    plain = {m.group(1).decode() for m in OFFLOAD_ID.finditer(data)}
                    # A marker, or device code that names no id, must yield its architectures.
                    marked = (data.find(BUNDLE_MARK) != -1 or data.find(OFFLOAD_BINARY_MAGIC) != -1
                              or (data[:4] == b"\x7fELF" and len(data) > 20
                                  and struct.unpack_from("<H", data, 18)[0] == EM_AMDGPU))
                    blobs = _ccob_blobs(data, budget)   # the scan's cap, checked before each copy
                    if not marked and not plain and blobs == []:
                        continue
                    if blobs:
                        budget -= sum(len(b) for b in blobs)
            except (OSError, ValueError):
                out.append({"path": path, "plain": set(), "plain_marked": True, "blobs": None})
                continue
            out.append({"path": path, "plain": plain, "plain_marked": marked, "blobs": blobs})
    return out


def list_compressed(jail: "Jail", blobs: list[bytes]) -> list[set[str] | None]:
    """The architectures each CCOB blob names, listed by clang-offload-bundler in the jail; None for
    a blob it did not list. With no jail (an in-process stand-in) or no bundler, nothing is run and
    every blob is None: the bundler is never run outside the jail."""
    bundler = toolchain().get("bundler")
    if not blobs:
        return []
    if not jail.argv or not bundler or jail.listing_dir is None:
        return [None] * len(blobs)
    import time
    out: list[set[str] | None] = []
    for i, blob in enumerate(blobs):
        left = _deadline(jail) - time.monotonic()
        if left <= 0:
            out.append(None)                # the build's listing budget is spent: unreadable
            continue
        path = jail.listing_dir / f"bundle-{len(list(jail.listing_dir.glob('bundle-*')))}.ccob"
        path.write_bytes(blob)
        try:
            proc = subprocess.run([*jail.argv, bundler, "--list", "--type=o", f"--input={path}"], env=jail.env,
                                  capture_output=True, timeout=min(LIST_TIMEOUT, left))
        except (OSError, subprocess.SubprocessError):
            out.append(None)
            continue
        finally:
            path.unlink(missing_ok=True)
        archs = {m.group(1).decode() for m in OFFLOAD_ID.finditer(proc.stdout or b"")}
        out.append(archs if proc.returncode == 0 and archs else None)
    return out


def _deadline(jail: "Jail") -> float:
    """One listing budget for all of one build's compressed bundles (LIST_BUDGET seconds)."""
    import time
    if getattr(jail, "_list_deadline", None) is None:
        jail._list_deadline = time.monotonic() + LIST_BUDGET
    return jail._list_deadline


def offload_archs(jail: "Jail", paths) -> tuple[set[str], list[Path]]:
    """(every architecture the outputs' bundles name, the files whose architectures could not all be
    read). The second list makes the gate fail closed."""
    found: set[str] = set()
    unreadable: list[Path] = []
    for rec in scan(paths):
        ok = True
        if rec["plain_marked"] and not rec["plain"] and not rec["blobs"]:
            ok = False                      # a plain bundle whose ids were not found
        found |= rec["plain"]
        if rec["blobs"] is None:
            ok = False
        else:
            for archs in list_compressed(jail, rec["blobs"]):
                if archs is None:
                    ok = False
                else:
                    found |= archs
        if not ok:
            unreadable.append(rec["path"])
    return found, unreadable
