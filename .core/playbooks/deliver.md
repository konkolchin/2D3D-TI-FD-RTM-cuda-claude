# Deliver: build what ships, and prove it stands on its own

The delivery is the one thing that reaches the customer: each component at
its pinned commit with the patch series applied, nothing else. It must not
depend on the core, on the enablement project, or on any optimiser or tool
that helped make it. Two gates of the ladder hold that, and the controller
runs them.

**Entry condition:** `python3.10 -I CORE/bin/aec core.verdict PROJECT` shows
every port cell green on the target ([`port-loop.md`](port-loop.md)).
**Closing command:** `python3.10 -I CORE/bin/aec core.verdict PROJECT` shows
the `delivery_structure` and `delivery_isolated` cells green. Exit `1` with
either red: read its artifact (below).

## 1. The two gates, in the ladder since adapt

They are in the ladder from adapt on (adapt, step 1): adding them now would
change what was frozen, which is the human's decision.


- `delivery_structure` (common): the delivery is built from the pins and the
  patches alone, and no file or path in it names the core, its variables,
  its pinned copy, the project directory or an optimiser. Imports of the
  core are parsed, and a file that is a copy of the core is red.
- `delivery_isolated` (per target): the delivery is installed and its tests
  run where the core is not importable.

The controller builds the delivery under `work/` and runs both. To run the
structure gate by hand:

    python3.10 -I CORE/bin/aec core.deliver --gate delivery_structure --target common --root PROJECT

`delivery_isolated` runs the delivery's tests, which may touch the card: on a
shared host it waits for the human's yes, like any GPU gate.

## 2. When a delivery gate is red

- `delivery_structure` names each hit as `path:line: forbidden marker`. The
  fix is a patch that removes the dependency from the port, never an edit of
  the delivery under `work/` and never a change to what the gate forbids.
- `delivery_isolated` red: the port needs something only the project had.
  Find what, and remove the need with a patch.

## Limits, stated plainly

On this host the core stays on disk, so a computed import name or path
passes both gates. Only a run on a machine where the core was never present
proves the delivery stands alone. That run is NOT YET AVAILABLE: the remote pass ([`remote-verification.md`](remote-verification.md)) runs its clone from the pinned `.core/`, so it does not prove it either.

## Never

- Edit the built delivery under `work/`: it is rebuilt from pins and patches.
- Ship anything but the pinned sources and the patch series.
- Change a test of the library to make the isolated run pass.
