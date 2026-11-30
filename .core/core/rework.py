"""Rework bus: route a classified failure to the phase that owns it.

The classifier (core.classify) turns a failure into exactly one class; the
rework bus turns that class into a deterministic destination, with the
failing artifact attached so the routed phase knows what it is reworking. No
LLM in the path -- a pure table. The destinations are the phases of an
enablement project:

    port      -> port-loop  rework   (re-enter the porting loop: patch the source)
    env       -> preflight  rework   (fix the environment; NEVER patch source for env)
    harness   -> selftest   rework   (the pipeline itself is in doubt)
    known_gap -> --         continue (quarantined; do not block)
    flaky     -> hitl       hitl     (a human adjudicates instability)
    pass      -> --         continue (nothing to route)
    unclassified -> --      block    (silence is never green -- halts the gate)

An unknown class is an authoring bug and raises rather than being routed.

CLI:  python3.10 -I bin/aec core.rework CLASS [ARTIFACT]
      Prints the routing record as JSON; exit 1 for a blocking route, 2 for an
      unknown class or a usage error, 0 otherwise.
"""
from __future__ import annotations

import json
import sys

# class -> (destination, action). destination None means "no phase to enter".
_ROUTES: dict[str, tuple[str | None, str]] = {
    "port": ("port-loop", "rework"),
    "env": ("preflight", "rework"),
    "harness": ("selftest", "rework"),
    "known_gap": (None, "continue"),
    "pass": (None, "continue"),
    "flaky": ("hitl", "hitl"),
    "unclassified": (None, "block"),
}
_BLOCKING = {"block"}


def route(cls: str, artifact: str | None = None) -> dict:
    """Route a classified failure; raise ValueError on an unknown class."""
    if cls not in _ROUTES:
        raise ValueError(f"unknown class {cls!r}; expected one of {sorted(_ROUTES)}")
    destination, action = _ROUTES[cls]
    return {"class": cls, "destination": destination, "action": action, "artifact": artifact}


def format_log(record: dict) -> str:
    """A stable one-line audit string for the routing decision."""
    dest = record["destination"] or "--"
    art = record.get("artifact") or "--"
    return f"rework: class={record['class']} -> {dest} ({record['action']}) artifact={art}"


def main(argv: list[str]) -> int:
    if not argv or len(argv) > 2:
        print("usage: python3.10 -I bin/aec core.rework CLASS [ARTIFACT]", file=sys.stderr)
        return 2
    artifact = (argv[1] or None) if len(argv) == 2 else None
    try:
        record = route(argv[0], artifact)
    except ValueError as exc:
        print(f"rework: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(record))
    print(format_log(record), file=sys.stderr)
    return 1 if record["action"] in _BLOCKING else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
