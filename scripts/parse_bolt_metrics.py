#!/usr/bin/env python3
"""Parse BOLT --print-cache-metrics and cache-set coloring logs into CSV/JSON."""

import argparse
import csv
import json
import re
from pathlib import Path


def parse_log(path: Path) -> dict:
    txt = path.read_text(encoding="utf-8", errors="replace")
    rec = {"log": path.name}
    m = re.search(r"Expected i-TLB cache hit ratio:\s*([0-9.]+)%", txt)
    if m:
        rec["itlb_hit_pct"] = float(m.group(1))
    m = re.search(r"TSP score:\s*([0-9.]+)%", txt)
    if m:
        rec["tsp_score_pct"] = float(m.group(1))
    m = re.search(
        r"L1I set conflict \((\d+x\d+, \d+B)\): max-ways=(\d+), oversub-sets=(\d+)/(\d+), "
        r"heat-CoV=([0-9.]+), overflow-score=([0-9.]+)(?:, eff-ways=([0-9.]+))?",
        txt,
    )
    if m:
        rec["l1i_geom"] = m.group(1)
        rec["l1i_max_ways"] = int(m.group(2))
        rec["l1i_oversub_sets"] = int(m.group(3))
        rec["l1i_total_sets"] = int(m.group(4))
        rec["l1i_heat_cov"] = float(m.group(5))
        rec["l1i_overflow_score"] = float(m.group(6))
        if m.group(7):
            rec["l1i_eff_ways"] = float(m.group(7))
    m = re.search(
        r"DSB set conflict \((\d+x\d+, \d+B)\): max-ways=(\d+), oversub-sets=(\d+)/(\d+), "
        r"overflow-score=([0-9.]+)(?:, eff-ways=([0-9.]+))?(?: \(proxy: (\d+) effective ways\))?",
        txt,
    )
    if m:
        rec["dsb_geom"] = m.group(1)
        rec["dsb_max_ways"] = int(m.group(2))
        rec["dsb_oversub_sets"] = int(m.group(3))
        rec["dsb_total_sets"] = int(m.group(4))
        rec["dsb_overflow_score"] = float(m.group(5))
        if m.group(6):
            rec["dsb_eff_ways"] = float(m.group(6))
        if m.group(7):
            rec["dsb_proxy_ways"] = int(m.group(7))
    m = re.search(
        r"Caller-callee set aliasing: L1I=([0-9.]+)% \(\d+/\d+\)(?:, DSB=([0-9.]+)% \(\d+/\d+\))?",
        txt,
    )
    if m:
        rec["call_l1i_alias_pct"] = float(m.group(1))
        if m.group(2):
            rec["call_dsb_alias_pct"] = float(m.group(2))
    m = re.search(r"BOLT-INFO: cache-set coloring: (.+)", txt)
    if m:
        rec["coloring_summary"] = m.group(1).strip()
    return rec


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--logs-dir", required=True)
    ap.add_argument("--out-json", required=True)
    ap.add_argument("--out-csv", required=True)
    args = ap.parse_args()

    logs_dir = Path(args.logs_dir)
    rows = []
    for p in sorted(logs_dir.glob("bolt_*.log")):
        stem = p.stem[len("bolt_"):]
        parts = stem.rsplit("_", 1)
        rec = parse_log(p)
        if len(parts) == 2:
            rec["workload"], rec["config"] = parts
        rows.append(rec)

    Path(args.out_json).write_text(json.dumps(rows, indent=2), encoding="utf-8")
    keys = [
        "workload", "config", "itlb_hit_pct", "tsp_score_pct",
        "l1i_geom", "l1i_max_ways", "l1i_eff_ways", "l1i_oversub_sets", "l1i_heat_cov", "l1i_overflow_score",
        "dsb_geom", "dsb_max_ways", "dsb_eff_ways", "dsb_oversub_sets", "dsb_overflow_score",
        "call_l1i_alias_pct", "call_dsb_alias_pct", "coloring_summary",
    ]
    with open(args.out_csv, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=keys, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    print(f"Parsed {len(rows)} BOLT logs -> {args.out_csv}")


if __name__ == "__main__":
    main()
