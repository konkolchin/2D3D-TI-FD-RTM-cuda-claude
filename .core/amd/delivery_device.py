"""What the isolated delivery run binds to reach the target's card (core.deliver, delivery_isolated).

The core may not import amd/, so it reaches this by name through contracts/gates.yaml
`providers` (core.providers.provider), and only under the person's GPU approval:

    delivery_device(target_id, *, targets_dir=None, run=None) -> {"uuid", "devices", "sys_ro", "peers",
                                                                   "peer_pci"}
        uuid     the target's ONE card on this host, as rocminfo reports it (amd.host_profile.choose:
                 absent, no UUID or two cards are refusals). The core masks the jailed run to it
                 (ROCR_VISIBLE_DEVICES).
        devices  /dev/kfd and the render node of the card, then the render node of every OTHER GPU
                 the kernel's KFD attaches to a process (`peers`). The KFD driver opens a process on
                 every GPU it manages, and the ROCm runtime fails ("Failed to set mem policy for
                 GPU", HSA_STATUS_ERROR_OUT_OF_RESOURCES) when one of them has no render node; only
                 a device cgroup, which needs root, hides a GPU from KFD. A peer is bound so the
                 runtime comes up, and masked out by the UUID: it is never selected.
        sys_ro   the sysfs the runtime reads, read-only: the amdgpu module, the KFD topology, the
                 CPU and NUMA node lists, /sys/dev/char, and the PCI root(s) the bound render nodes
                 hang under. Nothing else of /sys.
        peers    the render nodes in `devices` that are not the card, for the record.
        peer_pci each peer's PCI address (domain:bus:device.function, the directory its drm/ hangs
                 in), in the order of `peers`. A peer has no UUID to name it by (an integrated GPU
                 reports none: rocminfo's GPU-XX, KFD unique_id 0), so the person's series names
                 the peers it lets the run see by this address (core.loop.gpu_series --peers).

The card is matched by its UUID to the KFD topology's unique_id (the same 64-bit id, decimal), and
its node's drm_render_minor names its render node. Every node must exist as a character device and
not be a link. Anything not as expected raises ValueError: the core then binds nothing and runs
nothing (fail closed).

rocminfo runs from the ROCm tree by its absolute path (amd.toolchain.ROCM_ROOT/bin/rocminfo), never
looked up on PATH: the gate runs with the project as its cwd, and a planted `rocminfo` there would
name the card. `run` is the injected runner of amd.host_profile (a check runs on a captured report);
`sys_root`, `dev_root` and `is_chardev` let a check build the topology and the nodes in a temporary
directory. Reads only: no tool but rocminfo runs, no device is opened.
"""
from __future__ import annotations

import os
import re
import stat
from pathlib import Path

from amd import host_profile, targets, toolchain

TOPOLOGY = Path("devices/virtual/kfd/kfd/topology")
# The sysfs the ROCm runtime reads beside the topology and the PCI tree (probed 2026-11-24 on
# ROCm 7.0.2: without any one of these rocminfo fails inside the jail).
SYS_FIXED = ("module/amdgpu", "devices/virtual/kfd", "devices/system/cpu", "devices/system/node", "dev/char")
DRM_MAJOR = 226
PCI_ADDRESS = re.compile(r"[0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-7]")


def _rocminfo_by_path(argv: list, env) -> tuple:
    """amd.host_profile's runner, with rocminfo taken from the ROCm tree by its absolute path."""
    tool = Path(toolchain.ROCM_ROOT) / "bin" / "rocminfo"
    return host_profile._run([str(tool), *argv[1:]], env)


def _props(path: Path) -> dict[str, str]:
    out = {}
    for line in path.read_text(encoding="ascii").splitlines():
        key, _, value = line.partition(" ")
        out[key] = value.strip()
    return out


def _gpu_nodes(sys_root: Path) -> list[dict]:
    """Every GPU node of the KFD topology: {"unique_id", "minor"} (CPU nodes have no SIMDs)."""
    nodes_dir = sys_root / TOPOLOGY / "nodes"
    if not nodes_dir.is_dir():
        raise ValueError(f"no KFD topology at {nodes_dir}: the amdgpu driver's KFD is not loaded")
    out = []
    for node in sorted(nodes_dir.iterdir(), key=lambda p: p.name):
        props = _props(node / "properties")
        if int(props.get("simd_count", "0")) == 0:
            continue
        minor = int(props.get("drm_render_minor", "-1"))
        if minor < 128:
            raise ValueError(f"KFD node {node.name} is a GPU without a render node (drm_render_minor {minor})")
        out.append({"unique_id": int(props.get("unique_id", "0")), "minor": minor})
    return out


def _pci_root(sys_root: Path, minor: int) -> str:
    """/sys/devices/pciDDDD:BB that render minor MINOR hangs under."""
    link = sys_root / "dev" / "char" / f"{DRM_MAJOR}:{minor}"
    real = Path(os.path.realpath(link))
    try:
        rel = real.relative_to(Path(os.path.realpath(sys_root)) / "devices")
    except ValueError:
        raise ValueError(f"render minor {minor} does not resolve under {sys_root}/devices ({real})") from None
    if not rel.parts or not rel.parts[0].startswith("pci"):
        raise ValueError(f"render minor {minor} is not a PCI device ({real})")
    return str(Path("/sys/devices") / rel.parts[0])


def _pci_address(sys_root: Path, minor: int) -> str:
    """The PCI address of the device render minor MINOR belongs to: .../<address>/drm/renderD<minor>."""
    real = Path(os.path.realpath(sys_root / "dev" / "char" / f"{DRM_MAJOR}:{minor}"))
    address = real.parent.parent.name
    if real.parent.name != "drm" or not PCI_ADDRESS.fullmatch(address):
        raise ValueError(f"render minor {minor} has no PCI address in its sysfs path ({real})")
    return address


def _is_chardev(path: Path) -> bool:
    try:
        return stat.S_ISCHR(os.lstat(path).st_mode)
    except OSError:
        return False


def delivery_device(target_id: str, *, targets_dir: Path | None = None, run=None,
                    sys_root: Path = Path("/sys"), dev_root: Path = Path("/dev"), is_chardev=None) -> dict:
    is_chardev = _is_chardev if is_chardev is None else is_chardev
    target = targets.load_target(target_id, targets_dir)
    agents = targets.parse_rocminfo(host_profile.read_rocminfo(run or _rocminfo_by_path))
    chosen = host_profile.choose(target, agents)
    if len(chosen["uuids"]) != 1:
        raise ValueError(f"target {target_id}: {len(chosen['uuids'])} cards ({chosen['mask']}); the isolated "
                         f"delivery run binds exactly one")
    uuid = chosen["uuids"][0]
    want = int(uuid.removeprefix("GPU-"), 16)
    sys_root, dev_root = Path(sys_root), Path(dev_root)
    gpus = _gpu_nodes(sys_root)
    card = [g for g in gpus if g["unique_id"] == want]
    if len(card) != 1:
        raise ValueError(f"target {target_id}: card {uuid} is {len(card)} node(s) of the KFD topology, not one")
    others = [g for g in gpus if g is not card[0]]
    render = [dev_root / "dri" / f"renderD{g['minor']}" for g in (card[0], *others)]
    devices = [dev_root / "kfd", *render]
    for node in devices:
        if not is_chardev(node):
            raise ValueError(f"{node} is not a character device (absent, a link or another kind)")
    sys_ro = [str(Path("/sys") / p) for p in SYS_FIXED]
    for root in dict.fromkeys(_pci_root(sys_root, g["minor"]) for g in (card[0], *others)):
        sys_ro.append(root)
    return {"uuid": uuid, "devices": [str(Path("/dev") / n.relative_to(dev_root)) for n in devices],
            "sys_ro": sys_ro, "peers": [str(Path("/dev") / n.relative_to(dev_root)) for n in render[1:]],
            "peer_pci": [_pci_address(sys_root, g["minor"]) for g in others]}
