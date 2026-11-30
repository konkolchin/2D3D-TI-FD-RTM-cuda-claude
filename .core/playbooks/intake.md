# Intake: the Plug & Play experiment

Does the **unmodified** library already run the target computation on AMD,
following only public instructions? You run that experiment once per
target, write one report per target, and let the core decide. If the answer
is yes everywhere, the project stops: there is nothing to enable.

**Entry condition:** `python3.10 -I CORE/bin/aec core.scope check PROJECT` exits `0`.
`PROJECT` is the project directory that onboarding created
([`onboarding.md`](onboarding.md)); intake works inside it and never
creates a second one. If it is absent, go back to onboarding.
**Closing command:** `python3.10 -I CORE/bin/aec core.intake check PROJECT` exits `0`:
every target in `scope.yaml` has a `decision.json` that re-derives from its
`report.json`, and at least one target is `barrier`. Exit `1` names each
target that is not closed (or says no target is `barrier`); exit `2` is a
malformed scope, report or decision. It is the entry condition of adapt.

**A rehearsal** is a walk of the pipeline on a toy project or a fixture target, never a port the human asked for. It can never honestly be `barrier`: nothing on a toy needs adapting for AMD.
- Its decision stays what the evidence says, usually `hold`. Never write a barrier to pass the check.
- A rehearsal proceeds past that `hold` into adapt with `core.intake check` exiting `1`. Say in every report and commit message that it is a rehearsal, and that the entry condition of adapt was not met.
- A real project never proceeds past a `hold`: it waits for the human.

Two worked examples, every claim backed by a captured output: PoreWise
([`docs/reference/porewise-plug-and-play-2026-11.md`](../docs/reference/porewise-plug-and-play-2026-11.md),
captures under `tests/fixtures/captured/porewise/`), where the unmodified
library already worked; and SeismicFlowCUDA
([`docs/reference/seismicflow-plug-and-play-2026-11.md`](../docs/reference/seismicflow-plug-and-play-2026-11.md),
captures under `tests/fixtures/captured/seismicflow/`), where no code was
published at all. Read both before you start: they are the quality of
evidence this phase asks for.

The worked examples are history, not candidates.

- **PoreWise is not a candidate.** It already runs on AMD through AMD's own
  package: AMD's CuPy from AMD's package index. By the standard-route rule
  below, a library that already works through the vendor's own stack has
  nothing to enable.
- **SeismicFlowCUDA** publishes no code.
- **The current candidate is libEMM**
  ([`docs/reference/libemm-plug-and-play-2026-11.md`](../docs/reference/libemm-plug-and-play-2026-11.md)).
  Its only GPU implementation is CUDA with cuFFT, built only by `nvcc`, and
  no route inside AMD's stack runs it.

## Where things go

- `work/intake/`: the clone and the virtual environments. Disposable.
- `PROJECT/intake/TARGET/`: `report.json`, the decision, and `captures/`
  with the raw output of every command you cite, each file starting with
  the command, working directory, date (UTC) and host it was captured on.
  Never edit a capture.

## Steps

### 0. Establish that the code of the target computation exists

Before anything else, confirm that the code of the target computation exists
at the named revision, and is public: list every branch, ref and tag
(`git ls-remote`), the files at the revision, and the contents of every
published release artefact (wheels, source archives), and find the files that
implement the target computation. Capture all of it. A README that describes
kernels is not the kernels.

If the code does not exist anywhere you can reach, **there is no GPU scenario
to enable**: stop, and ask the human. Do not write a barrier for it. The same
obstacle stands on every platform, no adaptation for AMD removes it, and the
core refuses such a report (`barrier_specific_to_amd` false is exit `2`).
This is what the SeismicFlowCUDA example found.

### 1. Pin the upstream commit

Onboarding already pinned the full 40-character commit in `pins.yaml` (`sources.NAME: {repo, sha}`, schema `pins.v1`): `core.scope check` requires it. Clone the repository named in `scope.yaml` into `work/intake/` and check out that commit. If `library.revision` now resolves to a different commit, stop and tell the human: the pin changes only by their decision. Record the same commit in `project.yaml` (`components[0].source` and `components[0].sha`), and as `source_revision` in every report. Check the pins:

    python3.10 -I CORE/bin/aec core.pins PROJECT/pins.yaml

Exit `0` fully pinned; `1` names each pin that floats (a branch, a tag, a
version range): pin it exactly and run it again; `2` the file is missing
or unparsable. At the end, `git status --porcelain` of the clone must be
empty: you changed no file of the library. Capture it.

### 2. Record and check the licence

Copy the licence text at that commit into `PROJECT/intake/LICENSE` and
compare it with `rights.licence` and `rights.distribution_model` in the
scope. If they disagree, or the licence does not allow the agreed
distribution, stop and ask the human.

### 3. Install the unmodified library, following only public instructions

Follow the library's own install instructions and the published packages of
the vendor (for example a ROCm build of a dependency from AMD's package
index). Change no source file and build no dependency from source in this
phase. Capture every command and its full output, failures included: they go
into `install_commands`.

A library with nothing to install (pure Python on a toolchain the host
already has) records the command that makes it importable from the pinned
checkout, and its output, as its install.

**Account for every standard route.** A published route that fails is not a
barrier by itself when a ready alternative route works. Before anything is
called a barrier, account for each of these four in `alternatives_checked`,
one entry per `kind`:

| `kind` | The route |
|---|---|
| `documented_gpu_extra` | the project's own documented GPU options: an extra, a build flag, a HIP, OpenCL or SYCL backend, a container it publishes |
| `vendor_package` | AMD's own ready package of a GPU dependency the project uses (for example AMD's package index for the ROCm version in use) |
| `vendor_container` | AMD's own container image that ships the dependency |
| `portable_layer` | a portable layer the project already supports (another backend, a framework it can run on) |

Each entry is `{kind, route, status, outcome, evidence}`: `status` is
`checked` (tried, with captured `evidence`, whether it worked or not) or
`not_applicable` (`outcome` says why, and `evidence` holds the capture that
shows it, for example the project's documented backends, or the vendor
index that has no package for the dependency). `barrier` requires all four
kinds accounted for with evidence, and at least one of them `checked`. If no
standard route applies at all, that is a question for the human, not a
barrier: the decision is `hold`.

**Third-party CUDA compatibility layers are not standard routes.** The
purpose of an enablement project is to make the library available on AMD by
means of AMD's own stack. A compiler or runtime from a third party that runs
unmodified CUDA on AMD hardware is therefore not tried by default: if you
find one, record it in `third_party_routes` (`name`, `source`, `claim` (what
its own documentation says, unverified), `status: not_tried`, `evidence:
[]`) and do not download it, run it or accept its licence. Such an entry
never turns a barrier into `hold`. Whether a customer accepts such a layer
is the human's call, answered in the scope as
`delivery.third_party_compat_layers` (proposed default: `false`, said aloud
during onboarding). Only when it is `true` do you treat a found layer as a
route to check, and only after the human said yes to its licence: then its
`status` is `checked`, with evidence.

Record the environment in `environment`: GPU model, OS, kernel, ROCm
version, interpreter and compiler versions, and the resolved package
versions (a `pip freeze` capture or equivalent).

### 4. Run the target computation on the GPU

- **Choose the GPU backend explicitly, never an automatic one.** An
  automatic choice can fall back to the CPU without a word and still exit
  `0`. In the worked example the library's `auto` backend silently ran on
  NumPy, and without `ROCM_HOME` set AMD's CuPy made the library report no
  GPU at all: the explicit GPU backend failed loudly instead.
- **Mask GPUs by UUID, never by index.** On a host with an integrated GPU,
  make only the target card visible (`ROCR_VISIBLE_DEVICES=GPU-<uuid>` from
  `rocminfo`). Indices change; UUIDs do not.
- **Ask the human before any run on the GPU when `machine.shared` is true**
  in `scope.yaml`, and wait for the yes. Then, as part of that run and
  with only the target card visible through its UUID mask, look for other
  compute processes on the card. Looking queries the device, so it never
  comes before the yes. Do not start if one holds the card. Never stop a
  process you did not start; ask the human.
- Capture the command, its exit code and its log: `run_command`. Name the
  computation and the backend in `scenario`. If no concrete GPU scenario is
  defined (what is computed, on which input, through which backend), stop
  and ask the human: the core refuses a report without one.
- **When the human says no to the GPU run**, nothing ran on the card: record
  the run as not completed, no kernels and no result, and the decision is
  `hold` for that target. `core.intake check` then exits `1`, and its message
  ("no target is 'barrier'") does not name the target: report the `hold` and
  why, and wait for a yes.

An exit code of `0` proves nothing on its own: it is neither "completed" nor
"correct".

### 5. Prove that GPU kernels executed

Collect GPU provenance: a kernel trace of the run (for example
`rocprofv3 --kernel-trace`) that shows the library's own target kernels on
the target agent, ideally with launch counts that match the iterations the
run reports. Utilisation samples are supporting evidence only. Capture it:
`gpu_provenance`. A run that completed on the CPU is not a failure of the
library; it is an invalid test, and the decision is `hold`.

### 6. Compare with a CPU result of the same case

Compute the reference on the CPU with the library's own CPU backend, for the
**same case** (same input, same parameters), and compare within a tolerance
you state before you look. Run the library's test suite on the GPU and
record executed, passed, failed and skipped counts. A test skipped because
no GPU was found proves nothing about AMD: list every skipped test in
`skipped_tests` and say whether it covers the target scenario. Capture it
all: `correctness_result`.

### 7. Write the report and decide

`PROJECT/intake/TARGET/report.json`, one per target. Its fields are named
after the `f1_experiment` block of the F1-F3a candidate record
([`f1-f3a-candidate-record.md`](../docs/reference/f1-f3a-candidate-record.md))
where they overlap; the four conditions are booleans, each backed by its
evidence field:

| Condition | Backed by | Record field |
|---|---|---|
| `installed` | `install_commands` | `f1_experiment.install_commands` |
| `completed` | `run_command` | `f1_experiment.run_command` |
| `gpu_kernels_executed` | `gpu_provenance` | `f1_experiment.gpu_provenance` |
| `correct` | `correctness_result` | `f1_experiment.correctness_result` |

plus `target`, `scenario`, `source_revision`, `environment`,
`evidence_artifacts`, `observed_barrier` (the concrete obstacle, or `null`),
`barrier_evidence` (the captures that show the obstacle),
`barrier_specific_to_amd` (`null`, or `{value, reason, evidence}`),
`alternatives_checked` and `skipped_tests`. Every evidence item is
`{command, exit_code, capture, sha256}`, where `capture` is the path of
the captured output relative to `PROJECT` (inside it, never a link) and
`sha256` its hash. Write the report with `"sha256": ""` placeholders, then
seal it, which records each capture's hash and refuses a capture that is
missing, a link or outside the project:

    python3.10 -I CORE/bin/aec core.intake seal PROJECT/intake/TARGET/report.draft.json --project PROJECT > PROJECT/intake/TARGET/report.json

Never edit a capture after sealing: `core.intake check` compares every one
with its recorded hash. That proves the report and its captures agree and
were not altered afterwards; it does not prove the captures are true, so
capture honestly. The full format is in `core/intake.py`.

**A barrier is an obstacle on AMD that adaptation removes, never one that
stands on every platform.** With an `observed_barrier`, say in
`barrier_specific_to_amd` whether it is specific to AMD, why, and with which
evidence (for example: the same install works on a CUDA host; only the ROCm
build is missing). If it is not specific to AMD (no source published, the
project builds nowhere), there is nothing to enable: stop and ask the human.

**A missing toolchain is not yet a barrier.** When the documented GPU route
stops because its toolchain is absent (`nvcc`, for example), check that the
original would build at the pinned commit at all before you call the
barrier AMD-specific. Either:
- compile its GPU sources the AMD way, compile only and touching no device:
  hipify them, then `hipcc -c`; or
- build it on the owner's consumer CUDA card, where they provide one. That
  card is for exactly this build check, never for timing.

An upstream that does not build anywhere at that commit is not a barrier.
Report it to the human, with the compile output.

**The standard-route rule decides here.**

- **A library that already runs the target computation through the
  vendor's own stack is not a candidate.** This covers AMD's ROCm, HIP and
  AMD's own packages and containers. It holds even when the project's own
  published instructions fail and only the vendor's package works, which is
  the PoreWise case. Its decision is `already_available`.
- **A barrier stands only when every standard route inside that stack has
  been accounted for** (step 3).
- **A third-party CUDA compatibility layer is not a standard route**, so it
  neither makes a library available nor turns a barrier into `hold`.
- The owner decided the PoreWise case this way on 2026-11-18: the vendor's
  working package makes the library available, whatever its own published
  instructions say.

    python3.10 -I CORE/bin/aec core.intake decide PROJECT/intake/TARGET/report.json > PROJECT/intake/TARGET/decision.json

| Decision | F1 status | When | Then |
|---|---|---|---|
| `already_available` | `FAIL` | all four conditions hold and no skipped test covers the target scenario | the library already works on this target |
| `barrier` | `PASS` | a condition is false, the run did not complete on the CPU, and the barrier is established: named, specific to AMD with evidence, shown by `barrier_evidence`, the failed attempt (the first false condition) carries its evidence, and all four standard routes are accounted for | the project continues on this target |
| `hold` | `HOLD` | anything else: a run completed on the CPU (whatever barrier is named), no established cause, a barrier without its evidence, a route not accounted for, a skipped target scenario | find the cause, or ask the human |

Exit `2`: the report is malformed; the message names the field. Fix the
report, never the evidence.

### 8. Stop, or go on

Commit `PROJECT/intake/` and `project.yaml`, and report each decision to
the human with its reasons. Then close the phase:

    python3.10 -I CORE/bin/aec core.intake check PROJECT

- `already_available` on every target: **stop**. Report it; there is
  nothing to enable. Do not start adapting.
- `barrier` on any target: the project continues with the adapt phase.
- `hold`: do not proceed on that target until the cause is established.

**Questions that are the human's to decide, not yours.** When a judgement
decides the outcome, put exactly that question to the human and wait; do
not decide it yourself. Ask the human, for example, whether a tolerance you
chose is acceptable, or whether a third-party compatibility layer you found
is acceptable to the customer. (Whether a failing published route is a
packaging barrier when the vendor's package works is no longer open: see the
standard-route rule in step 7.)

## Do not

- modify, patch or rebuild the library or a dependency from source;
- rely on an automatic backend choice, or mask a GPU by index;
- count an exit code of `0`, a successful import or GPU utilisation as
  proof that the computation ran on the GPU;
- compare against a CPU result of a different case;
- treat a skipped test as passed, or a failure of unknown cause as a
  barrier;
- write `observed_barrier` when all four conditions hold, or for an obstacle
  that is not specific to AMD;
- edit a `decision.json` by hand: `core.intake check` re-derives it;
- stop or signal a process on the GPU that you did not start.
