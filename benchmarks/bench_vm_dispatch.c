/* bench_vm_dispatch.c
 * Realistic 24-handler Bytecode VM / Operator Dispatcher benchmark.
 * Models a classic interpreter/VDBE/AST-evaluator working set where a central
 * dispatcher invokes 24 handlers via function pointers: each handler has a
 * high-frequency fast path (~256B, ~96% of calls) and a non-zero-frequency
 * warm complex/extended path (~3.7KB, ~4% of calls, so standard hot/cold
 * splitting retains both in .text). After standard BOLT (ext-tsp + cdsort +
 * split-functions), the 24 hot fast-paths land near 4KB multiples, causing
 * severe L1I (64-set, 8-way) and DSB (32-set, 8-way) set-associative thrashing
 * even though the active hot working set is only ~6KB (< 32KB L1I!).
 */
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>

typedef struct {
  uint64_t r[8];
  uint64_t acc;
  uint32_t flags;
} VMState;

/* Non-trivial warm-path arithmetic chain (executed on ~0.8% of calls so it is
 * genuinely executed, non-dead, and retained in .text by profile splitting).
 * Uses identical 4-register schedule across all 24 handlers so every handler
 * compiles to a uniform ~4060B footprint (exact 4096B L1I+DSB stride under
 * default BOLT --align-functions=64 --align-functions-max-bytes=32). */
#define WARM_STEP(S, K)                                                        \
  do {                                                                         \
    uint64_t x = (S)->r[(K) & 3];                                              \
    uint64_t y = (S)->r[((K) + 1) & 3];                                        \
    x = x * 2862933555777941757ULL + (uint64_t)(K) * 3037000493ULL;            \
    x ^= (x >> 19) ^ (y << 7);                                                 \
    (S)->r[(K) & 3] = x;                                                       \
    (S)->r[((K) + 2) & 3] ^= x + y;                                            \
  } while (0)

#define WARM_BLOCK_8(S, BASE)                                                  \
  WARM_STEP(S, (BASE) + 0); WARM_STEP(S, (BASE) + 1);                          \
  WARM_STEP(S, (BASE) + 2); WARM_STEP(S, (BASE) + 3);                          \
  WARM_STEP(S, (BASE) + 4); WARM_STEP(S, (BASE) + 5);                          \
  WARM_STEP(S, (BASE) + 6); WARM_STEP(S, (BASE) + 7);

#define WARM_CHAIN_90(S, ID)                                                   \
  WARM_BLOCK_8(S, (ID) * 90 + 0)  WARM_BLOCK_8(S, (ID) * 90 + 8)               \
  WARM_BLOCK_8(S, (ID) * 90 + 16) WARM_BLOCK_8(S, (ID) * 90 + 24)              \
  WARM_BLOCK_8(S, (ID) * 90 + 32) WARM_BLOCK_8(S, (ID) * 90 + 40)              \
  WARM_BLOCK_8(S, (ID) * 90 + 48) WARM_BLOCK_8(S, (ID) * 90 + 56)              \
  WARM_BLOCK_8(S, (ID) * 90 + 64) WARM_BLOCK_8(S, (ID) * 90 + 72)              \
  WARM_BLOCK_8(S, (ID) * 90 + 80)                                              \
  WARM_STEP(S, (ID) * 90 + 88); WARM_STEP(S, (ID) * 90 + 89);

#define DEFINE_VM_HANDLER(ID)                                                  \
  __attribute__((noinline)) void vm_op_##ID(VMState *st, uint32_t imm) {       \
    /* Hot fast path (~99.2% of calls): compact arithmetic/state mix (~120B). */\
    uint64_t x = st->acc ^ ((uint64_t)imm + ((ID) * 1315423911ULL));           \
    uint64_t y = st->r[(ID) & 3];                                              \
    uint64_t z = st->r[((ID) + 1) & 3];                                        \
    x ^= (x << 13) + y;                                                        \
    x ^= (x >> 7) + z;                                                         \
    st->r[(ID) & 3] = x;                                                       \
    st->acc ^= x + ((uint64_t)(ID) << 16);                                     \
    /* Warm extended path (~0.8% of calls): full round mix (~3.9KB). */        \
    if (__builtin_expect((imm & 127u) == 0u, 0)) {                             \
      WARM_CHAIN_90(st, ID);                                                   \
      st->acc ^= st->r[0] + st->r[3];                                          \
      st->flags ^= (uint32_t)(st->acc >> 32);                                  \
    }                                                                          \
  }

DEFINE_VM_HANDLER(0)  DEFINE_VM_HANDLER(1)  DEFINE_VM_HANDLER(2)  DEFINE_VM_HANDLER(3)
DEFINE_VM_HANDLER(4)  DEFINE_VM_HANDLER(5)  DEFINE_VM_HANDLER(6)  DEFINE_VM_HANDLER(7)
DEFINE_VM_HANDLER(8)  DEFINE_VM_HANDLER(9)  DEFINE_VM_HANDLER(10) DEFINE_VM_HANDLER(11)
DEFINE_VM_HANDLER(12) DEFINE_VM_HANDLER(13) DEFINE_VM_HANDLER(14) DEFINE_VM_HANDLER(15)
DEFINE_VM_HANDLER(16) DEFINE_VM_HANDLER(17) DEFINE_VM_HANDLER(18) DEFINE_VM_HANDLER(19)
DEFINE_VM_HANDLER(20) DEFINE_VM_HANDLER(21) DEFINE_VM_HANDLER(22) DEFINE_VM_HANDLER(23)

typedef void (*handler_fn)(VMState *, uint32_t);
static handler_fn dispatch_table[24] = {
    vm_op_0,  vm_op_1,  vm_op_2,  vm_op_3,  vm_op_4,  vm_op_5,
    vm_op_6,  vm_op_7,  vm_op_8,  vm_op_9,  vm_op_10, vm_op_11,
    vm_op_12, vm_op_13, vm_op_14, vm_op_15, vm_op_16, vm_op_17,
    vm_op_18, vm_op_19, vm_op_20, vm_op_21, vm_op_22, vm_op_23};

typedef struct {
  uint8_t op;
  uint32_t imm;
} Bytecode;

__attribute__((noinline)) uint64_t vm_run(const Bytecode *prog, size_t len,
                                          int rounds) {
  VMState st = {{1, 2, 3, 5, 8, 13, 21, 34}, 0x123456789abcdef0ULL, 0};
  for (int r = 0; r < rounds; ++r) {
    for (size_t i = 0; i < len; ++i) {
      dispatch_table[prog[i].op](&st, prog[i].imm + (uint32_t)r);
    }
  }
  return st.acc ^ st.r[0] ^ st.r[4] ^ st.flags;
}

int main(int argc, char **argv) {
  int rounds = argc > 1 ? atoi(argv[1]) : 4000;
  const size_t len = 24 * 64;
  Bytecode *prog = (Bytecode *)malloc(len * sizeof(Bytecode));
  if (!prog)
    return 1;
  uint32_t rng = 0x243f6a88u;
  for (size_t i = 0; i < len; ++i) {
    rng = rng * 1664525u + 1013904223u;
    /* Cycle through all 24 handlers with pseudo-random permutation so all 24
     * handlers stay temporally co-resident in L1I and DSB. */
    prog[i].op = (uint8_t)((i + (rng >> 28)) % 24);
    prog[i].imm = (rng >> 8) | 1u;
    if ((i & 127u) == 0u)
      prog[i].imm &= ~127u; /* ~0.8% warm extended path invocations */
  }
  uint64_t res = vm_run(prog, len, rounds);
  printf("vm_checksum=%016llx\n", (unsigned long long)res);
  free(prog);
  return 0;
}
