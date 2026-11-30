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

## 30 November 2026: the BP grids for tti2d_acousticRTM

`Toa_gpu_2dtti_rtm_adcigs_1orderfunciton.cu` (binary `tti2d_acousticRTM`)
reads `BP_vel.dat`, `BP_epsilon.dat`, `BP_delta.dat` and `BP_theta.dat`
(nx=1700, nz=601, float32: 4086800 bytes each). They are not in the pinned
commit. K.V. Kolchin supplied them on 30 November 2026 ("do scp of the
BP_{vel,epsilon,delta,theta}.dat files from
C:\Users\KonKolchin\AppData\Local\Temp\rtm-cpu\bp"). Their origin before that
directory is not recorded; ask the owner if it matters for delivery.

| file | bytes | sha256 |
|---|---|---|
| inputs/BP_vel.dat | 4086800 | a1a27f571f23b82dade7239ec8601f912fa467edf3bafd73cdb0ddc5cf7f23cf |
| inputs/BP_epsilon.dat | 4086800 | d57c302bceb26950449605e116f8fe6636ee22ccae1150afb081e968f6f4654a |
| inputs/BP_delta.dat | 4086800 | 9c18d3135f53efce209765a3ebc022c3488690d7f1728274773c0fda6af382f4 |
| inputs/BP_theta.dat | 4086800 | f18e68d34915c40c7f91798ada894faf79659296dc4166f657d69a962da75142 |

The same four hashes match the copies in
/home/amd/2D3D-TI-FD-RTM-cuda/reference/cpu/tti2d-acousticRTM/ on this host.

## 30 November 2026: synthetic grids for the four programs without inputs

No input grids exist for tti2d_acousticFD, tti2d_elasticFD (thrust_*_711_300),
vti3Dfd (waxian_*_301301201, 3-D) or vti3Drtm (waxian_*_201201201, 3-D: the
same names as the 2-D grids above, but 201x201x201). The CPU path of the fork
(konkolchin/2D3D-TI-FD-RTM-cuda, cpu_backend.h) reads models, it does not make
them. K.V. Kolchin chose (a): synthetic grids from a committed script.
Values proposed by the agent, confirmed by K.V. Kolchin on 30 November 2026; see notes/scope-proposal.md.

    python3.10 -I adapters/make_models.py inputs --2d        # committed below
    python3.10 -I adapters/make_models.py work/models --3d   # ~300 MB, regenerated, not committed

Two runs produced byte-identical files. Each files size equals the programs
nx*nz(*ny)*4.

| file | bytes | sha256 |
|---|---|---|
| inputs/thrust_vel_711_300.dat | 853200 | 8f045561c835146dbcd399e09dc6a78ffca9d199d82ef3540ce9cd3a4d439b0c |
| inputs/thrust_epsilon_711_300.dat | 853200 | 3671fb9d6561f168c68ae01d1af79b78a9e3ea429d823678844ca461ac78784a |
| inputs/thrust_delta_711_300.dat | 853200 | d52ebf931710285b36921146112ed165c576d18b93763e9563d1a8cd2f996167 |
| inputs/thrust_theta_711_300.dat | 853200 | f60da7782dea61e66d21515b4aa6b24d4f0b6b9d1b9ab056064061f5c169dabb |
| work/models/3d/waxian_vel_301301201.dat | 72843204 | c72b03697971b85821ba2610dd335c6cf395b42b537394f0d50bc389d669b337 |
| work/models/3d/waxian_eps_301301201.dat | 72843204 | 060ddb8226e17df1dc08d62f6c9fa1d0f40a4aa87945efbda86bd8b9c87d2f76 |
| work/models/3d/waxian_del_301301201.dat | 72843204 | 88150f31de417c55944973491518897215e1ab0e4ae2885b41cb4f977268ff2a |
| work/models/3d/waxian_vel_201201201.dat | 32482404 | aac0f6688a70050e7684aa1c9355f8efdfb2ce470ab7ee38c38985eb54cba3b3 |
| work/models/3d/waxian_eps_201201201.dat | 32482404 | 330d7f110ab7733a4d318a29091a311978ad610f2cd74fa5aeb334d65d7983e3 |
| work/models/3d/waxian_del_201201201.dat | 32482404 | 7534e437bbca7069c62202005fa9a7c7fbc79297af7f646cecd3f95c8ba5e60e |
