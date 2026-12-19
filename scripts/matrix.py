#!/usr/bin/env python3
"""One experiment matrix for server_master.sh and the prebuilt Docker image.

Stages: profile (host perf LBR only), optimize (including ELF assertions),
bench (run_bench.py), all (optimize then bench using existing profiles).
Examples:
  WORKLOADS=sqlite3 python3 matrix.py --stage profile
  RES=/results PROF=/inputs/profiles python3 matrix.py --docker --blocks 3
  RES=/new OPT_RES=/results PROF=/inputs/profiles python3 matrix.py --docker --stage bench

P3 defaults to the parent of scripts/. WL=P3/workloads. On the host, inputs
are BENCH/corpus.bin and BENCH/sqlite-amalgamation-3450300/sqlite3.c, with
BENCH=$HOME/bench and CLANG_RES_DIR taken from CLANG -print-resource-dir.
In Docker specify CORPUS, CLANG_INPUT, CLANG_RES_DIR (or matching CLI flags).
PROF must contain both NAME.fdata and NAME.profile.json from the profile stage.
The files in PROF and WL are read-only inputs at optimization/measurement time.
"""

import argparse
import csv
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.dont_write_bytecode = True  # The Docker image may be entirely read-only.
from compare_elf import compare, inspect_elf, sha256


SCRIPTS = Path(__file__).resolve().parent
BASE_FLAGS = ['--relocs', '--reorder-blocks=ext-tsp', '--reorder-functions=cdsort',
              '--split-functions', '--split-all-cold', '--print-cache-metrics', '--dyno-stats']
HYBRID = ['--icache-set-coloring', '--icache-coloring-mode=hybrid']
FLAGS = {'bolt-default': [],
         'color-swap': ['--icache-set-coloring', '--icache-coloring-mode=swap'],
         'color-pad': ['--icache-set-coloring', '--icache-coloring-mode=pad'],
         'color-nodsb': HYBRID + ['--dsb-sets=0'],
         'color-nosib': HYBRID + ['--icache-coloring-sibling-weight=0'],
         'color-hybrid': HYBRID}
MINIMAL = ('bolt-default', 'color-hybrid')
FULL = tuple(FLAGS)
# Workload: (randomized blocks, LBR Hz, optimized configurations, argv template).
# Keep the profiling and timed argv in sync, even for the zstd negative control.
MATRIX = {
    'bench_vm_dispatch': (11, 8000, FULL, ['30000']),
    'bench_pipeline_conflict': (11, 8000, FULL, ['2500000']),
    'sqlite3': (9, 4000, FULL, [':memory:', '.read "{input}"']),
    'lua': (9, 8000, FULL, ['{input}']),
    'clang': (5, 2000, tuple(c for c in FULL if c != 'color-nosib'),
              ['-resource-dir', '{resource}', '-O2', '-S', '-o', '-', '{input}']),
    'zstd': (9, 8000, MINIMAL, ['-3', '-q', '-f', '{input}', '-o', '{output}']),
    'bench_compute_tight': (9, 8000, MINIMAL, ['50000']),
    'bench_dram_chase': (9, 8000, MINIMAL, ['8000000']),
}


def flag(key, default):
    value = os.environ.get(key, str(int(default)))
    if value not in ('0', '1'):
        raise ValueError(f'{key} must be 0 or 1')
    return value == '1'


def options():
    env = os.environ.get
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--stage', choices=['profile', 'optimize', 'bench', 'all'], default='all')
    parser.add_argument('--docker', action='store_true', help='prebuilt profiles, 3 configs, 5 blocks, wall time by default')
    parser.add_argument('--list', action='store_true', help='validate and print selected workload names, without running')
    parser.add_argument('--workloads', default=env('WORKLOADS', ' '.join(MATRIX)), help='WORKLOADS: comma or space separated')
    parser.add_argument('--blocks', type=int, default=env('BLOCKS'), help='BLOCKS: override block count for all selections')
    parser.add_argument('--cpu', type=int, default=env('CPU'), help='CPU: host 8, Docker first allowed CPU')
    parser.add_argument('--jobs', type=int, default=env('JOBS', '4'), help='JOBS: BOLT thread count')
    parser.add_argument('--full', action='store_true', help='FULL=1: original host ablation matrix')
    parser.add_argument('--no-perf', action='store_true', help='NO_PERF=1: skip perf stat, not perf record')
    parser.add_argument('--bolt', default=env('BOLT', 'llvm-bolt'))
    parser.add_argument('--perf2bolt', default=env('PERF2BOLT', 'perf2bolt'))
    parser.add_argument('--res', type=Path, default=env('RES'), help='RES: fresh results directory')
    parser.add_argument('--prof', type=Path, default=env('PROF'), help='PROF: fdata and profile metadata')
    parser.add_argument('--opt-res', type=Path, default=env('OPT_RES'), help='OPT_RES: separate optimization results for bench only')
    parser.add_argument('--resource-dir', type=Path, default=env('CLANG_RES_DIR'))
    parser.add_argument('--corpus', type=Path, default=env('CORPUS'))
    parser.add_argument('--clang-input', type=Path, default=env('CLANG_INPUT'))
    args = parser.parse_args()
    args.workloads = re.split(r'[,\s]+', args.workloads.strip())
    if len(set(args.workloads)) != len(args.workloads) or not set(args.workloads) <= MATRIX.keys():
        parser.error('WORKLOADS must be distinct names from: ' + ', '.join(MATRIX))
    if args.blocks is None and args.docker:
        args.blocks = 5
    if args.cpu is None:
        args.cpu = min(os.sched_getaffinity(0)) if args.docker and hasattr(os, 'sched_getaffinity') else 8
    if args.jobs < 1 or args.cpu < 0 or (args.blocks is not None and args.blocks < 1):
        parser.error('need JOBS and BLOCKS > 0 and CPU >= 0')
    args.full = args.full or flag('FULL', not args.docker)
    args.no_perf = args.no_perf or flag('NO_PERF', args.docker)
    if args.list:
        print(*args.workloads, sep='\n')
        sys.exit(0)
    if args.docker and args.stage == 'profile':
        parser.error('Docker uses immutable pre-collected profiles')
    p3 = Path(env('P3', SCRIPTS.parent)).resolve()
    bench = Path(env('BENCH', Path.home() / 'bench'))
    args.wl = Path(env('WL', p3 / 'workloads')).resolve()
    if not args.res:
        args.res = Path(tempfile.mkdtemp(prefix='bolt-repro-')) if args.docker else p3 / 'results'
    args.res = args.res.resolve()
    args.prof = (args.prof or (p3 / 'profiles' if args.docker else args.res / 'data')).resolve()
    args.opt_res = args.opt_res.resolve() if args.opt_res and args.stage == 'bench' else args.res
    args.inputs = {'sqlite3': p3 / 'benchmarks/sqlite_bench.sql', 'lua': p3 / 'benchmarks/lua_bench.lua',
                   'zstd': args.corpus or bench / 'corpus.bin',
                   'clang': args.clang_input or bench / 'sqlite-amalgamation-3450300/sqlite3.c'}
    if 'clang' in args.workloads and args.stage != 'optimize':
        if not args.resource_dir:
            resource = subprocess.check_output([env('CLANG', 'clang'), '-print-resource-dir'], text=True).strip()
            args.resource_dir = Path(resource)
        args.resource_dir = args.resource_dir.resolve()
        if not (args.resource_dir / 'include').is_dir():
            parser.error(f'invalid CLANG_RES_DIR: {args.resource_dir}')
    return args


def fresh(path):
    if path.exists() or path.is_symlink():
        raise FileExistsError(f'refusing to overwrite {path}; choose a new RES/PROF')


def write_json(path, obj):
    with path.open('x') as f:
        json.dump(obj, f, indent=2)
        f.write('\n')


def run_logged(cmd, path, discard_stdout=False):
    print(f'+ {cmd} -> {path}', flush=True)
    with path.open('x') as f:
        subprocess.run(cmd, stdout=subprocess.DEVNULL if discard_stdout else f, stderr=f, check=True)


class Workload:
    def __init__(self, args, name):
        blocks, self.hz, configs, self.template = MATRIX[name]
        self.name = name
        self.blocks = args.blocks or blocks
        self.configs = configs if args.full else MINIMAL
        self.binary = args.wl / ('clang-relocs' if name == 'clang' else name)
        if not self.binary.is_file() or not os.access(self.binary, os.X_OK):
            raise FileNotFoundError(f'missing executable: {self.binary}')
        self.profile = args.prof / f'{name}.fdata'
        self.metadata = args.prof / f'{name}.profile.json'
        self.input = args.inputs[name].resolve() if name in args.inputs else None
        if self.input and (not self.input.is_file() or not self.input.stat().st_size):
            raise FileNotFoundError(f'missing or empty workload input: {self.input}')
        # Fingerprint contents and the relocatable recipe, not absolute paths:
        # the same binary, scripts and corpus are staged under /opt in Docker.
        self.identity = dict(workload=name, binary_sha256=sha256(self.binary),
                             input_sha256=sha256(self.input) if self.input else None,
                             argv_template=self.template)
        if args.stage != 'profile':
            profile = json.loads(self.metadata.read_text())
            self.identity['fdata_sha256'] = sha256(self.profile)
            if profile['identity'] != self.identity:
                raise ValueError(f'{name}: stale or mismatched profile; recollect in a new PROF')

    def argv(self, args, output):
        return [arg.format(input=self.input, resource=args.resource_dir, output=output)
                for arg in self.template]

    def collect(self, args):
        pdata = args.prof / f'{self.name}.perf.data'
        output = args.prof / f'{self.name}.profile.zst'
        for target in (pdata, self.profile, self.metadata, output):
            fresh(target)
        argv = [str(self.binary), *self.argv(args, output)]
        record = ['perf', 'record', '-e', 'cycles:u', '-j', 'any,u', '-F', str(self.hz),
                  '-o', str(pdata), '--', 'taskset', '-c', str(args.cpu), *argv]
        run_logged(record, args.res / f'logs/perf_record_{self.name}.log', discard_stdout=True)
        if not pdata.stat().st_size or (self.name == 'zstd' and not output.stat().st_size):
            raise ValueError(f'{self.name}: empty perf data or zstd output')
        convert = [args.perf2bolt, '-p', str(pdata), '-o', str(self.profile), str(self.binary)]
        run_logged(convert, args.res / f'logs/perf2bolt_{self.name}.log')
        # Require a positive LBR branch record, not merely a non-empty header.
        with self.profile.open('rb') as f:
            if not any(re.match(rb'^[01] .+ [01] .+ \d+ [1-9]\d*\s*$', line) for line in f):
                raise ValueError(f'{self.profile}: no positive branch counts')
        self.identity['fdata_sha256'] = sha256(self.profile)
        # Publish the manifest only after both processes and validation succeed.
        write_json(self.metadata, dict(identity=self.identity, record=record, convert=convert))

    def optimized(self, args, config):
        return args.opt_res / 'bin' / f'{self.name}.{config}'

    def optimize(self, args, overhead, checks):
        for config in self.configs:
            out = self.optimized(args, config)
            fresh(out)
            log = args.res / f'logs/bolt_{self.name}_{config}.log'
            cmd = [args.bolt, str(self.binary), '--data', str(self.profile), '-o', str(out),
                   f'--thread-count={args.jobs}', *BASE_FLAGS, *FLAGS[config]]
            start = time.monotonic()
            run_logged(cmd, log)
            elapsed = time.monotonic() - start
            overhead.writerow([self.name, config, f'{elapsed:.3f}', out.stat().st_size])
            text = log.read_text(errors='replace')
            if not re.search(r'BOLT-INFO: [1-9]\d* out of \d+ functions .*have non-empty execution profile', text):
                raise ValueError(f'{log}: no profiled functions')
            snapshot = inspect_elf(out)
            if not snapshot['hot_bytes'] or snapshot['hot_bytes'] < 0:
                raise ValueError(f'{out}: missing/invalid __hot_start and __hot_end')
            if config == 'bolt-default':
                base = snapshot
                continue
            row = compare(base, snapshot, log)
            row.update(workload=self.name, config=config, profile=self.identity)
            checks.append(row)
            print(f"{self.name}/{config}: {row['gate']}; emitted hot span "
                  f"{row['base_hot_bytes']} -> {row['hot_bytes']} B ({row['hot_delta_pct']:+.3f}%); "
                  f"ELF check passed={row['passed']}", flush=True)

    def benchmark(self, args, checks):
        # A separate PHASE=5 must not benchmark binaries left over from another
        # profile, a failed optimization, or an edited output after the ELF check.
        output = args.res / 'configs/zstd.output.zst'
        argv = self.argv(args, output)
        cfg = {'no-bolt': [str(self.binary), *argv]}
        rows = {row['config']: row for row in checks if row['workload'] == self.name}
        for config in self.configs:
            path = self.optimized(args, config)
            baseline = config == 'bolt-default'
            row = rows['color-hybrid' if baseline else config]
            snapshot = row['baseline' if baseline else 'candidate']
            if not row['passed'] or row['profile'] != self.identity or sha256(path) != snapshot['binary_sha256']:
                raise ValueError(f'{path}: invalid or stale optimization results')
            cfg[config] = [str(path), *argv]
        cfg_path = args.res / 'configs' / f'{self.name}.json'
        for suffix in ('_rounds.csv', '_summary.json'):
            fresh(args.res / (self.name + suffix))
        write_json(cfg_path, cfg)
        cmd = [sys.executable, '-u', str(SCRIPTS / 'run_bench.py'), '--name', self.name,
               '--configs', str(cfg_path), '--out-dir', str(args.res),
               '--blocks', str(self.blocks), '--cpu', str(args.cpu)]
        if args.no_perf:
            cmd.append('--no-perf')
        if self.name == 'zstd':
            fresh(output)
            cmd.extend(['--check-file', str(output)])
        label = self.name if self.name.startswith('bench_') else 'bench_' + self.name
        log = args.res / 'logs' / f'{label}.out'
        run_logged(cmd, log)
        print(log.read_text(), flush=True)


def optimize(args, workloads):
    (args.res / 'bin').mkdir(exist_ok=True)
    checks = []
    with (args.res / 'bolt_overhead.csv').open('x', newline='') as f:
        writer = csv.writer(f)
        writer.writerow(['workload', 'config', 'bolt_time_s', 'binary_bytes'])
        for workload in workloads:
            workload.optimize(args, writer, checks)
            f.flush()
    write_json(args.res / 'elf_checks.json', checks)
    columns = ['workload', 'config'] + [key for key in checks[0]
                                       if key not in ('baseline', 'candidate', 'profile', 'workload', 'config')]
    with (args.res / 'elf_checks.csv').open('x', newline='') as f:
        writer = csv.DictWriter(f, columns, extrasaction='ignore')
        writer.writeheader()
        writer.writerows(checks)
    if not all(row['passed'] for row in checks):
        raise ValueError(f'ELF equality assertion failed; see {args.res / "elf_checks.json"}')


def main():
    os.environ['LC_ALL'] = 'C'
    args = options()
    print(f'=== {args.stage}: WL={args.wl} PROF={args.prof} RES={args.res} OPT_RES={args.opt_res} ===', flush=True)
    (args.res / 'logs').mkdir(parents=True, exist_ok=True)
    done = args.res / 'ALL_EXPERIMENTS_DONE'
    fresh(done)
    workloads = [Workload(args, name) for name in args.workloads]
    if args.stage == 'profile':
        args.prof.mkdir(parents=True, exist_ok=True)
        for workload in workloads:
            workload.collect(args)
    if args.stage in ('all', 'optimize'):
        optimize(args, workloads)
    if args.stage in ('all', 'bench'):
        checks = json.loads((args.opt_res / 'elf_checks.json').read_text())
        (args.res / 'configs').mkdir(exist_ok=True)
        for workload in workloads:
            workload.benchmark(args, checks)
        with done.open('x') as f:
            print(time.strftime('%Y-%m-%dT%H:%M:%S%z'), *args.workloads, file=f)
    print(f'=== {args.stage} complete: {args.res} ===')


if __name__ == '__main__':
    main()
