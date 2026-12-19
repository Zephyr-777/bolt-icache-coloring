#!/usr/bin/env bash
set -euo pipefail

WORK="${WORK:-$HOME/bolt-work-v4}"
BUILD="${BUILD:-$WORK/build}"
P3="${P3:-$WORK/project3}"
RES="${RES:-$P3/results-v4}"
BENCH="${BENCH:-$HOME/bench}"
CLANG_BIN="${CLANG:-/home/ps/bolt-work/build/bin/clang}"
CLANG_RES_DIR="${CLANG_RES_DIR:-$("$CLANG_BIN" -print-resource-dir)}"
STAGE="$P3/docker-stage-v4"
IMAGE_TAG="${1:-bolt-icache-coloring:latest}"
VERIFY_BLOCKS="${VERIFY_BLOCKS:-3}"
VERIFY_JOBS="${VERIFY_JOBS:-16}"

rm -rf "$STAGE"
mkdir -p "$STAGE/bin" "$STAGE/lib" "$STAGE/workloads" "$STAGE/profiles" \
         "$STAGE/inputs" "$STAGE/clang-resource" \
         "$STAGE/benchmarks" "$STAGE/scripts" "$STAGE/patch"

echo "[1/5] Staging patched llvm-bolt, merge-fdata, and runtime libraries..."
cp -f "$BUILD/bin/llvm-bolt" "$STAGE/bin/llvm-bolt"
cp -f "$BUILD/bin/merge-fdata" "$STAGE/bin/merge-fdata"
cp -f "$BUILD/lib/"libbolt_rt*.a "$STAGE/lib/" 2>/dev/null || true
cp -f "$BUILD/tools/bolt/bolt_rt-bins/lib/"libbolt_rt*.a "$STAGE/lib/" 2>/dev/null || true

echo "[2/5] Staging all 8 -Wl,-q workloads, LBR profiles + SHA-256 manifests, and inputs..."
for w in bench_vm_dispatch bench_pipeline_conflict sqlite3 lua clang zstd bench_compute_tight bench_dram_chase; do
  bin_name="$w"
  [[ "$w" == "clang" ]] && bin_name="clang-relocs"
  [[ -x "$P3/workloads/$bin_name" ]] || { echo "ERROR: missing workload $P3/workloads/$bin_name" >&2; exit 1; }
  [[ -f "$RES/data/${w}.fdata" ]] || { echo "ERROR: missing profile $RES/data/${w}.fdata" >&2; exit 1; }
  [[ -f "$RES/data/${w}.profile.json" ]] || { echo "ERROR: missing manifest $RES/data/${w}.profile.json" >&2; exit 1; }
  cp -f "$P3/workloads/$bin_name" "$STAGE/workloads/$bin_name"
  cp -f "$RES/data/${w}.fdata" "$STAGE/profiles/${w}.fdata"
  cp -f "$RES/data/${w}.profile.json" "$STAGE/profiles/${w}.profile.json"
done

cp -f "$BENCH/corpus.bin" "$STAGE/inputs/corpus.bin"
cp -f "$BENCH/sqlite-amalgamation-3450300/sqlite3.c" "$STAGE/inputs/sqlite3.c"
cp -a "$CLANG_RES_DIR/include" "$STAGE/clang-resource/include"

echo "[3/5] Staging benchmarks, unified scripts, patch, and Dockerfile..."
cp -f "$P3/benchmarks/sqlite_bench.sql" "$P3/benchmarks/lua_bench.lua" "$STAGE/benchmarks/"
cp -f "$P3/benchmarks/"bench_*.c "$STAGE/benchmarks/"
cp -f "$P3/scripts/matrix.py" "$P3/scripts/compare_elf.py" \
      "$P3/scripts/run_bench.py" "$P3/scripts/parse_bolt_metrics.py" "$STAGE/scripts/"
cp -f "$P3/docker/docker-reproduce.sh" "$STAGE/scripts/docker-reproduce.sh"
cp -f "$P3/patch/bolt-icache-set-coloring.patch" "$STAGE/patch/bolt-icache-set-coloring.patch"
cp -f "$P3/docker/Dockerfile" "$STAGE/Dockerfile"

echo "[4/5] Building Docker image $IMAGE_TAG ..."
docker build -t "$IMAGE_TAG" "$STAGE"
docker images "$IMAGE_TAG"

echo "[5/5] Verifying Docker image end-to-end across all 8 workloads (BLOCKS=$VERIFY_BLOCKS, JOBS=$VERIFY_JOBS)..."
mkdir -p "$RES/logs"
docker run --rm -e BLOCKS="$VERIFY_BLOCKS" -e JOBS="$VERIFY_JOBS" "$IMAGE_TAG" \
  2>&1 | tee "$RES/logs/docker_verify.log"

echo "Saving compressed Docker image tarball..."
docker save "$IMAGE_TAG" | gzip -1 > "$P3/bolt-icache-coloring-docker.tar.gz"
ls -lh "$P3/bolt-icache-coloring-docker.tar.gz"
echo "=== DOCKER BUILD & VERIFY COMPLETE ==="
