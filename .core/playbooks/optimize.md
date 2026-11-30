# Optimize: an untrusted optimiser on a correct port

An optional phase. A working, correct raw port exists. An optimiser (an agent
system that rewrites code to make it faster) tries to improve it. You prepare
its run, the human starts it, and every change it keeps goes back through the
same gates as the raw port before it counts. The optimiser is a second,
**untrusted patch author**: what it says about its own changes proves
nothing.

**Entry condition:** all of these hold:

- `python3.10 -I CORE/bin/aec core.verdict PROJECT` exits `0`, with every
  required cell of the Instinct target green (`pass`). A `pass_partial`
  that leaves the Instinct target unverified does not count. A green
  verdict on a development card is not the entry either.
- The `bench` gate has measured the raw port's timing on that target, and its cell is green and current (`port-loop.md`, "Timing: the `bench` gate"). Without that artifact, this phase cannot be entered.
- `optimization.hyperloom` in `scope.yaml` is `required` or `wanted`. With
  `none`, skip this phase.
- The optimiser's credential names are in `PROJECT/.env.template`, and
  `python3.10 -I CORE/bin/aec core.secrets check --root PROJECT` exits `0`.
  This comes before any optimiser command.
- **The entry verdict is the one reproduced on the Instinct** by the remote
  verification pass (NOT YET AVAILABLE end to end: its reproduce step waits
  for plan Task A11b). The owner decided that the result that counts is
  always the one from the remote AMD Instinct card. A verdict produced on a
  development host is your working claim, not the entry. State where every
  verdict you report was produced.

**Closing command:** `python3.10 -I CORE/bin/aec core.verdict PROJECT` exits `0` over the patch
series that holds the kept changes, every required cell of the Instinct
target green. Beside it, `python3.10 -I CORE/bin/aec core.bench compare RAW.json OPTIMISED.json` compares the raw port's `bench` artifact with the optimised one's. It exits `0` compared and `2` refused.

- Exit `1`: an optimiser patch broke a gate. Remove that patch and run it
  again.
- Exit `2`: the project or its evidence is unreadable. Fix the input, never
  the evidence.

If no change survives, the phase closes over the raw series, and the result
is reported as zero.

## What the three comparisons prove

| Comparison | What it proves |
|---|---|
| 1. CPU reference against the raw HIP port | the port preserves the results within the agreed tolerances |
| 2. raw HIP against optimised HIP, on the same Instinct GPU | the optimiser's contribution to speed and resources |
| 3. the original CUDA against the final HIP | **deferred**: no NVIDIA measurement is available yet; it will be added later (the owner's decision). Until then, record both timings so they stay comparable across vendors: the same inputs, tolerances and measure |

**One physics check covers both HIP variants.** It is the same frozen
reference and the same tolerances from `scope.yaml`.

**Both timings are taken the same way**: the same inputs, the same numerical
tolerances, the same GPU. The measure is the time from start to the
simulation's result.

**What the measure includes is the owner's decision**: the whole program's
wall time, from process start to the result written.
- It includes data loading and GPU initialisation (and so any kernel
  compilation the program does on its way).
- If the library prints a solver-only time, record it beside the measure as
  the library's own claim. It never replaces the measure.
- Write it into the script's header. If a library makes this ambiguous (for
  example, it keeps running after writing the result), **stop and ask the
  human**; do not choose.

- **A speed-up is reported and never changes the correctness verdict.**
- **A zero or negative result is reported as it is.** It is a result, not a
  failure to hide or to retry until it looks better.

## The optimiser contract (any optimiser)

Whatever optimiser the scope names, it is used only through this contract:

1. **It works on a throwaway independent clone.** It never touches the
   project tree, `work/`, `refs/` or `patches/`.
   - The clone is a fresh `git clone` of the upstream at the pinned commit,
     with the project's patch series applied, in a directory outside the
     project.
   - It is never a git worktree of another repository. Optimisers stash,
     reset and clean in the tree they are given, and all worktrees of one
     repository share one stash.
2. **Its benchmark script reports two things:**
   - the time from start to result of one run of the target computation;
   - a quality gate.
3. **The quality gate is judged against the frozen reference** by the
   core: the reference adapter's `run` reports the measured values, and
   `core.reference judge` compares them with the frozen `refs/` (the adapter
   has no `compare` verb any more). It is never the optimiser's own say-so.
   - **`refs/` must not be writable by the optimiser.** Outside the clone is
     not enough: an optimiser's agents may run with a shell as the user who
     started them, and that user can write anywhere they can. Give the
     optimiser the reference read-only: a read-only mount into its
     container, or files owned by another user than the one it runs as.
   - **After the run, and before anything counts, re-check the frozen
     reference**: `python3.10 -I CORE/bin/aec core.frozen check` must exit
     `0`. Show the human the SHA256SUMS hash and the freeze commit, so they
     can compare them with the anchor they hold. If either differs, nothing
     of the run counts; stop and tell the human.
   - The tolerance is the one in `refs/`, which came from `scope.yaml`. It
     is the human's (see below).
4. **What the optimiser keeps is only a candidate.** Its kept changes are
   exported as patches into `patches/<component>/`, one change per patch, and
   re-verified through the same gates as the raw port. A change counts only
   once the verdict is green over it.
5. **The delivered port must not depend on the optimiser**, no more than it
   depends on the core. No optimiser tool, library, runtime, configuration or
   service may be needed to build or run the delivery. A kept change that
   needs one is not delivered.

## Three decisions that are the human's: stop, ask, wait

Each of these is a full stop. Put the question to the human, wait for the
answer, and record it. Never decide it yourself, and never take silence for
a yes.

1. **Starting an optimiser run.** You prepare the run (step 4) and the human
   starts it.
   - A new run, a restart after a failure and a run with changed switches are
     each a new question.
   - So is a run on the target's GPU, under the shared-host rules of
     onboarding.
2. **Spending the credential.** The optimiser's credential is the human's.
   - Never read it, print it or pass it on yourself.
   - Before the run, ask the human to confirm the spend limit set at the
     gateway. If none is set, stop: a run without one is not prepared.
   - If the run will spend more than `budgets.llm_spend` allows, stop and ask.
3. **The tolerance.** It is the human's, recorded in `scope.yaml` and frozen
   in `refs/`.
   - Never choose, loosen or reinterpret it.
   - If `refs/` holds no tolerance for a quantity the quality gate must
     judge, **stop and ask**. Do not fill one in, and do not judge that
     quantity without one.
   - If a tolerance looks wrong (too loose to tell a broken port from a
     correct one, or tighter than the reference's own precision), **stop and
     ask**. Say what you saw; do not change it.

## Hyperloom as an instance

The owner plans to use AMD Hyperloom. What follows is from the stage-1 check
of version 1.1.5
([`docs/reference/hyperloom-start-check-2026-11.md`](../docs/reference/hyperloom-start-check-2026-11.md)).
Read it before preparing a run. Facts there marked as a survey were not
re-read line by line.

- **It is an optimiser, not a porting tool.**
  - Its custom mode (`--framework custom`) needs a workload that already
    runs.
  - It needs `HYPERLOOM_BENCHMARK_BACKEND=bypass`, a code checkout
    (`--framework-path`), a script directory (`--benchmark-scripts-dir`)
    and `--model`.
- **The script writes `inferencex_result.json`.** Its keys are
  `output_throughput`, which Hyperloom always maximises, and a mandatory
  `quality_gate`. Report the start-to-result time as
  `output_throughput = 1 / seconds`, together with `mean_e2el_ms`. Pass the
  gate only when `core.reference judge` of that run's measured values
  passes against `refs/`.
- **It keeps a change for a gain of at least 1 %**, a bar that decays with
  each cycle. It commits every kept change into `--framework-path`, and it
  reverts with `git reset --hard` and `git clean -fd`. Hence the independent
  clone.
- **Preconditions the stage-1 check imposes:**
  - **Where it may run: only on the Instinct machine**, never on the shared
    development host. This is the owner's decision. The reasons it must not
    run on a shared host under the human's own user:
    - its agents run unsandboxed by default (Claude in `bypassPermissions`
      mode with a shell);
    - every `hyperloom optimize` run with an Anthropic URL writes the
      Anthropic key in plain text into `$HOME/.claude/config.json`;
    - it has no spend cap.
    
    On the Instinct machine too, the human decides whether it runs in a
    container or under a separate user.
  - **An explicit `HOME`** pointing at a throwaway directory of the run.
    Without one, the key lands in the real user's configuration.
  - **A spend limit on the LLM key**, at or under `budgets.llm_spend`. The
    owner's gateway is Anthropic's API directly, so the limit is the one
    set on the key's workspace. The human confirms it before each run.
  - **The target GPU masked by UUID** with `ROCR_VISIBLE_DEVICES`. Even
    `hyperloom optimize --help` runs `rocm-smi` unless a mask is set.
  - **The vendor's knowledge base may be contacted** (the owner's decision,
    after the stage-1 document's section 11 explained how and why). By
    default, only upstream pull-request data is read from it. `--degraded-pr`
    stays the documented fallback that stops the contact.
  - `--enablement off`, unless the human wants Hyperloom's self-heal lanes,
    which may install runtimes.

## Steps

### 1. Check the entry and the inputs

Check each entry condition above and show the human the result. Then check
the credential the optimiser needs, without reading it:

    python3.10 -I CORE/bin/aec core.secrets check --root PROJECT

Exit `0` lets you go on. On exit `1`, tell the human which names to fix. The
secrets check comes before any optimiser command.

### 2. Record the baseline

Record what the comparison will be made against: the project commit and its
patch series, the verdict over it, and the raw timing: the path of the raw port's `bench` artifact. Commit the project first, so the raw series can always be restored by its commit id.

### 3. Prepare the clone and the script

Create the throwaway independent clone (contract point 1) outside the
project. Then write the benchmark script in its own directory, outside the
clone. It runs the target computation once, times the whole program from
process start to the result written (see "What the three comparisons
prove"), records a solver-only time the library prints beside it, calls
the reference adapter's `run` and `core.reference judge` against `refs/`,
and writes the optimiser's result file. Run the script by hand once on the target, after
the human's yes for that GPU run, and show the human its output.

### 4. Hand the run to the human

Write down for the human what the run will do:

- the exact optimiser command;
- its environment: `HOME`, the UUID mask, the switches above;
- where it will run;
- its time budget;
- the spend limit it relies on.

**Stop here and wait. The human starts the run; you do not**, and you do not
spend the credential (decisions 1 and 2 above). While it runs, read its state
when asked. Do not restart it after a failure without the human's yes.

When it has finished, re-check the frozen reference (contract point 3)
before you look at any result.

### 5. Export and re-verify the kept changes

Take each kept commit of the clone as a patch, from the baseline commit on:
`git format-patch`, in order. Put the patches into `patches/<component>/`,
numbered after the raw series. Do not change a patch's content. A patch that
breaks the English-only rule for added lines is not taken: report it.

Then run the same gates as for the raw port, through the loop controller (`python3.10 -I CORE/bin/aec core.loop.controller --root PROJECT`, `port-loop.md`), and the closing command above.

- **A patch that turns a gate red is removed**, with its reason recorded.
- **A patch that needs the optimiser at build or run time is removed**
  (contract point 5).

### 6. Measure and report

Compare the raw and the optimised series on the same target, device, input
and reference: the `bench` gate's artifact for each, and `core.bench compare` over the two. Report to the human:

- the two comparisons in force (CPU reference against the raw port, raw
  against optimised); the third is deferred until an NVIDIA measurement exists;
- the before and after timings, with the GPU they were taken on;
- every change the optimiser kept, with what happened to it here (kept or
  removed, and why);
- the optimiser's own log and spend;
- a zero or negative result, stated as it is.

## Do not

- start an optimiser run, or spend its credential: that is the human's;
- choose, loosen or reinterpret a tolerance: that is the human's, recorded
  in `scope.yaml` and frozen in `refs/`;
- give the optimiser the project tree, `refs/`, `patches/` or a git
  worktree;
- accept the optimiser's own quality verdict instead of the frozen
  reference;
- count a kept change before the same gates are green over it;
- run the optimiser on a shared host under the human's own user, without an
  explicit `HOME`, or without the UUID mask;
- report a speed-up as a correctness result, or retry until a zero result
  looks better;
- deliver anything that needs the optimiser to build or run.
