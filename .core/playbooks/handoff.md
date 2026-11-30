# Handoff: the verdict, reproduced, and told as it is

The port is handed over with its verdict, the proof that the verdict
reproduces from a clean state, the matrix of gates and targets with every
unverified cell named, and the anchor of the frozen reference. The result
that counts is the one reproduced on the AMD Instinct card.

**Entry condition:** the delivery gates are green
([`deliver.md`](deliver.md)).
**Closing command:** `python3.10 -I CORE/bin/aec core.reproduce replay --root PROJECT`
exits `0`: every gate was re-run from a clean state and the fresh verdict
equals the committed one. Exit `1` names each difference, each cell not
regenerated and each not replayable: report them, do not hand over. Exit
`2`: the replay could not run; it says why.

## 1. Commit the evidence, and read the verdict

The verdict is computed from `evidence/`, which the gates wrote: commit
`evidence/`. Then:

    python3.10 -I CORE/bin/aec core.verdict PROJECT

It prints the verdict. Its exit code is the verdict:
- `0`: `pass` or `pass_partial`, produced on the declared target;
- `1`: `incomplete` or `fail`;
- `5`: a pass produced on a development host, or of unknown origin. It is a working claim, never success. Its headline says where it was produced; repeat that in your report.

## 2. Replay it

It wipes `work/` first, rebuilds every tree from pins and patches, re-runs
every gate, and compares.

**Run it in a fresh clone, not in the project you worked in.** In the working project it refuses ("the project differs from what was committed"), because `work/` exists there. The launcher writes no bytecode into `.core/` (`bin/aec` sets `sys.dont_write_bytecode`), so no `-B` is needed.

    git clone PROJECT REPLAY
    cd REPLAY
    python3.10 -I .core/bin/aec core.tripwire install
    python3.10 -I .core/bin/aec core.reproduce replay --root .

Add `--targets-dir targets` (or wherever the project keeps its profiles) to
the replay when the project's targets are not the core's (adapt, step 1).

`core.reproduce --help` lists only `compare`; `replay` is its other verb.

**The replay asks the GPU question the way the controller does** (`port-loop.md`, "The GPU on a shared machine").
- Without a series the human approved (`core.loop.gpu_series approve`), and without `--gpu-approved`, it stops before a gate that needs the card. That stop is exit `20`.
- On a shared host, ask the human and wait for the yes. Pass `--gpu-approved` only within their word.

A replay on this development host is a rehearsal. The replay that counts
runs on the Instinct, by the remote pass ([`remote-verification.md`](remote-verification.md)), which is required before handover. `core.remote run` replays the target there and lands its artifacts (the first pass with `--first-on-target`). Without a remote replay, hand over with the verdict stated as a development-host working claim, say that the remote pass is owed, and let the human decide.

## 3. Report to the human

In one message:

- the verdict, and where it was produced: this host and its card, or the
  Instinct;
- the matrix: every gate by every target, each cell's status, and every
  unverified target named with why;
- the anchor again: the freeze commit and the `SHA256SUMS` hash, from
  `evidence/reference_freeze.json` (`payload.refs_commit`,
  `payload.sums_sha256`);
- the patch series, one line per patch;
- what is not verified, said as such: the weakening detector, the remote
  pass, and any limit a gate's artifact states.

## Never

- Hand over a verdict that did not reproduce, or one from a development host
  as the result.
- Leave out an unverified cell or a red one.
- Edit `evidence/` or the verdict by hand.
