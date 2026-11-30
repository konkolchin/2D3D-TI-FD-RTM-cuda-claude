/* Region norms of one float32 output file, for the reference and its comparison.

   Usage: metrics FILE NBLOCKS
   Prints one JSON object on stdout:
     {"n": N, "finite": true|false, "nonfinite": K, "l2": X, "maxabs": Y,
      "blocks": [l2_0, ..., l2_{B-1}]}
   The file is read as little-endian float32; it is cut into NBLOCKS contiguous
   pieces of equal length (the last takes the remainder). Sums run in double, in
   file order, so the same bytes give the same numbers on every host. A
   non-finite value is counted and left out of every sum; the caller decides.
   Exit 0 printed; 2 could not read the file or bad arguments. */
#include <math.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

int main(int argc, char **argv)
{
    if (argc != 3) { fprintf(stderr, "usage: metrics FILE NBLOCKS\n"); return 2; }
    long nb = strtol(argv[2], NULL, 10);
    if (nb < 1 || nb > 4096) { fprintf(stderr, "metrics: NBLOCKS out of range\n"); return 2; }
    FILE *f = fopen(argv[1], "rb");
    if (!f) { perror(argv[1]); return 2; }
    if (fseek(f, 0, SEEK_END) != 0) { perror(argv[1]); return 2; }
    long long bytes = ftello(f);
    rewind(f);
    if (bytes <= 0 || bytes % 4 != 0) {
        fprintf(stderr, "metrics: %s has %lld bytes, not a positive multiple of 4\n", argv[1], bytes);
        return 2;
    }
    long long n = bytes / 4, per = n / nb;
    if (per < 1) { fprintf(stderr, "metrics: fewer values than blocks\n"); return 2; }
    double *ss = calloc((size_t)nb, sizeof(double));
    double total = 0.0, maxabs = 0.0;
    long long nonfinite = 0, i = 0;
    enum { CH = 1 << 20 };
    float *buf = malloc(sizeof(float) * CH);
    if (!ss || !buf) { fprintf(stderr, "metrics: out of memory\n"); return 2; }
    while (i < n) {
        size_t want = (size_t)((n - i) < CH ? (n - i) : CH);
        size_t got = fread(buf, sizeof(float), want, f);
        if (got != want) { fprintf(stderr, "metrics: short read in %s\n", argv[1]); return 2; }
        for (size_t k = 0; k < got; k++, i++) {
            double v = (double)buf[k];
            if (!isfinite(v)) { nonfinite++; continue; }
            long long b = i / per;
            if (b >= nb) b = nb - 1;
            ss[b] += v * v;
            total += v * v;
            if (fabs(v) > maxabs) maxabs = fabs(v);
        }
    }
    fclose(f);
    printf("{\"n\": %lld, \"finite\": %s, \"nonfinite\": %lld, \"l2\": %.17g, \"maxabs\": %.17g, \"blocks\": [",
           n, nonfinite ? "false" : "true", nonfinite, sqrt(total), maxabs);
    for (long b = 0; b < nb; b++) printf(b ? ", %.17g" : "%.17g", sqrt(ss[b]));
    printf("]}\n");
    free(ss);
    free(buf);
    return 0;
}
