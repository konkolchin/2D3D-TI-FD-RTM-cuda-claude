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
