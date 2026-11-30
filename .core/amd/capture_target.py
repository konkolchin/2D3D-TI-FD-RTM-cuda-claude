"""Capture a target profile on a host that has the card (B3). Run BY THE OWNER, by hand.

    python3.10 -I CORE/bin/aec amd.capture_target --arch gfx942 --host-label <label> --out DIR
        [--id ID] [--tools-dir DIR] [--rocm-root DIR]

Writes DIR/<id>.yaml in the shape of the core's own profiles (amd/targets/*.yaml) and, beside
it, DIR/captures/ with the raw outputs it was written from and their SHA256SUMS -- the way
tests/fixtures/amd/<id>/ holds the captures of the core's profile. Copy both into the core
(amd/targets/<id>.yaml, tests/fixtures/amd/<id>/) in a reviewed change.

READ-ONLY PROBES ONLY; no workload starts on the device and no process is signalled:
    01 rocm-smi --showpids          who holds the card (recorded, so a busy card shows)
    02 rocminfo (unmasked)          agent Name (arch), Wavefront Size, Marketing Name
    03 rocm-smi --showproductname   the Card Series line product_match must hit
    04 <rocm-root>/.info/version    through amd.toolchain (the one reader of that file)

EVERY FIELD IS ESTABLISHED OR NO PROFILE IS WRITTEN. A probe that fails, or a value that cannot
be read unambiguously, exits 1 naming the field(s). The outputs the probes did give are KEPT,
redacted, in DIR/captures/ (they were paid for), and the message prints how to derive the
profile from them offline once the cause is fixed: --from-captures DIR/captures (no probe runs;
the SHA256SUMS must hold; label and date come from the captures).
    arch, wave_size   a GPU agent named exactly --arch, one Wavefront Size for all of them
    product_match     ONE Card Series among the GPUs whose rocm-smi GFX Version is the arch
                      (the device's own line: Card Series need not equal rocminfo's Marketing
                      Name, e.g. "AMD Instinct MI300X OAM"); without GFX Version lines, the
                      series equal to the Marketing Name. The anchored pattern hits no other
                      device's line. This rule is first-time on Instinct: the core holds no
                      live Instinct capture yet
    family            "Instinct" or "Radeon" in that Card Series; anything else is refused
    rocm              the base version of the version file (amd.toolchain.rocm_version)
    showpids          the probe itself must answer
verified: true is set only by a capture in which all of these held. run_wrapper is the
core's sampler wrapper, the same for every target.

WHAT IS KEPT, AND WHAT IS NOT. The profile holds no identifier of the machine: captured.host
is the owner's --host-label, never the hostname; captured.command is fixed text. In the
captures every GPU UUID is replaced by a stable placeholder (GPU-0000000000000001, ... in
order of first appearance) that still parses, so the gates' parsers can be shown to work on
them; the headers carry the command, the UTC date and the label -- no path, no hostname, no
environment. Card SKU and similar product identifiers in rocm-smi's text stay: they name the
product, not the rented machine. The output is deterministic except for the capture date.

A NEW TARGET IN A FROZEN PROJECT: project.yaml `targets` is a protected key, and the freeze
records the target profiles; adding gfx942 after the freeze is a NEW FREEZE (the reference is
re-frozen, every cell re-earned). Capture the profile BEFORE freezing whenever a card is
available.

The dry run: --tools-dir tests/fixtures/amd-capture-fakes/bin --rocm-root
tests/fixtures/amd-capture-fakes/rocm replays the core's own live capture without a card
(tests/unit/check_capture_target.py runs it end to end, each probe failing in turn).
"""
from __future__ import annotations

import argparse
import datetime as _dt
import hashlib
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

from amd import host_profile, targets, toolchain

COMMAND = ("rocm-smi --showpids; env -u ROCR_VISIBLE_DEVICES rocminfo; rocm-smi --showproductname; "
           "cat <rocm-root>/.info/version")
RUN_WRAPPER = ["{python}", "-I", "{aec}", "amd.sampler", "--target", "{target}", "--out", "{telemetry}", "--"]
_LABEL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,62}$")
_UUID = re.compile(r"GPU-[0-9a-fA-F]{12,32}")
_SERIES = re.compile(r"^GPU\[(\d+)\]\s*:\s*Card Series:\s*(.*?)\s*$", re.MULTILINE)
_GFX = re.compile(r"^GPU\[(\d+)\]\s*:\s*GFX Version:\s*(\S+)\s*$", re.MULTILINE)
TIMEOUT_S = 120


class CaptureError(RuntimeError):
    """One or more fields could not be established: no profile is written. `raw` holds what the
    probes did answer, so the paid outputs are kept (redacted) even then."""

    def __init__(self, problems: list[str], raw: dict | None = None):
        self.problems = list(problems)
        self.raw = dict(raw or {})
        super().__init__("; ".join(self.problems))


def _runner(tools_dir: Path | None):
    """Run a probe tool by its name, from `tools_dir` when given (the dry run), else as named."""
    def run(argv, env):
        tool = str(Path(tools_dir) / argv[0]) if tools_dir else argv[0]
        proc = subprocess.run([tool, *argv[1:]], capture_output=True, text=True, env=dict(env), timeout=TIMEOUT_S)
        return proc.returncode, proc.stdout, proc.stderr
    return run


def _probe(run, argv: list[str], env) -> tuple[str | None, str | None]:
    """(stdout, None) or (None, why)."""
    try:
        code, out, err = run(argv, env)
    except (OSError, subprocess.SubprocessError) as exc:
        return None, f"{' '.join(argv)} cannot run ({type(exc).__name__})"
    if code != 0:
        return None, f"{' '.join(argv)} exited {code}: {str(err).strip()[:200]}"
    return out, None


class _Redactor:
    def __init__(self):
        self.seen: dict[str, str] = {}

    def __call__(self, text: str) -> str:
        def sub(m):
            uuid = m.group(0).lower()
            if uuid not in self.seen:
                self.seen[uuid] = f"GPU-{len(self.seen) + 1:016d}"
            return self.seen[uuid]
        return _UUID.sub(sub, text)


def _rocm_live(rocm_root):
    def read():
        return toolchain.rocm_version(rocm_root), toolchain.rocm_build(rocm_root), \
            Path(rocm_root or toolchain.ROCM_ROOT) / ".info" / "version"
    return read


def establish(arch: str, *, run, rocm_root: Path | None = None, rocm=None) -> tuple[dict, dict]:
    """(profile fields, {capture name: raw text}). Raises CaptureError naming every field missing,
    carrying the raw outputs the probes did give."""
    problems: list[str] = []
    raw: dict[str, str] = {}
    env = host_profile.unmasked_env()

    pids, why = _probe(run, ["rocm-smi", "--showpids"], env)
    if why:
        problems.append(f"showpids: {why}")
    else:
        raw["01-rocm-smi-showpids.txt"] = pids

    fields: dict = {}
    info, why = _probe(run, ["rocminfo"], env)
    marketing: set[str] = set()
    if why:
        problems.append(f"arch, wave_size: {why}")
    else:
        raw["02-rocminfo-unmasked.txt"] = info
        try:
            agents = [a for a in targets.parse_rocminfo(info) if a.device_type == "GPU"]
        except targets.UnrecognisedReportError as exc:
            agents = []
            problems.append(f"arch, wave_size: rocminfo's report is not recognised ({exc})")
        found = [a for a in agents if a.name == arch]
        waves = {a.wave_size for a in found}
        if not found:
            if agents or not problems:
                problems.append(f"arch: no GPU agent named {arch} on this host "
                                f"(seen: {', '.join(sorted({a.name for a in agents})) or 'none'})")
        elif len(waves) != 1 or None in waves:
            problems.append(f"wave_size: the {arch} agents report {sorted(map(str, waves))}, not one value")
        else:
            fields["arch"], fields["wave_size"] = arch, waves.pop()
            marketing = {a.marketing_name for a in found if a.marketing_name}

    names, why = _probe(run, ["rocm-smi", "--showproductname"], env)
    if why:
        problems.append(f"product_match, family: {why}")
    else:
        raw["03-rocm-smi-showproductname.txt"] = names
        by_gpu = {m.group(1): m.group(2) for m in _SERIES.finditer(names)}
        gfx = {m.group(1): m.group(2) for m in _GFX.finditer(names)}
        if gfx:
            # The device's own line: rocm-smi names each GPU's GFX Version beside its Card Series,
            # which need not equal rocminfo's Marketing Name ("AMD Instinct MI300X OAM").
            mine = sorted({by_gpu[i] for i, v in gfx.items() if v == arch and i in by_gpu})
            basis = f"the Card Series of the GPUs whose GFX Version is {arch}"
        else:
            mine = sorted(set(by_gpu.values()) & marketing)
            basis = f"a Card Series equal to the {arch} agents' Marketing Name {sorted(marketing)}"
        if "arch" in fields and len(mine) != 1:
            problems.append(f"product_match, family: not exactly one {basis} (found {mine}; every series "
                            f"{sorted(set(by_gpu.values()))})")
        elif len(mine) == 1:
            pattern = r"Card Series:\s+" + re.escape(mine[0]).replace(r"\ ", " ") + r"\s*$"
            others = [line for line in names.splitlines() if "Card Series:" in line and line.rstrip().split(
                "Card Series:", 1)[1].strip() != mine[0]]
            if any(re.search(pattern, line) for line in others):
                problems.append("product_match: the pattern also hits another device's Card Series line")
            else:
                fields["product_match"] = pattern
            low = mine[0].lower()
            family = "instinct" if "instinct" in low else "radeon" if "radeon" in low else None
            if family is None:
                problems.append(f"family: {mine[0]!r} names neither Instinct nor Radeon")
            else:
                fields["family"] = family

    try:
        base, build, where = (rocm or _rocm_live(rocm_root))()
        if base is None:
            problems.append(f"rocm: no {where}")
        else:
            fields["rocm"] = [base]
            raw["04-rocm-version.txt"] = build + "\n"
    except toolchain.ToolchainError as exc:
        problems.append(f"rocm: {exc}")
    missing = [f for f in ("arch", "wave_size", "product_match", "family", "rocm") if f not in fields]
    if missing and not problems:  # every field is established or named; never a profile with a gap
        problems.append(f"{', '.join(missing)}: not established")
    if problems:
        raise CaptureError(problems, raw)
    return fields, raw


def _header(command: str, date: str, label: str) -> str:
    return (f"# command: {command}\n# date: {date}\n# host: {label}\n"
            f"# GPU UUIDs replaced by stable placeholders (amd.capture_target)\n# ---- output ----\n")


COMMANDS = {"01-rocm-smi-showpids.txt": "rocm-smi --showpids",
            "02-rocminfo-unmasked.txt": "env -u ROCR_VISIBLE_DEVICES rocminfo",
            "03-rocm-smi-showproductname.txt": "rocm-smi --showproductname",
            "04-rocm-version.txt": "cat <rocm-root>/.info/version"}
_TOOL_OF = {("rocm-smi", "--showpids"): "01-rocm-smi-showpids.txt", ("rocminfo",): "02-rocminfo-unmasked.txt",
            ("rocm-smi", "--showproductname"): "03-rocm-smi-showproductname.txt"}


def _capture_files(raw: dict, *, label: str, date: str) -> dict:
    redact = _Redactor()
    files = {name: _header(COMMANDS[name], date, label) + redact(text) for name, text in sorted(raw.items())}
    files["SHA256SUMS"] = "".join(f"{hashlib.sha256(body.encode()).hexdigest()}  {name}\n"
                                  for name, body in sorted(files.items()))
    return files


def _place(out: Path, files: dict, *, check=None) -> None:
    """Write `files` (relative names) into `out` through a staging directory, all or nothing."""
    import shutil
    stage = Path(tempfile.mkdtemp(prefix=".capture-", dir=out))
    try:
        for name, body in files.items():
            (stage / name).parent.mkdir(parents=True, exist_ok=True)
            (stage / name).write_text(body, encoding="utf-8")
        if check:
            check(stage)
        for top in sorted({Path(n).parts[0] for n in files}):
            os.replace(stage / top, Path(out) / top)
    finally:
        shutil.rmtree(stage, ignore_errors=True)


def write_captures(out: Path, raw: dict, *, label: str, date: str) -> Path:
    """<out>/captures/: the redacted outputs and their SHA256SUMS. Never overwrites."""
    dest = Path(out) / "captures"
    if dest.exists():
        raise CaptureError([f"{dest} exists: a capture is never overwritten"])
    _place(out, {f"captures/{n}": b for n, b in _capture_files(raw, label=label, date=date).items()})
    return dest


def write_profile(out: Path, tid: str, fields: dict, *, label: str, date: str, role: str) -> Path:
    import yaml

    profile_path = Path(out) / f"{tid}.yaml"
    if profile_path.exists():
        raise CaptureError([f"{profile_path} exists: a capture is never overwritten"])
    doc = {"id": tid, "family": fields["family"], "arch": fields["arch"], "wave_size": fields["wave_size"],
           "product_match": fields["product_match"], "rocm": fields["rocm"], "verified": True, "role": role,
           "captured": {"command": COMMAND, "date": date, "host": label}, "run_wrapper": list(RUN_WRAPPER)}
    head = (f"# Written by amd.capture_target from the captures beside it (captures/, SHA256SUMS):\n"
            f"#   arch, wave_size   02-rocminfo-unmasked.txt (agent Name, Wavefront Size)\n"
            f"#   product_match     03-rocm-smi-showproductname.txt (the Card Series of the device)\n"
            f"#   family            the same Card Series\n"
            f"#   rocm              04-rocm-version.txt, its base version (amd.toolchain)\n")
    text = head + yaml.safe_dump(doc, sort_keys=False, default_flow_style=None, width=1000)
    _place(out, {f"{tid}.yaml": text}, check=lambda stage: targets.load_target(tid, stage))
    return profile_path


def write(out: Path, tid: str, fields: dict, raw: dict, *, label: str, date: str, role: str) -> Path:
    """The captures, then the profile."""
    if (Path(out) / f"{tid}.yaml").exists() or (Path(out) / "captures").exists():
        raise CaptureError([f"{Path(out) / tid}.yaml or {Path(out) / 'captures'} exists: a capture is never "
                            f"overwritten"])
    write_captures(out, raw, label=label, date=date)
    return write_profile(out, tid, fields, label=label, date=date, role=role)


def replay(captures: Path):
    """(run, rocm, label, date) from a captures/ directory written by this command: the offline
    derivation. The SHA256SUMS must hold."""
    captures = Path(captures)
    sums = {}
    for line in (captures / "SHA256SUMS").read_text(encoding="utf-8").splitlines():
        digest, name = line.split("  ", 1)
        sums[name] = digest
    bodies = {}
    for name, digest in sums.items():
        data = (captures / name).read_bytes()
        if hashlib.sha256(data).hexdigest() != digest:
            raise CaptureError([f"{captures / name}: does not match SHA256SUMS"])
        bodies[name] = data.decode("utf-8")
    first = next(iter(bodies.values()))
    meta = dict(re.findall(r"^# (date|host): (.*)$", first, re.MULTILINE))

    def body(name):
        text = bodies.get(name)
        return None if text is None else text.split("# ---- output ----\n", 1)[1]

    def run(argv, env):
        name = _TOOL_OF.get(tuple(argv))
        text = body(name) if name else None
        return (1, "", "not in the captures") if text is None else (0, text, "")

    def rocm():
        text = body("04-rocm-version.txt")
        if text is None:
            return None, None, captures / "04-rocm-version.txt"
        m = toolchain._VERSION.match(text.strip())
        if not m:
            raise toolchain.ToolchainError(f"{text.strip()[:80]!r} is not a ROCm version")
        return m.group(1), text.strip(), captures / "04-rocm-version.txt"
    return run, rocm, meta.get("host", ""), meta.get("date", "")


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python3.10 -I CORE/bin/aec amd.capture_target", allow_abbrev=False,
                                description="capture a target profile on a host with the card (read-only probes)")
    p.add_argument("--arch", required=True, help="the agent Name rocminfo reports, e.g. gfx942")
    p.add_argument("--id", default=None, help="the profile id (default: the arch)")
    p.add_argument("--host-label", default=None, help="a label for the machine; never its hostname")
    p.add_argument("--out", required=True, type=Path)
    p.add_argument("--role", required=True, choices=("development", "acceptance"),
                   help="the human's word: acceptance for the card whose result counts (the Instinct), "
                        "development for a card that only shows the pipeline works")
    p.add_argument("--tools-dir", type=Path, default=None, help="take rocminfo and rocm-smi from here (dry run)")
    p.add_argument("--rocm-root", type=Path, default=None)
    p.add_argument("--from-captures", type=Path, default=None,
                   help="derive the profile offline from a captures/ directory this command wrote (no probe runs)")
    try:
        args = p.parse_args(argv)
    except SystemExit as exc:
        return 2 if exc.code else 0
    tid = args.id or args.arch
    if not re.match(r"^gfx[0-9a-f]+$", args.arch) or not args.out.is_dir():
        print("amd.capture_target: --arch is a gfx name and --out an existing directory", file=sys.stderr)
        return 2
    if args.from_captures is not None:
        try:
            run, rocm, label, date = replay(args.from_captures)
            fields, _ = establish(args.arch, run=run, rocm=rocm)
            path = write_profile(args.out, tid, fields, label=label, date=date, role=args.role)
        except (CaptureError, OSError, ValueError) as exc:
            problems = exc.problems if isinstance(exc, CaptureError) else [f"{type(exc).__name__}: {exc}"]
            print("amd.capture_target: NO PROFILE WRITTEN from the captures:", file=sys.stderr)
            for problem in problems:
                print(f"  {problem}", file=sys.stderr)
            return 1
        print(path)
        return 0
    if not args.host_label or not _LABEL.match(args.host_label) or args.host_label == os.uname().nodename:
        print("amd.capture_target: --host-label must be a short label (letters, digits, . _ -), not the hostname",
              file=sys.stderr)
        return 2
    date = _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        fields, raw = establish(args.arch, run=_runner(args.tools_dir), rocm_root=args.rocm_root)
        path = write(args.out, tid, fields, raw, label=args.host_label, date=date, role=args.role)
    except CaptureError as exc:
        print("amd.capture_target: NO PROFILE WRITTEN -- these fields could not be established:", file=sys.stderr)
        for problem in exc.problems:
            print(f"  {problem}", file=sys.stderr)
        if exc.raw and not (args.out / "captures").exists():
            kept = write_captures(args.out, exc.raw, label=args.host_label, date=date)
            print(f"The probes' outputs are KEPT, redacted, in {kept} (the profile is not). Once the cause is "
                  f"fixed, derive the profile from them offline, without the card:\n"
                  f"  python3.10 -I <core>/bin/aec amd.capture_target --arch {args.arch} --from-captures {kept} "
                  f"--out <an empty directory>", file=sys.stderr)
        return 1
    print(path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
