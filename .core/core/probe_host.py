"""Host facts the onboarding agent shows the human instead of asking.

    python3.10 -I bin/aec core.probe_host [--path DIR] [--tools] [--gpus] [--remote URL]

Prints one JSON object and exits 0 (a probe is not a verdict; exit 2 on a
usage error, and when --path is not an existing directory, naming it).
probe() itself never raises. With defaults NO tool runs: the GPU section,
the host tools and the remote check are each opt-in, on the human's yes
(--gpus opens every card of the host; --tools runs hipconfig, sudo -n,
docker and podman; --remote is a network call). Sections:

  gpus        not_probed unless --gpus; then from the host probe provider
              (core.providers, entry `host_probe` of contracts/gates.yaml),
              called with query_devices=True: ok with devices, absent,
              unrecognised or not_probed, passed through; any other shape, and
              any exception (a provider that fails to load included), is
              unrecognised. not_available while no provider is registered or
              installed. GPU facts belong to the target layer; this module
              names none of its modules and never parses a GPU tool's output
              itself. The section is never a bare list: an empty list would
              read as "no GPU".
  rocm        version from <rocm_root>/.info/version; HIP version from
              `hipconfig --version` with --tools only
  sudo        with --tools: `sudo -n true`: passwordless, password_required,
              or absent; not_probed otherwise
  disk        free and total bytes of --path (default: the working directory);
              absent for a path that does not exist
  containers  with --tools: docker and podman, present, and the first line
              of --version; not_probed otherwise
  remote      `git ls-remote --heads URL` reachability by exit code, run with
              core.tree's git environment (no prompt, no ext::). The URL is
              shown with userinfo, an scp-like user, the query and the
              fragment removed; a token inside the path cannot be told from
              the path. not_asked without --remote; a remote starting with "-"
              is refused (it would reach git as an option), and "--"
              separates it from git's options

Every fact either has a value or says why not (`absent`, `not_available`,
`unrecognised` with a detail, `timeout`, `not_asked`). None never appears.
Parsers of foreign output raise UnrecognisedOutputError on anything they do
not recognise; the section then reports `unrecognised`, never an empty value.
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

# The core's one redactor (core.redact) shows a remote; core.tree's git
# environment keeps git from prompting and keeps helper transports such as
# ext:: off.
from core import redact
from core.tree import _git_env

ROCM_ROOT = Path("/opt/rocm")
TIMEOUT_S = 20.0


class UnrecognisedOutputError(ValueError):
    """A foreign tool's output did not have a known shape."""


def _run(cmd: list[str], timeout: float, env: dict | None = None) -> tuple[int, str]:
    """(exit code, stdout+stderr). Raises FileNotFoundError if the program is
    missing and subprocess.TimeoutExpired on timeout."""
    p = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                       stderr=subprocess.STDOUT, text=True, timeout=timeout, env=env)
    return p.returncode, p.stdout


# ------------------------------------------------------------------ parsers

def parse_rocm_version(text: str) -> str:
    """The content of <rocm_root>/.info/version: one line `X.Y.Z`."""
    lines = text.splitlines()
    if len(lines) != 1 or not re.fullmatch(r"\d+\.\d+\.\d+", lines[0].strip()):
        raise UnrecognisedOutputError(f"ROCm version file: expected one line X.Y.Z, got {len(lines)} line(s)")
    return lines[0].strip()


def parse_hip_version(text: str) -> str:
    """`hipconfig --version` prints the HIP version, `X.Y.BUILD-HASH`, with
    no trailing newline (captured on ROCm 7.0.2)."""
    value = text.strip()
    if "\n" in value or not re.fullmatch(r"\d+\.\d+\.\d+(-[0-9a-f]+)?", value):
        raise UnrecognisedOutputError("hipconfig --version: expected X.Y.BUILD-HASH")
    return value


def parse_sudo(code: int, text: str) -> str:
    """`sudo -n true`: exit 0 means no password is needed; exit 1 with
    `a password is required` means one is (captured on Ubuntu 22.04)."""
    if code == 0:
        return "passwordless"
    if code == 1 and "a password is required" in text:
        return "password_required"
    raise UnrecognisedOutputError(f"sudo -n true: exit {code} with unrecognised output")


def redact_url(url: str) -> str:
    """The remote as it may be shown, by core.redact.url: userinfo, an
    scp-like user, the query and the fragment removed. A token written into
    the path itself cannot be told from the path and is not removed."""
    return redact.url(url)


# ----------------------------------------------------------------- sections

GPU_DEVICE_KEYS = {"arch": str, "uuid": str, "marketing_name": str, "wave_size": int, "selectable": bool}


def _default_gpu_source():
    """The host probe provider, or None while none is registered or
    installed. A provider that exists but fails to load raises."""
    from core.providers import provider
    return provider("host_probe")


def _gpu_shape_problem(report) -> str | None:
    """Why `report` is not one of the provider's shapes, or None."""
    if not isinstance(report, dict):
        return f"expected an object, got {type(report).__name__}"
    status = report.get("status")
    if status == "ok":
        if set(report) != {"status", "source", "devices"} or not isinstance(report["source"], str):
            return "an ok report needs exactly status, source and devices"
        if not isinstance(report["devices"], list):
            return "devices is not a list"
        for i, dev in enumerate(report["devices"]):
            if not isinstance(dev, dict) or set(dev) != set(GPU_DEVICE_KEYS):
                return f"devices[{i}] does not have exactly {', '.join(GPU_DEVICE_KEYS)}"
            for key, kind in GPU_DEVICE_KEYS.items():
                value = dev[key]
                if not isinstance(value, kind) or (kind is int and isinstance(value, bool)):
                    return f"devices[{i}].{key} is not a {kind.__name__}"
        return None
    field = {"absent": "reason", "unrecognised": "detail", "not_probed": "reason"}.get(status)
    if field is None:
        return f"unknown status {status!r}"
    if set(report) != {"status", field} or not isinstance(report[field], str) or not report[field]:
        return f"a {status} report needs exactly status and a non-empty {field}"
    return None


NOT_PROBED_TOOLS = {"status": "not_probed",
                    "reason": "host tools run only when asked: pass --tools after the human allowed it"}
NOT_PROBED_GPUS = {"status": "not_probed",
                   "reason": "the GPU section is opt-in: querying the devices opens every card of the "
                             "host; pass --gpus after the human allowed it"}


def gpus(*, query_devices: bool = False, source=None, lookup=_default_gpu_source) -> dict:
    """The GPUs on this host. By default nothing runs and the section is
    `not_probed`: querying the devices wakes every card of a possibly shared
    host, so it is opt-in (query_devices=True), on the human's yes.

    With query_devices, from `source()` (default: the host probe provider
    that `lookup()` returns, called with query_devices=True, which reads the
    unmasked device report). Its shapes pass through unchanged: ok
    with devices (an integrated GPU has selectable false), absent,
    unrecognised, not_probed. Anything else, and any exception, is reported
    as unrecognised: never as an empty device list, which would read as "no
    GPU". Never raises."""
    if not query_devices:
        return dict(NOT_PROBED_GPUS)
    if source is None:
        try:
            fn = lookup()
        except Exception as exc:  # a provider that fails to load is not absent
            return {"status": "unrecognised",
                    "detail": f"the host probe provider failed to load: {type(exc).__name__}: {exc}"}
        if fn is None:
            return {"status": "not_available",
                    "reason": "no host probe provider is registered or installed on this core; "
                              "until one is, the probe reports no GPU facts at all (not 'no GPU')"}
        source = lambda: fn(query_devices=True)  # noqa: E731
    try:
        report = source()
    except Exception as exc:  # a probe reports, it never raises
        return {"status": "unrecognised",
                "detail": f"the host probe provider raised {type(exc).__name__}: {exc}"}
    problem = _gpu_shape_problem(report)
    if problem is not None:
        return {"status": "unrecognised",
                "detail": f"the host probe provider returned an unknown shape: {problem}"}
    return report


def rocm(*, rocm_root: Path = ROCM_ROOT, run=_run, host_tools: bool = True) -> dict:
    version_file = Path(rocm_root) / ".info" / "version"
    if not version_file.is_file():
        return {"status": "absent", "reason": f"{version_file} does not exist"}
    try:
        out = {"status": "ok", "version": parse_rocm_version(version_file.read_text(encoding="utf-8")),
               "source": str(version_file)}
    except (UnrecognisedOutputError, OSError, UnicodeDecodeError) as exc:
        return {"status": "unrecognised", "detail": str(exc), "source": str(version_file)}
    if not host_tools:
        out["hip_version"] = "not_probed: hipconfig runs only with --tools"
        return out
    try:
        code, text = run(["hipconfig", "--version"], TIMEOUT_S)
        out["hip_version"] = parse_hip_version(text) if code == 0 else f"unrecognised: exit {code}"
    except FileNotFoundError:
        out["hip_version"] = "absent: hipconfig not found"
    except subprocess.TimeoutExpired:
        out["hip_version"] = "timeout"
    except UnrecognisedOutputError as exc:
        out["hip_version"] = f"unrecognised: {exc}"
    return out


def sudo(*, run=_run, which=shutil.which) -> dict:
    if which("sudo") is None:
        return {"status": "absent"}
    try:
        return {"status": parse_sudo(*run(["sudo", "-n", "true"], TIMEOUT_S))}
    except subprocess.TimeoutExpired:
        return {"status": "timeout"}
    except UnrecognisedOutputError as exc:
        return {"status": "unrecognised", "detail": str(exc)}


def disk(path: Path) -> dict:
    """Free and total bytes of the file system holding `path`. A path that
    does not exist is `absent`, never an exception."""
    path = Path(path)
    if not path.is_dir():
        return {"status": "absent", "path": str(path), "reason": f"{path} is not an existing directory"}
    usage = shutil.disk_usage(path)
    return {"status": "ok", "path": str(path), "free_bytes": int(usage.free), "total_bytes": int(usage.total)}


def containers(*, run=_run, which=shutil.which) -> dict:
    out = {}
    for name in ("docker", "podman"):
        if which(name) is None:
            out[name] = {"present": False}
            continue
        try:
            code, text = run([name, "--version"], TIMEOUT_S)
            line = text.strip().splitlines()[0] if text.strip() else ""
            out[name] = {"present": True, "version_line": line if code == 0 and line
                         else f"unrecognised: exit {code}"}
        except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
            out[name] = {"present": True, "version_line": f"unrecognised: {type(exc).__name__}"}
    return out


def remote(url: str | None, *, run=_run) -> dict:
    """Reachability by exit code alone: git's output is not reported, because
    git echoes the URL, credentials included. A network check, so opt-in:
    not_asked without a URL. A URL that starts with "-" would reach git as
    an OPTION (`--upload-pack=<cmd>` runs a command): refused, and "--"
    separates the URL from git's options in any case."""
    if url is None:
        return {"status": "not_asked"}
    if url.startswith("-"):
        return {"status": "refused", "reason": "the remote starts with '-' and would reach git as an option"}
    shown = redact_url(url)
    try:
        code, _ = run(["git", "ls-remote", "--heads", "--", url], TIMEOUT_S, env=_git_env())
    except subprocess.TimeoutExpired:
        return {"status": "timeout", "url": shown}
    except FileNotFoundError:
        return {"status": "absent", "reason": "git not found", "url": shown}
    if code == 0:
        return {"status": "reachable", "url": shown}
    return {"status": "unreachable", "url": shown, "exit_code": code}


def probe(*, remote_url: str | None = None, path: Path | None = None, query_devices: bool = False,
          host_tools: bool = False, rocm_root: Path = ROCM_ROOT, run=_run, which=shutil.which,
          gpu_source=None) -> dict:
    """The host facts. With defaults no tool runs at all: the GPU section and
    the host tools (hipconfig, sudo -n, docker, podman) are not_probed and
    the remote not_asked; each is opt-in, on the human's yes. Files are
    read (the ROCm version file, free disk)."""
    return {
        "gpus": gpus(query_devices=query_devices, source=gpu_source),
        "rocm": rocm(rocm_root=rocm_root, run=run, host_tools=host_tools),
        "sudo": sudo(run=run, which=which) if host_tools else dict(NOT_PROBED_TOOLS),
        "disk": disk(path or Path.cwd()),
        "containers": containers(run=run, which=which) if host_tools else dict(NOT_PROBED_TOOLS),
        "remote": remote(remote_url, run=run),
    }


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="python3.10 -I bin/aec core.probe_host",
                                     description="print host facts as JSON for the human to confirm")
    parser.add_argument("--remote", help="git URL whose reachability to check (a network call: "
                                         "ask the human first)")
    parser.add_argument("--gpus", action="store_true",
                        help="query the GPUs (opens every card of the host: ask the human first)")
    parser.add_argument("--tools", action="store_true",
                        help="run the host tools hipconfig, sudo -n, docker and podman (ask first)")
    parser.add_argument("--path", type=Path, help="directory whose free disk space to report")
    args = parser.parse_args(argv)
    if args.path is not None and not args.path.is_dir():
        print(f"probe_host: --path {args.path} is not an existing directory; name the existing "
              f"parent directory the project will be created in", file=sys.stderr)
        return 2
    if args.remote is not None and args.remote.startswith("-"):
        print("probe_host: --remote starts with '-' and would reach git as an option; refused",
              file=sys.stderr)
        return 2
    print(json.dumps(probe(remote_url=args.remote, path=args.path, query_devices=args.gpus,
                           host_tools=args.tools), indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
