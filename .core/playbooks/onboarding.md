# Onboarding

The first phase of every enablement project. You walk the human through the
scope of the work, one question at a time, and probe whatever you can check
yourself. **Do not edit anything else until the scope is complete**: no
clone, no install, no adapter, no patch. The scope is three files of the new
project, and the closing command reads all three: `scope.yaml`,
`budgets.yaml` and `pins.yaml`.

**Entry condition:** none. This is the first phase.
**Closing command:** `python3.10 -I CORE/bin/aec core.scope check PROJECT` exits `0`,
where `PROJECT` is the project directory created in step 2.

Run every core command through the core's launcher, `python3.10 -I
CORE/bin/aec MODULE ...`, where `CORE` is the core checkout (once the project
exists, its pinned copy `PROJECT/.core`). Never `python3.10 -m` with the core
on `PYTHONPATH`: run from the project, that imports a `core/` or `yaml.py`
found in the project before the core's own.

## Steps

### 1. Probe the host first

    python3.10 -I CORE/bin/aec core.probe_host --path DIR

`DIR` is the existing directory the project will be created in (the
`--parent` of step 2); a directory that does not exist is exit `2`. By
default the probe runs no tool at all: it reads the ROCm version file and
the free disk. Show the human those facts and ask them to confirm or correct
them. A fact the probe gives is not asked again.

Three checks are opt-in, each **only after the human said yes**, and you
say what each does:

- `--tools` runs `hipconfig --version`, `sudo -n true`, `docker --version`
  and `podman --version`.
- `--gpus` queries the GPUs. It opens every card of the host, so on a shared
  machine say that this is why you ask.
- `--remote URL` checks that the project's git remote answers: a network
  call, asked once the human has named the remote. A URL starting with `-`
  is refused (exit `2`).

Run the probe again with the flags the human allowed. A section left out is
`not_probed`.

- **GPUs** (`gpus`): with status `ok`, list each device with its
  architecture, name, UUID and whether it is `selectable` (an integrated GPU
  usually is not), and use that list when you ask the targets question.
- **A status that is not `ok` is not a "no".** `absent`, `not_available`,
  `not_probed`, `unrecognised` and `timeout` mean the fact **could not be
  established**: `gpus` with `absent`, `not_available` or `not_probed` never
  means "this host has no GPU". Say so, and ask about that fact instead.

### 2. Create the project

Ask the first question of the scope: which library, and which concrete
computation. Then create the project directory; it is where the scope
lives, and creating it is the one edit allowed before the scope is complete:

    python3.10 -I CORE/bin/aec core.init_project NAME --parent DIR

`NAME` is a short lower-case name for the library. It creates
`DIR/NAME-amd-enablement`, called `PROJECT` below: a git repository with no
commit yet, a pinned copy of the core in `.core/`, `scope.yaml` with every
field unanswered, and `.env.template`. Exit `2` means it refused (an
existing directory, a bad name); it says why on stderr. The next phase,
intake, works inside this project and never creates a second one. Write each
answer into `PROJECT/scope.yaml` as you get it.

### 3. Ask what the probe cannot answer

Ask in plain language, **one question at a time**, and wait for the answer
before the next. The questions follow the scope's sections, in this order:
library and scenario, targets, delivery, verification, rights, correctness,
autonomy, budgets, optimization, confidentiality, data, machine, git, done.
The fields of each section, and the values an enum field allows, are in
`contracts/scope.schema.json` of the core.

- **Autonomy and the agents' spend are the human's.**
  - `autonomy.mode` in `scope.yaml` records the answer. The switch that a controller run reads is set by the human alone, with `python3.10 -I CORE/bin/aec core.autonomy set --mode auto|hitl --decided-by NAME`. Tell them the command; never run it yourself. Where the host has a trust root (README section 5f), the human signs it with their own key (`AEC_SIGNING_KEY`) and decides under their principal; you never hold, ask for or use their key, and an unsigned line you write would not count.
  - `budgets.llm_spend` is a cap in USD, or `unlimited` when the human decides the agents' LLM spend is not capped. Ask which, and write exactly what they answer. `null` is unanswered.
  - Nothing in the core enforces either value today: a cap is set on the LLM key's workspace by the human. Say so.
- **Say every default aloud.** When you propose a value instead of asking an
  open question ("I will assume one delivery for all targets"), say so and
  wait for the human to accept or reject it. A default the human never heard
  cannot be rejected.
- **The target is an AMD Instinct GPU** (`targets`, `verification`). The host
  you are on is usually a development host, which may carry another AMD card.
  - Propose the Instinct target, and say aloud that results on a development
    card show that the pipeline works but are not the claim.
  - Ask how the Instinct will be reached: `verification.mode`, and for a
    rented machine `verification.rental_budget`.
  - Never list the development card as the target unless the human says it
    is one.
  - A rehearsal on a fixture target (a profile that is not the core's) keeps
    the profile in the project, as adapt step 1 says, and names that id here
    and in `project.yaml` alike.
  - **When the core has no profile for the Instinct card yet**, the scope
    can only name a target whose profile exists. `CORE/amd/targets/` today
    holds only the development card. Then:
    - propose the development card, marked DEVELOPMENT in the project's
      notes, and say aloud what that costs;
    - the Instinct profile is captured on the card itself, never written
      from memory;
    - adding it later changes what was frozen, and costs a new freeze, which
      is the human's decision.

    Record the human's yes before you write the development card into
    `targets`.
- **`verification.allow_not_verified` takes targets, never gates.** It
  lists the targets whose cells may stay not verified, so that a run which
  verified every other target ends `pass_partial` instead of `incomplete`.
  - It only matters with several targets: with one target, write `[]`.
  - Never a gate name (`bench`, `tests` ...), a cell or `common`: the common
    cells must always be green. `core.scope check` names such an entry and
    exits `1`.
  - Ask it as "which of these targets may the delivery leave unverified?",
    and say aloud that a target named here can ship without its own green
    cells.
- **Is the host shared?** (`machine.shared`). Ask it; never assume it is not.
  The shared-host rules below apply until the human says the host is not
  shared.
- **Third-party CUDA compatibility layers** (`delivery.third_party_compat_layers`):
  propose `false` and say why: the project makes the library available on
  AMD's own stack, so a third-party layer that runs unmodified CUDA on AMD
  is not tried unless the human accepts it here.
- **`unknown` is not an answer.** If the human does not know, ask what would
  settle it, or probe it. Never fill a field with a guess.
- **When the human is away**, two kinds of answer may go in, and nothing else:
  - **The human's written answers.** An answer the owner already gave in
    writing (a candidate record, a decision recorded in the project's
    documents) is entered with its source named in the notes.
  - **Proposals.** Everything else is entered as a proposal. List each one in
    `PROJECT/notes/scope-proposal.md` under the heading PROVISIONAL, with
    what you proposed and why. No command can see that a value is a
    proposal: `core.scope check` exits `0` on them, and the freeze accepts
    them. Keeping them apart is yours.
  - **`git.agent_may`** is a list in the human's words (for example
    `commit`, `push branches`); push only if it says push.

  Until the human confirms or changes every proposal: nothing is frozen, no
  device is touched, and you report the scope as provisional, never as
  complete.
- If the library was already selected with an F1-F3a candidate record, load
  it instead of retyping its answers:

      python3.10 -I CORE/bin/aec core.scope import-record RECORD.yaml > PROJECT/scope.yaml

  The import fills only the fields the record shares with the scope (see
  `core/scope.py`). It never fills `targets` from the record's free-text
  card name and never defaults the sections the record does not cover: ask
  those as usual.

### Rules on a shared host

These hold in every phase, from the first probe on, while `machine.shared`
is true or unanswered:

- **Ask the human before every run that touches a GPU**, and wait for the
  yes. That covers `--gpus`, a GPU test, a profiler run and an optimiser run.
  A yes covers the run you named, or the bounded series of runs the human
  named (so many runs, or until a stated time), not the next one after it.
- **Looking for other compute processes on the card queries the device.**
  So it is part of the run the human said yes to:
  - do it after that yes, never before;
  - with only the target card visible, through its UUID mask;
  - do not start while another process holds the card.
- **Never stop, signal or renice a process you did not start.** Tell the
  human who holds the card, and wait.
- **Mask GPUs by UUID, never by index.** Make only the target card visible
  (`ROCR_VISIBLE_DEVICES=GPU-<uuid>`). Indices change; UUIDs do not.
- **A CPU run of an MPI program can open the GPU device too.** Set
  `HWLOC_COMPONENTS=-opencl,-gl` for it.

### 4. Credentials: name them, never ask for them

If the work needs a credential (for example a key for an LLM gateway):

- **Never ask the human for a key, a token or a password, and never print,
  repeat or log one.** Not in the chat, not in a file, not in a commit.
- Add the variable *name* to `PROJECT/.env.template`, with an empty value.
- Tell the human: the file `PROJECT/.env`, and the variable names to fill
  in there. Nothing else.
- Then check, without reading the values out:

      python3.10 -I CORE/bin/aec core.secrets check --root PROJECT

  Exit `0`: the file exists, is untracked and ignored by git, and every name
  is set. Exit `1`: it names each problem by variable name; tell the human
  which names to fix. Exit `2`: a malformed file; say which file and line,
  never its content.

### 5. Close the phase

    python3.10 -I CORE/bin/aec core.scope check PROJECT

- Exit `0`: the scope is complete. Go on to step 6.
- Exit `1`: it lists each unanswered field, in `scope.yaml`, `budgets.yaml`
  and `pins.yaml`. Ask about the first one and run it again.
  - The caps in `budgets.yaml` are the human's answers, like the scope's.
  - **The source is pinned here, at onboarding**, because `core.scope check` exits `0` only with it.
    - Resolve `library.revision` to its full 40-character commit, for example with `git ls-remote REPO REVISION`, or from a clone into `work/intake/`.
    - Record it in `pins.yaml` as `sources.NAME: {repo, sha}`. Intake step 1 checks out that commit and records it everywhere else.
  - The toolchain is observed on this host:

        python3.10 -I CORE/bin/aec core.pins observe --root PROJECT

    It records Python, `jsonschema`, `yaml` and `git`. It also records ROCm and `hipcc` through the amd layer's toolchain probe, which reads versions only and queries no device. A value that differs from one already pinned is refused unless you pass `--overwrite`. Never write a version by hand.
- Exit `2`: `scope.yaml` is missing or malformed (wrong type, unknown key, a
  value outside its enum). Fix the file and run it again.

### 6. Commit and push the scope

Commit `scope.yaml`, `budgets.yaml`, `pins.yaml`, `.env.template`, `notes/`
and the pinned core `.core/` with `core.lock` (never `.env`) in the project
repository: the pre-commit hook `core.init_project` installed refuses a
commit that does not carry the pinned core. Push to the remote named in
`git.remote` if `git.agent_may` allows you to push; otherwise ask the human
to push.

Creating that remote is the human's: where the project lives, and that it
refuses force-pushes, which the freeze relies on. For a rehearsal only, a
local bare repository (`git init --bare`, then `git remote add origin`) will
do, said as such. The scope is an input
of the pipeline: changing it later is an explicit act, told to the human.

## Do not

- edit anything but the new project's `scope.yaml`, `budgets.yaml`,
  `pins.yaml`, `.env.template` and `notes/` before the scope check exits `0`;
- ask more than one question at a time, or ask what the probe already
  answered;
- ask for, read out or echo any credential value, or open `.env` to look;
- run anything on a GPU of a shared host without the human's yes for that
  run, or mask a GPU by index;
- record a development card as the target, or present its results as the
  claim;
- write `unknown`, a guess or an unstated default into a field, or enter a
  proposal of yours without listing it as PROVISIONAL;
- go on to the next phase while `python3.10 -I CORE/bin/aec core.scope check` exits `1`
  or `2`.
