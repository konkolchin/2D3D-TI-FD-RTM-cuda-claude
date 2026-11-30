"""Messages about a bad input that never echo the input's values.

A file the core reads may hold a credentialed URL, a token pasted into the
wrong field, anything. Two library messages repeat it: a YAML syntax error
prints a snippet of the offending line, and a jsonschema error repr's the
instance that broke the rule. Every message about an input goes through here
instead, and says WHERE (line and column; the field path) and WHICH RULE,
never WHAT the value was.

    yaml_problem(exc)       "not valid YAML at line L, column C"
    schema_problem(err)     "breaks the schema rule `type` ('string')": the
                            rule and the schema's own value for it (the
                            schema is ours, not the input), shown only when
                            short; for `additionalProperties`, the unknown
                            key names
    schema_path(parts)      a field path: `a.b[2].c`
    shown_key(key)          a key of the input as it may be shown: a key is
                            input too, and one that does not look like a
                            field name (letters, digits, `_`, `-`, at most 32
                            characters, no long unbroken run, no token
                            prefix) is replaced by KEY_NOT_SHOWN. A short
                            random secret that looks like a field name
                            cannot be told from one: the rule stops token
                            shapes, not every secret
"""
from __future__ import annotations

import re

SHOWN_SCHEMA_VALUE = 120
KEY_NOT_SHOWN = "<a key not shown>"
_FIELD_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,31}$")
_TOKEN_PREFIX = re.compile(r"^(gh[pousr]_|github_pat_|glpat-|xox[abpr]-|sk-|AKIA|ASIA|AIza|ya29\.)", re.IGNORECASE)
_LONG_RUN = re.compile(r"[A-Za-z0-9]{21,}")


def shown_key(key) -> str:
    """`key` when it looks like a field name; KEY_NOT_SHOWN otherwise."""
    if (isinstance(key, str) and _FIELD_NAME.match(key) and not _TOKEN_PREFIX.match(key)
            and not _LONG_RUN.search(key)):
        return key
    return KEY_NOT_SHOWN


def yaml_problem(exc) -> str:
    """Where a YAML document stopped parsing; never its text."""
    mark = getattr(exc, "problem_mark", None) or getattr(exc, "context_mark", None)
    if mark is not None:
        return f"not valid YAML at line {mark.line + 1}, column {mark.column + 1}"
    return "not valid YAML"


def schema_path(parts) -> str:
    out = ""
    for part in parts:
        if isinstance(part, int):
            out += f"[{part}]"
        else:
            out += f".{part}" if out else str(part)
    return out


def _scalar(value) -> bool:
    return isinstance(value, (str, int, float, bool)) or value is None


def schema_problem(err) -> str:
    """Which rule a jsonschema ValidationError broke, from the schema's side only."""
    rule = err.validator
    if rule == "additionalProperties" and isinstance(err.instance, dict):
        known = set((err.schema or {}).get("properties", {}))
        unknown = sorted(shown_key(k) for k in err.instance if k not in known)
        return f"unknown field(s): {', '.join(unknown)}"
    if rule == "required" and isinstance(err.instance, dict):
        missing = [k for k in err.validator_value if k not in err.instance]
        return f"required field(s) missing: {', '.join(missing)}"
    value = err.validator_value
    shown = ""
    if _scalar(value) or (isinstance(value, list) and all(_scalar(v) for v in value)):
        text = repr(value)
        if len(text) <= SHOWN_SCHEMA_VALUE:
            shown = f" ({text})"
    return f"breaks the schema rule `{rule}`{shown}"
