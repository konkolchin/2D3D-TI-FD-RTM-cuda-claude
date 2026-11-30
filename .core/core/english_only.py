"""English only: no Cyrillic character in what a repository holds.

    scan(root) -> list[Hit]                          the whole repository
    scan_paths(root, paths, *, staged=True)          the paths given
    scan_diff_added(diff_text) -> list[Hit]          a patch's added lines
    python3.10 -I bin/aec core.english_only [ROOT] [--staged PATH ...] [--diff FILE]

A hit is a character of the Cyrillic Unicode blocks (U+0400-U+052F,
U+2DE0-U+2DFF, U+A640-U+A69F). There is no allowlist: a file that needs such
a character is a design question to raise, not an entry to add.

What is read: the content git holds for every tracked path, the blob in
the index (`git ls-files -s`, `git cat-file --batch`), not the working copy,
so a staged letter cannot be hidden by cleaning or deleting the working
file; and, under templates/, every regular file on disk, tracked or not (a
template is copied into every new project). Every path is scanned as a
string too, and a symlink's target string (the blob git stores for it).

How content is decoded (UTF-8 first, always):
  * valid UTF-8 (a NUL byte included, whatever the first bytes): scanned;
  * not valid UTF-8 and beginning with a known binary signature (PNG, JPEG,
    GIF, PDF, ZIP, gzip, xz, bzip2, ELF, tar, ar; SIGNATURES): binary, skipped;
  * anything else, a UTF-16 or UTF-32 file included: REPORTED as
    `path:0:0 not UTF-8 text, cannot be verified`. The core is UTF-8, and an
    undecodable file is exactly where a legacy-encoded letter (cp1251,
    KOI8-R) hides. The same for a symlink target that is not UTF-8.
    Remaining gap, named: a signature is the file's own claim. A file made
    to start with one and then not valid UTF-8 is skipped whole, unscanned;
    closing it would take parsing each listed format. A UTF-8 file is never
    skipped, whatever it starts with.

scan_diff_added checks only the ADDED lines of a unified diff (context and
removed lines are upstream text and exempt), each reported at its line in
the new file and its line in the patch; a renamed-to or `+++` name is
scanned with line 0; a binary hunk is a finding ("binary patch: not
checked"); a text that is not a unified diff raises ValueError, never an
empty list.

NOT checked, by design: commit messages; submodule content (the gitlink's
path is scanned, not the submodule); look-alike letters outside the three
ranges (Greek omicron and the like); untracked files outside templates/.

CLI: ROOT defaults to the working directory. Exit 0 no hit; 1 hits, one
line each on stdout; 2 when ROOT is not inside a git work tree, or a diff
is not a unified diff.
"""
from __future__ import annotations

import argparse
import codecs
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

CYRILLIC = re.compile("[%s-%s%s-%s%s-%s]" % tuple(map(chr, (
    0x0400, 0x052F, 0x2DE0, 0x2DFF, 0xA640, 0xA69F))))
TEMPLATES = "templates"
NOT_UTF8 = "not UTF-8 text, cannot be verified"
IN_PATH = "in the path"
IN_TARGET = "in the link target"
BINARY_PATCH = "binary patch: not checked"


class NotAWorkTree(ValueError):
    """ROOT is not inside a git work tree."""


@dataclass(frozen=True, order=True)
class Hit:
    path: str
    line: int
    column: int
    reason: str = ""
    patch_line: int | None = None

    def __str__(self) -> str:
        out = f"{self.path}:{self.line}:{self.column}"
        if self.reason:
            out += f" {self.reason}"
        if self.patch_line is not None:
            out += f" (patch line {self.patch_line})"
        return out


class _Binary(Exception):
    pass


# Known binary signatures, a short fixed list: a non-UTF-8 blob is skipped
# only when it begins with one. Adding one is a reviewed code change, never
# an allowlist of paths.
SIGNATURES = (
    (0, b"\x89PNG\r\n\x1a\n"),             # PNG
    (0, b"\xff\xd8\xff"),                     # JPEG
    (0, b"GIF87a"), (0, b"GIF89a"),           # GIF
    (0, b"%PDF-"),                            # PDF
    (0, b"PK\x03\x04"), (0, b"PK\x05\x06"), (0, b"PK\x07\x08"),  # ZIP, wheel
    (0, b"\x1f\x8b"),                         # gzip
    (0, b"\xfd7zXZ\x00"),                     # xz
    (0, b"BZh"),                              # bzip2
    (0, b"\x7fELF"),                          # ELF
    (257, b"ustar"),                          # tar
    (0, b"!<arch>\n"),                       # ar (a static library: build outputs, tests/fixtures/build)
)
_WIDE_BOMS = (codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE, codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)


def _has_signature(data: bytes) -> bool:
    return any(data[off:off + len(sig)] == sig for off, sig in SIGNATURES)


def _decode(data: bytes) -> str:
    """The text of `data`, or why not (see the module docstring): UTF-8 is
    tried FIRST, so a UTF-8 file is always scanned whatever it starts with;
    only what does not decode is then a binary by signature (_Binary) or
    unverifiable (UnicodeDecodeError), a UTF-16 or UTF-32 file included."""
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        pass
    if any(data.startswith(bom) for bom in _WIDE_BOMS):
        raise UnicodeDecodeError("utf-8", data, 0, len(data), "a UTF-16 or UTF-32 file is not verified")
    if _has_signature(data):
        raise _Binary()
    raise UnicodeDecodeError("utf-8", data, 0, len(data), "not UTF-8 and no known binary signature")


def _in_text(path: str, text: str, *, patch_line: int | None = None) -> list[Hit]:
    hits = []
    for lineno, line in enumerate(text.splitlines(), 1):
        for m in CYRILLIC.finditer(line):
            hits.append(Hit(path, lineno, m.start() + 1, patch_line=patch_line))
    return hits


def _in_string(path: str, s: str, reason: str, *, patch_line: int | None = None) -> list[Hit]:
    return [Hit(path, 0, m.start() + 1, reason, patch_line) for m in CYRILLIC.finditer(s)]


def scan_blob(path: str, data: bytes) -> list[Hit]:
    """Hits in the content `data` of `path` (the path name not included)."""
    try:
        text = _decode(data)
    except _Binary:
        return []
    except UnicodeDecodeError:
        return [Hit(path, 0, 0, NOT_UTF8)]
    return _in_text(path, text)


def _git(root: Path, *args: str, input: bytes | None = None) -> bytes:
    res = subprocess.run(["git", "-C", str(root), *args], input=input, capture_output=True)
    if res.returncode != 0:
        raise NotAWorkTree(f"{root} is not inside a git work tree "
                           f"(git {args[0]} exited {res.returncode})")
    return res.stdout


def _index(root: Path) -> list[tuple[str, str, str]]:
    """(mode, object, path) of every index entry, at stage 0 or the first."""
    out, seen = [], set()
    for rec in _git(root, "ls-files", "-s", "-z").split(b"\0"):
        if not rec:
            continue
        meta, _, path = rec.partition(b"\t")
        mode, obj, _stage = meta.decode().split()
        p = path.decode("utf-8", "surrogateescape")
        if p not in seen:
            seen.add(p)
            out.append((mode, obj, p))
    return out


def _blobs(root: Path, objects: list[str]) -> dict[str, bytes]:
    if not objects:
        return {}
    raw = _git(root, "cat-file", "--batch", input=("\n".join(objects) + "\n").encode())
    out, pos = {}, 0
    for obj in objects:
        nl = raw.index(b"\n", pos)
        header = raw[pos:nl].split()
        size = int(header[2])
        out[obj] = raw[nl + 1:nl + 1 + size]
        pos = nl + 1 + size + 1
    return out


def _scan_entries(root: Path, entries: list[tuple[str, str, str]]) -> list[Hit]:
    contents = _blobs(root, sorted({obj for mode, obj, _ in entries if mode != "160000"}))
    hits = []
    for mode, obj, path in entries:
        hits += _in_string(path, path, IN_PATH)
        if mode == "160000":  # a submodule: its content is not scanned
            continue
        data = contents[obj]
        if mode == "120000":  # a symlink: the blob is its target string
            try:
                hits += _in_string(path, data.decode("utf-8"), IN_TARGET)
            except UnicodeDecodeError:
                hits.append(Hit(path, 0, 0, f"{NOT_UTF8} ({IN_TARGET})"))
        else:
            hits += scan_blob(path, data)
    return hits


def _scan_disk(root: Path, rels: list[str]) -> list[Hit]:
    hits = []
    for rel in rels:
        f = root / rel
        hits += _in_string(rel, rel, IN_PATH)
        if f.is_symlink():
            hits += _in_string(rel, str(f.readlink()), IN_TARGET)
        elif f.is_file():
            hits += scan_blob(rel, f.read_bytes())
    return hits


def scan(root: Path) -> list[Hit]:
    """Every hit in the repository at `root` (see the module docstring).
    Raises NotAWorkTree outside a git work tree."""
    root = Path(root)
    hits = _scan_entries(root, _index(root))
    templates = root / TEMPLATES
    if templates.is_dir():
        rels = sorted(str(p.relative_to(root)) for p in templates.rglob("*")
                      if p.is_symlink() or p.is_file())
        hits += _scan_disk(root, rels)
    return sorted(set(hits))


def scan_paths(root: Path, paths, *, staged: bool = True) -> list[Hit]:
    """Hits in the given paths (relative to `root`): their index blobs when
    `staged` (what a commit will hold; a path not in the index has nothing
    to check), else their working copies. Path names and symlink targets are
    scanned too."""
    root = Path(root)
    wanted = {str(p) for p in paths}
    if staged:
        return sorted(set(_scan_entries(root, [e for e in _index(root) if e[2] in wanted])))
    return sorted(set(_scan_disk(root, sorted(wanted))))


_HUNK = re.compile(r"^@@ -\d+(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def _diff_name(raw: str) -> str:
    name = raw.split("\t", 1)[0].strip()
    return name[2:] if name.startswith(("a/", "b/")) else name


def _split(diff, nl, cr):
    """Lines of a diff split on newline ONLY (a carriage return, form feed or
    other separator inside a line stays in it, as git sees it), a final
    carriage return before the newline dropped."""
    parts = diff.split(nl)
    if parts and parts[-1] == diff[:0]:
        parts.pop()
    return [p[:-1] if p.endswith(cr) else p for p in parts]


def _lines(diff) -> list:
    """The diff's lines: str lines for a str, and for bytes each line
    decoded strictly (None for a line that is not UTF-8)."""
    if isinstance(diff, str):
        return _split(diff, "\n", "\r")
    out = []
    for raw in _split(diff, b"\n", b"\r"):
        try:
            out.append(raw.decode("utf-8"))
        except UnicodeDecodeError:
            out.append(None)
    return out


def scan_diff_added(diff_text) -> list[Hit]:
    """Hits in the ADDED lines of the unified diff `diff_text` (str, or bytes
    decoded line by line, strictly), each at its new-file line and its patch
    line; renamed-to and `+++` header names at line 0; a binary hunk, and an
    added line that is not UTF-8, are Hits of their own. Inside a hunk the
    line counts of its @@ header decide what is content: a `+++ x` line
    there is an added line, not a header. Raises ValueError when the text is
    not a unified diff."""
    hits: list[Hit] = []
    current: str | None = None
    new_line = old_left = new_left = 0
    saw_header = False
    for idx, line in enumerate(_lines(diff_text), 1):
        if old_left > 0 or new_left > 0:
            if line is None:
                if new_left <= 0:
                    raise ValueError(f"patch line {idx}: hunk longer than its header says")
                hits.append(Hit(current, new_line, 0, NOT_UTF8, idx))
                new_line += 1
                new_left -= 1
                continue
            tag = line[:1]
            if tag == "+":
                hits += [Hit(current, new_line, m.start() + 1, patch_line=idx)
                         for m in CYRILLIC.finditer(line[1:])]  # the whole line, no further split
                new_line += 1
                new_left -= 1
            elif tag == "-":
                old_left -= 1
            elif tag in (" ", ""):
                new_line += 1
                new_left -= 1
                old_left -= 1
            elif tag == "\\":  # "\ No newline at end of file": its text is scanned too
                hits += _in_string(current, line, "in a patch marker line", patch_line=idx)
            else:
                raise ValueError(f"patch line {idx}: a line inside a hunk that is no hunk line")
            if old_left < 0 or new_left < 0:
                raise ValueError(f"patch line {idx}: hunk longer than its header says")
            continue
        if line is None:
            raise ValueError(f"patch line {idx}: a header line that is not UTF-8")
        if line.startswith("\\"):  # "\ No newline at end of file", after the hunk's last line
            hits += _in_string(current or "?", line, "in a patch marker line", patch_line=idx)
            continue
        if line.startswith("diff --git "):
            parts = line.split(" b/", 1)
            current = parts[1] if len(parts) == 2 else None
            saw_header = True
        elif line.startswith("rename to "):
            name = line[len("rename to "):]
            hits += _in_string(name, name, IN_PATH, patch_line=idx)
            current, saw_header = name, True
        elif line.startswith("Binary files ") or line.startswith("GIT binary patch"):
            hits.append(Hit(current or "?", 0, 0, BINARY_PATCH, idx))
            saw_header = True
        elif line.startswith("--- "):
            saw_header = True
        elif line.startswith("+++ "):
            name = _diff_name(line[4:])
            if name != "/dev/null":
                current = name
            hits += _in_string(name, line[4:], IN_PATH, patch_line=idx)  # the whole tail
            saw_header = True
        elif _HUNK.match(line):
            if current is None:
                raise ValueError(f"patch line {idx}: a hunk with no file it applies to")
            m = _HUNK.match(line)
            old_left = int(m.group(1)) if m.group(1) is not None else 1
            new_line = int(m.group(2))
            new_left = int(m.group(3)) if m.group(3) is not None else 1
        elif line[:1] in ("+", "-"):
            raise ValueError(f"patch line {idx}: an added or removed line outside a hunk")
    if not saw_header:
        raise ValueError("not a unified diff: no file header")
    if old_left > 0 or new_left > 0:
        raise ValueError("the last hunk is shorter than its header says")
    return hits


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="python3.10 -I bin/aec core.english_only",
                                     description="report every Cyrillic character; English only")
    parser.add_argument("root", nargs="?", type=Path, default=Path.cwd())
    parser.add_argument("--staged", nargs="+", metavar="PATH",
                        help="scan only these paths, as staged in the index")
    parser.add_argument("--diff", type=Path, help="scan the added lines of this unified diff")
    args = parser.parse_args(argv)
    try:
        if args.diff is not None:
            hits = scan_diff_added(args.diff.read_bytes())
        elif args.staged:
            hits = scan_paths(args.root, args.staged)
        else:
            hits = scan(args.root)
    except (NotAWorkTree, ValueError, OSError) as exc:
        print(f"english_only: {exc}", file=sys.stderr)
        return 2
    for hit in hits:
        print(hit)
    if hits:
        print(f"english_only: {len(hits)} finding(s); English only, no allowlist", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
