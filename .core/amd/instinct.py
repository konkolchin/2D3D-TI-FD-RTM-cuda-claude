"""The AMD Instinct architectures: the only ones a target profile may name as `role: acceptance`.

The owner's rule is that only the AMD Instinct result counts (AGENTS.md, "A development host is not
the target"). This list is that rule in code. It is held by the core, pinned with it, and only a
change to the core extends it: a project profile can never add an arch to it.

Each entry was checked on 2026-11-19 against the two published tables below, never from memory:
  * LLVM, "AMDGPU Processors", https://llvm.org/docs/AMDGPUUsage.html (Example Products column);
  * AMD ROCm, "AMD GPU specifications", https://rocm.docs.amd.com/en/latest/reference/gpu-arch-specs.html
    (the "AMD Instinct GPUs" table, LLVM target name column).

  gfx908  LLVM: AMD Instinct MI100 Accelerator.             ROCm: MI100 (CDNA).
  gfx90a  LLVM: AMD Instinct MI210, MI250, MI250X.         ROCm: MI250X, MI250, MI210 (CDNA2).
  gfx942  LLVM: AMD Instinct MI300X, MI300A.               ROCm: MI325X, MI300X, MI300A (CDNA3).
  gfx950  LLVM: example products "TBA".                    ROCm: MI355X, MI350X, MI350P (CDNA4).

Left out, with the reason:
  gfx940, gfx941  named in the work order, but in NEITHER table (no processor row, no Instinct part).
  gfx803, gfx900, gfx906  the pre-CDNA "Radeon Instinct" parts (MI6/MI8, MI25, MI50/MI60): LLVM
                  names them Radeon Instinct, and gfx906's row is shared with Radeon VII and Radeon
                  Pro VII, so the arch alone does not say the card is an Instinct.
"""
from __future__ import annotations

INSTINCT_ARCHES = frozenset({"gfx908", "gfx90a", "gfx942", "gfx950"})


def acceptance_arches() -> frozenset:
    """The provider `acceptance_arches` (contracts/gates.yaml): the arches a target may be accepted on."""
    return INSTINCT_ARCHES
