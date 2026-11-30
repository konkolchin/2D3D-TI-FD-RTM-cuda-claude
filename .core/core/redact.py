"""The core's one credential redactor for git remotes and the text around them.

THE CORE NEVER PRINTS A REMOTE BEYOND ITS HOST. Parsing a remote to cut the
secret out of it failed five times (a password may hold `?`, `#`, `/`, `@`,
`:`, a quote, a space, a tab or a newline, and two parses are then
possible), so nothing after the host is ever shown: no userinfo, no path,
no query, no fragment.

    url(u)            one remote, as it may be shown: scheme and host (and
                      port), or the bare host of an scp-like remote, or
                      SOURCE_MARK when no host can be established with
                      certainty. A bare local path prints unchanged.
    secret_parts(u)   the credential strings of one remote
    text(s, *sources) defence in depth for a message: every remote-looking
                      token rebuilt through url(), every secret part of the
                      given sources masked

When two parses are possible, the one that hides more wins.

Nothing is ever derived from the secret-bearing string either: no hash, not
even a truncated one (a short hash of a string holding a guessable token is
an offline oracle for it). A message names a remote by what the project
already calls it (the component, or "the project remote") plus url().

How url() finds the host:

  * a `name::` transport prefix (git's remote-helper form) is kept;
  * `scheme://authority...`: the authority runs to the first `/`. If an `@`
    appears anywhere after it, the authority may have ended inside a
    password (`https://x/SECRET@host/`, `https://S:12/34x@host/`): no host
    is certain, SOURCE_MARK. Otherwise the host is what follows the LAST `@`
    of the authority;
  * scp-like `[user[:password]@]host:path`: the host is what follows the
    LAST `@` of the remote, up to the `:` (or `/`) after it;
  * a local path (no scheme, no `@`, no `host:` before a `/`) prints as is;
  * the host must look like a host (letters, digits, dots, hyphens, or a
    bracketed IPv6) and a port like a port, and the authority may hold no
    whitespace, quote or angle bracket; otherwise SOURCE_MARK.

text(s, *sources) is NOT the guarantee. The guarantee is that the core
does not print raw output of a tool that may echo a remote (git, curl,
pip): it reports the exit code and a message of its own, and keeps the raw
output in a file under the project's work/ directory (core.tree does).
text() is the defence in depth for what slips through: every token of `s`
that contains `://`, or an `@` followed by something host-like, is
replaced by its url(); a `user:password` token, or a scheme URL with no
`@`, right before such an `@` token (a password broken by a space or a
quote) is masked, the scheme URL as SOURCE_MARK; then every
secret part of each given source is masked as a whole token, whatever its
length for the userinfo, from MIN_VALUE characters for query, fragment and
path parameter values, never a query key.

Limits, said plainly: a credential printed by a tool in a shape this module
does not recognise can still pass text(), with or without the source. One
such shape is known: without the source, an scp-like user broken by a
space from the rest of its user (`S x@host:path`) cannot be told from a
word before `user@host:path`, and the word before stays. Pass
the source whenever a message may be about it (curl may report part of a
password as the host it could not resolve), and do not echo tool output at
all where you can.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

MARK = "<redacted>"
SOURCE_MARK = "<redacted source>"
MIN_VALUE = 8

_PREFIX = re.compile(r"\A([A-Za-z][A-Za-z0-9+.\-]*::)(?=.)", re.S)
_SCHEME = re.compile(r"\A([A-Za-z][A-Za-z0-9+.\-]*://)", re.S)
_HOST = re.compile(r"\A(?:[A-Za-z0-9](?:[A-Za-z0-9.\-]*[A-Za-z0-9])?|\[[0-9A-Fa-f:.]+\])\Z")
_PORT = re.compile(r"\A[0-9]{1,5}\Z")
_UNSAFE = re.compile(r"[\s'\"<>]")
_PIECES = re.compile(r"[\s:@?#&=;/'\"<>]+")
# A token of free text: no whitespace, quote or angle bracket.
_TOKEN = re.compile(r"[^\s'\"<>]+")
_HOSTLIKE_AFTER_AT = re.compile(r"@(?:\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9][A-Za-z0-9.\-]*)")
_USER_PASS = re.compile(r"\A[^\s/@:]+:[^\s/@]+\Z")


@dataclass
class Remote:
    prefix: str = ""
    scheme: str = ""
    userinfo: str = ""
    host: str = ""
    port: str = ""
    rest: str = ""     # everything after the host: path, query, fragment
    local: bool = False
    ok: bool = True


def _host_port(hostport: str) -> tuple[str, str, bool]:
    if _UNSAFE.search(hostport):
        return hostport, "", False
    if hostport.startswith("["):
        host, sep, after = hostport.partition("]")
        host += "]"
        if not sep or (after and not after.startswith(":")):
            return host, "", False
        port = after[1:]
        return host, port, bool(_HOST.match(host)) and (not after or bool(_PORT.match(port)))
    if hostport.count(":") > 1:
        return hostport, "", False
    host, colon, port = hostport.partition(":")
    return host, port, bool(_HOST.match(host)) and (not colon or bool(_PORT.match(port)))


def parse(u: str) -> Remote:
    """The one parse every function here uses (see the module docstring)."""
    r = Remote()
    m = _PREFIX.match(u)
    if m and "://" in u[m.end():]:
        r.prefix, u = m.group(1), u[m.end():]
    m = _SCHEME.match(u)
    if m:
        r.scheme, rest = m.group(1), u[m.end():]
        authority, slash, path = rest.partition("/")
        if "@" in slash + path:
            # The authority may have ended inside a password: no host is
            # certain, and everything before the LAST @ may be secret.
            r.ok = False
            r.userinfo, r.rest = rest.rsplit("@", 1)
            return r
        if "@" in authority:
            r.userinfo, authority = authority.rsplit("@", 1)
        r.rest = slash + path
        if r.scheme.lower() == "file://" and authority == "" and not r.userinfo:
            return r
        r.host, r.port, r.ok = _host_port(authority)
        return r
    if "@" not in u and not re.match(r"\A[^/]*:", u):
        r.local = True
        return r
    if "@" in u:
        r.userinfo, u = u.rsplit("@", 1)
    m = re.match(r"\A(\[[^\]]*\]|[^:/]*)(.*)\Z", u, re.S)
    r.host, r.rest = m.group(1), m.group(2)
    r.ok = (bool(_HOST.match(r.host)) and not _UNSAFE.search(r.host)
            and (r.rest[:1] in (":", "/") or r.rest == ""))
    return r


def url(u: str) -> str:
    """One remote as it may be shown: scheme and host (and port), the bare
    host of an scp-like remote, a local path unchanged, or SOURCE_MARK."""
    r = parse(u)
    if r.local:
        return u
    if not r.ok:
        return SOURCE_MARK
    if r.scheme:
        return f"{r.prefix}{r.scheme}{r.host}{':' + r.port if r.port else ''}"
    return r.host


def _values(s: str, seps: str) -> list[str]:
    out = []
    for pair in re.split(f"[{seps}]", s):
        if "=" in pair:
            out.append(pair.split("=", 1)[1])
        elif pair:
            out.append(pair)
    return out


def secret_parts(u: str) -> list[str]:
    """The credential strings of remote `u`, by the parse url() uses: the
    userinfo (everything before the host's `@`, the last one), its user,
    its password and their pieces, whatever their length; and the values
    (never the keys) of its query, fragment and `;key=value` path parameters
    from MIN_VALUE characters. Longest first."""
    r = parse(u)
    parts = set()
    if r.userinfo:
        parts.add(r.userinfo)
        parts.update(r.userinfo.split(":", 1))
        parts.update(_PIECES.split(r.userinfo))
    rest, _, fragment = r.rest.partition("#")
    path, _, query = rest.partition("?")
    values = _values(query, "&;") + ([fragment] if fragment else [])
    for segment in path.split("/"):
        if ";" in segment:
            values += _values(segment.split(";", 1)[1], ";")
    for value in values:
        if len(value) >= MIN_VALUE:
            parts.add(value)
            parts.update(p for p in _PIECES.split(value) if len(p) >= MIN_VALUE)
    return sorted((p for p in parts if p), key=len, reverse=True)


def _mask(s: str, piece: str) -> str:
    return re.sub(rf"(?<![A-Za-z0-9_]){re.escape(piece)}(?![A-Za-z0-9_])", MARK, s)


_SCP_WITH_TAIL = re.compile(r"\A(?:\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9][A-Za-z0-9.\-]*):[^\s]*[?#;]")


def _is_remote_token(tok: str) -> bool:
    """`://`, an `@` followed by something host-like, or an scp-like
    `host:path` carrying a query, a fragment or a path parameter."""
    return "://" in tok or bool(_HOSTLIKE_AFTER_AT.search(tok)) or bool(_SCP_WITH_TAIL.match(tok))


def _rebuild_tokens(s: str) -> str:
    """Every remote-looking token rebuilt through url(); a `user:password`
    token right before one (a password broken by a space or a quote) masked."""
    tokens = list(_TOKEN.finditer(s))
    out, last = [], 0
    for i, m in enumerate(tokens):
        tok = m.group(0)
        stripped = tok.rstrip(",;.)]}")
        trail = tok[len(stripped):]
        replacement = tok
        joined_to_at = (i + 1 < len(tokens)
                        and _HOSTLIKE_AFTER_AT.search(tokens[i + 1].group(0))
                        and "://" not in tokens[i + 1].group(0)
                        and not s[m.end():tokens[i + 1].start()].strip(" \t\n'\""))
        if "://" in stripped and joined_to_at and "@" not in stripped.split("://", 1)[1].split("/", 1)[0]:
            # `https://S x@host/`: a space or a quote may have broken the
            # password; two parses are possible, and the one that hides more wins.
            replacement = SOURCE_MARK + trail
        elif _is_remote_token(stripped):
            replacement = url(stripped) + trail
        elif joined_to_at and (_USER_PASS.match(stripped) or tokens[i + 1].group(0).startswith("@")):
            # The next token starts with `@`: its user was cut off by a
            # space, a tab, a newline or a quote, and this token is that user.
            replacement = MARK + trail
        out.append(s[last:m.start()])
        out.append(replacement)
        last = m.end()
    out.append(s[last:])
    return "".join(out)


def text(s: str, *sources: str) -> str:
    """`s` with every secret part of `sources` masked and every
    remote-looking token shown by url(): defence in depth, not the guarantee
    (see the module docstring, and its limits)."""
    for source in sources:
        if source:
            s = s.replace(source, url(source))
    for source in sources:
        for piece in secret_parts(source):
            s = _mask(s, piece)
    # A credential INSIDE the text (core.secrets.mask_inline: a credential-named KEY=value or
    # KEY: value anywhere in a line, a known token shape), masked BEFORE the tokens are rebuilt so
    # no rebuilt piece can carry it; the key stays, the value never shows.
    from core import secrets
    s = secrets.mask_inline(s)
    return _rebuild_tokens(s)
