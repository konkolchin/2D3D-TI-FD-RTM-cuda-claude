# Remote verification: reproduce the verdict on the Instinct

The result that counts is always the one reproduced on an AMD Instinct card.
A verdict produced on a development host is your working claim. This phase
sends the project as it is committed to a remote Instinct machine, checks
there that it is the project you sent, reproduces the verdict, and compares
it with yours. **It is required before a port is handed over.**

**Why the replay runs there and not on the development host.** The replay
(`aec core.reproduce replay`) gives each
cell its own nonce. The nonce is handed to the gate on an inherited file
descriptor, which the launcher reads and closes before the gate starts
anything. It is never in an environment, argv or file, and an artifact counts
only when its own gate run printed it and it carries that nonce. An adapter
still runs as the same user as its gate. Where ptrace is allowed, or by other
same-uid means, it can attack that gate and forge the cell the gate runs it
for: reference, provenance, delivery, the selftest. On a machine the agent
does not control, that code is the project's, run once, under the replay; on
the development host it may have been shaped to cheat. So the result that
counts is the remote one, and a development-host replay is a rehearsal.
`core.verdict` and `core.reproduce compare` exit `5` for a pass produced on a development host. `core.reproduce replay` does not exit `5` yet: such a replay exits `0` like any other. Read where it was produced from the fresh verdict's headline, and say it. The replay wipes `work/` by
default; `--keep-work` keeps it for debugging (the result then says it is not
a clean replay), and `--scratch` replays a scratch copy, marked `scratch_of`.

The machine is a plain cloud VM with an Instinct GPU, reached over ssh. **The
human creates it and destroys it** in the provider's console. **Assume it
bills while it exists, whether anything runs on it or not**: for one
provider, powering a machine off does not stop the bill, and only destroying
it does. Availability can also float: a card may be listed with no region
that has one free. So:

- everything that can be checked before the machine exists is checked first;
- when the pass is finished, you tell the human at once so they can destroy
  the machine. You never just stop and leave it running.

**Entry condition:** all of these hold:

- `python3.10 -I CORE/bin/aec core.frozen check` exits `0`.
- `python3.10 -I CORE/bin/aec core.verdict PROJECT` has been run on the
  development host and its verdict kept: the working claim you will compare
  with. Its exit code may say that it was produced on a development host,
  not on the target; that is expected here. The reproduced verdict on the
  Instinct is the one that counts.
- A target profile for the remote card exists under the core's
  `amd/targets/`. For an MI300X that is gfx942, which the core does not hold
  yet: its facts are captured on the card (step 5b), never written from
  memory. Until it exists, the pass cannot name its target.

**Closing command:** `python3.10 -I CORE/bin/aec core.remote run HOST BUNDLE --target TARGET --local-verdict VERDICT --out RESULTS --root PROJECT --targets-dir TARGETS_DIR [--first-on-target] [--gpu-approved]` exits `0`: the verdict reproduced (or, the first time, was established) on the remote card, and the target's artifacts were landed in `PROJECT/evidence/`. Commit them.

- **The first pass on a target** passes `--first-on-target`. Nothing of the
  card can be committed from the development host, so its cells are not
  verified in your verdict: the remote replay then ESTABLISHES the target
  (every required cell of it green, everything else reproduced) instead of
  comparing it. Every later pass, once those artifacts are committed, runs
  without the flag and compares.
- `--gpu-approved` is the human's yes for the GPU runs of the pass, given on
  this side; without it the remote replay stops before the first device gate
  of a shared machine and the run exits `20` with the question.
- `--targets-dir` is the project's own profile directory, as a path inside
  the project (the remote side refuses one outside it).

- Exit `1`: the bundle was refused on the way (its hash, its commit, its
  freeze or its pinned core), the reproduced verdict differs from yours, or
  the returned artifacts were refused (nothing is landed then). The output
  names each.
- Exit `2`: usage, a transport failure, or the remote replay could not run.
- Exit `20`: the remote replay asks for the human's GPU approval.

Whatever the exit code, the last step is the same: tell the human the pass is
finished.

## What the human does, and you do not

- **The human chooses the machine, pays for it, creates it and destroys it.**
  You never create, resize, stop or destroy a machine, and you assume no
  rental tool.
- **The machine's ssh credential is the human's.**
  - You never ask for it, read it, copy it, or pass a key file or password to
    any command.
  - `core.remote run` uses the human's own ssh setup and passes no key, no
    password and no config file.
  - It refuses to skip host-key checking. So the human adds the machine's
    host key to their known hosts, after checking its fingerprint in the
    provider's console.
- **The human approves the GPU runs on the machine as a bounded series**, as on any shared or billed card (`port-loop.md`, "The GPU on a shared machine"). They approve with `core.loop.gpu_series approve --target T --gates ... --max-passes N --minutes M --decided-by NAME`, run in the clone on the machine.
  - A foreign process on the card stops the series, and the question returns to the human.
  - The replay asks the same way: without a series or `--gpu-approved`, it stops (exit `20`) before a gate that needs the card. Ask, and wait for the yes.
- **The human supplies the host and the user** (`user@host`, or an ssh
  config alias). For a port or other options, the human writes an alias in
  their own ssh config. `core.remote run` passes no option through.

## Steps

### Before the machine exists (free)

1. **Commit and push everything.** The bundle is the committed state and
   nothing else. A dirty working tree, an unpushed freeze or a red frozen
   check is refused.

       python3.10 -I CORE/bin/aec core.frozen check

2. **Write the local verdict** to a file outside the project:

       python3.10 -I CORE/bin/aec core.verdict PROJECT > OUT/local-verdict.json

   `OUT` is a new directory outside the project. Exit `1` from the verdict
   means it is red: there is nothing to reproduce yet.

3. **Bundle the project.**

       python3.10 -I CORE/bin/aec core.remote bundle PROJECT OUT/project.bundle

   - It writes the bundle and `OUT/project.bundle.manifest.json`.
   - It prints the anchor: the project commit, the freeze commit, the
     SHA256SUMS hash, the pinned core's commit and the bundle's sha256.
     Show these to the human. The freeze commit and the SHA256SUMS hash must
     equal the ones they hold from the freeze.
   - Exit `1` names every refusal, and each is fixed in the project, never by
     loosening the check:
     - a dirty tree;
     - an unpushed or red freeze;
     - a changed pinned core;
     - a path named like a credential anywhere in the history;
     - a credential-like value in a committed capture, evidence or intake
       file, or a real token (by its shape) anywhere in the history -- a
       library's own source is not alarmed on literal values (contracts/README,
       "Credentials");
     - a symlink out of the tree;
     - a repository config that runs programs.

4. **Receive it here first.** This runs the receiving side's checks in a
   temporary directory on this host:

       python3.10 -I CORE/bin/aec core.remote dry-receive OUT/project.bundle --target TARGET

   Exit `0`: the remote would accept it. Exit `1`: it would refuse it, for
   the reasons named. Fix them before any machine exists.

5. **Ask the human whether a card is available now**, and then to create the
   machine. Both are the human's: checking availability needs the provider's
   credential, which you never read. Ask for `user@host` once the machine's
   host key is in their known hosts. Say that you assume it bills from that
   moment on.

### While the machine exists (billed)

5b. **Capture the card's target profile, if the core has none for it** (for
   an MI300X, gfx942). Do it on the first machine with the card, before the
   project is frozen if at all possible: `targets` in `project.yaml` is
   protected, and the freeze records the target profiles, so a target added
   after the freeze means a new freeze, with every cell earned again.
   - Rehearse it first, free and with no card, against the core's own
     fakes:

         python3.10 -I .core/bin/aec amd.capture_target --arch gfx942 --role acceptance --host-label LABEL --out EMPTY_DIR --tools-dir .core/tests/fixtures/amd-capture-fakes/bin --rocm-root .core/tests/fixtures/amd-capture-fakes/rocm

     To see it pass, give the arch of the fakes' own target (the one under
     `.core/tests/fixtures/amd/`).
   - On the card, with a short label that is not the host name:

         python3.10 -I .core/bin/aec amd.capture_target --arch gfx942 --role acceptance --host-label LABEL --out EMPTY_DIR

     It runs read-only probes only (`rocm-smi --showpids`, `rocminfo`,
     `rocm-smi --showproductname`, the ROCm version file); nothing runs on
     the device. The card is matched by the GFX version `rocm-smi` reports,
     so a series name such as "AMD Instinct MI300X OAM" is fine.
   - If a field cannot be established, it exits `1` and writes no profile,
     naming the field. It still keeps the redacted captures in
     `EMPTY_DIR/captures/` and prints the command that derives the profile
     from them later, without the card:

         python3.10 -I .core/bin/aec amd.capture_target --arch gfx942 --role acceptance --from-captures EMPTY_DIR/captures --out ANOTHER_EMPTY_DIR

     Copy the captures back before the machine is destroyed.
   - The files go to the CORE, not the project, in one reviewed change:
     `OUT/gfx942.yaml` to `amd/targets/gfx942.yaml`, and `OUT/captures/` to
     `tests/fixtures/amd/gfx942/`. The captures carry placeholders for the
     GPU UUIDs, and no host name or path.

6. **Run the pass**, after the human's yes for the GPU runs it will make:

       python3.10 -I CORE/bin/aec core.remote run HOST OUT/project.bundle --target TARGET --local-verdict OUT/local-verdict.json --out OUT/results

   It does the following, in order:
   - makes a fresh directory on the machine;
   - sends the bundle and the manifest, and nothing else;
   - checks the bundle's hash on the machine against the manifest, on this
     side;
   - unpacks the bundle into a fresh clone, with no hooks;
   - runs the receiving checks there with the project's pinned core, and
     installs the pinned git hooks in the clone (hooks are never cloned, and
     every gate's preamble requires them);
   - replays the target there (`core.reproduce replay --target TARGET`,
     `--first-on-target` on the first pass), writing the fresh verdict and
     the replay's report into the clone;
   - fetches `evidence/`, the verdict and the report into `OUT/results`;
   - compares that verdict with yours, both narrowed to TARGET (the remote
     replay compared the anchors of the committed evidence with its fresh
     ones itself);
   - lands the target's artifacts into the project's `evidence/`, all or
     none: each must be a valid artifact of its own cell with the project's
     current recipe hash, any device it records must have the target
     profile's arch, and at least one must record such a device (the
     preflight's probe does), or nothing ties the results to the card.
     `python3.10 -I CORE/bin/aec core.remote land RESULTS --target TARGET`
     lands fetched results by hand the same way.

   The remote needs `python3.10` with `yaml` and `jsonschema`, `git`,
   `sha256sum` and `tar`. If the run fails because one is missing, tell the
   human; do not install anything on their machine without their yes.

7. **Report** to the human:
   - the exit code and what it means;
   - every difference it named;
   - where the remote directory is, if one is left for them to inspect;
   - which card the result came from.

   A verdict reproduced on the Instinct is the result; say so and name the
   card.

### Close the pass

8. **Tell the human the pass is finished, so they can destroy the machine.**
   Do this right after step 7, whatever the outcome. Do not leave the machine
   running while you think about the next step, and do not stop it yourself.

## The pass and an optimiser run are separate sessions

An optimiser such as Hyperloom has no remote split: its agents, its LLM
credential and the workload all run on the same machine. On the Instinct
machine, the verification pass and an optimiser run are two separate
sessions, **the verification first**. The optimiser's entry is the verdict
reproduced here.

**The bundle never carries a credential**: it refuses one in the history. An
optimiser's credential reaches that machine only through the human, for the
optimiser's own session.

## What the pass does not prove

The remote machine runs the same port and the same adapters you wrote, from
the same commit.
- **What it proves:** the verdict does not depend on this host, its files
  outside the commit, its caches or its card. It is reproduced from the
  committed state alone, on the target hardware.
- **What it does not prove:** that the adapters measure the right thing, or
  that the port is correct beyond what the gates check. A wrong reference
  comparison reproduces as faithfully as a right one.
- **Its checks run from the pinned core inside the bundle.** A deliberately
  forged bundle could carry a forged checker. The anchor against that is:
  - the human comparing the manifest's ids with the ones they hold;
  - the bundle's hash, which `core.remote run` checks on this side.

## Do not

- create, stop, resize or destroy a machine, or assume a rental tool;
- ask for, read, copy or pass the machine's credential, or weaken host-key
  checking;
- send anything but the bundle and its manifest, or copy fetched results
  into the project's `evidence/` yourself: `core.remote land` is the one way,
  and it refuses what does not tie to the card;
- run anything on the remote GPU without the human's yes for that run;
- leave the pass without telling the human it is finished, so the machine
  can be destroyed;
- report a verdict without saying where it was produced.
