#!/usr/bin/env python3
"""Generate publication-grade SVG figures from BOLT CacheSetColoring experiment JSONs.
Pure Python standard library (zero external dependencies).
"""

import argparse
import json
import math
from pathlib import Path
from xml.sax.saxutils import escape

FONT = "PingFang SC, Hiragino Sans GB, Helvetica Neue, Arial, sans-serif"


def svg_header(w, h, title=""):
    return [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{w}" height="{h}" viewBox="0 0 {w} {h}">',
        f'<rect width="{w}" height="{h}" fill="#ffffff"/>',
        f'<style>text {{ font-family: {FONT}; fill: #1f2937; }} .title {{ font-size: 16px; font-weight: 700; }} '
        f'.subtitle {{ font-size: 11.5px; fill: #4b5563; }} .axis {{ font-size: 11px; fill: #374151; }} '
        f'.label {{ font-size: 11px; font-weight: 600; }} .small {{ font-size: 10px; fill: #4b5563; }}</style>',
    ]


def load_summaries(res_dir: Path):
    data = {}
    for p in sorted(res_dir.glob("*_summary.json")):
        with open(p) as f:
            d = json.load(f)
        if d.get("baseline", "bolt-default") != "bolt-default":
            raise ValueError(f"{p}: charts require bolt-default as the baseline")
        data[d["workload"]] = d
    return data


def number(value):
    if type(value) in (float, int) and math.isfinite(value):
        return value
    return None


def unavailable(out_path, title):
    # Overwrite a previous plot rather than leaving stale PMU results behind.
    out = svg_header(920, 105)
    out.append(f'<text x="30" y="35" class="title">{escape(title)}</text>')
    out.append('<text x="30" y="70" class="subtitle">N/A: no matching measurements available.</text>')
    out.append('</svg>')
    out_path.write_text("\n".join(out), encoding="utf-8")


def plot_fig1_overview(data: dict, out_path: Path):
    order = [
        ("bench_vm_dispatch", "VM Dispatcher (24-op)", True),
        ("bench_pipeline_conflict", "Pipeline (20-stage)", True),
        ("clang", "Clang Compiler", True),
        ("sqlite3", "SQLite3 Engine", True),
        ("lua", "Lua 5.4 VM", True),
        ("zstd", "Zstd", False),
        ("bench_compute_tight", "Compute Loop", False),
        ("bench_dram_chase", "DRAM Chase", False),
    ]
    rows = []
    for key, label, is_valid in order:
        if key not in data:
            continue
        cfg = data[key]["configs"].get("color-hybrid")
        if not cfg:
            continue
        cyc_red = number(cfg.get("cycles_reduction_vs_base_pct"))
        wall_red = number(cfg.get("wall_reduction_vs_base_pct"))
        ci = cfg.get("cycles_ci95_pct")
        if (cyc_red is None or not isinstance(ci, (tuple, list)) or len(ci) != 2
                or any(number(bound) is None for bound in ci) or ci[0] > ci[1]):
            ci = None
        rows.append((label, is_valid, cyc_red, ci, wall_red))

    if not rows:
        return unavailable(out_path, "Figure 1. Cycle and Wall-Time Reduction")

    w, row_h = 940, 44
    top, bot, left, right = 82, 54, 175, 135
    h = top + bot + len(rows) * row_h + 24
    values = [v for _, _, cyc, ci, wall in rows for v in (cyc, wall, *(ci or ())) if v is not None]
    max_v = max(5.0, max(values, default=0.0) * 1.10)
    min_v = min(-2.0, min(values, default=0.0) - 1.0)
    span = max_v - min_v
    plot_w = w - left - right

    def x_of(v):
        return left + (v - min_v) / span * plot_w

    out = svg_header(w, h)
    out.append(f'<text x="{left}" y="28" class="title">Figure 1. Cycle &amp; Wall-Time Reduction: color-hybrid vs. bolt-default</text>')
    out.append(f'<text x="{left}" y="48" class="subtitle">Whiskers: 95% bootstrap CI for cycles where available. Dashed line: −1% non-inferiority margin. N/A: unavailable.</text>')

    # Legend
    out.append(f'<rect x="{left}" y="58" width="12" height="10" fill="#2563eb" rx="2"/>')
    out.append(f'<text x="{left+17}" y="67" class="small">Target (cycles:u)</text>')
    out.append(f'<rect x="{left+170}" y="58" width="12" height="10" fill="#93c5fd" rx="2"/>')
    out.append(f'<text x="{left+187}" y="67" class="small">Target (wall time)</text>')
    out.append(f'<rect x="{left+340}" y="58" width="12" height="10" fill="#6b7280" rx="2"/>')
    out.append(f'<text x="{left+357}" y="67" class="small">Negative control (cycles / wall time)</text>')

    # Grid lines
    step = 2.0 if span <= 15 else (5.0 if span <= 40 else 10.0 * math.ceil(span / 100))
    gv = math.floor(min_v / step) * step
    while gv <= max_v + 1e-6:
        gx = x_of(gv)
        if left <= gx <= w - right:
            col = "#374151" if abs(gv) < 1e-6 else "#e5e7eb"
            sw = "1.4" if abs(gv) < 1e-6 else "1"
            out.append(f'<line x1="{gx:.1f}" y1="{top-4}" x2="{gx:.1f}" y2="{h-bot+4}" stroke="{col}" stroke-width="{sw}"/>')
            out.append(f'<text x="{gx:.1f}" y="{h-bot+20}" text-anchor="middle" class="axis">{gv:+.0f}%</text>')
        gv += step

    x0 = x_of(0.0)
    margin_x = x_of(-1.0)
    out.append(f'<line x1="{margin_x:.1f}" y1="{top-4}" x2="{margin_x:.1f}" y2="{h-bot+4}" stroke="#b45309" stroke-dasharray="4,3"/>')
    y = top + 6
    prev_valid = True
    for label, is_valid, cyc_red, ci, wall_red in rows:
        if prev_valid and not is_valid:
            out.append(f'<line x1="20" y1="{y-6}" x2="{w-20}" y2="{y-6}" stroke="#d1d5db" stroke-dasharray="5,4"/>')
            y += 10
        prev_valid = is_valid

        out.append(f'<text x="{left-10}" y="{y+16}" text-anchor="end" class="label">{escape(label)}</text>')

        for metric, value, offset, height, color in [
            ("cycles", cyc_red, 2, 13, "#2563eb" if is_valid else "#6b7280"),
            ("wall", wall_red, 17, 10, "#93c5fd" if is_valid else "#d1d5db"),
        ]:
            text = "N/A" if value is None else f"{value:+.2f}%"
            out.append(f'<text x="{w-right+10}" y="{y+offset+10}" class="small">{metric}: {text}</text>')
            if value is not None:
                bx1, bx2 = sorted([x0, x_of(value)])
                out.append(f'<rect x="{bx1:.1f}" y="{y+offset}" width="{bx2-bx1:.2f}" height="{height}" fill="{color}" rx="2"/>')
        if ci is not None:
            cx1, cx2 = map(x_of, ci)
            cy = y + 8.5
            out.append(f'<line x1="{cx1:.1f}" y1="{cy:.1f}" x2="{cx2:.1f}" y2="{cy:.1f}" stroke="#111827" stroke-width="1.3"/>')
            for x in (cx1, cx2):
                out.append(f'<line x1="{x:.1f}" y1="{cy-3:.1f}" x2="{x:.1f}" y2="{cy+3:.1f}" stroke="#111827" stroke-width="1.3"/>')
        y += row_h

    out.append(f'<text x="{left + plot_w/2:.1f}" y="{h-12}" text-anchor="middle" class="axis">Reduction vs. BOLT Default (%) — Higher is Better</text>')
    out.append("</svg>")
    out_path.write_text("\n".join(out), encoding="utf-8")


def plot_fig2_pmu(data: dict, out_path: Path):
    order = [
        ("bench_vm_dispatch", "VM Dispatch"),
        ("bench_pipeline_conflict", "Pipeline"),
        ("clang", "Clang"),
        ("sqlite3", "SQLite3"),
        ("lua", "Lua 5.4"),
        ("zstd", "Zstd"),
        ("bench_compute_tight", "Compute"),
        ("bench_dram_chase", "DRAM Chase"),
    ]
    metrics = [
        ("L1-icache-load-misses:u_change_pct", "L1I Misses", "#059669"),
        ("idq.mite_uops:u_change_pct", "MITE uops", "#0284c7"),
        ("iTLB-load-misses:u_change_pct", "i-TLB Misses", "#d97706"),
    ]
    items = []
    for key, label in order:
        if key not in data:
            continue
        cfg = data[key]["configs"].get("color-hybrid", {})
        vals = [number(cfg.get(m[0])) for m in metrics]
        items.append((label, vals))
    all_v = [v for _, vs in items for v in vs if v is not None]
    if not all_v:
        return unavailable(out_path, "Figure 2. Hardware PMU Frontend Counter Change")

    w, h = 920, 390
    left, right, top, bot = 75, 30, 76, 65
    plot_w, plot_h = w - left - right, h - top - bot
    ymin = min(-10.0, min(all_v) * 1.18)
    ymax = max(10.0, max(all_v) * 1.25)
    span = ymax - ymin

    def y_of(v):
        return top + (ymax - v) / span * plot_h

    out = svg_header(w, h)
    out.append(f'<text x="{left}" y="28" class="title">Figure 2. Hardware PMU Frontend Counter Change (color-hybrid vs. bolt-default)</text>')
    out.append(f'<text x="{left}" y="47" class="subtitle">Negative = lower event count. MITE counts delivered uops, not cache misses. N/A: unavailable or undefined change.</text>')

    lx = left
    for _, mlabel, col in metrics:
        out.append(f'<rect x="{lx}" y="56" width="11" height="10" fill="{col}" rx="2"/>')
        out.append(f'<text x="{lx+15}" y="65" class="small">{escape(mlabel)}</text>')
        lx += 180

    step = 10.0 if span <= 60 else 20.0 * math.ceil(span / 200)
    gv = math.floor(ymin / step) * step
    while gv <= ymax + 1e-6:
        gy = y_of(gv)
        if top - 2 <= gy <= h - bot + 2:
            col = "#374151" if abs(gv) < 1e-6 else "#e5e7eb"
            out.append(f'<line x1="{left}" y1="{gy:.1f}" x2="{w-right}" y2="{gy:.1f}" stroke="{col}"/>')
            out.append(f'<text x="{left-8}" y="{gy+4:.1f}" text-anchor="end" class="axis">{gv:+.0f}%</text>')
        gv += step

    y0 = y_of(0.0)
    gw = plot_w / len(items)
    bw = min(30.0, (gw - 24.0) / len(metrics))
    for gi, (label, vals) in enumerate(items):
        gx = left + gi * gw + (gw - len(metrics) * bw) / 2.0
        for mi, val in enumerate(vals):
            bx = gx + mi * bw
            if val is None:
                out.append(f'<text x="{bx + (bw-3)/2:.1f}" y="{y0-4:.1f}" text-anchor="middle" class="small">N/A</text>')
                continue
            by1, by2 = sorted([y0, y_of(val)])
            out.append(f'<rect x="{bx:.1f}" y="{by1:.1f}" width="{bw-3:.1f}" height="{by2-by1:.2f}" fill="{metrics[mi][2]}" rx="2"/>')
            if abs(val) >= 3.0 or val == 0:
                ty = by1 - 4 if val >= 0 else by2 + 11
                out.append(f'<text x="{bx + (bw-3)/2:.1f}" y="{ty:.1f}" text-anchor="middle" style="font-size:9px;fill:#374151">{val:+.0f}%</text>')
        out.append(f'<text x="{left + (gi+0.5)*gw:.1f}" y="{h-bot+22}" text-anchor="middle" class="label">{escape(label)}</text>')

    out.append(f'<text x="20" y="{top + plot_h/2:.1f}" transform="rotate(-90 20 {top + plot_h/2:.1f})" text-anchor="middle" class="axis">Relative Change (%)</text>')
    out.append("</svg>")
    out_path.write_text("\n".join(out), encoding="utf-8")


def plot_fig3_ablation(data: dict, out_path: Path):
    workloads = [
        ("bench_vm_dispatch", "VM Dispatch"),
        ("bench_pipeline_conflict", "Pipeline"),
        ("clang", "Clang"),
        ("sqlite3", "SQLite3"),
        ("lua", "Lua 5.4"),
    ]
    cfgs = [
        ("color-swap", "Swap Only", "#64748b"),
        ("color-pad", "Pad Only", "#0ea5e9"),
        ("color-nodsb", "Hybrid (L1I-Only)", "#f59e0b"),
        ("color-hybrid", "Full Hybrid (L1I+DSB)", "#1d4ed8"),
    ]
    items = []
    for key, label in workloads:
        if key not in data:
            continue
        vals = []
        for ck, _, _ in cfgs:
            e = data[key]["configs"].get(ck, {})
            vals.append(number(e.get("cycles_reduction_vs_base_pct")))
        items.append((label, vals))
    all_v = [v for _, vs in items for v in vs if v is not None]
    if not all_v:
        return unavailable(out_path, "Figure 3. Ablation Study: Cycle Reduction")

    w, h = 960, 380
    left, right, top, bot = 75, 30, 76, 62
    plot_w, plot_h = w - left - right, h - top - bot
    ymin = min(-3.0, min(all_v) - 1.5)
    ymax = max(5.0, max(all_v) * 1.18)
    span = ymax - ymin

    def y_of(v):
        return top + (ymax - v) / span * plot_h

    out = svg_header(w, h)
    out.append(f'<text x="{left}" y="28" class="title">Figure 3. Ablation Study: Cycle Reduction Across Mitigation Modes (%)</text>')
    out.append(f'<text x="{left}" y="47" class="subtitle">Positive = fewer user-space cycles than bolt-default. N/A: configuration or cycles measurement unavailable.</text>')

    lx = left
    for _, clabel, col in cfgs:
        out.append(f'<rect x="{lx}" y="56" width="11" height="10" fill="{col}" rx="2"/>')
        out.append(f'<text x="{lx+15}" y="65" class="small">{escape(clabel)}</text>')
        lx += 190

    step = 2.0 if span <= 15 else (5.0 if span <= 40 else 10.0 * math.ceil(span / 100))
    gv = math.floor(ymin / step) * step
    while gv <= ymax + 1e-6:
        gy = y_of(gv)
        if top - 2 <= gy <= h - bot + 2:
            col = "#374151" if abs(gv) < 1e-6 else "#e5e7eb"
            out.append(f'<line x1="{left}" y1="{gy:.1f}" x2="{w-right}" y2="{gy:.1f}" stroke="{col}"/>')
            out.append(f'<text x="{left-8}" y="{gy+4:.1f}" text-anchor="end" class="axis">{gv:+.0f}%</text>')
        gv += step

    y0 = y_of(0.0)
    gw = plot_w / len(items)
    bw = min(34.0, (gw - 24.0) / len(cfgs))
    for gi, (label, vals) in enumerate(items):
        gx = left + gi * gw + (gw - len(cfgs) * bw) / 2.0
        for ci, val in enumerate(vals):
            bx = gx + ci * bw
            if val is None:
                out.append(f'<text x="{bx + (bw-3)/2:.1f}" y="{y0-4:.1f}" text-anchor="middle" class="small">N/A</text>')
                continue
            by1, by2 = sorted([y0, y_of(val)])
            out.append(f'<rect x="{bx:.1f}" y="{by1:.1f}" width="{bw-3:.1f}" height="{by2-by1:.2f}" fill="{cfgs[ci][2]}" rx="2"/>')
            ty = by1 - 4 if val >= 0 else by2 + 11
            out.append(f'<text x="{bx + (bw-3)/2:.1f}" y="{ty:.1f}" text-anchor="middle" style="font-size:8.8px;fill:#374151">{val:+.1f}%</text>')
        out.append(f'<text x="{left + (gi+0.5)*gw:.1f}" y="{h-bot+22}" text-anchor="middle" class="label">{escape(label)}</text>')

    out.append(f'<text x="20" y="{top + plot_h/2:.1f}" transform="rotate(-90 20 {top + plot_h/2:.1f})" text-anchor="middle" class="axis">Cycle Reduction vs. BOLT Default (%)</text>')
    out.append("</svg>")
    out_path.write_text("\n".join(out), encoding="utf-8")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--results-dir", required=True)
    ap.add_argument("--out-dir", required=True)
    args = ap.parse_args()
    res_dir = Path(args.results_dir)
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    data = load_summaries(res_dir)
    if not data:
        ap.error(f"No workload summaries in {res_dir}")
    plot_fig1_overview(data, out_dir / "fig1_speedup_overview.svg")
    plot_fig2_pmu(data, out_dir / "fig2_pmu_frontend_breakdown.svg")
    plot_fig3_ablation(data, out_dir / "fig3_ablation_study.svg")
    print(f"Generated SVG figures in {out_dir}")


if __name__ == "__main__":
    main()
