#!/usr/bin/env python3.10
"""The test_runner adapter of this project -- a stub until it is written.

Contract: test_run.v1. Invocation:

    test_runner --out FILE [--repeat N] [--target T]

The contract is described in .core/contracts/README.md. Exit 0 means it ran
and wrote its document; exit 2 means it could not run. This stub always exits
2, so the core reads it as "could not run" and nothing can pass through it.
"""
import sys

print("test_runner adapter: not implemented yet -- write adapters/test_runner.py "
      "against .core/contracts/README.md", file=sys.stderr)
sys.exit(2)
