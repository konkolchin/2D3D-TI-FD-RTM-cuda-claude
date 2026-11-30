// Device and wavefront probe, ported from the source's tools/probe/probe.hip.cpp
// at 80890ef (code unchanged; comments generalised).
//
// The preflight gate (amd/preflight.py) must prove that the EFFECTIVE device
// equals the target profile. Two things are asked of this translation unit:
//
//   1. report the visible device's arch, name, UUID and VRAM as JSON, so the
//      preflight compares them with the target profile instead of trusting it;
//
//   2. report the wavefront size the hardware ACTUALLY uses at runtime -- not
//      the compile-time assumption. The compiler-provided wavefront-size macro
//      is deliberately never referenced (it records what the compiler was TOLD,
//      so on a mismatch it would confirm the very belief under test). The value
//      is read two independent ways instead:
//        * hipDeviceProp_t::warpSize        -- the runtime's answer, host side
//        * __builtin_amdgcn_wavefrontsize() -- evaluated ON the device
//      A disagreement between them is itself a finding, so both are emitted.
//
// Libraries are often validated on one wavefront size and run on a target with
// another, which is exactly why this is measured and not assumed.
//
// It refuses to run unless exactly one device is visible: the caller masks the
// target's device by UUID (amd.host_profile.device_env).
//
// Output is a single JSON object on stdout (schema device_probe.v1). A non-zero
// exit means the probe could not run; the preflight treats that as class env,
// never as a passing probe.

#include <hip/hip_runtime.h>

#include <cstdio>
#include <cstdlib>

// Reports the wavefront size from the device's own point of view.
__global__ void wavefront_probe(int *out) {
  if (threadIdx.x == 0) {
    out[0] = __builtin_amdgcn_wavefrontsize();
  }
}

#define CHECK(expr, what)                                                   \
  do {                                                                      \
    hipError_t _e = (expr);                                                 \
    if (_e != hipSuccess) {                                                 \
      std::fprintf(stderr, "probe: %s failed: %s\n", (what),                \
                   hipGetErrorString(_e));                                  \
      return 1;                                                             \
    }                                                                       \
  } while (0)

static void print_uuid(const char *bytes, int n) {
  // hipUUID::bytes is NOT raw binary here: ROCm fills it with the ASCII TEXT of
  // the hex id, so re-hexing it would print the hex of the characters instead
  // of the id rocminfo prints. Emit the characters as-is so the probe and
  // rocminfo use ONE convention; a device identity that only matches itself is
  // useless for detecting a swapped card.
  std::printf("GPU-");
  for (int i = 0; i < n; ++i) {
    const char c = bytes[i];
    if (c == '\0') {
      break;
    }
    std::printf("%c", c);
  }
}

int main() {
  int count = 0;
  CHECK(hipGetDeviceCount(&count), "hipGetDeviceCount");
  if (count != 1) {
    // More than one visible device means the mask is not in force; continuing
    // would let work land on the wrong card.
    std::fprintf(stderr,
                 "probe: expected exactly 1 visible device, got %d -- is "
                 "ROCR_VISIBLE_DEVICES set by UUID?\n",
                 count);
    return 1;
  }

  hipDeviceProp_t prop{};
  CHECK(hipGetDeviceProperties(&prop, 0), "hipGetDeviceProperties");

  int *d_wave = nullptr;
  CHECK(hipMalloc(&d_wave, sizeof(int)), "hipMalloc");
  hipLaunchKernelGGL(wavefront_probe, dim3(1), dim3(1), 0, 0, d_wave);
  CHECK(hipGetLastError(), "kernel launch");
  CHECK(hipDeviceSynchronize(), "hipDeviceSynchronize");

  int kernel_wave = -1;
  CHECK(hipMemcpy(&kernel_wave, d_wave, sizeof(int), hipMemcpyDeviceToHost),
        "hipMemcpy");
  CHECK(hipFree(d_wave), "hipFree");

  std::printf("{");
  std::printf("\"schema_version\":\"device_probe.v1\",");
  std::printf("\"arch\":\"%s\",", prop.gcnArchName);
  std::printf("\"device_name\":\"%s\",", prop.name);
  std::printf("\"uuid\":\"");
  print_uuid(prop.uuid.bytes, static_cast<int>(sizeof(prop.uuid.bytes)));
  std::printf("\",");
  std::printf("\"vram_bytes\":%llu,",
              static_cast<unsigned long long>(prop.totalGlobalMem));
  std::printf("\"runtime_warp_size\":%d,", prop.warpSize);
  std::printf("\"kernel_wavefront_size\":%d,", kernel_wave);
  std::printf("\"multi_processor_count\":%d", prop.multiProcessorCount);
  std::printf("}\n");
  return 0;
}
