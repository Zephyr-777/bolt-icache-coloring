/* bench_compute_tight.c
 * Negative (non-qualifying) workload #1: Tight Compute-Bound Loop Kernel.
 * Entire hot code working set is < 1KB (< 2KB DSB period & < 4KB L1I period).
 * With --icache-set-coloring enabled, the eligibility gate must trigger cleanly
 * with 0 bytes modified and 0.0% performance regression.
 */
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>

__attribute__((noinline)) uint64_t tight_compute_kernel(const uint64_t *a,
                                                        const uint64_t *b,
                                                        size_t n, int reps) {
  uint64_t s0 = 0x9e3779b97f4a7c15ULL;
  uint64_t s1 = 0xbf58476d1ce4e5b9ULL;
  for (int r = 0; r < reps; ++r) {
    for (size_t i = 0; i < n; ++i) {
      uint64_t x = a[i] ^ s0;
      uint64_t y = b[i] + s1;
      s0 = (s0 * 6364136223846793005ULL) ^ (x >> 13) ^ y;
      s1 = (s1 + (y << 7)) ^ (s0 >> 17);
    }
  }
  return s0 ^ s1;
}

int main(int argc, char **argv) {
  int reps = argc > 1 ? atoi(argv[1]) : 25000;
  const size_t n = 4096;
  uint64_t *a = (uint64_t *)malloc(n * sizeof(uint64_t));
  uint64_t *b = (uint64_t *)malloc(n * sizeof(uint64_t));
  for (size_t i = 0; i < n; ++i) {
    a[i] = i * 2654435761ULL + 17ULL;
    b[i] = i * 11400714819323198485ULL + 31ULL;
  }
  uint64_t res = tight_compute_kernel(a, b, n, reps);
  printf("compute_checksum=%016llx\n", (unsigned long long)res);
  free(a);
  free(b);
  return 0;
}
