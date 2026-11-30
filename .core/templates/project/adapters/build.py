#!/usr/bin/env python3.10
"""The build adapter of this project -- a stub until it is written.

Contract: no document. Invocation:

    build materialise|build|install --prefix DIR [--target T]

The contract is described in .core/contracts/README.md. Exit 0 means it ran
and wrote its document; exit 2 means it could not run. This stub always exits
2, so the core reads it as "could not run" and nothing can pass through it.
"""
import sys

print("build adapter: not implemented yet -- write adapters/build.py "
      "against .core/contracts/README.md", file=sys.stderr)
sys.exit(2)
