"""The secrets check: is the project's credential file in place and safe?

Credentials (for example an LLM gateway key) live in an untracked `.env` in
the enablement project. The committed `.env.template` lists the variable
names with empty values. The agent never asks the human for a key and never
prints one: it names the file and the variable names, and this check
verifies the rest.

    python3.10 -I bin/aec core.secrets check [--root DIR] [--template FILE] [--env FILE]

    defaults: --root is the project root (core.paths), --template is
    <root>/.env.template, --env is <root>/.env

Exit 0: the file exists, is untracked and ignored by git, and every template
name has a non-empty value. Exit 1: problems, each named on stderr. Exit 2:
malformed input (unreadable or malformed file, a template that assigns a
value, a root outside git, no project).

**No value ever leaves this module.** Problems and errors are built only from
variable names, line numbers and paths. A malformed line is reported by its
number, never by its text. Errors are raised outside any `except` block, so
no original exception (which may carry file content) is attached to them,
not even as `__context__`.
"""
from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path

NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
LINE = re.compile(r"^(?:export[ \t]+)?([^=\s]+)[ \t]*=(.*)$")


class SecretsInputError(ValueError):
    """Malformed input. The message never contains a value."""


def _read_lines(path: Path, what: str) -> list[str]:
    # The errors are raised after the `except` block, not inside it: even
    # `raise ... from None` keeps the original exception as __context__, and
    # a UnicodeDecodeError carries the raw bytes of the file - the secret.
    try:
        data = path.read_bytes()
    except OSError:
        data = None
    if data is None:
        raise SecretsInputError(f"{what} {path} cannot be read")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        text = None
    if text is None:
        raise SecretsInputError(f"{what} {path} is not valid UTF-8")
    return text.splitlines()


def _unquote(raw: str) -> str:
    value = raw.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        value = value[1:-1]
    return value.strip()


def assignments(path: Path, what: str) -> list[tuple[int, str, str]]:
    """(line number, name, value) for every assignment in a dotenv-style
    file. Blank lines and `#` comments are skipped; anything else that is not
    `NAME=value` (optionally prefixed with `export`) is malformed and
    reported by line number only."""
    out = []
    for number, line in enumerate(_read_lines(path, what), 1):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        m = LINE.match(stripped)
        if not m or not NAME.fullmatch(m.group(1)):
            raise SecretsInputError(f"{what} {path}: line {number} is not a NAME=value assignment")
        out.append((number, m.group(1), _unquote(m.group(2))))
    return out


def template_names(template: Path) -> list[str]:
    """The names a template requires. A template holds names only: a line
    that assigns a value is malformed (a value in a tracked file is a leak)."""
    names = []
    for number, name, value in assignments(template, "template"):
        if value:
            raise SecretsInputError(f"template {template}: line {number} ({name}) assigns a value; "
                                    f"a template holds names only")
        names.append(name)
    return names


def _git(root: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True)


def check(root: Path, *, template: Path, env_file: Path) -> list[str]:
    """Problems with the project's credential file, by name and path only.
    An empty list means: the file exists, is untracked and ignored by git, and
    every template name has a non-empty value. Raises SecretsInputError on
    malformed input."""
    root = Path(root)
    if _git(root, "rev-parse", "--is-inside-work-tree").stdout.strip() != "true":
        raise SecretsInputError(f"{root} is not inside a git work tree; cannot tell whether "
                                f"the env file is tracked or ignored")
    names = template_names(template)
    problems: list[str] = []
    try:
        rel = str(Path(env_file).resolve().relative_to(root.resolve()))
    except ValueError:
        rel = str(env_file)
    if _git(root, "ls-files", "--error-unmatch", "--", rel).returncode == 0:
        problems.append(f"{rel} is tracked by git; remove it from the index and keep it untracked")
    if not Path(env_file).exists():
        if not names:  # no credential declared: nothing to keep, nothing missing
            return problems
        problems.append(f"{rel} is missing; create it and fill in: {', '.join(names)}")
        return problems
    if _git(root, "check-ignore", "-q", "--no-index", "--", rel).returncode != 0:
        problems.append(f"{rel} is not ignored by git; add it to .gitignore")
    values = {name: value for _, name, value in assignments(Path(env_file), "env file")}
    for name in names:
        if name not in values:
            problems.append(f"{name} is not set in {rel}")
        elif not values[name]:
            problems.append(f"{name} is empty in {rel}")
    return problems


# --- leaks in files that get committed ------------------------------------------
#
# Used by the pre-commit tripwire (core.tripwire) on captured fixtures and
# evidence. Same rule as above: only names and line numbers come out.

SECRET_NAME = re.compile(r"(?:token|secret|password|passwd|api[_-]?key|apikey|"
                         r"private[_-]?key|access[_-]?key|secret[_-]?key|credentials?|pwd|"
                         r"[_.-]pass)$", re.I)
# Review session 9's finding 21 on r183. `pass` counts as the LAST COMPONENT of a key (db_pass, DB_PASS,
# user.pass), never as a key on its own: bare `pass` is the core's own word for a green result
# ("pass": 3 in evidence/gpu_series_passes.jsonl, "pass: exit 0" in a capture), and an alarm on it would
# refuse the core's evidence. A *pwd key with a PATH value is a working directory, not a secret; a *pass
# key with a plain number counts passes.
_PATH_VALUE = re.compile(r"""\A["']?(?:/|~|\.{1,2}/)""")
_NUMBER = re.compile(r"""\A["']?[0-9]+["']?\Z""")


def is_secret(name: str, value: str, *, alarm: bool = False) -> bool:
    """Whether `name` assigned `value` is a credential: the name rule and an actual value. For the
    ALARM only (an automated review of e4f9b32: an exemption must never leave a value unmasked), PWD
    or OLDPWD holding a path is the working directory, and a *pass key holding a plain number is a
    count; masking takes every such value."""
    if not SECRET_NAME.search(name) or not _has_value(value):
        return False
    if not alarm:
        return True
    low, value = name.lower(), value.strip()
    if name in ("PWD", "OLDPWD") and _PATH_VALUE.match(value):  # the environment's exact names only
        return False
    return not (low.endswith("pass") and _NUMBER.match(value))


ENV_NAMES = frozenset({"PATH", "HOME", "USER", "SHELL", "PWD", "OLDPWD", "LANG", "LOGNAME", "HOSTNAME",
                       "TERM", "SHLVL", "MAIL", "DISPLAY", "XDG_RUNTIME_DIR", "SSH_AUTH_SOCK"})
ENV_DUMP_MIN = 4  # distinct well-known environment variables with values make a dump
_QUOTED_KEY = re.compile(r"""["']([A-Za-z_][\w.-]*)["']\s*:\s*("(?:[^"\\]|\\.)*"|'[^']*'|[^,{}\[\]\s]+)""")
_BARE_KEY = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][\w.-]*)\s*[:=]\s*(.*?)\s*,?\s*$")
_EMPTY = frozenset({"", "null", "~", "none"})


def _pairs(line: str) -> list[tuple[str, str]]:
    pairs = [(m.group(1), m.group(2)) for m in _QUOTED_KEY.finditer(line)]
    if not pairs:
        m = _BARE_KEY.match(line)
        if m:
            pairs.append((m.group(1), m.group(2)))
    return pairs


def _has_value(raw: str) -> bool:
    return _unquote(raw).lower() not in _EMPTY


# A credential INSIDE a line (review session 9's finding 18 on r180): a crashed program's line
# such as `error: ... GITHUB_TOKEN=ghp_...` lands in an artifact's first_errors, a JSON string, where
# the line-start forms above never look. INLINE finds a credential-named KEY=value or KEY: value
# anywhere in a line, the key and the value possibly quoted, the quotes possibly escaped (a JSON
# string inside a JSON string); TOKEN_SHAPES are tokens recognisable without a key.
# The key may follow `-`, `--` or `.` (`--password=x`, `-Dapp.password=x`): only a word character
# before it means it is the tail of another word. The VALUE is found by _value(): a quoted one runs to
# its matching closing quote (escaped as it was opened), an unquoted one to the next whitespace --
# never cut at punctuation, so no tail of it is left in the clear.
INLINE = re.compile(r"""(?<![A-Za-z0-9_])(\\*["'])?([A-Za-z_][A-Za-z0-9_.-]*)(\\*["'])?[ \t]*([:=])[ \t]*"""
                    r"""(\\*["'])?""")
# For the ALARM only (leaked_names: a false alarm refuses a commit): with `:` in free text a key must
# look like one, not like a word of prose ("no credential: where it stops") -- quoted, or holding
# `_`, `-`, `.` or a capital. Masking (mask_inline) never skips: a masked word of prose costs less
# than a leaked value.
_KEYLIKE = re.compile(r"[_.\-A-Z]")
_TRAILING_QUOTES = re.compile(r"""(?:\\*["'])+$""")
# A command-line flag whose value follows after a space (`--api-key VALUE`, `-password VALUE`): the
# next word is the value unless it is another flag.
FLAG = re.compile(r"""(?<![A-Za-z0-9_])--?([A-Za-z][A-Za-z0-9_.-]*)[ \t]+(\\*["'])?""")
# For the ALARM only: the next word is another flag (`--password-file --other`), not a value. Masking
# masks the next word whatever it is: a secret may begin with `-`.
_NEXT_FLAG = re.compile(r"--?[A-Za-z][A-Za-z0-9_.-]*(?:=|$)")


def _value(line: str, start: int, opened: str | None) -> tuple[int, int] | None:
    """(start, end) of an assignment's value beginning at `start`: up to the matching `opened` quote,
    or to the end of the line when it never closes; unquoted, up to the next whitespace, without the
    closing quotes of an enclosing string."""
    if opened:
        # The closing quote is `opened` again with NO extra backslash before it. Any extra backslash
        # means an escaped quote at some level -- `\"` inside "...", `\\\"` inside \"...\" (a JSON
        # string in a JSON string) -- so it is part of the value: when unsure, mask more. No such
        # closing quote: the value runs to the end of the line.
        end, at = len(line), start
        while True:
            hit = line.find(opened, at)
            if hit < 0:
                break
            extra, k = 0, hit - 1
            while k >= start and line[k] == "\\":
                extra, k = extra + 1, k - 1
            if extra == 0:
                end = hit
                break
            at = hit + 1
    else:
        m = re.compile(r"\S+").match(line, start)
        if not m:
            return None
        end = start + len(_TRAILING_QUOTES.sub("", m.group(0)))
    return (start, end) if end > start else None
TOKEN_SHAPES = (
    ("github token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{40,})")),
    ("anthropic key", re.compile(r"\bsk-ant-[A-Za-z0-9_-]{20,}")),
    ("aws access key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("slack token", re.compile(r"\bxox[abposr]-[A-Za-z0-9-]{10,}")),
    ("bearer token", re.compile(r"\bBearer[ \t]+([A-Za-z0-9._~+/-]{16,}=*)")),
)
REDACTED_PREFIX = "<redacted"


def inline_findings(line: str, *, alarm: bool = False) -> list[tuple[str, int, int]]:
    """(name, start, end) of every credential VALUE inside `line`: a credential-named assignment
    anywhere (named by its key) and every known token shape (named by the shape). Spans only.
    `alarm` (leaked_names): a `:` after an unquoted key that looks like a word of prose is not
    reported; for masking it always is."""
    found = []
    for label, pattern in TOKEN_SHAPES:
        for m in pattern.finditer(line):
            span = m.span(1) if pattern.groups else m.span(0)
            found.append((label, *span))
    for m in INLINE.finditer(line):
        quoted, name, sep = bool(m.group(1) or m.group(3)), m.group(2), m.group(4)
        if not SECRET_NAME.search(name):
            continue
        if alarm and sep == ":" and not quoted and not _KEYLIKE.search(name):
            continue
        span = _value(line, m.end(), m.group(5))
        if span is None:
            continue
        value = line[span[0]:span[1]]
        if is_secret(name, value, alarm=alarm) and not value.startswith(REDACTED_PREFIX):
            found.append((name, *span))
    for m in FLAG.finditer(line):
        name = m.group(1)
        if not SECRET_NAME.search(name):
            continue
        span = _value(line, m.end(), m.group(2))
        if span is None:
            continue
        value = line[span[0]:span[1]]
        if alarm and not m.group(2) and _NEXT_FLAG.fullmatch(value):
            continue
        if is_secret(name, value, alarm=alarm) and not value.startswith(REDACTED_PREFIX):
            found.append((name, *span))
    return found


def mask_inline(text: str) -> str:
    """`text` with every value inline_findings() names replaced by a fixed marker: `<redacted>` after a
    key (the key stays), `<redacted github token>` and the like for a token shape. Never derived from
    the value."""
    out = []
    for line in text.split("\n"):
        spans = sorted(inline_findings(line), key=lambda f: f[1])
        merged: list[list] = []
        for name, start, end in spans:  # overlapping spans (a token assigned to a key): the widest wins
            if merged and start < merged[-1][2]:
                merged[-1][2] = max(merged[-1][2], end)
                continue
            merged.append([name, start, end])
        for name, start, end in reversed(merged):
            marker = MARK_SHAPE.format(name) if any(name == label for label, _ in TOKEN_SHAPES) else MARK_KEY
            line = line[:start] + marker + line[end:]
        out.append(line)
    return "\n".join(out)


MARK_KEY = "<redacted>"
MARK_SHAPE = "<redacted {}>"


def leaked_names(text: str, *, inline: bool = True) -> list[tuple[int, str]]:
    """(line number, name) for every TOKEN/SECRET/PASSWORD-style assignment with a value,
    in dotenv, shell, YAML or JSON form, and every credential inside a line -- an assignment
    anywhere in it, a JSON string's included, or a known token shape (named by the shape).
    Never the value.

    `inline` (default): the KEY=value-anywhere alarm too -- for what the core writes or captures
    (evidence/, tests/fixtures/captured/, intake/: first_errors, logs). Without it (any other blob,
    a library's source and its history, which can never be renamed): the line-start forms and the
    token SHAPES only, so `if (token == NULL)` or `char *password = getpass(...)` is no alarm while
    a real token still is (review session 9's finding 22 on r183). Masking (mask_inline) is
    unchanged everywhere.

    A name is credential-like when it ENDS in one of the words, joined or not
    (API_TOKEN, GITHUBTOKEN, client_secret): a false alarm costs a rename, a
    miss costs a leak. max_tokens or token_count do not end in one."""
    out = []
    for number, line in enumerate(text.splitlines(), 1):
        names = []
        for name, raw in _pairs(line):
            if is_secret(name, _unquote(raw), alarm=True):
                names.append(name)
        if inline:
            names += [name for name, _, _ in inline_findings(line, alarm=True)]
        else:
            labels = {label for label, _ in TOKEN_SHAPES}
            names += [name for name, _, _ in inline_findings(line, alarm=True) if name in labels]
        for name in dict.fromkeys(names):
            out.append((number, name))
    return out


def env_dump_names(text: str) -> list[str]:
    """The well-known environment variables assigned a value in `text`, when there are at
    least ENV_DUMP_MIN of them (an environment dump); [] otherwise. Names only."""
    seen = []
    for line in text.splitlines():
        for name, raw in _pairs(line):
            if name in ENV_NAMES and name not in seen and _has_value(raw):
                seen.append(name)
    return seen if len(seen) >= ENV_DUMP_MIN else []


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="python3.10 -I bin/aec core.secrets",
                                     description="check the project's credential file; never prints a value")
    sub = parser.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("check")
    c.add_argument("--root", type=Path)
    c.add_argument("--template", type=Path)
    c.add_argument("--env", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.root is None:
            from core.paths import ProjectNotFoundError, project_root
            try:
                args.root = project_root()
            except ProjectNotFoundError as exc:
                print(f"secrets: {exc}", file=sys.stderr)
                return 2
        root = args.root.resolve()
        problems = check(root, template=args.template or root / ".env.template",
                         env_file=args.env or root / ".env")
    except SecretsInputError as exc:
        print(f"secrets: malformed input: {exc}", file=sys.stderr)
        return 2
    if problems:
        print("secrets: FAIL", file=sys.stderr)
        for p in problems:
            print(f"  {p}", file=sys.stderr)
        return 1
    template = args.template or root / ".env.template"
    if not template_names(template):
        print("secrets: OK -- the template declares no name: no credential is needed")
        return 0
    print("secrets: OK -- the env file is in place, untracked, ignored, and every name is set")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
