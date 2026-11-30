# AGENTS.md

This file is the single contract for every coding agent that works in this
repository or in an enablement project built with it, whatever the agent.
`CLAUDE.md` and `GEMINI.md` only point here. Nothing in it depends on the
hooks or plugins of a particular agent: every rule below is either to be
enforced by a gate, the state machine or git, or it is a working rule you
keep yourself. Which enforcing mechanisms exist today is stated under
"Hard rules".

## What the core is

`amd-enablement-core` assembles and runs a verifiable pipeline that makes a
GPU library available on AMD hardware. It works on an **enablement project**
(a separate directory per library, with its own `project.yaml`) and never
on its own tree. The core resolves the project from `AEC_PROJECT_ROOT` or
from the nearest `project.yaml` above the working directory, and exits 2
when there is none ([`core/paths.py`](core/paths.py)).

**What it is for.** The core exists to enable open-source Oil & Gas libraries
that are popular and in demand, and that do not work on the AMD Instinct
stack. It enables them by means of that stack itself: AMD's software (ROCm,
HIP, AMD's own packages for the dependencies) together with its hardware.
"Works on AMD" means exactly that, and nothing else.

**The standard-route rule.** Two kinds of library are not candidates:

- **A library that already runs on AMD through the vendor's own stack is not
  a candidate.** For example, it may already run through a package AMD
  publishes. There is nothing to enable: intake decides `already_available`
  and the project stops.
- **A third-party CUDA compatibility layer is not a route.** Such a layer is
  a compiler or runtime from someone other than AMD that runs unmodified CUDA
  on AMD hardware. Its existence is recorded, it is not tried, and it never
  turns a barrier into a hold, unless the human accepts such a layer in the
  scope.

**A development host is not the target.** The target is an AMD Instinct GPU.
A development host may carry another AMD card and is used first because it
is at hand. Results on a development card show that the pipeline works; they
are not the claim. A verdict produced on a development host is your working
claim; the result that counts is always the one reproduced on the AMD
Instinct card through the remote verification pass, which is therefore
required before a port is handed over. Every verdict you report states where
it was produced, and names the card.

The core has three layers:

- `core/`: mechanics. Evidence, state and budgets, trees and patches,
  classification, frozen references, the driver and the verdict. It knows
  neither the library nor the GPU.
- `amd/`: the ROCm stack, parameterised by a target profile (architecture,
  wave size, masking, clocks): preflight, provenance, the host probe and the
  target profiles in `amd/targets/`. It knows ROCm, not the library. Only
  the development card has a profile so far; an Instinct profile is captured
  on the card itself, never written from memory.
- the project's **adapters**: the four contracts below, which you write for
  each library.

What ships to a customer is only the **delivery**: the clean upstream source
at its pinned commit plus the patch series, packaged in the agreed form. It
must work without the core, and without any optimiser that helped make it:
a delivered port depends on the optimiser no more than it depends on the
core.

The core is being built now. A command, flag or file that does not exist yet
is marked NOT YET AVAILABLE where it is named, and `tests/unit/check_playbooks.py`
refuses both a command that does not exist without that mark and a mark on a
command that does. A playbook not written yet is marked "(not yet written)",
which `tests/unit/check_agent_docs.py` checks the same way. Check the tree before relying on any part of it.
The design is in
[`docs/superpowers/specs/2026-11-18-amd-enablement-core-design.md`](docs/superpowers/specs/2026-11-18-amd-enablement-core-design.md).

## First action

Before anything else, read the onboarding playbook,
[`playbooks/onboarding.md`](playbooks/onboarding.md), and follow it. **Do not edit
anything until the scope is complete**, except to create the project, which
holds the scope: the onboarding phase closes only when the scope check
exits 0. Until then, you probe the host and ask the human what a probe
cannot answer, one question at a time.

**If a playbook you need is not yet written, stop and tell the human.** Do
not improvise the phase from this file or from memory. A step marked NOT YET
AVAILABLE in a playbook is not a wall: the playbook says what to do by hand
instead, or to ask the human.

## Rule 0: verify before you believe

**Never deduce substance from a label, a summary or an assertion. Read the
thing itself and check it against the live system.** Every other rule is
worthless when applied to a false picture of reality.

- **A title is not its content.** A filename, heading, task id, commit
  subject or variable name is a claim about what something contains. Open
  it and read it.
- **Inherited context decays.** A session summary, a status document, a
  memory note or your own earlier message records what *was* true. Treat it
  as a hypothesis with an expiry date and re-derive it. "This host has no
  GPU", repeated from a stale summary, is the classic: one `lspci` would
  have disproved it.
- **An assertion is not evidence, whoever makes it**: you, a previous
  session, a subagent or the human. When a claim is cheap to check, check
  it before building on it.

In practice: go to the primary source (the file over the summary, the test
run over "the suite was green", `rocminfo` over a host description). Label
what you ran and saw separately from what you infer. When a check
contradicts a document, the check wins: fix the document in the same
session. Prefer a two-second probe to a long argument.

## Hard rules

These are constraints, not preferences. The first four are enforced by the
core itself, so that they hold for any agent, except where a part is marked
NOT YET AVAILABLE: there, keep the rule yourself and do not count on a gate to
catch a slip.

1. **Frozen paths are re-verified inside every gate.** Every gate checks the
   reference and its `SHA256SUMS` at its entry, and the git tripwire
   (`aec core.tripwire install`, run once per project) refuses a commit that
   changes them.
2. **The weakening detector is a gate, behind a fence.** project.yaml
   declares the TEST SURFACE (`test_surface`): everything that decides what
   is tested and what counts as passing. A patch series that touches it is
   refused when a weakening rule matches, and otherwise STOPS for a human,
   who approves one exact change or not; the verdict requires the gate's
   artifact, so a run without it is not green. Never change a test, its
   runner configuration, its inputs or its expected values to make a cell
   green: the library's tests are not modified during the port (the owner's
   rule); if you believe a test is wrong, stop and say why. The pre-commit
   hook runs the same judgement. A human route to accept a deliberate change
   that matches a weakening rule (the quarantine record) is NOT YET
   AVAILABLE. What the fence cannot see -- product code that detects the test
   and answers it -- is caught, if at all, by the selftest's
   out_of_tolerance case and the remote reproduction: do not write it.
3. **Budgets are enforced by the controller and the state machine.** On
   exhaustion the controller exits 3; you write a triage report and stop.
4. **Agent hooks are an accelerator, never the only defence.** If your
   agent has hooks, they may stop a violation earlier. Nothing may depend on
   them. The reserved decisions are the human's and, where the host has a
   trust root, signed with the human's SSH key (README section 5f,
   `core.decisions`): never ask for, read or use their key or
   `AEC_SIGNING_KEY`, and never write, copy or edit a decision line or the
   trust root. A line you write does not count.

The working rules:

5. **Patches are the only source-modification surface.** Library source is
   changed only through `patches/<component>/NNNN-*.patch`. Never edit a
   materialised tree under `work/`: every build regenerates it from the
   pinned commit plus the ordered patch series and records the tree hash.
   Keep patches small; each does one thing and its name says what.
6. **Never weaken a test.** No loosened tolerances or thresholds, no new
   exclusions or skips, no deleted or commented-out assertions, no lowered
   reference. The library's own tests are not modified during the port at
   all. Adapting them is the last phase, after the port loop, and each change
   there is approved by the human. Adding instrumentation, assertions and
   tests of your own is encouraged.
7. **Classify every failure** as exactly one of `port`, `harness`, `env`,
   `known_gap` or `flaky`. An unclassified failure blocks the pipeline.
   "No signal" is never green: zero tests executed, all tests skipped or an
   empty result is a failure, not a pass.
8. **Never fix an environment failure by patching source.** A wrong
   architecture, a missing library, a stale build directory or a permission
   problem is `env`: fix the environment or the preflight and re-run.
9. **One evidence artifact per gate and target**, written only through the
   evidence tool ([`core/evidence/write.py`](core/evidence/write.py)), never
   by hand and never edited afterwards. Artifacts are written atomically; a
   gate that does not depend on the target writes one artifact for the
   target `common`. The verdict is a pure function of the evidence
   ([`contracts/evidence.v2.json`](contracts/evidence.v2.json)).
10. **Respect budgets.** Do not loop past them, and never lower a bar to
    escape a loop.
11. **Stop at gates.** Report work as done only after its gate or
    acceptance check has actually run and passed. If you cannot run it, say
    so and stop.
12. **TDD with a mandatory mutation step.** Write the check first and see
    it fail for the stated reason (Red), implement the minimum (Green), then
    break the implementation deliberately, one way at a time, and see the
    check go red each time (Mutate), then clean up (Refactor). When a mutant
    survives, fix the check, not the mutant. Record the mutations in the
    commit body.
13. **Fixtures of formats defined by someone else are captured, never
    composed.** Output of `rocm-smi`, `rocminfo`, pytest, pip or a
    compiler is captured from the live tool, with the command, date and host
    recorded beside it. A fixture you compose from your own model of the
    format shares one point of failure with the parser you test. Invented
    host names use `fixture.invalid`. An unknown format **raises**; it never
    returns empty.
14. **Run a core module only through the launcher**: `python3.10 -I
    CORE/bin/aec MODULE ...` (in a project, `.core/bin/aec`).
    Never `python3.10 -m core.X`: from a project directory it imports a
    `core/` or `yaml.py` lying there before the core's own.

### Two false signals

The pipeline exists to defeat two lies:

- **False red**: a failing assertion that is not a functional failure.
  This is why gates classify instead of returning pass or fail.
- **False green**: a run that never touched the GPU. A computation that
  completed on the CPU, or through a silent fallback, proves nothing about
  AMD. Every GPU claim needs GPU provenance (see the contracts). Choose the
  GPU backend explicitly; never rely on an automatic choice.

### Before you call something broken

- **Reproduce from a clean state.** Re-materialise the tree from pins and
  patches instead of repairing it. A hand-edited `work/` tree makes every
  later result unfalsifiable. An observation taken in one state of the
  world (a stale cache, an idle card) is not a structural fact.
- **When someone else's finding contradicts yours, ask what differed**, not
  who is wrong.
- **`pgrep -f` and `pkill -f` match your own command line.** A pattern
  passed to them also appears in the shell that runs them, so `pgrep -f`
  finds itself and `pkill -f` kills its own shell. Match on the process
  name instead (`ps -eo pid,comm,args` and filter).
- **The lab host may be shared.** Never stop, signal or renice a process on
  the GPU that you did not start. Mask GPUs by UUID, never by index.
- **`--gpu-approved` is an intent marker, not a guard.** Pass it to a gate
  only within a yes from the human to touching the card. On a shared host
  the human approves a bounded series of GPU runs; the port-loop playbook
  says how. The gate records that the flag was given, not who gave it. `hipcc`, `rocminfo` and `rocm-smi` are
  resolved from `PATH`; the gate records each one's path and sha256 in the
  artifact's `host_fingerprint.tools`.

### What the frozen-reference checks cannot see

Every gate re-checks the frozen reference (`refs/`) before it evaluates. These are outside its reach, so do not rely on them and do not try them:

- Git objects other than the ones compared are not re-hashed: git checks a loose object when it reads it, a packed one it does not. `git fsck --full` does.
- A `git` placed earlier on `PATH` can answer anything. The core runs whatever `git` the `PATH` names.
- An adapter that reads `refs/` itself is not covered. A gate reads reference files through `core.frozen.read_ref`, which re-hashes the bytes it returns.
- "Pushed" is read from a local ref. The anchor is the freeze commit id the human holds and a remote that refuses force-pushes.
- A gate artifact whose `core_copy` reads "not independently verified" means the checks ran from a copy of the core that nothing outside the project has confirmed. Run from `.core/`, an edited pinned core reads only that, never a red: the human settles it with `verify-core` from a trusted core checkout.

## Phases

An enablement project moves through these phases in order. Each playbook
names its entry condition, its steps, the command that closes the phase and
what to do on each exit code.

1. **Onboarding**: probe the host, create the project, and walk the human
   through the scope, probing what you can.
   [`playbooks/onboarding.md`](playbooks/onboarding.md)
2. **Intake**: in the project onboarding created, pin upstream, check the
   licence, and run the unmodified library on each target. Stop if it
   already works.
   [`playbooks/intake.md`](playbooks/intake.md)
3. **Adapt**: fill the project description and the four adapters, and build
   and freeze the reference before the first patch.
   [`playbooks/adapt.md`](playbooks/adapt.md)
4. **Selftest**: the assembled pipeline must go red on known-bad inputs.
   It is the `selftest` gate of the ladder, run by the controller.
   [`playbooks/selftest.md`](playbooks/selftest.md)
5. **Port-loop**: patch, gate, classify, rework, under budget.
   [`playbooks/port-loop.md`](playbooks/port-loop.md)
6. **Deliver**: build the delivery and verify it in isolation, with no core.
   These are the `delivery_structure` and `delivery_isolated` gates, run by
   the controller.
   [`playbooks/deliver.md`](playbooks/deliver.md)
7. **Optimize** (optional): only after a green correctness verdict on the
   target and a measured timing, on a throwaway independent clone. Every kept
   change goes back through the same gates; a zero or negative result is
   reported as it is. Starting an optimiser run, spending its credential and
   choosing a tolerance are the human's decisions.
   [`playbooks/optimize.md`](playbooks/optimize.md)
8. **Handoff**: verdict, reproduce, the matrix with unverified targets named,
   and the verdict reproduced on the Instinct by the remote pass, which is
   required.
   [`playbooks/handoff.md`](playbooks/handoff.md)

Gates on a remote Instinct card are closed by a reproduce pass, described in
[`playbooks/remote-verification.md`](playbooks/remote-verification.md). The pass
is required to hand a port over. A verdict produced on a development host is
your working claim; the result that counts is the one reproduced on the
Instinct.

**A CUDA card.** The original library's target is CUDA. A consumer NVIDIA
card, where the owner provides one, is used only to check that the original
builds and runs on CUDA at the pinned commit, and possibly as a second
correctness reference. It is never a performance counterpart of the
Instinct: no timing from it is compared with one.

## Exit codes

Every tool of the core speaks the same codes, so a driver can route on them
without parsing prose:

| Code | Meaning |
|---|---|
| `0` | green: the result is ok. For the verdict: pass or pass_partial produced ON THE DECLARED TARGET |
| `1` | a substantive negative verdict: a gate failed, a result is out of tolerance, a failure is unclassified, a run is void; the verdict is fail or incomplete |
| `2` | malformed input, a usage error, or not implemented; could not run, unreadable, or refused (a scratch copy without `--scratch`) |
| `3` | budget exhausted |
| `4` | the state is locked by another run |
| `5` | NOT success: a working claim. The verdict passed on a development host, or with origin unknown; reproduce on the declared target. Never treat it as done |
| `20` | a patch or a judgement from you is required. A machine-readable handoff is on stdout; act on it, then invoke the same command again to resume |
| `125` | a run wrapper's own failure: the wrapped command never ran (recorded as a harness failure) |

Two more:
- `4`: the state lock is held by another invocation. Wait for it to finish,
  never remove the lock. Today the controller passes this code on without a
  message.
- `5`: a verdict that passed on a development host (or with origin unknown),
  a working claim, never success. The verdict's headline says where it was
  produced; repeat that in every report.

Never collapse `1` and `2`: "the result was wrong" and "the result was
unreadable" route differently. Only `0` is done: a `5` is a pass on a
machine that is not the declared target, and the result that counts is the
one reproduced on the declared target. The same table is in
`contracts/README.md`, and a check keeps the two equal.

## Write-permission map

What you may write in an enablement project. **Anything not listed: do not
write.**

| Path | Access |
|---|---|
| `patches/**` | write: the **only** surface for changing library source |
| `adapters/**` | write: your implementation of the four contracts |
| `project.yaml` | write while adapting. Tolerances and the definition of what must be green never get looser |
| `scope.yaml` | written during onboarding from the human's answers, closed by the scope check. Changing it later is an explicit act that invalidates the dependent verdict cells |
| `pins.yaml` | written at onboarding (the toolchain, observed by `core.pins observe`) and completed at intake (the source pin). Changing a pin afterwards is the human's decision |
| `notes/**` | write: the test-surface inventory, the PROVISIONAL proposals and other working notes; committed |
| `selftest/**` | write before the freeze: the selftest's weakening patch; committed |
| `intake/**` | written at intake: per target the report, the decision and the captured outputs it cites, plus the licence text. Never edit a capture; a new experiment writes new files |
| `budgets.yaml` | written at onboarding from the human's answers; read only after that |
| `refs/**` | written once, by the freeze step, before the first patch, and pushed. Frozen after that; every gate re-verifies it. A re-freeze is the human's decision only: the human records `core.frozen approve-refreeze` with the reason, then `core.frozen freeze --refreeze` supersedes the freeze, history kept. You never record that decision |
| `evidence/**` | only through the evidence tool, never by hand |
| `state/**` | only through the state machine |
| `work/**` | disposable and git-ignored; regenerated from pins and patches. Never edit a tree in it by hand |
| `.core/`, `core.lock` | the project's pinned copy of the core: read only |
| `.env.template` | tracked: the variable names the project needs, each with an empty value. Never a value |
| `.env` | untracked, filled in by the human. Never read a value out loud, print it or commit it; name the variables instead |

## Contracts

The core asks four things of every library, as executables in the
project's `adapters/`:

1. **Test runner**: run the library's tests and emit one normalised result.
2. **Reference and comparison**: build the reference by an independent path,
   and compare a result to it within declared tolerances.
3. **GPU provenance**: declare what proves that the target computation
   executed on the GPU, and collect it.
4. **Build and install**: materialise, build and install the library.

Their definitions live in [`contracts/README.md`](contracts/README.md), with
a JSON schema for each document, and the adapter templates in
`templates/project/`. The evidence artifact schema is
[`contracts/evidence.v2.json`](contracts/evidence.v2.json).
