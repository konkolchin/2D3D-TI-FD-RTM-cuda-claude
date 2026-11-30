#!/usr/bin/env python3.10
"""The reference adapter of this project -- a stub until it is written.

Contracts: reference_expected.v1 (frozen) and reference_measured.v1. Two verbs:

    reference build --out DIR
    reference run --out FILE --target T

`build` makes the frozen reference by an independent path (a CPU
implementation, a published result; no GPU) and writes refs/expected.json --
every metric's reference value, tolerance and kind -- frozen with the rest of
refs/. `run` performs the target computation for target T and writes a
reference_measured.v1 document: the MEASURED values only. The core judges them
against refs/expected.json itself; a document carrying a reference or a
tolerance is refused.

The contract is described in .core/contracts/README.md. Exit 0 means it ran
and wrote its document; exit 2 means it could not run. This stub always exits
2, so the core reads it as "could not run" and nothing can pass through it.
"""
import sys

print("reference adapter: not implemented yet -- write adapters/reference.py "
      "against .core/contracts/README.md", file=sys.stderr)
sys.exit(2)
