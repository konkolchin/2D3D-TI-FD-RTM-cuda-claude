# amd-enablement-core

An agent-neutral core for making a GPU library available on AMD hardware.
A coding agent uses it, one library at a time, to pin the upstream source,
try the unmodified library, freeze an independent reference, port through a
patch series under gates and budgets, and hand over a delivery that works
without the core.

This file is for the person who runs it. **Agents: read
[`AGENTS.md`](AGENTS.md).** It is the single contract for every agent,
whatever the agent; this README does not restate its rules. `CLAUDE.md` and
`GEMINI.md` only point to it. The shortest path for a person is
[`docs/QUICKSTART.md`](docs/QUICKSTART.md).

Below, `CORE` is the path of your core checkout and `PROJECT` the path of
one enablement project. Every step is a command you can paste.

## 1. Requirements

- **Python 3.10**, called as `python3.10` (override with `AEC_PYTHON`), with
  `jsonschema` 3.2.0 and `pyyaml` 5.4.1 importable under `python3.10 -I`.
  `-I` ignores the user's site directory, so install them in the
  interpreter's own site-packages (system packages, or a venv), not with
  `pip install --user`. Check:

      python3.10 -I -c "import jsonschema, yaml; print(jsonschema.__version__, yaml.__version__)"

- [`just`](https://github.com/casey/just), to run the core's own tests.
- git.
- **ROCm**, for the gates that touch the card (`hipcc`, `rocminfo` and
  `rocm-smi` on `PATH`). The core's own tests and every CPU-only step need
  no GPU.

There is no build step, no formatter and no linter.

## 2. Get it

    git clone <url of this repository> amd-enablement-core
    cd amd-enablement-core

## 3. Check it

    just test-unit          # one module at a time
    just test-smoke         # fast end-to-end sanity, hardware-free part
    just test-integration   # several modules through their CLIs on a toy project

None of them needs a GPU. `just test` runs all three and is the release
gate: it exits 0 only when every check is green.

**Today `just test` exits 1, and that is expected.** The unit and smoke
tiers must be green. The integration tier holds four checks named
`check_stub_*` that print `STUB ... waits for: ...` and `not checked: this
is a gap, not a pass`: each names core work that has not landed yet, and
counts as failed until it has. A real failure is a `FAIL` line not
followed by a `STUB` line, or any failing check not named `check_stub_*`.
An empty tier is not green either: it exits 2.
`just smoke-gpu` runs the live checks; run it only on a host with the target
card, and never on a shared card without its owner's yes. It is not part of
`just test`.

## 4. Create a project

Each library gets its own project directory, a git repository with a pinned
copy of the core in `.core/`. Probe the host first (it runs no tool and
opens no card unless you add `--tools` or `--gpus`), then create the
project:

    python3.10 -I CORE/bin/aec core.probe_host --path DIR
    python3.10 -I CORE/bin/aec core.init_project NAME --parent DIR

This creates `DIR/NAME-amd-enablement` (`PROJECT`). Its `scope.yaml`,
`budgets.yaml` and `pins.yaml` start with every value unset, and this lists
what is still unanswered (exit 1 until the scope is complete):

    python3.10 -I PROJECT/.core/bin/aec core.scope check PROJECT

The new repository has **no commit yet**, and that is expected: the first
commit is the agent's, at the end of onboarding
([`playbooks/onboarding.md`](playbooks/onboarding.md), step 6), once the
scope check exits 0. Until then nothing that reads the project's history
runs: no freeze, no controller, no `approve-refreeze` (it refuses and says
so). `core.init_project` prints the project path on stdout and these next
steps on stderr.

You do not fill these in by hand: the agent asks you, one question at a
time, by the onboarding playbook. The phases after that are in
[`playbooks/`](playbooks/), in order: onboarding, intake (pin upstream, run
the unmodified library; stop if it already works), adapt (the four adapters,
the reference, the freeze), selftest, port-loop, deliver, optimize
(optional), handoff. [`playbooks/intake.md`](playbooks/intake.md) and
[`playbooks/adapt.md`](playbooks/adapt.md) are the ones to read when you
take on a new library.

## 5. Your decisions: the commands only you run

Some decisions are reserved for the human. The core records each one in the
project's decision log, `evidence/autonomous_decisions.jsonl`, with your
name, and refuses it when the name given is the agent's. The agent stops and
prints the command when it needs one; it never runs them itself. Run each
from `PROJECT` with the launcher of a core checkout you trust.

On a host with a **trust root** (section f), each of these decisions is
signed with your SSH key and every reader of it verifies the signature: a
line the agent writes -- any agent, Claude or not -- does not count. On a
host without one, `--decided-by` is self-declared: the line makes the
decision deliberate and visible in git, but it is not a lock, since a
process of the same OS user could write the same line.

**a. The scope, the budgets and the anchor.** You answer the scope
questions, including the tolerances and the budgets. The agent freezes the
reference (`core.frozen freeze --root PROJECT`) only on your answers, then
stops and shows you the anchor: the freeze commit, the `SHA256SUMS` hash and
every frozen tolerance. No patch is written until you say the anchor is
right.

**b. Autonomy.** Whether the controller answers the delegable judgements
itself (`auto`) or asks you every time (`hitl`, the default):

    python3.10 -I CORE/bin/aec core.autonomy set --root PROJECT --mode auto --decided-by "YOUR NAME"
    python3.10 -I CORE/bin/aec core.autonomy show --root PROJECT

`auto` never covers the reserved questions: the GPU on a shared host, the
reference, tolerances, scope, budgets, the test surface and the pinned core
stay yours.

**c. A bounded GPU series** (on a shared host, the first time the controller
reaches a gate that touches the card). One approval covers a number of passes
within a time window, on one card named by its UUID:

    python3.10 -I CORE/bin/aec core.loop.gpu_series approve --root PROJECT --target TARGET \
        --gates GATES --max-passes 20 --minutes 1440 \
        --decided-by "YOUR NAME" --device-uuid GPU-UUID
    python3.10 -I CORE/bin/aec core.loop.gpu_series show --root PROJECT

`TARGET`, `GATES` and `GPU-UUID` are placeholders: give the values the
controller's stop prints. `GATES` is its comma-separated list; `GPU-UUID` is
the card's `Uuid` line from `rocminfo` (`GPU-` and 12 to 32 hex digits). The
command checks them before it records anything: the target must have a
profile and be one of the project's, every gate must be one the registry
knows that touches the card in this project, and the UUID must have the
form of one card; otherwise it says which value is wrong and exits 2. A
series covers a pass whose card gates are exactly `GATES`: approving fewer
than the controller asks for covers only a CPU-only run, and the command
says so. A series is tied to the freeze: after a re-freeze you approve a
new one.

**d. A new core pin.** To move a project to a newer core, the agent or you
stage it from the new checkout, and you approve it:

    python3.10 -I NEWCORE/bin/aec core.init_project repin --project PROJECT
    python3.10 -I NEWCORE/bin/aec core.init_project approve-repin --project PROJECT \
        --decided-by "YOUR NAME" --rationale "why"

Then commit `.core`, `core.lock` and the decision log together. A cell counts
only under the core that produced it: after a re-pin every gate cell made by
the old core reads not verified, and the controller runs those gates again.

**e. A re-freeze.** The reference never moves on the agent's word. When it
must (a new core pin changes what was frozen, a target is added), you record
the reason, and then the freeze supersedes the old one, history kept:

    python3.10 -I CORE/bin/aec core.frozen approve-refreeze --root PROJECT \
        --decided-by "YOUR NAME" --reason "why"
    python3.10 -I CORE/bin/aec core.frozen freeze --root PROJECT --refreeze

`approve-refreeze` needs a committed freeze to supersede: on a project
with no commit yet it refuses. Cells produced before a re-freeze no longer count: every gate cell made under
the superseded freeze reads not verified (the freeze's own cell excepted), and
the controller runs those gates again.

**f. Signing your decisions** (the owner's decision of 2026-11-26). The lock
is the operating system's and the cryptography's, not any agent's harness:
it holds for whatever agent runs. You need OpenSSH 8.1 or later.

1. *A key that is yours alone.* Any SSH key works; a hardware-backed one
   (`ssh-keygen -t ed25519-sk`) or one with a passphrase is best, since the
   agent must never be able to use it.
2. *The trust root:* an OpenSSH `allowed_signers` file outside every
   project, that the agent's OS user can read but not write. The core looks
   for these two, and uses the first that exists -- root's wins outright, so
   a key revoked in your home file still counts while `/etc` holds it:

       /etc/amd-enablement/allowed_signers        (root's)
       ~/.config/amd-enablement/allowed_signers   (in your home: no sudo needed)

   `~` is the home of the user who owns the core code that runs: you. The
   variable `AEC_ALLOWED_SIGNERS=FILE` names another file, for your own
   processes (and root's) only: it never turns the requirement off, and a
   process of any other user -- the agent's -- that sets it is refused
   outright, so with the agent as its own user the trust root lives at one
   of the two paths above. A process whose `/proc` shows a user namespace
   (`unshare -U`, a rootless container) is refused too -- but that check
   catches only an honest or accidental namespace: in one of its own the
   agent can mount another `/proc`, and another core over yours. **On a
   host where user namespaces are allowed (the default), an agent can make
   its OWN processes read every project as legacy.** It still cannot forge a
   signature. The boundary is your `core.decisions audit`, run from your own
   core checkout before you accept a verdict or a delivery (section 7,
   "Before you accept"). One line per key, your principal
   (letters, digits, `. _ @ + -`) and the namespace option exactly as here:

       YOUR-PRINCIPAL namespaces="amd-enablement-decision" ssh-ed25519 AAAA...

   The file and every directory above it must be owned by root or by you and
   not writable by group or others; a file that breaks this, has a line in
   any other form, or holds no key refuses every reserved decision, with the
   reason. `python3.10 -I CORE/bin/aec core.decisions trust --root PROJECT`
   shows which file is used, its principals and the project's state.
3. *The agent as its own OS user,* with no access to your key, your
   ssh-agent or the trust root. The core prints the script; read it, then
   run it:

       python3.10 -I CORE/bin/aec core.agent_user plan --agent-user aec-agent \
           --project PROJECT --principal YOUR-PRINCIPAL --public-key ~/.ssh/id_ed25519.pub

   Making the user needs root once. The script touches no sysctl: user
   namespaces stay allowed, and your audit (section 7, "Before you accept")
   is the boundary. `--block-userns` is opt-in, for a host dedicated to the
   agent where nobody needs `bwrap`: it denies user namespaces to every
   unprivileged user. That is a HOST-WIDE kernel switch: unprivileged `bwrap`
   and rootless containers go for every user, so `core.deliver` refuses
   (exit 2, naming the cause) unless the project sets `delivery:
   require_sandbox: false`. With it, the script refuses to finish while the
   agent can still create a user namespace. Without sudo at all the home trust root
   still works, but an agent of your own OS user could write it or use your
   ssh-agent: start the agent without `SSH_AUTH_SOCK`, keep the key behind a
   passphrase or hardware, and rely on your own audit (below).

   After it, the project directory, `.core`, `.aec` and the decision log
   `evidence/autonomous_decisions.jsonl` are yours; everything else,
   `.git` included, is the agent's. Your approve commands, `trust` and
   `audit` read the agent's `.git` with `-c safe.directory=PROJECT` for that
   one path, its hooks, fsmonitor and transports switched off, and only
   reading commands (`core.gitenv`); never add the project to your own
   `safe.directory`. Commits are the agent's: it commits your decisions as
   they are and runs `freeze --refreeze` after your approve-refreeze (a
   freeze run as you refuses there). After `repin` the agent reinstalls its
   hooks: `core.tripwire install --root PROJECT`. If the agent removes or
   replaces the log, your next decision refuses: rerun the plan's log lines.
4. *Sign each decision* by naming the key in your own shell, and decide
   under your principal:

       AEC_SIGNING_KEY=~/.ssh/id_ed25519 python3.10 -I CORE/bin/aec core.frozen approve-refreeze \
           --root PROJECT --decided-by YOUR-PRINCIPAL --reason "why"

   (For a key held by ssh-agent, `AEC_SIGNING_KEY` names its `.pub` file.)
   The same holds for approve-repin, the GPU series, the autonomy switch and
   a test-surface change. A signature binds the project (the `name` in
   `project.yaml` and its root commit), the question, the answer, the reason,
   your principal and the time: it cannot be replayed into another project
   or onto another decision. A signed `auto` holds 24 hours (`--hours N`).

**Every project on a host with a trust root needs signatures**, old ones
too: a project keeps its unsigned decisions only by a line in the trust root
itself, never by anything in the project or the environment:

    # aec-legacy name=NAME roots=ROOT-COMMIT

`core.decisions trust --root PROJECT` prints the name and root commit to
put there. Add the line for every legacy project on the host (libEMM on
ours) BEFORE you install the trust root, or their gates stop. Renaming the
project, or changing its root commit, takes the exemption away. To move a
legacy project to signing instead, list the unsigned decisions it holds,
read each, and sign exactly the ones you made, by their hashes:

    python3.10 -I CORE/bin/aec core.decisions adopt --root PROJECT --list
    AEC_SIGNING_KEY=... python3.10 -I CORE/bin/aec core.decisions adopt --root PROJECT \
        --decided-by YOUR-PRINCIPAL --reason "these were mine" --hash HASH --hash HASH

**What it guarantees, plainly.** A decision cannot be forged, and every
honest reader refuses a forged one. It does not stop an agent from running
code of its own that skips the check; so audit from your own checkout of the
core, which the agent cannot touch:

    python3.10 -I YOUR-CORE/bin/aec core.decisions audit --root PROJECT

It lists every reserved decision and whether it counts, and it walks what
was DONE under one, from the project's git and evidence: every re-freeze in
the freeze history, every change of the core pin in `core.lock`, every GPU
pass recorded under a series, every controller run in `auto`. Each needs a
counting decision. Deleting a decision line does not hide the effect: the
re-freeze, the re-pin, the pass and the run stay, and the audit names each
one that has no decision behind it. A log that cannot be read whole -- a
link, a FIFO, an unreadable or undecodable file, a line that is no JSON
object, a log on another device than the project, a committed line removed
or rewritten -- is refused by name too. Exit 1 when anything is refused.
Agent hooks, where an agent has them, stay a defence in depth, never the
lock.

## 6. Hand the agent the task

Start the agent in `PROJECT` (or in `CORE`, before the project exists) and
give it one line:

> Read `.core/AGENTS.md` and follow it: port LIBRARY to AMD by the playbooks.

From the core checkout the path is `AGENTS.md`. The agent probes the host,
asks you the scope, and works through the phases. Its main loop is the
controller, which runs the project's gate ladder and is resumable:

    python3.10 -I .core/bin/aec core.loop.controller --root PROJECT

The controller runs only on a project past onboarding, intake and adapt:
the scope answered, `project.yaml` filled in, the reference frozen. On a
project still being set up it exits 2 with a `ProjectError` and says so;
that refusal is expected, not a fault.

The agent's report is not your acceptance. Before you accept any verdict it
hands back, and before any delivery, run the audit from YOUR OWN checkout of
the core (section 7, "Before you accept"); this step is required:

    python3.10 -I YOUR-CORE/bin/aec core.decisions audit --root PROJECT

## 7. What a stop looks like

Every core command speaks one set of exit codes (the full table is in
[`AGENTS.md`](AGENTS.md#exit-codes)). The ones you will meet most:

| exit | meaning | what you do |
|---|---|---|
| `0` | every required cell is green, on the declared target | nothing: read the verdict |
| `1` | a gate failed and no patch can help (class `env` or `harness`) | read the stop and the artifact it names |
| `2` | the project cannot run, or a command was refused (usage, invalid input) | read stderr: it says why |
| `20` | the agent needs a patch, or a judgement from you | answer, then the same command runs again and resumes |

`3` is a budget exhausted, `4` another run holds the lock, `5` a pass on a
development host that is not the claim yet.

**Before you accept a verdict or a delivery: audit (required).** An exit 0
is the agent's report, not yet yours. Run the audit from YOUR OWN checkout
of the core -- never the project's `.core/`, which the agent's processes run
-- and accept only on exit 0:

    python3.10 -I YOUR-CORE/bin/aec core.decisions audit --root PROJECT

It lists every reserved decision and whether it counts, and every effect
(re-freeze, re-pin, GPU pass, run in `auto`) that has no counting decision;
exit 1 names what does not count, and then the verdict is not accepted. This step is the
boundary, not a remark: where user namespaces are allowed (the default), an
agent can make its own processes read every project as legacy (step 5f).

Every failure has exactly one class. The three that decide who acts:

- **`port`**: the library's code is wrong on AMD. The agent's job: it writes
  a patch and reruns.
- **`env`**: the machine, not the code: a missing tool, a busy card, a wrong
  architecture. Fix the environment and rerun; never a patch.
- **`harness`**: a defect of the core itself. Not the agent's to fix, and
  not yours to work around by editing `.core/`. Report it to the core's
  maintainers with the artifact it names, `PROJECT/evidence/<gate>__<target>.json`.

The first real trial (libEMM on a gfx1100 development card, 2026-11-21)
shows each kind. A clean agent, from `AGENTS.md` alone, reached a reference
PASS (0 of 1207 metrics out of tolerance) in under an hour of wall clock,
the owner's answers included. On the way:

1. **Exit 20, `use_gpu_on_shared_host`, at preflight.** Another process held
   the card. The core stopped without touching it and spent no pass of the
   series; the agent asked the owner. Remedy: wait for the card to be free,
   then rerun.
2. **Exit 1, class `harness`, at `selftest/common`.** The selftest refused
   libtool's `.libs/X.la -> ../X.la` links in a dependency's build tree. A
   core defect: the agent stopped, did not touch `.core/`, and the owner
   chose a way around it (removing the disposable build tree under `work/`).
   The fix landed in the core and reached the project by a re-pin.
3. **Exit 20, `request_patch`, class `port`, at the `tests` gate.** A kernel
   crashed with an illegal memory access. The agent wrote a patch guarding a
   read past the grid edge; the gate went green.
4. **Exit 20, `request_patch`, class `port`, at the `reference` gate.** 382
   of 1207 metrics were out of tolerance, systematically. The agent found an
   upstream CUDA defect (a bound checked against the wrong grid dimension) and
   patched it; the reference passed.
5. **A stop of class `harness`, at provenance.** The core truncated a run's
   times to the second and then refused real telemetry as another run's. The
   agent traced it to the line and asked; the core was fixed, re-pinned
   (step 5d) and re-frozen (step 5e).

## 8. What never to do

- **Never edit `.core/` or `core.lock` by hand.** A new core arrives only by
  a re-pin you approve (step 5d). The project's git hooks refuse a commit
  that does not carry the pinned core.
- **Never edit `evidence/` by hand**, and above all not
  `evidence/autonomous_decisions.jsonl`: every decision goes in through its
  command. A hand-written line is not a decision.
- **Never run the device gates on a shared GPU without an approved series**
  (step 5c), and never stop, signal or renice a process on the card that you
  did not start. A shared host is the default until the scope says it is not.
- **Never change `refs/` after the freeze**, or a test of the library to make
  it pass. The reference moves only by step 5e.
- **Never commit `.env`.** It holds the secrets; `.env.template` names them.

## 9. Layout and tests

| path | what it holds |
|---|---|
| `AGENTS.md` | the agent contract |
| `bin/aec` | the one launcher for every core module |
| `core/` | mechanics: evidence, state, budgets, trees and patches, classification, frozen references, the controller, the verdict |
| `amd/` | the ROCm stack: preflight, provenance, the host probe, target profiles in `amd/targets/` |
| `contracts/` | the four adapter contracts, the JSON schemas, the gate registry and the exit-code table |
| `playbooks/` | one playbook per phase |
| `templates/project/` | what `core.init_project` copies into a new project |
| `tests/` | the core's own checks (`tests/README.md`) |
| `docs/` | the design, the plan, the quickstart and trial records |

The design is in
[`docs/superpowers/specs/2026-11-18-amd-enablement-core-design.md`](docs/superpowers/specs/2026-11-18-amd-enablement-core-design.md)
(section 4 is the layout), the plan in
[`docs/superpowers/plans/2026-11-18-amd-enablement-core.md`](docs/superpowers/plans/2026-11-18-amd-enablement-core.md).

### Running a core module

Every core module runs through one launcher, from any directory:

    python3.10 -I CORE/bin/aec MODULE [ARGS...]

`-I` keeps the cwd, `PYTHONPATH` and the user's site directory off the import
path; the launcher puts exactly this core's root first and refuses to run
without `-I`. `python3.10 -m core.X` with the core on `PYTHONPATH` must not be
used from a project directory: the cwd comes first, so a `core/` package or a
`yaml.py` in the project would run instead of the core. Inside a project the
launcher is `.core/bin/aec`; a child process is started with
`core.launch.argv(module, *args)`.
