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
