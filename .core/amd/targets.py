"""Target profiles: what an AMD target is, read from amd/targets/<id>.yaml.

A target profile carries the facts the rest of the AMD layer used to hard-code:
the architecture name rocminfo reports (`arch`), the wavefront size, the
`rocm-smi --showproductname` line that names the card, and the ROCm versions
validated on it. Each profile is written from live captures stored under
tests/fixtures/amd/<id>/ with their command, date and host, and says so with
`verified: true` and `captured: {command, date, host}`.

`load_target` refuses:
  * an id that is not a plain name, and the reserved word "common" (it marks a
    common gate's cell in evidence and in project.yaml, never a target);
  * an id with no `<targets_dir>/<id>.yaml` (exactly `.yaml`, as core.project
    checks it);
  * a profile that is not valid YAML, breaks contracts/target.schema.json,
    names an id other than its file name, or whose product_match is no regex;
  * a profile with `verified: false`: an uncaptured profile is a guess, and a
    guess about the device is not something a gate may stand on. No Instinct
    profile exists until one is captured on a machine that has the card.

`targets_dir` defaults to CORE_ROOT/amd/targets -- the same default as
core.project -- and tests point it at fixture profiles.

Matching is exact: `matches_arch` compares the whole name, so a profile for
one architecture never claims a sibling whose name it is a prefix of.

`parse_rocminfo` reads a rocminfo report into agents. An unknown format
raises UnrecognisedReportError; it never returns an empty answer.

CLI:
    python3.10 -I bin/aec amd.targets validate ID [--targets-dir DIR]
exit 0 when the profile loads, 2 when it is refused or the usage is wrong.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

import jsonschema
import yaml

from core.messages import schema_problem, yaml_problem

from core.paths import CORE_ROOT

SCHEMA_PATH = CORE_ROOT / "contracts" / "target.schema.json"
DEFAULT_TARGETS_DIR = CORE_ROOT / "amd" / "targets"
PROFILE_SUFFIX = ".yaml"
COMMON = "common"
# run_wrapper: whole-element placeholders the core substitutes (agreed with A7).
RUN_WRAPPER_PLACEHOLDERS = ("{python}", "{aec}", "{target}", "{telemetry}")
ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


class TargetError(ValueError):
    """A target id is unknown, reserved or malformed, or its profile is refused."""


class UnrecognisedReportError(ValueError):
    """A tool report is not in a format this parser knows. Never read as empty."""


@dataclass(frozen=True)
class Agent:
    """One HSA agent from a rocminfo report."""
    name: str
    uuid: str
    device_type: str
    marketing_name: str | None
    wave_size: int | None


@dataclass(frozen=True)
class Target:
    id: str
    family: str
    arch: str
    wave_size: int
    product_match: str
    rocm: tuple[str, ...]
    verified: bool
    captured: dict = field(compare=False)
    run_wrapper: tuple | None = None

    def matches_arch(self, name: str) -> bool:
        """True iff `name` is exactly this target's architecture."""
        return name.strip() == self.arch

    def matches_product(self, text: str) -> bool:
        """True iff product_match is found in some line of `text`."""
        rx = re.compile(self.product_match)
        return any(rx.search(line) for line in text.splitlines())

    def devices(self, agents) -> tuple[Agent, ...]:
        """The GPU agents that are this target, in report order."""
        return tuple(a for a in agents if a.device_type == "GPU" and self.matches_arch(a.name))


def _schema() -> dict:
    return json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))


def load_target(target_id: str, targets_dir: Path | None = None) -> Target:
    """Load and check the profile of `target_id`. Raises TargetError."""
    if not isinstance(target_id, str) or not ID_PATTERN.match(target_id):
        raise TargetError(f"target id {target_id!r} is not a plain name "
                          f"(pattern {ID_PATTERN.pattern})")
    if target_id == COMMON:
        raise TargetError(f"{COMMON!r} is reserved: it marks a common gate's cell, never a target")
    tdir = DEFAULT_TARGETS_DIR if targets_dir is None else Path(targets_dir)
    path = tdir / f"{target_id}{PROFILE_SUFFIX}"
    if not path.is_file():
        raise TargetError(f"unknown target {target_id!r}: no profile {path}")
    try:
        doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError) as e:
        raise TargetError(f"{path}: unreadable profile ({type(e).__name__})") from None
    except yaml.YAMLError as e:
        raise TargetError(f"{path}: unreadable profile ({yaml_problem(e)})") from None
    try:
        jsonschema.validate(doc, _schema())
    except jsonschema.ValidationError as e:
        where = "/".join(str(p) for p in e.absolute_path) or "<root>"
        raise TargetError(f"{path}: {where}: {schema_problem(e)}") from None
    if doc["id"] != target_id:
        raise TargetError(f"{path}: id {doc['id']!r} differs from the file name {target_id!r}")
    try:
        re.compile(doc["product_match"])
    except re.error as e:
        raise TargetError(f"{path}: product_match is not a regex ({e})") from None
    wrapper = doc.get("run_wrapper")
    if wrapper is not None:
        bad = [w for w in wrapper if ("{" in w or "}" in w) and w not in RUN_WRAPPER_PLACEHOLDERS]
        if bad:
            raise TargetError(f"{path}: run_wrapper element(s) {bad} are not whole placeholders "
                              f"({', '.join(RUN_WRAPPER_PLACEHOLDERS)}); nothing is interpolated inside a string")
        if "{telemetry}" not in wrapper:
            raise TargetError(f"{path}: run_wrapper names no {{telemetry}}: the wrapper would write nowhere")
    if doc["verified"] is not True:
        raise TargetError(f"{path}: verified is false -- a profile not checked against live "
                          f"captures on a host with the device is refused")
    return Target(id=doc["id"], family=doc["family"], arch=doc["arch"],
                  wave_size=doc["wave_size"], product_match=doc["product_match"],
                  rocm=tuple(doc["rocm"]), verified=True, captured=dict(doc["captured"]),
                  run_wrapper=tuple(wrapper) if wrapper is not None else None)


_FIELD = re.compile(r"^  (Name|Uuid|Device Type|Marketing Name|Wavefront Size):\s+(.*?)\s*$")
_AGENT = re.compile(r"^Agent (\d+)\s*$")
_WAVE = re.compile(r"^(\d+)(\(0x[0-9a-fA-F]+\))?$")


def parse_rocminfo(text: str) -> tuple[Agent, ...]:
    """The agents of a rocminfo report, in report order.

    Only top-level agent fields (two-space indent) are read, so the ISA names
    nested deeper are never taken for the agent's name. Raises
    UnrecognisedReportError when the report has no agent section, no agent,
    no end marker, an agent lacking Name, Uuid or Device Type or listing one
    of them twice, or a GPU agent without a readable Wavefront Size.
    """
    lines = text.splitlines()
    if not any(ln.strip() == "HSA Agents" for ln in lines):
        raise UnrecognisedReportError("not a rocminfo report: no 'HSA Agents' section")
    if not any(ln.strip() == "*** Done ***" for ln in lines):
        raise UnrecognisedReportError("rocminfo report is truncated: no '*** Done ***' line")
    blocks: list[dict] = []
    for ln in lines:
        m = _AGENT.match(ln)
        if m:
            blocks.append({"#": m.group(1)})
            continue
        f = _FIELD.match(ln)
        if f and blocks:
            if f.group(1) in blocks[-1]:
                raise UnrecognisedReportError(
                    f"rocminfo agent {blocks[-1]['#']} lists {f.group(1)!r} twice")
            blocks[-1][f.group(1)] = f.group(2)
    if not blocks:
        raise UnrecognisedReportError("rocminfo report lists no agent")
    agents = []
    for b in blocks:
        missing = [k for k in ("Name", "Uuid", "Device Type") if not b.get(k)]
        if missing:
            raise UnrecognisedReportError(f"rocminfo agent {b['#']} lacks {', '.join(missing)}")
        wave = None
        if "Wavefront Size" in b:
            w = _WAVE.match(b["Wavefront Size"])
            if not w:
                raise UnrecognisedReportError(
                    f"rocminfo agent {b['#']}: unreadable Wavefront Size {b['Wavefront Size']!r}")
            wave = int(w.group(1))
        if b["Device Type"] == "GPU" and wave is None:
            raise UnrecognisedReportError(f"rocminfo GPU agent {b['#']} has no Wavefront Size")
        agents.append(Agent(name=b["Name"], uuid=b["Uuid"], device_type=b["Device Type"],
                            marketing_name=b.get("Marketing Name"), wave_size=wave))
    return tuple(agents)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python3.10 -I bin/aec amd.targets")
    sub = parser.add_subparsers(dest="cmd")
    val = sub.add_parser("validate", help="load one target profile")
    val.add_argument("target_id")
    val.add_argument("--targets-dir", type=Path, default=None,
                     help=f"target profile directory (default: {DEFAULT_TARGETS_DIR})")
    try:
        args = parser.parse_args(argv)
    except SystemExit as e:
        return 2 if e.code else 0
    if args.cmd != "validate":
        parser.print_usage(sys.stderr)
        return 2
    try:
        t = load_target(args.target_id, targets_dir=args.targets_dir)
    except TargetError as e:
        print(f"amd.targets: {e}", file=sys.stderr)
        return 2
    print(f"amd.targets: {t.id} ok -- {t.family}, {t.arch}, wave {t.wave_size}, rocm {', '.join(t.rocm)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
