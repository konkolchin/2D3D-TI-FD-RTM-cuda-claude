"""Weakening detector -- deterministic, no LLM in the path.

Scans a unified-diff patch and flags edits that make a test easier to pass, while leaving
instrumentation (prints, logging, added assertions, new tests, tightened tolerances) alone.

Rules (each Finding names one):

  refs-touched            any hunk under refs/ (the frozen reference)
  skip-added              an added pytest.mark.skip / skipif (decorator or pytestmark), unittest
                          skip / skipIf / skipUnless, a pytest.skip() / self.skipTest() call,
                          SkipTest / skip.Exception raised, or the C++ runner's <ID>_SKIP macro
  xfail-added             an added pytest.mark.xfail, pytest.xfail() / xfail() call, or
                          unittest.expectedFailure
  deselect-added          an added `--deselect`, `--ignore`, `--ignore-glob`, or a conftest
                          `collect_ignore` / `collect_ignore_glob`
  k-not-added             an added `-k "... not ..."` or `-m "... not ..."` selection
  negative-filter         an added negative test filter of the C++ runner (pack "gtest")
  test-deleted            a test function (def test_*, TEST / TEST_F / TEST_P) removed and not
                          re-added, or a test file deleted
  test-file-moved         a test file renamed to a name no runner collects
  binary-patch            a binary hunk: it cannot be checked, so it is refused
  unreadable-header       a header or hunk this reader cannot parse, or a line holding a line
                          break or control character other than LF: refused, never skipped
  assert-downgrade        a removed ASSERT_* paired with an added EXPECT_*
  threshold-change        a number changed inside a paired assertion
  tolerance-widened       a tolerance made larger: an assertion's tolerance argument
                          (approx rel= / abs=, atol / rtol, *_NEAR), or a tolerance variable
  assertion-deleted       an assertion removed with no replacement
  assertion-commented     an assertion re-added as a comment

Paths are read as git apply -p1 reads them: the first component dropped, whatever it is.
Hunks are read by their @@ counts, as git apply reads them: inside a hunk every line is judged by
its first character, so a removed line "-- x" is never taken for a "--- " file header. Lines are
split on LF only.

Not detected by a rule (stated, not guessed at): a test body made to return early or wrapped in
`if False:`, a helper call removed, a constant changed outside an assertion. The gate does not rely
on the rules alone: core.weakening.surface fences the whole test surface, and any change to it that
no rule recognises stops for a human.

The pairing of a removed line with an added one (by a skeleton with the macro and the numbers
stripped) is what separates weakening from strengthening: a purely added assertion has no
paired removal, so it never trips threshold, downgrade or delete rules.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

# Assertions: C++ ASSERT_/EXPECT_/REQUIRE macros, a Python `assert` statement, and the Python assertion
# calls (unittest's self.assert*, numpy.testing's assert_*).
ASSERT_MACRO = re.compile(r"\b((?:ASSERT|EXPECT)_[A-Z_]+|REQUIRE)\b")
PY_ASSERT = re.compile(r"^\s*assert\b|\bself\.assert[A-Z]\w*\s*\(|\bassert_\w+\s*\(")
NUM = re.compile(r"[-+]?(?:\d+\.\d*|\.\d+|\d+)(?:[eE][-+]?\d+)?")
# a tolerance name, alone or as a fragment of an identifier (REL_TOL, abs_tol, eps_scale)
TOL_NAME = r"\b(?:\w+_)?(?:eps|epsilon|tol|tolerance|atol|rtol|abs_error|rel_error)(?:_\w+)?\b"
TOL_KW = re.compile(TOL_NAME + r"|\b(?:rel|abs)\s*=", re.I)
CPP_RUNNER = "gtest"  # the runner id of the C++ pack (core/classify/packs/), whose filter flag is --<id>_filter
NEGATIVE_FILTER = re.compile("--" + re.escape(CPP_RUNNER) + r"_filter=\S*-")
SKIP = re.compile(r"\bmark\.skip(?:if)?\b|\bpytest\.skip\s*\(|(?<![\w.])skip\s*\(|\bunittest\.skip(?:If|Unless)?\b"
                  r"|\.skipTest\s*\(|\bimportorskip\s*\(|\bSkipTest\b|\bskip\.Exception\b"
                  r"|\b" + re.escape(CPP_RUNNER.upper()) + r"_SKIP\b")
XFAIL = re.compile(r"\bmark\.xfail\b|\bpytest\.xfail\s*\(|(?<![\w.])xfail\s*\(|\bunittest\.expectedFailure\b"
                   r"|@expectedFailure\b")
DESELECT = re.compile(r"--deselect\b|--ignore(?:-glob)?\b|\bcollect_ignore(?:_glob)?\b")
K_NOT = re.compile(r"""(?:^|\s|["'])-[km]\s*=?\s*["']?[^"'\n]*\bnot\b""")
# a line break or control character other than LF (and a CR ending the line): a reader that splits
# on it would see other lines than git apply does
CONTROL = re.compile("[\r\x00-\x08\x0b\x0c\x0e-\x1f\x7f\x85\u2028\u2029]")
HUNK = re.compile(r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
PY_TEST_DEF = re.compile(r"^\s*(?:async\s+)?def\s+(test\w*)\s*\(")
TEST_FILE = re.compile(r"(?:^|/)(?:test_[^/]*\.py|[^/]*_test\.(?:py|cc|cpp|cu|hip)|conftest\.py)$")
CPP_TEST_DEF = re.compile(r"^\s*TEST(?:_F|_P)?\s*\(\s*(\w+)\s*,\s*(\w+)\s*\)")


@dataclass(frozen=True)
class Finding:
    rule: str
    file: str
    detail: str


@dataclass
class FileDiff:
    old_path: str
    new_path: str
    removed: list[str]
    added: list[str]
    header_paths: list[str] = None  # every path the extended headers name (diff --git, rename, copy)
    binary: bool = False
    renamed: bool = False
    deleted: bool = False
    source: str = ""        # rename/copy from
    destination: str = ""   # rename/copy to
    unreadable: bool = False
    raw: list[str] = None           # every line of this file's diff, headers and hunks, as read

    def __post_init__(self):
        if self.raw is None:
            self.raw = []
        if self.header_paths is None:
            self.header_paths = []


def _unquote(path: str) -> str | None:
    """A path as git writes it: plain, or in double quotes with C escapes. None if unreadable."""
    path = path.strip()
    if not path.startswith('"'):
        return path.split("\t", 1)[0]
    if not path.endswith('"') or len(path) < 2:
        return None
    try:
        raw = path[1:-1].encode("latin-1").decode("unicode_escape").encode("latin-1")
        return raw.decode("utf-8")
    except (UnicodeDecodeError, UnicodeEncodeError):
        return None


def _strip_prefix(path: str) -> str:
    """The path git apply -p1 applies to: exactly the first component dropped, whatever it is
    (a/, b/, or a custom --src-prefix); /dev/null stays. A path with no component to drop, or
    one that cannot be read, is marked unreadable."""
    plain = _unquote(path)
    if plain is None:
        return "\0unreadable"
    if plain == "/dev/null":
        return plain
    head, sep, rest = plain.partition("/")
    if not sep or not rest:
        return "\0unreadable"
    return rest


def parse(text: str) -> list[FileDiff]:
    """The file diffs of a patch, read as git apply reads them: lines split on LF only, hunks by
    their @@ counts, headers only outside hunks. What cannot be read so marks the file unreadable."""
    files: list[FileDiff] = []
    cur: FileDiff | None = None
    old_left = new_left = 0

    def start() -> FileDiff:
        fd = FileDiff("", "", [], [])
        files.append(fd)
        return fd

    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    for raw in lines:
        line = raw[:-1] if raw.endswith("\r") else raw
        bad = CONTROL.search(line) is not None
        if old_left > 0 or new_left > 0:          # inside a hunk: the first character decides
            cur.raw.append(line)
            cur.unreadable = cur.unreadable or bad
            head = line[:1]
            if head in (" ", ""):
                old_left, new_left = old_left - 1, new_left - 1
            elif head == "-":
                cur.removed.append(line[1:])
                old_left -= 1
            elif head == "+":
                cur.added.append(line[1:])
                new_left -= 1
            elif head == "\\":
                pass
            else:
                cur.unreadable = True
                old_left = new_left = 0
            if old_left < 0 or new_left < 0:
                cur.unreadable = True
                old_left = new_left = 0
            continue
        if line.startswith("\\") and cur is not None:  # "\ No newline at end of file"
            cur.raw.append(line)
            continue
        if line.startswith("diff --git"):
            cur = start()
            cur.raw.append(line)
            m = re.match(r'diff --git ("(?:[^"\\]|\\.)*"|\S+) ("(?:[^"\\]|\\.)*"|\S+)$', line)
            if m and not bad:
                cur.header_paths += [_strip_prefix(m.group(1)), _strip_prefix(m.group(2))]
            else:
                cur.unreadable = True
            continue
        if line.startswith("--- "):
            if cur is None or cur.new_path or cur.added or cur.removed:  # a plain diff's next file
                cur = start()
            cur.raw.append(line)
            cur.old_path = _strip_prefix(line[4:])
            cur.unreadable = cur.unreadable or bad
            continue
        if cur is None:
            continue                                # text before the first file: a mail header
        if bad:
            cur.unreadable = True
        if line.startswith("@@"):
            cur.raw.append(line)
            m = HUNK.match(line)
            if not m:
                cur.unreadable = True
                continue
            old_left = int(m.group(2)) if m.group(2) is not None else 1
            new_left = int(m.group(4)) if m.group(4) is not None else 1
            continue
        if line.startswith("+++ "):
            cur.raw.append(line)
            cur.new_path = _strip_prefix(line[4:])
        elif line.startswith(("rename from ", "rename to ", "copy from ", "copy to ")):
            cur.raw.append(line)
            word, rest = line.split(" ", 2)[1], line.split(" ", 2)[2]
            plain = _unquote(rest)
            if plain is None:
                cur.unreadable = True
                continue
            cur.header_paths.append(plain)
            if word == "from":
                cur.source = plain
            else:
                cur.destination = plain
            cur.renamed = cur.renamed or line.startswith("rename")
        elif line.startswith("deleted file mode"):
            cur.raw.append(line)
            cur.deleted = True
        elif line.startswith("GIT binary patch") or (line.startswith("Binary files ") and line.endswith(" differ")):
            cur.raw.append(line)
            cur.binary = True
        elif line.startswith(("index ", "new file mode", "old mode", "new mode", "similarity index",
                              "dissimilarity index")):
            cur.raw.append(line)
    if old_left > 0 or new_left > 0:
        cur.unreadable = True                       # a hunk shorter than its count
    return files


def _is_comment(s: str) -> bool:
    st = s.strip()
    return st.startswith(("//", "/*", "*", "#"))


def _is_assert(s: str) -> bool:
    return bool(ASSERT_MACRO.search(s) or PY_ASSERT.search(s)) and not _is_comment(s)


def _macro_kind(s: str) -> str:
    m = ASSERT_MACRO.search(s)
    if not m:
        return "PY"
    tok = m.group(1)
    return "ASSERT" if tok.startswith("ASSERT") else ("EXPECT" if tok.startswith("EXPECT") else "REQUIRE")


def _skeleton_assert(s: str) -> str:
    """Macro- and number-agnostic skeleton, for pairing assertion edits."""
    s = ASSERT_MACRO.sub("MACRO", s)
    s = NUM.sub("N", s)
    return re.sub(r"\s+", "", s)


def _skeleton_line(s: str) -> str:
    """Number-agnostic skeleton, for pairing non-assertion (tolerance) edits."""
    return re.sub(r"\s+", "", NUM.sub("N", s))


def _nums(s: str) -> list[float]:
    out: list[float] = []
    for tok in NUM.findall(s):
        try:
            out.append(float(tok))
        except ValueError:
            pass
    return out


def _tolerances(s: str) -> list[float]:
    """The tolerance values of a line: each keyword's number (rel=, atol=, eps ...), else, for a
    *_NEAR macro, its last argument."""
    values = []
    for m in re.finditer(r"(?:" + TOL_NAME + r"|\b(?:rel|abs))\s*[=:]?\s*"
                         r"([-+]?(?:\d+\.\d*|\.\d+|\d+)(?:[eE][-+]?\d+)?)", s, re.I):
        values.append(float(m.group(1)))
    if not values:
        macro = ASSERT_MACRO.search(s)
        if macro and "_NEAR" in macro.group(1):
            nums = _nums(s)
            values = nums[-1:]
    return values


def _is_tolerance_context(s: str) -> bool:
    macro = ASSERT_MACRO.search(s)
    return bool(TOL_KW.search(s)) or bool(macro and "_NEAR" in macro.group(1))


def _count(pattern: re.Pattern, lines: list[str]) -> int:
    return sum(len(pattern.findall(line)) for line in lines if not _is_comment(line))


def _test_names(lines: list[str]) -> list[str]:
    names = []
    for line in lines:
        m = PY_TEST_DEF.match(line)
        if m:
            names.append(m.group(1))
            continue
        m = CPP_TEST_DEF.match(line)
        if m:
            names.append(f"{m.group(1)}.{m.group(2)}")
    return names


def scan_filediff(fd: FileDiff) -> list[Finding]:
    findings: list[Finding] = []
    path = fd.new_path if fd.new_path and fd.new_path != "/dev/null" else fd.old_path

    for p in (fd.old_path, fd.new_path, *fd.header_paths):
        if p and p != "/dev/null" and p.startswith("refs/"):
            findings.append(Finding("refs-touched", p, "diff modifies a frozen refs/ path"))
            break
    if fd.unreadable or any("\0" in p for p in (fd.old_path, fd.new_path, *fd.header_paths)):
        findings.append(Finding("unreadable-header", path or "?", "a diff header this reader cannot parse is refused"))
    if fd.binary:
        findings.append(Finding("binary-patch", path, "a binary patch cannot be checked; a test change is text"))
    deleted = fd.deleted or fd.new_path == "/dev/null"
    source = fd.source or fd.old_path
    if fd.renamed and source and TEST_FILE.search(source):
        dest = fd.destination or fd.new_path
        same_dir = dest.rsplit("/", 1)[0] == source.rsplit("/", 1)[0] if "/" in source or "/" in dest else True
        if not TEST_FILE.search(dest) or not same_dir:
            findings.append(Finding("test-file-moved", path, f"{source} renamed to {dest}"))
    if deleted and fd.old_path and TEST_FILE.search(fd.old_path) and not _test_names(fd.removed):
        findings.append(Finding("test-deleted", path, f"{fd.old_path} deleted"))

    # added selections: more of a marker added than removed
    for rule, pattern in (("skip-added", SKIP), ("xfail-added", XFAIL), ("deselect-added", DESELECT),
                          ("k-not-added", K_NOT)):
        if _count(pattern, fd.added) > _count(pattern, fd.removed):
            line = next(a for a in fd.added if pattern.search(a) and not _is_comment(a))
            findings.append(Finding(rule, path, line.strip()))
    for a in fd.added:
        if NEGATIVE_FILTER.search(a):
            findings.append(Finding("negative-filter", path, a.strip()))

    removed_tests = _test_names(fd.removed)
    added_tests = set(_test_names(fd.added))
    for name in removed_tests:
        if name not in added_tests:
            findings.append(Finding("test-deleted", path, f"{name} removed"))

    commented_added = [a for a in fd.added if _is_comment(a) and (ASSERT_MACRO.search(a) or
                                                                  re.search(r"#\s*assert\b", a))]
    commented_skels = {_skeleton_assert(re.sub(r"^\s*(//|#)\s*", "", a)) for a in commented_added}
    for a in commented_added:
        findings.append(Finding("assertion-commented", path, a.strip()))

    removed_asserts = [r for r in fd.removed if _is_assert(r)]
    added_asserts = [a for a in fd.added if _is_assert(a)]
    add_pool: dict[str, list[str]] = {}
    for a in added_asserts:
        add_pool.setdefault(_skeleton_assert(a), []).append(a)
    deleted_whole = {n for n in removed_tests if n not in added_tests}
    for r in removed_asserts:
        sk = _skeleton_assert(r)
        if add_pool.get(sk):
            a = add_pool[sk].pop(0)
            if _macro_kind(r) == "ASSERT" and _macro_kind(a) == "EXPECT":
                findings.append(Finding("assert-downgrade", path, f"{r.strip()} -> {a.strip()}"))
            nr, na = _nums(r), _nums(a)
            if nr != na:
                if _is_tolerance_context(r):
                    tr, ta = _tolerances(r), _tolerances(a)
                    if tr and ta and any(y > x for x, y in zip(tr, ta)):
                        findings.append(Finding("tolerance-widened", path, f"{r.strip()} -> {a.strip()}"))
                    rest_r, rest_a = list(nr), list(na)
                    for v in tr:
                        if v in rest_r:
                            rest_r.remove(v)
                    for v in ta:
                        if v in rest_a:
                            rest_a.remove(v)
                    if rest_r != rest_a:  # the expected value moved, whatever the tolerance did
                        findings.append(Finding("threshold-change", path, f"{r.strip()} -> {a.strip()}"))
                else:
                    findings.append(Finding("threshold-change", path, f"{r.strip()} -> {a.strip()}"))
        elif sk in commented_skels:
            pass  # already reported as assertion-commented
        elif not deleted_whole:
            findings.append(Finding("assertion-deleted", path, r.strip()))

    rem_tol = [r for r in fd.removed if TOL_KW.search(r) and not _is_assert(r)]
    add_tol_pool: dict[str, list[str]] = {}
    for a in fd.added:
        if TOL_KW.search(a) and not _is_assert(a):
            add_tol_pool.setdefault(_skeleton_line(a), []).append(a)
    for r in rem_tol:
        sk = _skeleton_line(r)
        if add_tol_pool.get(sk):
            a = add_tol_pool[sk].pop(0)
            nr, na = _nums(r), _nums(a)
            if nr and na and na[-1] > nr[-1]:
                findings.append(Finding("tolerance-widened", path, f"{r.strip()} -> {a.strip()}"))

    return findings


def scan_text(text: str) -> list[Finding]:
    findings: list[Finding] = []
    for fd in parse(text):
        findings.extend(scan_filediff(fd))
    return findings
