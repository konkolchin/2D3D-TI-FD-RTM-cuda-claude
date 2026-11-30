# Port loop: patch, gate, classify, under budget

The controller runs the project's ladder and tells you what happens next.
You write patches; the controller decides whether one is needed, whether the
budget allows it, and when to stop. A decision the controller hands to a
human is not yours to take.

**Entry condition:** `python3.10 -I CORE/bin/aec core.frozen check`, run in `PROJECT`,
exits `0` ([`adapt.md`](adapt.md)): the reference is frozen and pushed. The
human has approved the anchor, the tolerances and the test-surface inventory.
**Closing command:** `python3.10 -I CORE/bin/aec core.verdict PROJECT` exits `0`: the
verdict is `pass` (every required cell green) or `pass_partial` (no red, and
only the targets the scope allows are unverified).

Exit `1` is `incomplete` or `fail`: go back into the loop, or report what stops you.

**Exit `5` is a pass that is only a working claim, never success.**
- It is a pass produced on a development host (the verdict's headline names the card it saw), or one whose origin no captured device fact ties to the declared target.
- A pass in a scratch copy is a working claim too.
- The result that counts is the one reproduced on the AMD Instinct card by the remote pass ([`remote-verification.md`](remote-verification.md)).
- Until that pass exists, say in every report where the verdict was produced and on which card, as the headline does.

It is the entry condition of deliver.

## The loop

Run the controller from `PROJECT`:

    python3.10 -I CORE/bin/aec core.loop.controller --root PROJECT

**The mode is the human's switch.**
- It is `core.autonomy set --mode auto|hitl --decided-by NAME`, run by the human alone. You never run it, and never edit `.aec/autonomy.yaml`. A switch whose file and decision line disagree stops the controller (exit `2`): report that to the human.
- Under `auto` you answer only the delegable judgements. Every reserved question stays the human's: the GPU on a shared host, quarantine, budgets, the reference, tolerances, the scope, the test surface, the pinned core, and the switch itself.
- `--autonomous` or `--hitl` sets the mode for one run, and only within the human's word.
- The controller's first line states the mode it runs under, and `budgets.llm_spend`.

It skips every cell that is already green for the current patches, runs the
next gate, and exits with one of these codes. Do exactly what the code says.

- **`0`** -- every required cell is green. Run the closing command.
- **`20`, `"action": "request_patch"`** -- a gate failed on the port itself.
  stdout is one JSON object naming the `gate`, the `target`, the `class` and
  the `artifact`. For a red build (gate `build`) its `detail` holds the
  build pack's `reason` and the `first_errors` the compiler printed, with the
  tree's path shown as `{tree:COMPONENT}`; the whole output is in the 0600 log
  the artifact's `output` names. For a run that crashed on the card (gate
  `reference`, reason `run-failed`: the reference adapter's `run` exited `1`
  because the ported program started and failed) `first_errors` holds the
  run's error lines -- a HIP error, an illegal memory access, the file and
  line -- and the whole output is in the log the artifact's `output` names.
  Read the artifact, then write ONE patch as
  `patches/<component>/NNNN-<what>.patch` (the next number), commit it, and
  run the controller again. The iteration was already counted.
- **`20`, `"action": "judgement"`** -- a decision for the human. Put the
  `question` to them word for word, with the artifact, and wait for the
  answer before you run anything else. Among the questions:
  - `use_gpu_on_shared_host` -- the next gate touches the card on a shared
    machine, and no approved series covers it. See "The GPU on a shared machine" below;
  - `flaky_disposition` -- a result that differed across repeats;
  - `quarantine_failure` -- a known gap no quarantine covers. Quarantining is
    the human's decision, never yours;
  - `retry_worthwhile` -- a result that needs a human's look (class `hitl`):
    whether another iteration is worth it is theirs to say;
  - `approve_test_surface_change`: the patch series changes the test surface
    (adapt, step 3) in a way no weakening rule recognises. stderr prints the
    diff and its sha256. Put both to the human.
    - Only the human approves, and only that exact change. They record it
      as a line in `evidence/autonomous_decisions.jsonl`, with:
      - the question `approve_test_surface_change`;
      - the answer `approve sha256:<the hash>`;
      - `decided_by`, their own name;
      - `at`, the time.
    - A command that records it is NOT YET AVAILABLE. You never write that
      line. A change that matches a weakening rule is refused outright, and
      no route exists for the human to accept it.
  Every judgement has one action: ask, wait, and do what the answer says.
- **`3`** -- a budget is exhausted. Stop. Report to the human what the last
  artifact says and what `core.state show` reports as spent (the stop
  message does not always name the cap). Never raise a budget,
  reset the state, or edit the ledger: a budget is the limit on the loop
  itself.
- **`4`** -- another run holds the state lock. Wait for it to finish and run
  the controller again; never remove the lock. Today this exit comes with
  no message.
- **`1`** -- a gate failed and no patch can help. stderr names the gate and
  the class. All three classes go to the human, with the artifact, and you
  wait:
  - `env`: the environment is broken. It is fixed by the environment's owner,
    never by a source patch, and on a shared host that is not you.
  - `harness`: the pipeline itself is in doubt, for example a gate that timed
    out, crashed or wrote no artifact. A missing `pins.yaml` shows up this
    way today, as a gate with no artifact.
  - `unclassified`.

  A problem with the frozen reference (not pushed, a file changed, a patch
  committed before the freeze) is `env` here too: it goes to the human, never
  to a fix of yours under `refs/`.
- **`2`** -- the project cannot run. stderr names each cause, which is one
  of:
  - an invalid description;
  - an incomplete scope;
  - a gate the core has not built yet (see adapt, step 1).

  Before the loop, check that `budgets.yaml` and `pins.yaml` exist and are
  complete (`core.scope check` reads both): today a missing `budgets.yaml`
  stops the controller with a traceback (exit `1`), not a named cause.

  Go back to the human with it. Never fill in a scope answer, a budget or a
  pin yourself, and never touch anything frozen. Only a plain mistake in a
  field you wrote at adapt (a typo in an adapter command) is yours to
  correct.

To see what has been spent, read the state:

    python3.10 -I CORE/bin/aec core.state show

## The GPU on a shared machine

With no approval covering the next pass, the controller stops before the first gate that touches the card on a shared machine. It stops with the question `use_gpu_on_shared_host`, reserved to a human, and its message gives the command the human runs.

- **The owner's rule:** on a shared host the human approves a bounded SERIES of passes at once, never one run at a time. **The human, never you,** records it:

      python3.10 -I CORE/bin/aec core.loop.gpu_series approve --target T --gates g1,g2 --max-passes N --minutes M --decided-by NAME

  - The approval covers one target and its device, named by UUID, and the gates that touch the card in a pass. It is bound to the project's current freeze.
  - `core.loop.gpu_series show` lists the approvals and the passes used.
  - Each pass under it appends a line to `evidence/gpu_series_passes.jsonl`.
- **A series is at most 20 passes and 24 hours**, the core's ceiling. `approve` refuses more.
- **It ends** at the maximum number of passes, at its expiry, when the target, the device or the gate list differs, or with a new freeze. A changed patch series does not end it. When it ends, the controller stops and the human is asked again.
- **A scope changed since the freeze refuses every device gate**, whatever the flags (`scope_changed_since_freeze`). This applies to a scope edited, committed or not, replaced or missing. Never "fix" it by editing the scope back by hand: report it to the human, who restores the scope or re-freezes.
- **A foreign process on the card stops it at once.** Before every pass and every device gate, the card's process list is read. A process that is not the run's own is never signalled or waited out: the question goes back to the human. If the list cannot be read, the series stops too.
- **The card mask is cooperative.** A common gate runs with `ROCR_VISIBLE_DEVICES` set to its card's UUID. That is the environment only, not isolation: never reset it and never open `/dev/kfd` or `/dev/dri` yourself. Another card's use is caught by the foreign-holder check and the sampler, and it stops the series.
- **A run that exits 1 because of the machine is not yours to patch.** No device, the card lost or reset, an out-of-memory while another process held the card: the gate classes it env (`run-env`, `env_cause`), and the loop stops for the human.
- **The replay asks the same way** (`handoff.md`). Without a series or `--gpu-approved`, it stops before a gate that needs the card.
- **`--gpu-approved`** on the controller still covers ONE device gate (`contracts/README.md`). It is the human's yes for that gate alone. Pass it only within the human's word, never outside it: the flag is recorded in every artifact, and the human reads it.
- **`--cpu-only`** is passed to every gate, but it drops the GPU question only for a gate that applies it. Such a gate is an `adapter` gate run under `cpu_only_env` with no run wrapper: today `tests` and `reference` (`contracts/README.md`). Any other gate that needs the card is never started under `--cpu-only`. It is reported as not verified and named, and the run exits `1`. CPU-only runs need no approval and consume no pass.

## Timing: the `bench` gate

A timing counts only after correctness: the bench refuses to run until the
target's `reference` cell is green and current. What the PoC's timing needs
from you:

- **Whole-program wall time.** The core keeps the clock, from the start of
  the reference adapter's `run` until its whole process group has exited and
  its result is on disk. A solver-only time the adapter reports is kept as
  the adapter's claim, never the measure.
- **K repeats, at least four.** The first run is kept apart (warm-up); the
  measure is the median of the later runs, with their spread. A claim of
  "faster" or "slower" needs at least three later runs on each side.
- **Every repeat is judged.** A wrong answer in any repeat fails the bench:
  a fast wrong result is not a measurement. Another process on the card
  voids it.
- **The approval names the set.** One `--gpu-approved` covers the whole set
  of K runs. The controller's question states the number of runs and an
  estimate; put it to the human word for word, and say K yourself if you
  chose it.
- **Comparing two timings** (the raw port against a later one):

      python3.10 -I CORE/bin/aec core.bench compare A.json B.json

  It refuses timings of different targets, devices, inputs or frozen
  references, and never prints "faster" without the numbers.
- **A timing from a development host is never the result that counts.** The
  one that counts is taken on the AMD Instinct card.

## The library's tests

The owner's rule: the library's tests are not modified during the port.
- No patch touches a test file or the test configuration.
- A test that cannot pass on AMD as it stands is reported to the human, not
  edited.
- Adapting the tests, where the human agrees one is needed, is the last phase
  of the port, after this loop. Each change there is approved by the human,
  one by one.

## A CUDA card

The original library's target is CUDA. A consumer NVIDIA card, where the
owner provides one, is used only to check that the original builds and runs
on CUDA at the pinned commit. Its results may serve as a second correctness
reference beside the CPU one. No timing from it is compared with the
Instinct.

## Never

- Edit anything under `refs/`, `budgets.yaml`, `scope.yaml`, or a frozen
  tolerance. The pre-commit hook refuses a staged `refs/` change; the rule
  holds whether or not the hook is installed.
- Change a test of the library. Skipping, deselecting, marking `xfail`,
  widening a tolerance or deleting an assertion is weakening, and so is any
  other edit to a test during the loop.
- Run a GPU gate on a shared machine outside a series the human approved, or
  pass `--gpu-approved` on your own.
- Answer a judgement yourself, or start another iteration after exit `3`.
- Write anything but patch files under `patches/`.
- Write or edit `evidence/autonomous_decisions.jsonl`: an approval in it is
  the human's, and one written by you is a forged decision.
- Edit an adapter, the selftest cases or anything else fixed at adapt after
  the freeze: they decide what the gates measure.
- Report a verdict from a development host as the result: the result that
  counts is the one from the remote Instinct card (the owner's rule).
