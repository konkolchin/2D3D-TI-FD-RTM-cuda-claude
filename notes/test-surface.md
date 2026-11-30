# Test surface: inventory

Upstream (Rtoax/2D3D-TI-FD-RTM-cuda at 8ff789c) ships no test suite: six CUDA
programs, a Makefile, no inputs. The owner decided on 30 November 2026 that
the library's tests are the seven cases below (notes/scope-proposal.md), and
that their list lives IN THE TREE, inside the weakening gate's fence.

## What the test_runner adapter runs

| Test id | Program | Arguments | Inputs |
|---|---|---|---|
| cases/tti2d_acousticFD | tti2d_acousticFD | (none) | synthetic thrust_* 711x300 (adapters/make_models.py) |
| cases/tti2d_elasticFD | tti2d_elasticFD | ns=1 | synthetic thrust_* 711x300 |
| cases/tti2d_acousticRTM | tti2d_acousticRTM | ns=1 | BP_* 1700x601 (refs/inputs) |
| cases/vti2d_FD | vti2d_FD_RTM | kind=1 | waxian_*_201201201 2-D (refs/inputs) |
| cases/vti2d_RTM | vti2d_FD_RTM | kind=2 | waxian_*_201201201 2-D (refs/inputs) |
| cases/vti3Dfd | vti3Dfd | (none) | synthetic waxian_*_301301201 3-D |
| cases/vti3Drtm | vti3Drtm | ns=1 | synthetic waxian_*_201201201 3-D |

- Seven tests, one per case, `runner_kind: none`. Command:
  `python3.10 adapters/test_runner.py TREE --out FILE [--repeat N]`.
- A test passes when its program exits 0, prints no "error open", writes at
  least one `.dat` output, and every value it wrote is finite.
- Agreement with CUDA is the reference gate's: per output file, its length
  (exact), L2 norm, max |x| and 16 region L2 norms at 1% (a region under
  0.1 x the file's region RMS is judged absolutely, at 1% of that floor).
- Intake: none of these ran at intake (upstream ships no inputs), so there is
  no failing or skipped test to report yet.

## Where each part lives, and what guards it

| Part | Where | Guard |
|---|---|---|
| The case list (programs, arguments, input sets) | tree: `tests/cases.json`, added by patch 0002 | weakening gate (`**/tests/**`); 0002 needs the owner's `approve_test_surface_change`, once |
| `ns=` on the command line | tree: patch 0001 (3 programs, 2 lines each) | product code: the reference gate, selftest out_of_tolerance |
| Pass rule, metrics, the tolerance formula | `adapters/cases.py`, `adapters/metrics.c` | the frozen `refs/expected.json` holds every metric and its tolerance |
| Expected values | `refs/expected.json`, `refs/cuda_reference.json` | freeze (SHA256SUMS), checked by every gate |
| Committed inputs | `refs/inputs/` (BP, 2-D waxian) | freeze |
| Generated inputs | `adapters/make_models.py`; hashes in `adapters/cases.py` | every run checks each input's sha256 |
| CUDA build | upstream `Makefile` | fenced (`**/Makefile`); the port builds with its own `Makefile.hip` |
| Any `.dat` in the tree | none upstream | fenced (`**/*.dat`) |

## Stated limits

- The fence sees the tree only. The case list is read from the tree alone,
  but the pass rule (exit 0, finite outputs) lives in `adapters/cases.py`,
  which is not frozen: a change there shows in git, not in a gate.
- `core.weakening.suggest` was not run: the test runner needs a HIP build of
  the tree, which does not exist before the port, so it would exit 2.

## Selftest

`selftest/weakening.patch` deletes the vti3Drtm case from `tests/cases.json`
(a test removed). The gate must refuse it: it changes the fenced list in a
way the owner's approval of 0002 does not cover (`test_surface_touched`).
