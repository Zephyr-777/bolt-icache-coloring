/* bench_dram_chase.c
 * Negative (non-qualifying) workload #2: DRAM Latency-Bound Pointer Chasing.
 * Traverses a random cyclic permutation over a 64 MiB array (exceeding L3),
 * completely bottlenecked on memory latency with tiny hot code (< 512B).
 * With --icache-set-coloring enabled, must produce 0 modifications and 0% regression.
 */
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>

__attribute__((noinline)) uint64_t pointer_chase(const uint32_t *next,
                                                 uint32_t start,
                                                 uint64_t steps) {
  uint32_t cur = start;
  uint64_t acc = 0;
  for (uint64_t i = 0; i < steps; ++i) {
    cur = next[cur];
    acc += cur;
  }
  return acc;
}

int main(int argc, char **argv) {
  uint64_t steps = argc > 1 ? strtoull(argv[1], NULL, 10) : 8000000ULL;
  const uint32_t n = 16u * 1024u * 1024u; /* 64 MiB */
  uint32_t *perm = (uint32_t *)malloc((size_t)n * sizeof(uint32_t));
  uint32_t *next = (uint32_t *)malloc((size_t)n * sizeof(uint32_t));
  if (!perm || !next)
    return 1;
  for (uint32_t i = 0; i < n; ++i)
    perm[i] = i;
  uint64_t rng = 0x853c49e6748fea9bULL;
  for (uint32_t i = n - 1; i > 0; --i) {
    rng = rng * 6364136223846793005ULL + 1442695040888963407ULL;
    uint32_t j = (uint32_t)((rng >> 33) % (i + 1));
    uint32_t tmp = perm[i];
    perm[i] = perm[j];
    perm[j] = tmp;
  }
  for (uint32_t i = 0; i < n - 1; ++i)
    next[perm[i]] = perm[i + 1];
  next[perm[n - 1]] = perm[0];
  free(perm);

  uint64_t res = pointer_chase(next, 0, steps);
  printf("chase_checksum=%016llx\n", (unsigned long long)res);
  free(next);
  return 0;
}
