# Adapt: describe the project, write the adapters, freeze the reference

Intake showed that the unmodified library does not run on at least one target.
Before the first patch you:

1. describe the project to the core;
2. write the four adapters through which the core learns about the library;
3. take stock of the library's tests;
4. build the reference by an independent path, and freeze it.

The freeze is the bar every later result is judged by: once it exists,
nothing you do may move it.

**Entry condition:** `python3.10 -I CORE/bin/aec core.intake check PROJECT` exits `0`
([`intake.md`](intake.md)): every target has a decision and at least one is
`barrier`. Work inside `PROJECT`, the directory onboarding created.
**Closing command:** `python3.10 -I CORE/bin/aec core.frozen check`, run in `PROJECT`,
exits `0`. That means:
- `refs/` matches its `SHA256SUMS`;
- the freeze artifact exists;
- the freeze commit is on the project's remote;
- no commit touching `patches/` predates it.

Exit `1` names each problem. It is the entry condition of the selftest and of
the port loop ([`port-loop.md`](port-loop.md)).

## Before you start: the scope must be the human's

The freeze records the scope, the budgets and the pins it was made under, and
refuses one that has an unanswered field. Do not freeze on an answer that is
yours rather than the human's:
- If onboarding left any answer marked PROVISIONAL (a proposal entered while
  the human was away, listed in the project's notes), go back to the human
  and have every proposal confirmed or changed first.
- Until then you may write the description and the adapters below, but you
  freeze nothing and touch no device.

**When no profile exists for the intended target** (for example the Instinct
card is gfx942, and `CORE/amd/targets/` has only the development card), the
project names the development card as its target, marked DEVELOPMENT in the
notes. The Instinct profile is captured later, on the card itself, never
written from memory. Adding it to the project afterwards is a change to what
was frozen, and costs a new freeze, which is the human's decision.

## 1. Describe the project

Fill `PROJECT/project.yaml` (the template from onboarding has placeholders):

- `components`: the library at the commit intake pinned -- `source`, the full
  40-character `sha`, and `patches: patches/<component>` (empty for now);
- `targets`: the target ids from `scope.yaml`. Each needs a profile: the
  core's own in `CORE/amd/targets/`, or one committed in the project (for
  example `PROJECT/targets/<id>.yaml`). In that case pass
  `--targets-dir PROJECT/targets` to every command below that takes it:
  `core.project validate`, `core.frozen freeze`, the controller,
  `core.verdict` and `core.reproduce replay`. The freeze refuses a profile
  directory outside the project. The targets named in `scope.yaml`'s
  `verification.allow_not_verified` must be listed here too, since the
  verdict reads this list: `core.scope check` names one that is not;
- `adapters`: the four commands below, each an argv list run from `PROJECT`;
- `layers` and `gates`: the ladder, in order. Every gate id must be one the
  core's registry knows (`CORE/contracts/gates.yaml`). The ladder is frozen
  with the reference: a gate added after the freeze is a protected change,
  so put the WHOLE ladder in now. Start from the template's, and add:
  - `{id: selftest, scope: common, required: true}` to layer `L1`, after
    `weakening`: the four selftest cases name `reference_freeze` and
    `weakening`, so both stay in the ladder;
  - for a library that is COMPILED (C, C++, HIP), `{id: build, scope: per_target, required: true}`
    as the FIRST gate of the correctness layer, before `tests` and `reference`. It runs the
    build adapter's `build` verb in the build jail, with the card out of reach, so it needs no
    GPU approval; a compile error in the port comes back from the loop as a patch request with
    the error in it, never as a red `reference`;
  - a last layer `L3`, delivery, with
    `{id: delivery_structure, scope: common, required: true}` and
    `{id: delivery_isolated, scope: per_target, required: true}`.
- Every gate of this ladder is built, so the controller runs it to the end.
  The verdict requires the reference-freeze and weakening artifacts whatever
  the ladder says: keep both gates in it.
- The `bench` gate (timing, below the port loop) goes in a layer after the
  correctness layer, per target, if the human wants a timing: it needs the
  target's `reference` cell green and current first.

Check it:

    python3.10 -I CORE/bin/aec core.project validate PROJECT

Exit `0` is a valid description; exit `2` names every offending field. Every
pin in `pins.yaml` must be immutable (a full commit id, never a branch).

`budgets.yaml` was written at onboarding from the human's answers. Do not
create or change it here: a budget is the human's to set.

## 2. Write the four adapters

The contract for each is `CORE/contracts/README.md`, sections 1 to 4; a
starting point is in `CORE/templates/project/`. In short: an adapter runs,
writes one JSON document to `--out`, and exits `0`. When it could not run it
exits `2` and writes nothing. It reports; the core decides.

- `test_runner --out FILE [--repeat N] [--target T]` -- the library's own
  tests, unchanged, normalised to `test_run.v1`;
- `reference build --out DIR` -- the expected values by an independent path
  (a CPU implementation, a published result), never the GPU code under test.
  Beside its raw data it writes `DIR/expected.json` (`reference_expected.v1`:
  each metric's `name`, `reference`, `tolerance`, `kind`). The tolerances are
  the human's answer in `scope.yaml` (`correctness.tolerances`), never yours.
  **An angle (a phase) is not a plain number.** The core judges kind `abs`
  as `|measured - reference| <= tolerance`, with no wrap: a correct value
  just across the branch cut (+-180 degrees, say) fails by about 360. Report
  the angle in a range whose cut lies where no reference value comes within
  the tolerance, with a clear margin (the widest gap between the reference
  values is a good place), and fix that range before the freeze. Tell the
  human which range and why. A core kind that judges the wrapped difference
  is NOT YET AVAILABLE;
- `reference run --out FILE --target T` -- the target computation on the GPU,
  reporting MEASURED values only (`reference_measured.v1`: `name`,
  `measured`). A document that carries a reference or a tolerance is refused;
- `provenance collect --run-dir DIR --out FILE --target T` -- what proves the
  computation ran on the card;
- `build materialise|build|install --prefix DIR [--target T]` -- no document,
  exit `0` is the answer. The build gate calls `build --prefix DIR --target T`
  (after the `{tree:COMPONENT}` element when the argv declares one) and reads
  its exit: `0` built, `1` the build ran and FAILED (print the compiler's and
  make's output on stdout or stderr: the core classifies exactly that), `2` it
  could not run. It runs with no device node, no network and no variable of
  yours but PATH, HOME, TMPDIR and the locale: everything it needs is under
  `PROJECT` (read-only) or `PROJECT/work` (writable) and the ROCm tree. Pass
  `--offload-arch=` the target profile's `arch` to every device compile: a
  compile without it fails there by design.

**The library tree comes in through one placeholder** (`contracts/README.md`, "The tree an adapter is given"). Put `"{tree:COMPONENT}"` in the adapter's argv in `project.yaml`, as a WHOLE element:

```yaml
adapters:
  test_runner: [python3.10, adapters/test_runner.py, "{tree:lib}"]
```

- Before any gate runs an adapter, the core materialises that tree into `work/trees/COMPONENT`, on every run: the pinned commit plus the patch series. It then passes the adapter that path.
- The core substitutes the placeholder from its own record. A placeholder inside a longer element, or one naming a component the project does not have, is refused (`harness`, exit `2`). There is no environment variable for it: this is the one way in.
- The adapter never materialises the tree itself, and never changes the tree's sources. It may build in the tree, adding new files. A source file the recipe produced that an adapter changed, deleted or replaced voids the run (`harness`, `reason_code: tree_modified`). The library is changed only by patches, in the port loop.

Check a document by hand before you rely on it:

    python3.10 -I CORE/bin/aec core.adapters judge test_run.v1 FILE
    python3.10 -I CORE/bin/aec core.reference judge FILE --root PROJECT

`core.reference judge` reads the expectations from the frozen `refs/` only,
so it answers after step 5 (before it, it says why and exits `1`).
`reference run` is the target computation on the GPU: running it by hand is a
GPU run like any other, so on a shared host ask the human first.

## 3. Take stock of the library's tests, and leave them as they are

The owner's rule: the library's tests are not modified during the port.

- **Before the freeze, declare the test surface** in `project.yaml`,
  `test_surface`. It is a list of globs, relative to each component's
  source tree, covering everything that decides what is tested and what
  counts as passing:
  - the test sources, conftest and the runner's configuration;
  - the test lists of the build files;
  - comparison scripts and thresholds;
  - reference inputs, input decks and expected-value files.

  The template starts the list with common test-file patterns. Add the
  library's own files to it.

  **A library with no test suite** still needs a test surface. Propose its
  example cases with their shipped responses, and the files that build or
  run them (for example `run_*/**` and `**/Makefile`), as PROVISIONAL.
  Whether those cases count as the library's tests, and so as what the
  `test_runner` adapter runs, is the human's decision: ask, and say meanwhile
  that the `tests` gate cannot pass on a library with zero tests. The freeze protects the list. The `weakening`
  gate refuses an empty one (`no_test_surface`), and so does
  `core.scope check`.
- **Write the inventory down too.** In `PROJECT/notes/test-surface.md`, list
  which test files and commands the `test_runner` adapter runs, how many
  tests each holds, and which ones the intake run showed failing or
  skipped. Show it to the human with the anchor (step 6).
  **Ask the core for a proposal first:**

      python3.10 -I CORE/bin/aec core.weakening.suggest --root PROJECT

  - It runs the `test_runner` adapter once on the baseline tree, on the CPU and in the delivery sandbox, under a file trace.
  - It proposes globs for what the tests actually read, including files outside the current `test_surface`. It writes nothing that a verdict counts, and it never writes `project.yaml`: you edit that, and the human confirms at the freeze.
  - It needs a real `test_runner` adapter. A stub that exits `2` makes it exit `2` too, which is honest: there is nothing to trace yet.
  - Without `bwrap` or `strace` it refuses (exit `2`).
  - After the freeze it refuses, unless you pass `--report-only`.
  - It cannot see a file that only a code path this run did not take reads, so check its proposal against the library's test layout.
- **During the port loop, no patch touches the test surface.** The
  `weakening` gate reads the patch series against it:
  - a patch that matches a weakening rule is refused;
  - any other change to the surface stops the loop for the human (the
    port-loop playbook says how).

  A test that cannot run on AMD as it stands is reported, not edited.
- **Adapting the tests**, where the human agrees one is needed, is the last
  phase of the port, after the loop. Each change there is approved by the
  human, one by one.

## 4. Build the reference

Run the reference build with no GPU. On this host a CPU run under MPI opens
the GPU device unless `HWLOC_COMPONENTS=-opencl,-gl` is set (the owner's
hygiene rule): set it for the build.

To confirm the build does not hold the card, use no device tool at all: never
`rocm-smi` or `rocminfo` on a shared host. While the build runs, list the
device files its processes hold, with `ls -l /proc/<pid>/fd` for the build's
process ids, and look for `/dev/kfd` or `/dev/dri/`. None may appear.

    HWLOC_COMPONENTS=-opencl,-gl python3.10 -I adapters/reference.py build --out refs

(A build that finishes in a moment leaves no time for the `/proc` check;
then say so, and say the build used no GPU module.)

Keep in `refs/` only what the comparison needs, and nothing from a third
party you are not allowed to redistribute.

Before the freeze, commit everything the gates will run from, in one or
more commits: `project.yaml`, `adapters/`, `notes/`, `selftest/` (step 3 of
the selftest playbook) and `refs/` exactly as built. The freeze refuses an
edited, staged or untracked file under `refs/`; it does not check the
others, but the selftest runs every case in a clone made from git, so an
uncommitted adapter is missing there.

## 5. Freeze, then push, before the first patch

The freeze adds `refs/SHA256SUMS` in one commit and the `reference_freeze`
artifact in a second. It computes every hash itself.

The tolerances the reference judge uses are those in `refs/expected.json`,
frozen:
- `SHA256SUMS` hashes the file;
- every judgement re-verifies the freeze and reads the bytes at one commit;
- a project-side tolerance can only narrow a bound, never widen it.

`scope.yaml`'s `correctness.tolerances` is the human's statement, recorded
with the freeze. Nothing compares its prose with `expected.json`'s numbers;
the human does, when the freeze command prints every frozen quantity with
its tolerance (generous or missing ones flagged).

It refuses a project whose scope has an unanswered field, whose
`budgets.yaml` is absent or incomplete, or whose pins are not all immutable.
Do not fill any of them in yourself: they are the human's answers. Go back to
the human with what the refusal names, and freeze only after they have
answered. A freeze that exists refuses a second one: re-freezing is the
human's decision.

    python3.10 -I CORE/bin/aec core.frozen freeze --root PROJECT

It prints the freeze commit (`refs_commit`), the `SHA256SUMS` hash
(`sums_sha256`), the frozen quantities with their tolerances, and as its last
line the push command. Run that push **before any commit touches
`patches/`**:
- until the push, every gate is red (not pushed);
- a patch committed before the freeze is pushed makes the freeze invalid.

`core.init_project` already installed the git hooks. In any other clone of
the project (a fresh checkout, a replay clone), install them once, from that
clone (a project has no justfile, whatever a message says):

    python3.10 -I .core/bin/aec core.tripwire install

The pre-commit hook refuses any staged change under `refs/`, and any commit
that does not carry the pinned core (`.core/`, `core.lock`).

## 6. Report the anchor to the human, then STOP

The anchor is what lets the human check later that the reference never
moved. In one message, report:
- the freeze commit id and the `SHA256SUMS` hash;
- the tolerances the freeze printed;
- the test-surface inventory (step 3).

The handoff prints the same anchor again.

Then STOP and wait. The tolerances are the human's to approve. Until the
human has answered that the anchor, the tolerances and the inventory are
right:
- write no patch;
- start no selftest or port loop.

If they are not right, the reference is rebuilt and re-frozen on the human's
word, never on yours.

## Never

- Change `refs/` after the freeze, or re-freeze: changing the reference is
  the human's decision.
- Freeze on a PROVISIONAL answer, or fill in an unanswered scope field, a
  budget or a pin to get a freeze through.
- Choose or widen a tolerance: it comes from the scope.
- Change `scope.yaml` or `budgets.yaml`.
- Change a test of the library, or its test configuration, during adapt or
  the port loop.
- Commit anything under `patches/` before the freeze is pushed.
