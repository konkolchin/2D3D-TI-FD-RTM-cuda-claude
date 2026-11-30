"""Preflight: the per-target host gate. The effective device must equal the
target profile before any work is judged on it.

Ported from the source's blocks/b1_preflight.py and blocks/b1_fast.py at
80890ef, parameterised by a Target (amd.targets): the source's hard-coded
architecture and wave size are the profile's fields here, and the wrong-arch
and wrong-device findings the classifier used to carry as fixed rules (A5,
the owner's decision) are decided here, from the profile.

run(target, root) reports each assertion as pass or fail, always all of them:

  device_selected      amd.host_profile.select finds the target's device(s) by
                       UUID in the unmasked rocminfo report;
  sole_visible         under the selection's mask rocminfo shows exactly one
                       GPU agent, and it is the target's;
  rocm_version         <rocm_root>/.info/version is one of the profile's `rocm`;
  probe_ran            the device probe (amd/probe/probe.hip.cpp) was built for
                       the profile's arch and ran under the selection's mask;
  device_arch          the probe's arch (gcnArchName, target features after a
                       ':' dropped) is exactly the profile's;
  device_uuid          the probe's device is the selected one;
  runtime_wave_size    the probe's runtime warp size equals the profile's
                       wave_size -- MEASURED, never taken from the profile;
  wavefront_agreement  the runtime warp size and the wavefront size the kernel
                       reported on the device agree.

Nothing that depends on a selected device passes when none is selected, and
nothing the probe measures passes when the probe could not be built or run:
the profile's value is never assumed ("not measured").

status pass iff every assertion holds. class env on any failure of the host
(the device, its visibility, the ROCm version, the probe unavailable): an
environment failure is never fixed by patching the library. class harness
when the only failure is that the probe printed something that is not
device_probe.v1 -- the core's own tool broke, not the host.

The probe is a HIP program that launches ONE single-thread kernel (it reads
__builtin_amdgcn_wavefrontsize) and allocates 4 bytes. It is built with
`hipcc --offload-arch=<target.arch> -O2 -std=c++17` FRESH for every run into
a private temporary directory that is removed afterwards -- never cached
under the project, whose work/ the agent can write -- and run under
amd.host_profile.device_env(selection); the sha256 of the binary that ran is
recorded (probe_binary_sha256). No wavefront-size flag is passed: the
probe would report back the assumption it was given.

Every tool call goes through `run(argv, env) -> (code, stdout, stderr)`, and
the probe through `probe(target, root, selection, run=...) -> stdout`; the
unit check passes captures and JSON, so it builds and runs nothing.

The gate entry point (amd.gate_entry's contract):

    python3.10 -I CORE/bin/aec amd.preflight --gate ID --target T --root ROOT [--targets-dir DIR]
                                [--gpu-approved]

touches the device only with --gpu-approved (the controller passes it after
the human's yes on a shared host); without it, exit 2, class harness, "no GPU
approval", nothing run. It writes evidence/preflight__<T>.json with the assertions in its payload and
the host fingerprint (amd.fingerprint) of the report it read. Exit 0 pass,
1 fail, 2 could not evaluate.
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
from pathlib import Path
from typing import Callable, Mapping

from amd import fingerprint, host_profile
from amd.host_profile import HostProfileError
from amd.targets import Target, UnrecognisedReportError

PROBE_SOURCE = Path(__file__).resolve().parent / "probe" / "probe.hip.cpp"
PROBE_SCHEMA = "device_probe.v1"
BUILD_TIMEOUT_S = 600.0
RUN_TIMEOUT_S = 120.0
GATE_MODULE = "amd.preflight"
PASS, FAIL = "pass", "fail"
ENV, HARNESS, NONE = "env", "harness", "none"
ASSERTIONS = ("device_selected", "sole_visible", "rocm_version", "probe_ran", "device_arch",
              "device_uuid", "runtime_wave_size", "wavefront_agreement")

Run = Callable[[list, Mapping[str, str]], tuple]


class ProbeUnavailableError(HostProfileError):
    """The device probe could not be built or run. Class env. device_queried
    is "unknown" when the runner failed around a tool it may have launched."""
    device_queried = "no"


class ProbeOutputError(UnrecognisedReportError):
    """The probe printed something that is not device_probe.v1. Class harness."""


def _run(argv: list, env: Mapping[str, str], timeout: float = RUN_TIMEOUT_S) -> tuple:
    """A device tool in its OWN process group, recorded so the gate's deadline or a TERM from the
    caller stops the whole group (core.adapters.stop_own_groups), not only the direct child."""
    from core import adapters
    proc = adapters._run(list(argv), cwd=None, timeout=timeout, env=dict(env), own_group=True)
    return proc.returncode, proc.stdout, proc.stderr


def _call(run: Run | None, argv: list, env: Mapping[str, str], what: str) -> str:
    try:
        code, out, err = (run or _run)(argv, env)
    except FileNotFoundError as e:
        if host_profile.tool_missing(e, argv):
            raise ProbeUnavailableError(f"{argv[0]} is not on PATH: {what}") from None
        err = ProbeUnavailableError(f"{what}: the runner failed around {argv[0]}, which may have run "
                                    f"-- a device query may have happened: {e}")
        err.device_queried = "unknown"
        raise err from None
    except (OSError, subprocess.SubprocessError) as e:
        if host_profile.did_not_run(e, argv):
            raise ProbeUnavailableError(f"{what}: {e}") from None
        err = ProbeUnavailableError(f"{what}: the runner failed around {argv[0]}, which may have run "
                                    f"-- a device query may have happened: {e}")
        err.device_queried = "unknown"
        raise err from None
    if code != 0:
        raise ProbeUnavailableError(f"{what}: exit {code}: {str(err).strip()[-300:]}")
    return out


def run_probe(target: Target, root, selection: Mapping, run: Run | None = None) -> tuple:
    """Build the probe FRESH for the profile's arch into a private temporary
    directory, run it under the selection's mask, remove the directory, and
    return (stdout, "sha256:<hex>" of the binary that ran).

    Never cached under the project: work/ is agent-writable, and a binary
    found there would be whatever the agent put there. `root` is accepted for
    the probe-callable interface and not used. Raises ProbeUnavailableError.
    """
    import shutil
    import tempfile
    tmp = Path(tempfile.mkdtemp(prefix="aec-probe-"))
    try:
        binary = tmp / "probe"
        builder = run or (lambda argv, env: _run(argv, env, BUILD_TIMEOUT_S))
        _call(builder, ["hipcc", f"--offload-arch={target.arch}", "-O2", "-std=c++17",
                        "-o", str(binary), str(PROBE_SOURCE)],
              dict(os.environ), f"the probe could not be built for {target.arch}")
        if not binary.is_file():
            raise ProbeUnavailableError(f"hipcc exited 0 but wrote no {binary}")
        sha = "sha256:" + hashlib.sha256(binary.read_bytes()).hexdigest()
        out = _call(run, [str(binary)], host_profile.device_env(selection),
                    "the probe could not run under the target's mask")
        return out, sha
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def parse_probe(text: str) -> dict:
    """The probe's device_probe.v1 document. Raises ProbeOutputError."""
    try:
        doc = json.loads(text)
    except ValueError:
        raise ProbeOutputError(f"probe output is not JSON: {text.strip()[:200]!r}") from None
    if not isinstance(doc, dict) or doc.get("schema_version") != PROBE_SCHEMA:
        raise ProbeOutputError(f"probe output is not {PROBE_SCHEMA}")
    for key, kind in (("arch", str), ("uuid", str), ("device_name", str), ("runtime_warp_size", int),
                      ("kernel_wavefront_size", int), ("vram_bytes", int)):
        if not isinstance(doc.get(key), kind) or isinstance(doc.get(key), bool):
            raise ProbeOutputError(f"probe output lacks {key} ({kind.__name__})")
    return doc


def _tool_record(name: str, env) -> dict:
    """Where `name` resolves on the PATH it runs under, and that file's sha256
    (audit I5: a tool planted earlier on PATH is then visible in the record)."""
    import shutil
    path = shutil.which(name, path=(env or {}).get("PATH") or os.environ.get("PATH"))
    if path is None:
        return {"path": "unresolved", "sha256": "none"}
    try:
        digest = "sha256:" + hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except OSError as e:
        digest = f"unreadable: {e}"
    return {"path": path, "sha256": digest}


def _ok(detail: str, **extra) -> dict:
    return {"verdict": PASS, "detail": detail, **extra}


def _no(detail: str, **extra) -> dict:
    return {"verdict": FAIL, "detail": detail, **extra}


def run(target: Target, root, *, run: Run | None = None, probe=None, rocm_root=None,
        base_env: Mapping[str, str] | None = None) -> dict:
    """Every preflight assertion for `target`. Never raises. See the module docstring."""
    probe = probe or run_probe
    rocm_root = fingerprint.DEFAULT_ROCM_ROOT if rocm_root is None else Path(rocm_root)
    a: dict = {}
    harness = False
    report = selection = measured = binary_sha = None
    queried = "no"   # did any device tool run: "yes", "no", or "unknown" (a runner failure)
    tools: dict = {}
    inner = run

    def run(argv, env):  # noqa: F811 -- every tool call is recorded, then made as before
        name = str(argv[0])
        if "/" not in name and name not in tools:
            tools[name] = _tool_record(name, env)
        if inner is not None:
            return inner(argv, env)
        return _run(argv, env, BUILD_TIMEOUT_S if name == "hipcc" else RUN_TIMEOUT_S)

    try:
        report = host_profile.read_rocminfo(run, base_env)
        queried = "yes"
        selection = host_profile.select(target, report=report)
        a["device_selected"] = _ok(f"{target.id}: {selection['mask']}", uuids=selection["uuids"])
    except (HostProfileError, UnrecognisedReportError) as e:
        if getattr(e, "device_queried", None) == "unknown":
            queried = "unknown"
        a["device_selected"] = _no(f"{type(e).__name__}: {e}")

    if selection is None:
        a["sole_visible"] = _no("not checked: no device of the target was selected")
    else:
        try:
            masked = host_profile.read_rocminfo_masked(selection, run, base_env)
            ok, msg = host_profile.assert_sole_agent(masked, target)
            a["sole_visible"] = (_ok if ok else _no)(msg)
        except (HostProfileError, UnrecognisedReportError) as e:
            a["sole_visible"] = _no(f"{type(e).__name__}: {e}")

    try:
        # The BASE version (x.y or x.y.z) is compared; the build suffix is shown, never compared
        # (amd.toolchain: "6.2.4-120" is ROCm 6.2.4).
        from amd import toolchain
        build = fingerprint.rocm_version(rocm_root)
        version = toolchain.rocm_version(rocm_root)
        if version is None:
            a["rocm_version"] = _no(f"absent: no {rocm_root}/.info/version")
        elif version in target.rocm:
            a["rocm_version"] = _ok(f"{version} (build {build})")
        else:
            a["rocm_version"] = _no(f"{version} (build {build}) is not one of the profile's {list(target.rocm)}",
                                    measured=version)
    except UnrecognisedReportError as e:
        a["rocm_version"] = _no(f"unrecognised: {e}")

    if selection is None:
        a["probe_ran"] = _no("not run: no device of the target was selected")
    else:
        try:
            text, binary_sha = probe(target, root, selection, run=run)
            measured = parse_probe(text)
            a["probe_ran"] = _ok(f"{measured['device_name']} ({measured['uuid']})")
        except ProbeOutputError as e:
            harness = True
            a["probe_ran"] = _no(f"the probe's output is not usable: {e}")
        except ProbeUnavailableError as e:
            if e.device_queried == "unknown" and queried != "yes":
                queried = "unknown"
            a["probe_ran"] = _no(str(e))

    if measured is None:
        for key in ("device_arch", "device_uuid", "runtime_wave_size", "wavefront_agreement"):
            a[key] = _no("not measured: the probe did not run, and the profile's value is never assumed")
    else:
        arch = measured["arch"].split(":", 1)[0]
        a["device_arch"] = (_ok if target.matches_arch(arch) else _no)(
            f"probe arch {measured['arch']!r}, profile {target.arch!r}", measured=measured["arch"])
        a["device_uuid"] = (_ok if measured["uuid"] in selection["uuids"] else _no)(
            f"probe device {measured['uuid']}, selected {selection['mask']}", measured=measured["uuid"])
        rt, kern = measured["runtime_warp_size"], measured["kernel_wavefront_size"]
        a["runtime_wave_size"] = (_ok if rt == target.wave_size else _no)(
            f"runtime warp size {rt}, profile wave_size {target.wave_size}", measured=rt)
        a["wavefront_agreement"] = (_ok if rt == kern else _no)(
            f"runtime warp size {rt}, kernel wavefront size {kern}", measured=kern)

    failed = [k for k in ASSERTIONS if a[k]["verdict"] != PASS]
    if not failed:
        status, cls = PASS, NONE
    else:
        status = FAIL
        host_failures = [k for k in failed if not (harness and k in ("probe_ran", "device_arch", "device_uuid",
                                                                       "runtime_wave_size",
                                                                       "wavefront_agreement"))]
        cls = ENV if host_failures else HARNESS
    return {"target": target.id, "status": status, "class": cls, "failed": failed,
            "assertions": {k: a[k] for k in ASSERTIONS}, "selection": selection,
            "probe": measured, "probe_binary_sha256": binary_sha, "device_queried": queried,
            "tools": tools, "_report": report}


# ----------------------------------------------------------------- the gate

def _evaluate(ctx: dict, run_, probe, rocm_root, base_env, gpu_approved: bool) -> tuple:
    from amd import gate_entry
    if not gpu_approved:
        # The gate touches the card (an unmasked rocminfo, a probe kernel): on a
        # shared host only after the human's yes, which the controller passes as
        # --gpu-approved. Without it nothing is run, and the record is ours.
        return 2, gate_entry.artifact(ctx, cls=HARNESS, status=FAIL, payload={
            "reason": "no GPU approval: preflight touches the device (rocminfo, the probe kernel) "
                      "and was not given --gpu-approved", "gpu_approved": False})
    res = run(ctx["target"], ctx["root"], run=run_, probe=probe, rocm_root=rocm_root, base_env=base_env)
    report = res.pop("_report")
    res["gpu_approved"] = True
    host = {}
    if report is not None and res["selection"] is not None:
        try:
            host = fingerprint.collect(target=ctx["target"], report=report,
                                       rocm_root=fingerprint.DEFAULT_ROCM_ROOT if rocm_root is None
                                       else Path(rocm_root))
        except Exception as e:  # noqa: BLE001 - the fingerprint is a record, not the verdict
            host = {"error": f"{type(e).__name__}: {e}"}
    host["tools"] = res["tools"]
    return (0 if res["status"] == PASS else 1), gate_entry.artifact(
        ctx, cls=res["class"], status=res["status"], payload=res, host_fingerprint=host)


def gate(root, gate_id: str, target_id: str, *, preamble=None, write=None, targets_dir=None,
         run=None, probe=None, rocm_root=None, base_env=None, gpu_approved: bool = False) -> tuple:
    """Run the preflight gate. Returns (exit code, artifact path or None).
    Touches the device only with gpu_approved (the CLI's --gpu-approved)."""
    from amd import gate_entry
    return gate_entry.entry(root, gate_id, target_id,
                            lambda ctx: _evaluate(ctx, run, probe, rocm_root, base_env, gpu_approved),
                            module=GATE_MODULE, preamble=preamble, write=write, targets_dir=targets_dir)


def main(argv=None) -> int:
    """python3.10 -I CORE/bin/aec amd.preflight --gate ID --target T --root ROOT [--targets-dir DIR]"""
    from amd import gate_entry
    return gate_entry.main(argv, gate, GATE_MODULE, touches_device=True)


if __name__ == "__main__":
    import sys
    sys.exit(main())
