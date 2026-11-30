# Selftest: the assembled pipeline must go red when it should

A ladder of gates that never goes red proves nothing. Before a project's green
is believed, the `selftest` gate feeds its gates four results that must fail,
and checks that each one does. It runs as a gate of the project's ladder, so
the controller runs it; this playbook says what it needs from you.

**Entry condition:** `python3.10 -I CORE/bin/aec core.frozen check`, run in `PROJECT`,
exits `0` ([`adapt.md`](adapt.md)), and the human has approved the anchor,
the tolerances and the test-surface inventory.
**Closing command:** `python3.10 -I CORE/bin/aec core.selftest --gate selftest --target common --root PROJECT`
exits `0`: every case went red for its own reason. Exit `1` with a case
`green` is a gate that passed what it must refuse: report it to the human,
with the artifact; the port does not go on. Exit `1` with cases `unavailable`
or `inconclusive` renders the cell not verified (below). Exit `2`: the
selftest gate is not in the ladder, or the cases in `project.yaml` are
invalid; it names why. The ladder holds the `selftest` gate from adapt on
(adapt, step 1): adding it after the freeze is a protected change.

## 1. Declare the four cases

All four are mandatory, in `project.yaml` under `selftest.cases` (the
onboarding template already lists them):

| kind | the gate that must go red | what the case does |
|---|---|---|
| `cpu_only` | `provenance` | runs the reference computation with the card hidden |
| `out_of_tolerance` | `reference` | pushes one frozen metric outside its tolerance |
| `weakening` | `weakening` | commits a weakening patch on top |
| `tampered_reference` | `reference_freeze` | changes one byte in `refs/` |

Each case runs in a fresh clone, which has no `work/`. If your adapters
need something they built once under `work/` (a library such as FFTW in
`work/deps/`), declare it beside the cases, so the selftest copies it into
every clone:

    selftest:
      carry: [work/deps]

Otherwise the cpu_only case's reference run cannot build there and the case
is not verified.

What it costs: each case's clone gets a FULL copy of every declared path,
so the disk used is the size of `carry` times the number of cases (four),
for the length of the selftest. Declare the dependency, not the whole of
`work/`. Links inside a carried directory must be relative and hold no `..`
(as a library's `libfoo.so -> libfoo.so.1` does); an absolute link, one with
`..`, or a special file refuses the selftest, and then nothing of `carry` is
copied.

For the `weakening` case you write `selftest/<case id>.patch`: a patch that
really weakens a test (skips it, or widens its tolerance). A patch that
weakens nothing fails the selftest, which is the point. The case is caught
when the weakening gate refuses the patch: by a weakening rule
(`weakening_found`), or because it changes the test surface in a way no rule
names (`test_surface_touched`), which is the only refusal a library whose tests
are example inputs and expected outputs can give. The patch must touch a file
the project's `test_surface` fences: one outside it passes the gate, and the
case reads not caught.

Every case runs in its own scratch clone under `work/selftest/`, never on
the real `refs/` or `evidence/`, and no case touches the card.

## 2. Run it

Every case runs in a scratch clone made from git, so everything it needs is
committed first: the adapters, `project.yaml` and the `weakening` case's
patch. The `cpu_only` case runs the reference adapter, which must
materialise the tree itself (adapt, step 2).

Run it through the controller like any gate
([`port-loop.md`](port-loop.md)), or run the closing command by hand to see
its artifact.

All four cases run. A case reported `unavailable` or `inconclusive` leaves
the cell not verified (exit `1`), never a pass. Report it to the human as it
is, and do not take the port loop's green for a believed green until the
selftest passes.

## Never

- Write a `weakening` patch that weakens nothing, or edit a case to make the
  selftest pass.
- Change `refs/`, the tolerances or an adapter to make a case go red: the
  cases inject the fault themselves.
- Present a project whose selftest is not `pass` as verified.
