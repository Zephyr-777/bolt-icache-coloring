/* bench_pipeline_conflict.c
 * Realistic 20-stage Direct-Call Record Processing Pipeline benchmark.
 * Models a multi-stage processing pipeline (e.g., parser/lexer/filter/codec)
 * where stages invoke each other directly via a chain + cross-stage helpers.
 * Each stage has a ~2KB total hot+warm footprint (matching Intel Ice Lake's
 * 2048B DSB index period!), stressing BOTH DSB (32-set) and L1I (64-set)
 * set-associative conflict elimination via swapping and budgeted coloring.
 */
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>

typedef struct {
  uint64_t v[4];
  uint64_t tag;
} Record;

#define PIPE_WARM_STEP(R, K)                                                   \
  do {                                                                         \
    uint64_t x = (R)->v[(K) & 3];                                              \
    uint64_t y = (R)->v[((K) + 1) & 3];                                        \
    x = x * 2862933555777941757ULL + (uint64_t)(K) * 3037000493ULL;            \
    x ^= (x >> 19) ^ (y << 7);                                                 \
    (R)->v[(K) & 3] = x;                                                       \
    (R)->v[((K) + 2) & 3] ^= x + y;                                            \
  } while (0)

#define PIPE_WARM_44(R, ID)                                                    \
  PIPE_WARM_STEP(R, (ID)*44+0);  PIPE_WARM_STEP(R, (ID)*44+1);                 \
  PIPE_WARM_STEP(R, (ID)*44+2);  PIPE_WARM_STEP(R, (ID)*44+3);                 \
  PIPE_WARM_STEP(R, (ID)*44+4);  PIPE_WARM_STEP(R, (ID)*44+5);                 \
  PIPE_WARM_STEP(R, (ID)*44+6);  PIPE_WARM_STEP(R, (ID)*44+7);                 \
  PIPE_WARM_STEP(R, (ID)*44+8);  PIPE_WARM_STEP(R, (ID)*44+9);                 \
  PIPE_WARM_STEP(R, (ID)*44+10); PIPE_WARM_STEP(R, (ID)*44+11);                \
  PIPE_WARM_STEP(R, (ID)*44+12); PIPE_WARM_STEP(R, (ID)*44+13);                \
  PIPE_WARM_STEP(R, (ID)*44+14); PIPE_WARM_STEP(R, (ID)*44+15);                \
  PIPE_WARM_STEP(R, (ID)*44+16); PIPE_WARM_STEP(R, (ID)*44+17);                \
  PIPE_WARM_STEP(R, (ID)*44+18); PIPE_WARM_STEP(R, (ID)*44+19);                \
  PIPE_WARM_STEP(R, (ID)*44+20); PIPE_WARM_STEP(R, (ID)*44+21);                \
  PIPE_WARM_STEP(R, (ID)*44+22); PIPE_WARM_STEP(R, (ID)*44+23);                \
  PIPE_WARM_STEP(R, (ID)*44+24); PIPE_WARM_STEP(R, (ID)*44+25);                \
  PIPE_WARM_STEP(R, (ID)*44+26); PIPE_WARM_STEP(R, (ID)*44+27);                \
  PIPE_WARM_STEP(R, (ID)*44+28); PIPE_WARM_STEP(R, (ID)*44+29);                \
  PIPE_WARM_STEP(R, (ID)*44+30); PIPE_WARM_STEP(R, (ID)*44+31);                \
  PIPE_WARM_STEP(R, (ID)*44+32); PIPE_WARM_STEP(R, (ID)*44+33);                \
  PIPE_WARM_STEP(R, (ID)*44+34); PIPE_WARM_STEP(R, (ID)*44+35);                \
  PIPE_WARM_STEP(R, (ID)*44+36); PIPE_WARM_STEP(R, (ID)*44+37);                \
  PIPE_WARM_STEP(R, (ID)*44+38); PIPE_WARM_STEP(R, (ID)*44+39);                \
  PIPE_WARM_STEP(R, (ID)*44+40); PIPE_WARM_STEP(R, (ID)*44+41);                \
  PIPE_WARM_STEP(R, (ID)*44+42); PIPE_WARM_STEP(R, (ID)*44+43);

#define DEFINE_STAGE(ID)                                                       \
  __attribute__((noinline)) void stage_##ID(Record *rec, uint32_t ctrl) {      \
    uint64_t a = rec->v[ID & 3] ^ ((uint64_t)ctrl + (ID * 1315423911ULL));     \
    uint64_t b = rec->v[(ID + 1) & 3];                                         \
    a ^= (a << 11) + b;                                                        \
    a ^= (a >> 5);                                                             \
    rec->v[ID & 3] = a;                                                        \
    rec->tag ^= a + ((uint64_t)ID << 16);                                      \
    if (__builtin_expect((ctrl & 63u) == 0u, 0)) {                             \
      PIPE_WARM_44(rec, ID);                                                   \
      rec->tag ^= rec->v[0] + rec->v[3];                                       \
    }                                                                          \
  }

DEFINE_STAGE(0)  DEFINE_STAGE(1)  DEFINE_STAGE(2)  DEFINE_STAGE(3)
DEFINE_STAGE(4)  DEFINE_STAGE(5)  DEFINE_STAGE(6)  DEFINE_STAGE(7)
DEFINE_STAGE(8)  DEFINE_STAGE(9)  DEFINE_STAGE(10) DEFINE_STAGE(11)
DEFINE_STAGE(12) DEFINE_STAGE(13) DEFINE_STAGE(14) DEFINE_STAGE(15)
DEFINE_STAGE(16) DEFINE_STAGE(17) DEFINE_STAGE(18) DEFINE_STAGE(19)

__attribute__((noinline)) uint64_t run_pipeline(int iters) {
  Record rec = {{0x1111, 0x2222, 0x3333, 0x4444}, 0x5555};
  for (int i = 0; i < iters; ++i) {
    uint32_t c = (uint32_t)i;
    stage_0(&rec, c);  stage_1(&rec, c);  stage_2(&rec, c);  stage_3(&rec, c);
    stage_4(&rec, c);  stage_5(&rec, c);  stage_6(&rec, c);  stage_7(&rec, c);
    stage_8(&rec, c);  stage_9(&rec, c);  stage_10(&rec, c); stage_11(&rec, c);
    stage_12(&rec, c); stage_13(&rec, c); stage_14(&rec, c); stage_15(&rec, c);
    stage_16(&rec, c); stage_17(&rec, c); stage_18(&rec, c); stage_19(&rec, c);
  }
  return rec.tag ^ rec.v[0] ^ rec.v[1] ^ rec.v[2] ^ rec.v[3];
}

int main(int argc, char **argv) {
  int iters = argc > 1 ? atoi(argv[1]) : 400000;
  uint64_t out = run_pipeline(iters);
  printf("pipeline_checksum=%016llx\n", (unsigned long long)out);
  return 0;
}
