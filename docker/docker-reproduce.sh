#!/usr/bin/env bash
set -euo pipefail

ROOT="/opt/bolt-icache-coloring"

# If the first argument is a directory path (not a CLI flag), use it as RES.
EXTRA_ARGS=()
if [[ $# -gt 0 && "$1" != -* ]]; then
  OUT="$1"
  shift
  mkdir -p "$OUT"
elif [[ -n "${RES:-}" ]]; then
  OUT="$RES"
  mkdir -p "$OUT"
else
  OUT=$(mktemp -d /tmp/bolt-repro-XXXXXX)
fi
if [[ $# -gt 0 ]]; then
  EXTRA_ARGS=("$@")
fi

echo "================================================================"
echo " LLVM BOLT CacheSetColoring (--icache-set-coloring) Reproducer"
echo "================================================================"
echo "Output directory: $OUT"
echo "Workloads: ${WORKLOADS:-all 8 (default)} | BLOCKS=${BLOCKS:-5} | FULL=${FULL:-0} | NO_PERF=${NO_PERF:-1}"

echo ""
echo "[1/3] Verifying patched llvm-bolt CLI options..."
llvm-bolt --version
llvm-bolt --help | grep -E "icache-|dsb-"

if [[ "${NO_PERF:-1}" == "0" ]]; then
  if ! command -v perf >/dev/null 2>&1 || ! perf stat -e cycles:u -- true >/dev/null 2>&1; then
    echo "ERROR: NO_PERF=0 requested, but a working perf binary / PMU permission is unavailable in container." >&2
    echo "       Mount host kernel-matched perf (-v /usr/lib/linux-tools-\$(uname -r)/perf:/usr/local/bin/perf:ro)" >&2
    echo "       and pass --privileged (or --cap-add=PERFMON), or use default NO_PERF=1 (wall-clock + SHA-256 + ELF checks)." >&2
    exit 1
  fi
fi

echo ""
echo "[2/3] Running unified matrix.py --docker (BOLT optimization, ELF identity checks, benchmarks)..."
python3 "$ROOT/scripts/matrix.py" --docker --res "$OUT" "${EXTRA_ARGS[@]}"

echo ""
echo "[3/3] Parsing BOLT cache metrics & summarizing ELF identity checks..."
python3 "$ROOT/scripts/parse_bolt_metrics.py" \
  --logs-dir "$OUT/logs" \
  --out-json "$OUT/bolt_metrics.json" \
  --out-csv "$OUT/bolt_metrics.csv"

echo "--- ELF Machine-Code & Symbol Identity Checks ($OUT/elf_checks.csv) ---"
cat "$OUT/elf_checks.csv"
echo ""
echo "Reproduction finished! All logs, CSVs, and JSON summaries saved under: $OUT"
