# Test inputs: provenance

The library is pinned at 8ff789c (upstream Rtoax). That commit does not
contain the three synthetic VTI grids the forward model reads. They come
from commit 68c72de of konkolchin/2D3D-TI-FD-RTM-cuda ("Add the synthetic
VTI grids the forward model opens"), which is two commits past the pin on the
fork (the other is 799788c, "Add a HIP build of the 2-D VTI program", which is
NOT used by this port).

Decision: keep the pin at 8ff789c and take the inputs from 68c72de as test
inputs. Approved by K.V. Kolchin on 30 November 2026 (answer "1").

| file | bytes | sha256 |
|---|---|---|
| inputs/waxian_vel_201201201.dat | 161604 | b88624ba69f32e4dd72760e17219874c130791caa3dc72392435735188777a02 |
| inputs/waxian_eps_201201201.dat | 161604 | 1fcda62ec264381af8a42920ef9b1b92db29965eda97156592ca6b9553d853ab |
| inputs/waxian_del_201201201.dat | 161604 | 1fcda62ec264381af8a42920ef9b1b92db29965eda97156592ca6b9553d853ab |

Hashes were computed on both the 7900 XTX host and the RTX 4080 host and
match. Note: eps and del are byte-identical (same sha256). Check with the
owner whether that is intended.
