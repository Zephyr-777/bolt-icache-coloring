#!/usr/bin/env bash
# Linux host entry point. PHASE and END_PHASE are inclusive; examples:
#   PHASE=2 END_PHASE=3 CLANG=$HOME/bolt-work/build/bin/clang bash server_master.sh
#   PHASE=4 END_PHASE=4 bash server_master.sh
#   PHASE=5 WORKLOADS=sqlite3 BLOCKS=3 NO_PERF=1 bash server_master.sh
# Use fresh WL/RES for another build/run. To re-optimize without re-profiling,
# point PROF at the previous data directory and RES at a new directory.
# Inputs: BENCH/{sqlite-amalgamation-3450300,zstd-1.5.6,corpus.bin},
# WL/lua-5.4.7.tar.gz, WL/clang-relocs (or a linked Ninja clang target).
# Requires bash, Python 3, GNU make/tar, ninja, Clang, Linux perf and taskset.
set -euo pipefail
SCRIPTS=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)
WORK=${WORK:-"$HOME/bolt-work-v4"}
SRC=${SRC:-"$WORK/llvm-project"}
BUILD=${BUILD:-"$WORK/build"}
export P3=${P3:-"$(dirname "$SCRIPTS")"}
export WL=${WL:-"$P3/workloads"} RES=${RES:-"$P3/results"}
export BENCH=${BENCH:-"$HOME/bench"} JOBS=${JOBS:-4}
export BOLT=${BOLT:-"$BUILD/bin/llvm-bolt"} PERF2BOLT=${PERF2BOLT:-"$BUILD/bin/perf2bolt"}
export CLANG=${CLANG:-"$BUILD/bin/clang"}
export PYTHONDONTWRITEBYTECODE=1 LC_ALL=C
PHASE=${PHASE:-1}
END_PHASE=${END_PHASE:-5}

fail() { echo "ERROR: $*" >&2; exit 1; }
fresh() { [[ ! -e $1 && ! -L $1 ]] || fail "refusing to overwrite $1; use fresh WL/RES"; }
[[ $PHASE =~ ^[1-5]$ && $END_PHASE =~ ^[1-5]$ && $PHASE -le $END_PHASE ]] || fail 'need 1 <= PHASE <= END_PHASE <= 5'
[[ $JOBS =~ ^[1-9][0-9]*$ ]] || fail 'JOBS must be positive'
mkdir -p "$RES/logs"
# Validate the selection before starting expensive work. This is the same list
# used for profiling, optimization, code equality checks and benchmarking.
names=$(python3 "$SCRIPTS/matrix.py" --list)
echo "P3=$P3 WL=$WL RES=$RES PROF=${PROF:-$RES/data} PHASE=$PHASE..$END_PHASE"

if (( PHASE == 1 )); then
  echo '=== PHASE 1: build BOLT and run lit/check-bolt ==='
  for file in ninja_build.log bolt_cli_opts.txt lit_new_tests.log check_bolt_full.log; do
    fresh "$RES/logs/$file"
  done
  # CMake creates perf2bolt in llvm-bolt's POST_BUILD step, not as a target.
  ninja -C "$BUILD" -j "$JOBS" llvm-bolt merge-fdata bolt_rt 2>&1 | tee "$RES/logs/ninja_build.log"
  command -v "$PERF2BOLT" >/dev/null || fail "missing perf2bolt executable: $PERF2BOLT"
  "$BOLT" --help | grep -E 'icache-|dsb-' | tee "$RES/logs/bolt_cli_opts.txt"
  grep -q -- '--icache-set-coloring' "$RES/logs/bolt_cli_opts.txt"
  # Run check-bolt first so ninja builds test dependencies (FileCheck, llvm-mc, etc.).
  ninja -C "$BUILD" -j "$JOBS" check-bolt 2>&1 | tee "$RES/logs/check_bolt_full.log"
  python3 "$BUILD/bin/llvm-lit" -sv --param bolt_site_config="$BUILD/tools/bolt/test/lit.site.cfg" \
    "$SRC/bolt/test/X86/"icache-set-coloring* "$SRC/bolt/test/runtime/X86/"icache-set-coloring* \
    2>&1 | tee "$RES/logs/lit_new_tests.log"
fi

if (( PHASE <= 2 && END_PHASE >= 2 )); then
  echo '=== PHASE 2: compile fresh non-PIE workloads with relocations ==='
  mkdir -p "$WL"
  flags=(-O2 -no-pie -Wl,-q)
  sqlite_source="$BENCH/sqlite-amalgamation-3450300"
  while IFS= read -r w; do
    [[ $w == clang ]] || fresh "$WL/$w"
  done <<< "$names"
  while IFS= read -r w; do
    echo "Building $w"
    case "$w" in
      bench_*)
        "$CLANG" "${flags[@]}" "$P3/benchmarks/$w.c" -o "$WL/$w" ;;
      sqlite3)
        "$CLANG" "${flags[@]}" -DSQLITE_THREADSAFE=0 -DSQLITE_OMIT_LOAD_EXTENSION \
          "$sqlite_source/sqlite3.c" "$sqlite_source/shell.c" -o "$WL/sqlite3" -lm -ldl ;;
      lua)
        tmp=$(mktemp -d "$WL/lua-build.XXXXXXXX")
        tar -xzf "${LUA_ARCHIVE:-$WL/lua-5.4.7.tar.gz}" -C "$tmp"
        # The tarball has two mains (lua.c and luac.c); only build lua.
        files=()
        for f in "$tmp"/lua-5.4.7/src/*.c; do
          if [[ ${f##*/} != luac.c ]]; then files+=("$f"); fi
        done
        "$CLANG" "${flags[@]}" -DLUA_USE_LINUX "${files[@]}" -o "$WL/lua" -lm -ldl ;;
      zstd)
        # Never clean, build in or copy a previously linked binary from BENCH.
        tmp=$(mktemp -d "$WL/zstd-build.XXXXXXXX")
        tar -C "$BENCH/zstd-1.5.6" --exclude=.obj --exclude='*.o' --exclude='*.d' \
          --exclude=programs/zstd --exclude=.git -cf - . | tar -C "$tmp" -xf -
        make -C "$tmp/programs" -j "$JOBS" -B zstd CC="$CLANG" CFLAGS=-O2 \
          LDFLAGS='-no-pie -Wl,-q' HAVE_ZLIB=0 HAVE_LZMA=0 HAVE_LZ4=0
        cp "$tmp/programs/zstd" "$WL/zstd" ;;
      clang)
        # Prefer a pre-staged relocation-enabled copy. If absent, replay just
        # the clang link argv, with a new destination, never a shell script or
        # the trailing symlink updates from Ninja's command line.
        if [[ ! -x $WL/clang-relocs ]]; then
          fresh "$WL/clang-relocs"
          if [[ -n ${CLANG_RELOCS:-} ]]; then
            cp "$CLANG_RELOCS" "$WL/clang-relocs"
          else
            version=$("$CLANG" -dumpversion)
            python3 - "$BUILD" "bin/clang-${version%%.*}" "$WL/clang-relocs" <<'PY'
import shlex, subprocess, sys
from pathlib import Path
build, target, output = sys.argv[1:]
cmd = subprocess.check_output(['ninja', '-C', build, '-t', 'commands', target], text=True).splitlines()[-1]
for segment in cmd.split(' && '):
    args = shlex.split(segment)
    if '-o' in args and args[args.index('-o') + 1] == target:
        pos = args.index('-o')
        args[pos:pos+2] = ['-Wl,-q', '-o', str(Path(output).absolute())]
        subprocess.run(args, cwd=build, check=True)
        break
else:
    raise SystemExit('Cannot identify clang link argv; stage a -Wl,-q clang as WL/clang-relocs')
PY
          fi
        fi
        [[ -x $WL/clang-relocs ]] || fail "missing $WL/clang-relocs" ;;
      *) fail "unexpected workload: $w" ;;
    esac
  done <<< "$names"
fi

if (( PHASE <= 3 && END_PHASE >= 3 )); then
  python3 "$SCRIPTS/matrix.py" --stage profile
fi
if (( PHASE <= 4 && END_PHASE >= 4 )); then
  python3 "$SCRIPTS/matrix.py" --stage optimize
fi
if (( END_PHASE == 5 )); then
  python3 "$SCRIPTS/matrix.py" --stage bench
fi
