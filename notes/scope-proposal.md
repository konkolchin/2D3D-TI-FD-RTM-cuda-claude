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
