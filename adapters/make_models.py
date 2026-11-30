#!/usr/bin/env python3.10
"""Synthetic model grids for the four programs whose inputs upstream does not ship.

Confirmed (notes/scope-proposal.md): proposed by the agent, accepted by K.V. Kolchin
on 30 November 2026 (answer "a"), values confirmed the same day (answer "yes").

The grids test only that the HIP port reproduces CUDA on the same input. They
are not geology. Every file is little-endian float32, laid out exactly as the
program's read_file loop reads it:

  2-D (tti2d_acousticFD, tti2d_elasticFD): for x in nx: for z in nz  -> z fastest
  3-D (vti3Dfd, vti3Drtm):  for y in ny: for x in nx: for z in nz    -> z fastest

Velocity is four flat layers in z, 2000/2500/3000/3500 m/s, at depth fractions
0, 1/4, 1/2, 3/4. epsilon=0.2, delta=0.1, theta=30 degrees, constant. The
3500 m/s cap keeps every program inside its CFL limit (worst case vti3Drtm:
dx=5 m, dt=0.5 ms, vpx=3500*sqrt(1.4) -> Courant 0.414).

Usage:  python3.10 -I make_models.py OUTDIR [--2d] [--3d]
(neither flag: both). 3-D grids go under OUTDIR/3d/, because vti3Drtm opens
the same file names as the 2-D waxian grids in inputs/.
"""
import argparse
import hashlib
import os
import struct
import sys

VELS = (2000.0, 2500.0, 3000.0, 3500.0)
EPS, DEL, THETA = 0.2, 0.1, 30.0


def column(nz):
    """One z column of layered velocity, as little-endian float32 bytes."""
    vals = [VELS[min(3, (4 * iz) // nz)] for iz in range(nz)]
    return struct.pack("<%df" % nz, *vals)


def write(path, chunk, repeat):
    with open(path, "wb") as f:
        for _ in range(repeat):
            f.write(chunk)
    h = hashlib.sha256(open(path, "rb").read()).hexdigest()
    print("%s %d %s" % (os.path.relpath(path), os.path.getsize(path), h))


def const(nz, value):
    return struct.pack("<%df" % nz, *([value] * nz))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("outdir")
    ap.add_argument("--2d", dest="d2", action="store_true")
    ap.add_argument("--3d", dest="d3", action="store_true")
    a = ap.parse_args()
    both = not (a.d2 or a.d3)
    if a.d2 or both:
        # thrust_*_711_300: tti2d_elasticFD reads nx=711, tti2d_acousticFD reads the first 600 columns.
        nx, nz = 711, 300
        os.makedirs(a.outdir, exist_ok=True)
        p = lambda n: os.path.join(a.outdir, "thrust_%s_711_300.dat" % n)
        write(p("vel"), column(nz), nx)
        write(p("epsilon"), const(nz, EPS), nx)
        write(p("delta"), const(nz, DEL), nx)
        write(p("theta"), const(nz, THETA), nx)
    if a.d3 or both:
        d = os.path.join(a.outdir, "3d")
        os.makedirs(d, exist_ok=True)
        for tag, nx, ny, nz in (("301301201", 301, 301, 201), ("201201201", 201, 201, 201)):
            p = lambda n: os.path.join(d, "waxian_%s_%s.dat" % (n, tag))
            write(p("vel"), column(nz), nx * ny)
            write(p("eps"), const(nz, EPS), nx * ny)
            write(p("del"), const(nz, DEL), nx * ny)
    return 0


if __name__ == "__main__":
    sys.exit(main())
