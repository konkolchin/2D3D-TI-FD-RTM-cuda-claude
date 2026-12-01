# 2d3d-ti-fd-rtm -- AMD enablement project

This directory makes `2d3d-ti-fd-rtm` available on AMD GPUs. It is operated on by
the pinned copy of the core in `.core/`, whose commit and content digest are
recorded in `core.lock`.

| path | what it holds |
|---|---|
| `project.yaml` | what must be green: components, targets, adapters, the gate ladder |
| `adapters/` | the four contract executables; see `.core/contracts/README.md` |
| `patches/<component>/` | each component's patch series, `NNNN-*.patch`, applied in order |
| `budgets.yaml`, `pins.yaml` | the caps and the pins; every value starts unset |
| `refs/` | the frozen reference and its `SHA256SUMS` |
| `evidence/` | one artifact per gate run, written only by the core |
| `state/` | budgets consumed and loop state |
| `work/` | disposable; ignored by git |
| `.core/`, `core.lock` | the pinned core and its record |
| `.env` | secrets, never tracked; `.env.template` names the variables |

The adapters in `adapters/` are stubs that exit 2 until they are written.

## The patch series

Each component of `project.yaml` names its series directory
(`patches/<component>/`). It does not exist yet, and nothing under
`patches/` may be committed before the reference is frozen: every patch is
written against a frozen reference. The directory appears with the
first patch, after the freeze. Until then the series is read as empty, and a fresh
clone computes the same recipe as the tree that froze.

## The questionnaire

`scope.yaml`, `budgets.yaml` and `pins.yaml` start with every value unset.

    python3.10 -I .core/bin/aec core.scope check

It names each unanswered field of the three. There are no silent defaults:
core.state refuses to load budgets with a cap the person did not set, so no
loop runs on them.

Not yet enforced: the freeze does not consult this check today. A freeze
that refuses unset budgets, scope and pins is owed by the frozen-reference
rework (main session 7). Until it lands, run the check before freezing.

## First results on the Radeon RX 7900 XTX

These are direct runs from a scratch tree: upstream `8ff789c` plus patches
`0001`-`0004`, built for `gfx1100` with `hipcc` (ROCm 7.0.2). They are not yet
recorded as pipeline evidence (see "Status" below).

### Execution time

| Run | RTX 4080 | RX 7900 | RX 7900, claude |
| --- | ---: | ---: | ---: |
| `vti2d` `kind=1` `ns=1` | 0.33 s | 0.18 s | 0.33 s ¹ |
| `vti2d` `kind=2` | 0.43 s | 0.28 s | 0.78 s ¹ |
| `vti3Dfd` | 18.78 s | 10.73 s | 11.24 s |
| `vti3Drtm` `ns=1` | 27.80 s | 16.68 s | 17.79 s ² |
| `tti2d_acousticFD` | 0.36 s | 0.18 s | 0.18 s |
| `tti2d_acousticRTM` `ns=1` | 4.95 s | 3.97 s | 4.15 s |
| `tti2d_elasticFD` `ns=1` | 1.00 s | 1.02 s | 1.07 s |
| **Total** | **53.65 s** | **33.04 s** | **35.54 s** |

The RTX 4080 and RX 7900 columns are from the hand-made port,
[konkolchin/2D3D-TI-FD-RTM-cuda](https://github.com/konkolchin/2D3D-TI-FD-RTM-cuda).
The last column is this port: the median of three wall-clock runs (`/usr/bin/time`).
All six programs build in 63.2 s.

1. Not the same workload as the first two columns. These runs use the
   program's default of 5 shots, not `ns=1`: upstream's `vti2d_FD_RTM` has no
   `ns=` option, and this patch series does not add one.
2. The three runs took 17.79 s, 19.15 s and 17.71 s. Every other run varied by
   less than 2 %.

The 3-D and `tti2d` runs are within a few percent of the hand-made port. The
model grids may differ from the ones the hand-made port used: the `tti2d` FD
runs read synthetic `thrust_*` grids, and the 3-D runs read synthetic `waxian`
grids.

### Accuracy against the frozen CUDA reference

The *frozen reference* is the set of answers the port is graded against. It was
made by the CUDA build on an RTX 4080 and is stored in `refs/`. `expected.json`
holds 421 values measured from the CUDA output files of the seven runs:

- the length of each file, which must match exactly;
- its L2 norm and its largest absolute value, within 1 %;
- the L2 norm of each of 16 regions, within 1 %, or within a small absolute
  floor when a region is nearly empty.

It is "frozen" because its commit (`6aa8db5`), the hash of `SHA256SUMS` and the
adapters that run and measure the programs are all recorded. If any of them
changes, every result counts as not verified until the reference is frozen
again. Only the owner can approve a re-freeze, so the agent cannot loosen a
tolerance or replace a value to make a failing port pass. "Correct" here means
"matches the CUDA run within tolerance", not "matches the true answer".

Result: **388 of 421** values are within tolerance. Most passing values agree
to better than 0.01 %.

| Program | Result | Comment |
| --- | --- | --- |
| `tti2d_acousticFD` | pass | every value far inside 1 % |
| `tti2d_elasticFD` | pass | every value far inside 1 % |
| `tti2d_acousticRTM` | fail * | only in the top 10 depth samples at the source |
| `vti2d` `kind=1` | pass | every value far inside 1 % |
| `vti2d` `kind=2` | fail | angle gathers and image differ by a few % |
| `vti3Dfd` | pass | every value far inside 1 % |
| `vti3Drtm` | pass | every value far inside 1 % |

\* Against a double-precision CPU run, HIP is closer than CUDA (next section).

`vti2d_FD_RTM` `kind=2`: `adcigs`, `smiled_adcigs`, `stkadcigs` and
`migration` differ from CUDA by a few percent. The hand-made port's
double-precision CPU check found CUDA itself 15 % off on these angle gathers.

### `tti2d_acousticRTM` against a double-precision CPU run

To find out which GPU is right, the same kernels were built for the host with
all arithmetic in `double`. The host build uses `cpu_backend.h` and
`Makefile.cpu` from the hand-made port's commit `f8a6d77`. Model files and
written results stay float32. The inputs were the same as in the GPU runs
(checked by SHA-256), with `ns=1`. The CPU run took 48.6 minutes on one core.

Relative L2 error, ‖GPU − CPU‖ / ‖CPU‖:

| Output | Region | HIP (RX 7900) | CUDA (RTX 4080) |
| --- | --- | ---: | ---: |
| `BP_migration` | whole image | 21.0 % | 116 % |
| | depth ≥ 10 samples | 0.33 % | 0.34 % |
| | depth ≥ 80 samples | 0.016 % | 0.067 % |
| `BP_adcigs` | whole volume | 80 % | 247 % |
| | depth ≥ 10 samples | 2.9 % | 3.3 % |
| | depth ≥ 80 samples | 0.70 % | 1.7 % |

The illumination and the shot record agree between HIP and CUDA to better than
10⁻⁴.

What this shows:

- The source is at the surface (`ix` = 850, `iz` = 1). Almost all of the
  difference is in the first 10 depth samples around it. There the image is the
  product of two very large wavefields, and float rounding decides the result.
  The three runs disagree with one another there.
- Image peak: CPU 0.053, HIP 0.062, CUDA 0.109. HIP is 21 % from the CPU run,
  CUDA 116 %.
- Below the first 10 samples, HIP and CUDA both match the CPU run to about
  0.3 %. Deeper down, HIP is closer: 0.016 % against 0.067 %.
- So the HIP port is not wrong here. The frozen CUDA reference is the less
  accurate one, and a 1 % tolerance on the whole image is a test of rounding
  at the source.
- The hand-made port also fixes upstream's bounds check in `cal_migration` and
  `cal_illumination`. Upstream writes up to 252 values past the end of each
  buffer on every time step. With the fix, the HIP output is bit-identical, so
  the out-of-bounds writes do not cause the mismatch.

### Status

- Bug in patch `0004`: `make -f Makefile.hip clean` deletes `Makefile.hip`
  itself. It will be fixed in the next patch.
- Before these results can be recorded as evidence, the reference adapter must
  build the programs itself, and the reference must be re-frozen.
- The `tti2d_acousticRTM` result needs the owner's decision. There are three
  options:
  - keep the CUDA reference and accept the mismatch as known;
  - re-freeze with tolerances that leave out, or loosen, the samples near the
    source;
  - re-freeze with the double-precision CPU run as the reference.
