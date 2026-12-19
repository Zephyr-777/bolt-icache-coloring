#!/usr/bin/env python3
"""Pinned randomized-block benchmarks with output checks and paired 95% CIs.

The point estimate is the reduction in medians, not the median of reductions.
Both configurations use the same resampled block IDs on each bootstrap draw.
A non-inferiority flag means the lower CI bound exceeds -1%; false means
non-inferiority was not established, not that regression was proved.
"""

import argparse
import csv
import hashlib
import json
import math
import os
import random
import statistics
import subprocess
import tempfile
import time
from contextlib import nullcontext
from pathlib import Path

# Require every event to report full activity on every measured run. Counter
# availability varies with CPU, SMT, kernel and other active perf clients.
DEFAULT_EVENTS = [
    "cycles:u",
    "instructions:u",
    "L1-icache-load-misses:u",
    "iTLB-load-misses:u",
    "idq.dsb_uops:u",
    "idq.mite_uops:u",
]
BOOTSTRAP_RESAMPLES = 10_000
NONINFERIORITY_MARGIN_PCT = 1.0


def parse_perf_csv(text: str, events=DEFAULT_EVENTS) -> tuple:
    """Parse `perf stat -x,` without accepting missing or scaled counters."""
    if not events or len(set(events)) != len(events):
        raise ValueError("perf needs a nonempty list of distinct events")
    # Some perf releases strip :u from the two legacy cache event names.
    aliases = {e: e for e in events}
    for event in ("L1-icache-load-misses:u", "iTLB-load-misses:u"):
        if event in events:
            aliases[event[:-2]] = event
    metrics = {}
    active = []
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        parts = [x.strip() for x in line.split(",")]
        if len(parts) < 3 or parts[2] not in aliases:
            continue
        event = aliases[parts[2]]
        if event in metrics:
            raise RuntimeError(f"Duplicate perf event: {event}")
        try:
            count = float(parts[0])
            running = float(parts[3])
            pct = float(parts[4].rstrip("%"))
        except (IndexError, ValueError) as exc:
            raise RuntimeError(f"Invalid or unavailable perf event {event}: {line}") from exc
        if not math.isfinite(count) or count < 0 or (event in ("cycles:u", "instructions:u") and count == 0):
            raise RuntimeError(f"Invalid count for {event}: {parts[0]}")
        if not math.isfinite(running) or running <= 0 or pct != 100.0:
            raise RuntimeError(f"Inactive or multiplexed perf event {event}: {line}")
        metrics[event] = count
        active.append(pct)
    missing = [e for e in events if e not in metrics]
    if missing:
        raise RuntimeError(f"Missing perf events: {', '.join(missing)}")
    return metrics, min(active)


def run_once(cmd: list, cpu: int, events: list, use_perf: bool, check_file: str = ""):
    output = Path(check_file) if check_file else None
    # Never hash or delete a pre-existing user file. Only consume scratch files
    # created by this invocation; every subsequent invocation must recreate it.
    if output and (output.exists() or output.is_symlink()):
        raise RuntimeError(f"--check-file must be a fresh scratch path: {output}")
    pinned = ["taskset", "-c", str(cpu)] + cmd
    pmu, min_active = {}, None
    with tempfile.TemporaryDirectory() if use_perf else nullcontext() as tmp:
        full_cmd = pinned
        if use_perf:
            # Isolate perf output from arbitrary diagnostics on workload stderr.
            stats = Path(tmp) / "perf.csv"
            full_cmd = ["perf", "stat", "--no-big-num", "-x,", "-o", str(stats),
                        "-e", ",".join(events), "--"] + pinned
        env = dict(os.environ, LC_ALL="C")
        t0 = time.perf_counter()
        proc = subprocess.run(full_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
        wall_ms = (time.perf_counter() - t0) * 1000.0
        if proc.returncode != 0:
            raise RuntimeError(
                f"Command failed (rc={proc.returncode}): {' '.join(full_cmd)}\n"
                f"stderr:\n{proc.stderr.decode('utf-8', errors='replace')[:2000]}"
            )
        if use_perf:
            if not stats.is_file():
                raise RuntimeError("perf stat did not produce its event report")
            pmu, min_active = parse_perf_csv(stats.read_text(encoding="utf-8"), events)

    if output:
        if output.is_symlink() or not output.is_file() or output.stat().st_size == 0:
            raise RuntimeError(f"Missing, empty or invalid output file: {output}")
        h = hashlib.sha256()
        with output.open("rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        digest = h.hexdigest()
        output.unlink()
    else:
        if not proc.stdout:
            raise RuntimeError("Empty stdout; use --check-file for file-producing commands")
        digest = hashlib.sha256(proc.stdout).hexdigest()
    return wall_ms, digest, pmu, min_active


def reduction_pct(base, opt):
    return (base - opt) / base * 100.0


def bootstrap_speedup_ci(base_vals, opt_vals, n_boot=BOOTSTRAP_RESAMPLES, seed=42):
    """Paired percentile interval; both sequences must be in the same block order."""
    n = len(base_vals)
    if not n or n != len(opt_vals) or n_boot < 2:
        raise ValueError("Need equal nonempty paired samples and at least two resamples")
    if any(not math.isfinite(v) or v <= 0 for series in (base_vals, opt_vals) for v in series):
        raise ValueError("Paired timings and cycles must be finite and positive")
    if n == 1:
        return None  # A single block cannot estimate sampling uncertainty.
    rng = random.Random(seed)
    reductions = []
    for _ in range(n_boot):
        ids = [rng.randrange(n) for _ in range(n)]
        mb = statistics.median(base_vals[i] for i in ids)
        mo = statistics.median(opt_vals[i] for i in ids)
        reductions.append(reduction_pct(mb, mo))
    bounds = statistics.quantiles(reductions, n=40, method="inclusive")
    return bounds[0], bounds[-1]


def summarize_rows(rows, cfg_names, blocks, events, seed):
    """Summarize a complete grid of in-memory rows or csv.DictReader records."""
    if blocks < 1 or not cfg_names:
        raise ValueError("Expected nonempty configurations and blocks")
    by_cfg = {name: {} for name in cfg_names}
    activity = []
    for row in rows:
        name, block = row["config"], row["block"]
        if isinstance(block, str):
            block = int(block)
        if name not in by_cfg or block not in range(blocks) or block in by_cfg[name]:
            raise ValueError(f"Unexpected or duplicate sample: {name}, block {block}")
        if events:
            pct = float(row["pmu_min_active_pct"])
            if pct != 100.0:
                raise ValueError(f"Invalid PMU activity for {name}, block {block}: {pct}")
            activity.append(pct)
        by_cfg[name][block] = row
    baseline = "bolt-default" if "bolt-default" in by_cfg else cfg_names[0]
    summary = {
        "baseline": baseline,
        "blocks": blocks,
        "pmu_min_active_pct": min(activity, default=None),
        "perf_events": events,
        "bootstrap": {
            "method": "paired block percentile",
            "statistic": "100 * (median(base) - median(config)) / median(base)",
            "resamples": BOOTSTRAP_RESAMPLES,
            "confidence": 0.95,
            "seed": seed,
        },
        "noninferiority_margin_pct": NONINFERIORITY_MARGIN_PCT,
        "configs": {},
    }
    series = {}
    for name, samples in by_cfg.items():
        if len(samples) != blocks:
            raise ValueError(f"Incomplete blocks for {name}: expected {blocks}, got {len(samples)}")
        values = {
            key: [float(samples[b][key]) for b in range(blocks)] for key in ["wall_ms", *events]
        }
        for key, samples_for_key in values.items():
            positive = key in ("wall_ms", "cycles:u", "instructions:u")
            if any(not math.isfinite(v) or v < 0 or (positive and v == 0) for v in samples_for_key):
                raise ValueError(f"Invalid {key} sample for {name}")
        series[name] = values
        entry = {key + "_median": statistics.median(vs) for key, vs in values.items()}
        wall = values["wall_ms"]
        entry["wall_ms_mean"] = statistics.mean(wall)
        entry["wall_ms_stdev"] = statistics.stdev(wall) if len(wall) > 1 else None
        if events:
            insns = entry["instructions:u_median"]
            entry["ipc"] = insns / entry["cycles:u_median"]
            entry["l1i_mpki"] = 1000.0 * entry["L1-icache-load-misses:u_median"] / insns
            # Two-source delivery share, not a cache hit rate. MITE counts uops.
            dsb = entry["idq.dsb_uops:u_median"]
            total = dsb + entry["idq.mite_uops:u_median"]
            entry["dsb_share_pct"] = 100.0 * dsb / total if total > 0 else None
        summary["configs"][name] = entry

    base = summary["configs"][baseline]
    no_bolt = summary["configs"].get("no-bolt")
    metrics = {"wall": "wall_ms"}
    if events:
        metrics["cycles"] = "cycles:u"
    for name, entry in summary["configs"].items():
        for label, key in metrics.items():
            ci = bootstrap_speedup_ci(series[baseline][key], series[name][key], seed=seed)
            median = key + "_median"
            entry[label + "_reduction_vs_base_pct"] = reduction_pct(base[median], entry[median])
            entry[label + "_ci95_pct"] = ci
            entry[label + "_noninferior"] = ci[0] > -NONINFERIORITY_MARGIN_PCT if ci else None
            if no_bolt:
                entry[label + "_reduction_vs_nobolt_pct"] = reduction_pct(no_bolt[median], entry[median])
        for event in events:
            if event in ("cycles:u", "instructions:u"):
                continue
            key = event + "_median"
            if base[key] > 0:
                entry[event + "_change_pct"] = -reduction_pct(base[key], entry[key])
    return summary


def format_comparison(entry, label):
    ci = entry[label + "_ci95_pct"]
    reduction = entry[label + "_reduction_vs_base_pct"]
    if not ci:
        return f"{reduction:+.2f}% CI and NI unavailable (one block)"
    verdict = "met" if entry[label + "_noninferior"] else "not established"
    return f"{reduction:+.2f}% CI95[{ci[0]:+.2f},{ci[1]:+.2f}] NI={verdict}"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--name", required=True, help="Workload name")
    ap.add_argument("--configs", required=True, help="JSON file mapping config_name -> argv list")
    ap.add_argument("--out-dir", required=True, help="Output directory")
    ap.add_argument("--blocks", type=int, default=9, help="Number of randomized blocks")
    ap.add_argument("--warmup", type=int, default=1, help="Warmup iterations per config")
    ap.add_argument("--cpu", type=int, default=8, help="Pinned CPU core")
    ap.add_argument("--seed", type=int, default=20261215, help="RNG seed")
    ap.add_argument("--no-perf", action="store_true", help="Disable perf stat (wall time only)")
    ap.add_argument("--check-file", default="", help="Fresh scratch output path; hashed and removed each run")
    args = ap.parse_args()
    if args.blocks < 1 or args.warmup < 0 or args.cpu < 0:
        ap.error("--blocks must be positive; --warmup and --cpu must be non-negative")

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    with open(args.configs) as f:
        cfg_map = json.load(f)
    if not isinstance(cfg_map, dict) or not cfg_map:
        ap.error("--configs needs at least one configuration")
    for name, cmd in cfg_map.items():
        if not name or not isinstance(cmd, list) or not cmd or not all(isinstance(arg, str) for arg in cmd):
            ap.error(f"invalid argv for configuration {name!r}")
    cfg_names = list(cfg_map)
    use_perf = not args.no_perf
    events = DEFAULT_EVENTS if use_perf else []

    ref_digest = None
    print(f"[{args.name}] Warmup ({args.warmup}x) across {len(cfg_names)} configs...")
    for cname in cfg_names:
        for _ in range(args.warmup):
            _, digest, _, _ = run_once(cfg_map[cname], args.cpu, [], False, args.check_file)
            if ref_digest is None:
                ref_digest = digest
            elif digest != ref_digest:
                raise RuntimeError(f"Output mismatch during warmup for {cname}: {digest} != {ref_digest}")

    rng = random.Random(args.seed)
    rows = []
    print(f"[{args.name}] Running {args.blocks} randomized blocks on CPU {args.cpu}...")
    for blk in range(args.blocks):
        order = cfg_names[:]
        rng.shuffle(order)
        for pos, cname in enumerate(order):
            wall_ms, digest, pmu, min_active = run_once(cfg_map[cname], args.cpu, events, use_perf, args.check_file)
            if ref_digest is None:  # --warmup 0: first measured run sets the reference.
                ref_digest = digest
            elif digest != ref_digest:
                raise RuntimeError(f"Correctness failure! {cname} block {blk}: {digest} != {ref_digest}")
            rows.append({
                "workload": args.name,
                "block": blk,
                "pos": pos,
                "config": cname,
                "wall_ms": wall_ms,
                "pmu_min_active_pct": min_active,
                "sha256": digest,
                **pmu,
            })

    summary = summarize_rows(rows, cfg_names, args.blocks, events, args.seed)
    summary.update(workload=args.name, ref_sha256=ref_digest, cpu=args.cpu, warmup=args.warmup, seed=args.seed)
    csv_path = out_dir / f"{args.name}_rounds.csv"
    fieldnames = ["workload", "block", "pos", "config", "wall_ms", "pmu_min_active_pct", "sha256"] + events
    with open(csv_path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fieldnames)
        w.writeheader()
        w.writerows(rows)
    json_path = out_dir / f"{args.name}_summary.json"
    with open(json_path, "w") as f:
        json.dump(summary, f, indent=2, allow_nan=False)

    print(f"\n=== Summary: {args.name} (baseline={summary['baseline']}, sha256={ref_digest}) ===")
    print(f"Paired block bootstrap; non-inferiority (NI): lower 95% CI > -{NONINFERIORITY_MARGIN_PCT:g}%")
    for cname, e in summary["configs"].items():
        line = f"  {cname:22s}: wall={e['wall_ms_median']:.2f}ms ({format_comparison(e, 'wall')})"
        if use_perf:
            share = e["dsb_share_pct"]
            share_text = f"{share:.2f}%" if share is not None else "N/A"
            line += (
                f" | cyc={e['cycles:u_median']/1e6:.1f}M ({format_comparison(e, 'cycles')})"
                f" | L1I misses={e['L1-icache-load-misses:u_median']/1e6:.2f}M"
                f" | MITE uops={e['idq.mite_uops:u_median']/1e6:.1f}M"
                f" | DSB share (DSB/(DSB+MITE))={share_text}"
                f" | iTLB misses={e['iTLB-load-misses:u_median']/1e3:.1f}K"
            )
        print(line)


if __name__ == "__main__":
    main()
