# Scope proposals

## PROVISIONAL

(none open)

## Confirmed

- **data.sets: the values of the synthetic grids** (adapters/make_models.py).
  K.V. Kolchin accepted synthetic grids on 30 November 2026 (answer "a"); the
  values are the agent's proposal:
  - velocity: four flat layers in z, 2000 / 2500 / 3000 / 3500 m/s at depth
    fractions 0, 1/4, 1/2, 3/4;
  - epsilon 0.2, delta 0.1, theta 30 degrees, constant everywhere;
  - why: a simple, deterministic model that makes reflections for the RTM
    programs; the 3500 m/s cap keeps every program inside its CFL limit
    (worst case vti3Drtm, Courant 0.414). Note vti3Dfd multiplies epsilon and
    delta by 0 when it reads them, so it runs isotropic whatever the file says.
  Confirmed by K.V. Kolchin on 30 November 2026 (answer "yes").

- **The library's tests** (adapters/test_runner.py). Upstream ships no test
  suite. The tests are the seven cases of adapters/cases.py (the six programs;
  vti2d_FD_RTM twice, kind=1 and kind=2), one test per case, id `cases/<id>`.
  A test passes when its program exits 0, reports no input it could not open,
  writes at least one .dat output, and every value it wrote is finite.
  Agreement with CUDA is judged by the reference gate, not by these tests.
  Confirmed by K.V. Kolchin on 30 November 2026 (answer "yes, the seven cases
  are counted as the library's tests").

- **The case list lives in the tree** (patch 0002, `tests/cases.json`), inside
  the weakening gate's fence (`**/tests/**`); the selftest's weakening patch
  deletes one case from it. Patch 0002 touches the fence once, so the owner
  records `approve_test_surface_change` for it after the freeze.
  Confirmed by K.V. Kolchin on 30 November 2026 (answer "List in tree").

- **Patch 0003: upstream's kind=2 heap overflow is fixed in the reference.**
  `adcigs_smiled()` in Toa_gpu2DvtiFdRtmAdcigsLaplace.cu sizes its buffer
  `nz*nx/dAdcigs*nangle` (8 columns at nx=201, dAdcigs=25) but writes 9; the
  CUDA run aborted with `malloc(): corrupted top size` on 1 December 2026.
  The fix is the owner's own from fork commit eb44bbd (buffer size only, no
  change to what is computed). The CUDA reference is upstream + 0001 + 0002 +
  0003, and so is the AMD side.
  Confirmed by K.V. Kolchin on 1 December 2026 (answer "Add fix patch 0003").

- **The anchor, the tolerances and the test-surface inventory.** refs_commit
  6aa8db5351223705166b84516623f22e42e434c3, sums_sha256
  b256475c9ef8e66c7d5f71b050e51212a9dc3a89f1c9d5e7d40d464a0571843a; 421 frozen
  quantities (25 exact lengths, 352 at rel 1%, 44 at the absolute floor, all
  44 flagged GENEROUS by the freeze); notes/test-surface.md. Pushed to the
  public origin with the BP grids on the owner's word.
  Approved by K.V. Kolchin on 1 December 2026 ("yes, I approve 1 and 2").
