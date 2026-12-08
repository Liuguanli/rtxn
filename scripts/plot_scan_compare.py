# /// script
# requires-python = ">=3.9,<3.14"
# dependencies = ["matplotlib==3.9.4"]
#
# [tool.uv]
# exclude-newer = "2026-11-01T00:00:00Z"
# ///
"""Plot check latency and AI-credit cost across baselines, rtxn, and active LLM scanning.

uv run --script scripts/plot_scan_compare.py
"""

from __future__ import annotations

import csv
import os
import types
from typing import Dict, List, Mapping, Tuple

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
from matplotlib.ticker import FixedLocator, FuncFormatter  # noqa: E402

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RESULTS = os.path.join(REPO, "results")
FIGURES = os.path.join(REPO, "figures")

# Okabe-Ito color-blind-safe palette
BLUE = "#0072B2"
SKY = "#56B4E9"
VERMILION = "#D55E00"
ORANGE = "#E69F00"
GREEN = "#009E73"
PURPLE = "#CC79A7"
SLATE = "#6B7280"
DARK = "#1F2937"

# Ordered top-to-bottom for Panels (b) & (c):
#   1. Missed cross-file staleness (fast, 0 credits, unsafe)
#   2. Commit-only detection (fast check, 0 scan credits, late/abort)
#   3. In-flight detection: rtxn (DB) vs. per-step LLM active scanning
ORDER: Tuple[str, ...] = (
    "coagent",
    "claim",
    "storm",
    "git",
    "mq",
    "occ",
    "ctr",
    "rtxn-sqlite",
    "rtxn-pg",
    "scan-claude-opus-5.5",
    "scan-gpt-6.2-sol",
    "scan-claude-haiku-4.5",
    "scan-gemini-4-carbon",
)


def _load_csv(name: str) -> List[Dict[str, str]]:
    path = os.path.join(RESULTS, name)
    with open(path, newline="", encoding="utf-8") as handle:
        return list(csv.DictReader(handle))


def _fmt_duration(ms: float) -> str:
    if ms < 1.0:
        return f"{ms:.2f} ms"
    if ms < 1000.0:
        return f"{ms:.0f} ms" if ms >= 10 else f"{ms:.1f} ms"
    return f"{ms / 1000.0:.1f} s"


def _time_tick_fmt(val: float, _pos: int) -> str:
    if val < 1.0:
        return f"{val:g} ms"
    if val < 1000.0:
        return f"{int(val)} ms"
    return f"{val / 1000.0:g} s"


def main() -> int:
    steps_raw = _load_csv("scan_compare_steps.csv")
    summary_raw = _load_csv("scan_compare_summary.csv")
    by_id = {r["method_id"]: r for r in summary_raw}
    present_ids = [m for m in ORDER if m in by_id]

    plt.rcParams.update(
        {
            "font.family": "sans-serif",
            "font.sans-serif": ["DejaVu Sans", "Arial", "Helvetica"],
            "font.size": 8.6,
            "axes.titlesize": 9.6,
            "axes.titleweight": "bold",
            "axes.labelsize": 8.6,
            "xtick.labelsize": 7.8,
            "ytick.labelsize": 8.2,
            "axes.edgecolor": "#CBD5E1",
            "axes.linewidth": 0.8,
        }
    )

    fig = plt.figure(figsize=(14.4, 5.05), dpi=320)
    # 5-column GridSpec: wide spacer between (a) and (b), tight spacer between (b) and (c)
    gs = fig.add_gridspec(
        1,
        5,
        width_ratios=[1.22, 0.36, 1.32, 0.05, 1.12],
        wspace=0.0,
        left=0.052,
        right=0.985,
        top=0.835,
        bottom=0.135,
    )
    ax_step = fig.add_subplot(gs[0, 0])
    ax_lat = fig.add_subplot(gs[0, 2])
    ax_cost = fig.add_subplot(gs[0, 4], sharey=ax_lat)

    # ------------------------------------------------------------------
    # Panel (a): Cumulative check latency across Steps 1..5 (log scale)
    # ------------------------------------------------------------------
    step_map: Dict[str, List[Tuple[int, float]]] = {}
    for r in steps_raw:
        step_map.setdefault(r["method_id"], []).append((int(r["step"]), float(r["cum_ms_median"])))
    for v in step_map.values():
        v.sort(key=lambda x: x[0])

    line_styles: Mapping[str, Tuple[str, str, object, str, float, float]] = types.MappingProxyType(
        {
            "storm": ("STORM (in-mem, misses)", SLATE, (0, (2, 1.5)), "x", 1.15, 3.8),
            "git": ("Git / Merge queue (misses)", "#9CA3AF", (0, (4, 2)), "^", 1.15, 3.8),
            "occ": ("MVCC + OCC (aborts at step 5)", ORANGE, (0, (3, 1.5)), "s", 1.35, 3.8),
            "rtxn-sqlite": ("rtxn SQLite (catches step 4)", BLUE, "solid", "o", 2.2, 4.8),
            "rtxn-pg": ("rtxn PostgreSQL (catches step 4)", SKY, "solid", "D", 1.8, 4.2),
            "scan-gpt-6.2-sol": ("GPT-6.2 Sol scan", VERMILION, "solid", "o", 1.75, 4.2),
            "scan-claude-opus-5.5": ("Claude Opus 5.5 scan", PURPLE, "solid", "s", 1.75, 4.0),
            "scan-claude-haiku-4.5": (
                "Claude Haiku 4.5 scan",
                "#B45309",
                (0, (4, 1.5)),
                "^",
                1.6,
                4.2,
            ),
            "scan-gemini-4-carbon": (
                "Gemini 4 Carbon scan",
                "#DC2626",
                (0, (2, 1.2)),
                "v",
                1.6,
                4.2,
            ),
        }
    )

    ax_step.axvspan(3.42, 4.18, color="#FEF3C7", alpha=0.65, zorder=0)
    ax_step.axvline(3.5, color="#D97706", linestyle="--", linewidth=0.9, zorder=1)
    ax_step.text(
        3.53,
        0.13,
        "A updates\nCSV (S1->S2)",
        fontsize=7.1,
        color="#92400E",
        fontweight="bold",
        va="bottom",
    )

    for mid, (lbl, col, ls, mk, lw, ms) in line_styles.items():
        if mid not in step_map:
            continue
        xs = [p[0] for p in step_map[mid]]
        ys = [max(p[1], 0.05) for p in step_map[mid]]
        ax_step.plot(
            xs,
            ys,
            label=lbl,
            color=col,
            linestyle=ls,
            marker=mk,
            linewidth=lw,
            markersize=ms,
            zorder=5 if "rtxn" in mid else 4,
        )

    # Dynamic speedup bracket across all plotted scan-* series vs. rtxn-sqlite
    llm_totals = [step_map[m][-1][1] for m in step_map if m.startswith("scan-") and step_map[m]]
    if "rtxn-sqlite" in step_map and step_map["rtxn-sqlite"] and llm_totals:
        y_rtxn = step_map["rtxn-sqlite"][-1][1]
        y_min_llm = min(llm_totals)
        y_max_llm = max(llm_totals)
        ratio_min = y_min_llm / max(y_rtxn, 1.0)
        ratio_max = y_max_llm / max(y_rtxn, 1.0)
        ax_step.annotate(
            "",
            xy=(5.04, y_rtxn * 1.12),
            xytext=(5.04, y_min_llm * 0.90),
            arrowprops=dict(arrowstyle="<->", color=BLUE, lw=1.25),
        )
        ax_step.text(
            4.92,
            (y_rtxn * y_min_llm) ** 0.5,
            f"{ratio_min:,.0f}–{ratio_max:,.0f}× faster\n& 0 scan credits",
            fontsize=7.2,
            fontweight="bold",
            color=BLUE,
            ha="right",
            va="center",
            bbox=dict(boxstyle="round,pad=0.22", fc="white", ec=BLUE, lw=0.65, alpha=0.96),
        )

    ax_step.set_yscale("log")
    ax_step.set_xlim(0.82, 5.22)
    ax_step.set_ylim(0.08, 650_000)
    ax_step.set_xticks([1, 2, 3, 4, 5])
    ax_step.set_xticklabels(["Step 1", "Step 2", "Step 3", "Step 4\n(stale!)", "Step 5\n(commit)"])
    ax_step.yaxis.set_major_locator(FixedLocator([0.1, 1, 10, 100, 1000, 10000, 100000]))
    ax_step.yaxis.set_major_formatter(FuncFormatter(_time_tick_fmt))
    ax_step.grid(True, axis="y", linestyle=":", linewidth=0.55, color="#CBD5E1", alpha=0.85)
    ax_step.set_ylabel("Cumulative check time (log scale, lower is better)")
    ax_step.set_title("(a) Cumulative Overhead Over 5 Execution Steps", loc="left", pad=8)
    # Place legend inside the empty 0.3s-10s band on Steps 1-3 so every curve stays visible
    ax_step.legend(
        loc="center left",
        bbox_to_anchor=(0.015, 0.53),
        fontsize=6.45,
        frameon=True,
        facecolor="white",
        edgecolor="#CBD5E1",
        framealpha=0.96,
        handlelength=1.75,
        labelspacing=0.22,
    )

    # ------------------------------------------------------------------
    # Panels (b) & (c): Horizontal comparison across ALL 13 methods
    # ------------------------------------------------------------------
    y_positions = list(range(len(present_ids)))[::-1]  # top-to-bottom

    bar_colors: List[str] = []
    edge_colors: List[str] = []
    labels_y: List[str] = []
    latencies_ms: List[float] = []
    credits_val: List[float] = []
    tokens_val: List[int] = []
    badges: List[Tuple[str, str]] = []

    for mid in present_ids:
        row = by_id[mid]
        lbl = row["method_label"]
        outcome = row["outcome"]
        ms = max(float(row["total_5step_ms"]), 0.12)
        cr = float(row["total_5step_credits"])
        tk = int(float(row["total_5step_tokens"]))
        labels_y.append(lbl)
        latencies_ms.append(ms)
        credits_val.append(cr)
        tokens_val.append(tk)

        if outcome.startswith("missed"):
            bar_colors.append("#CBD5E1")
            edge_colors.append("#64748B")
            badges.append(("✗ Missed", "#B91C1C"))
        elif outcome == "commit-abort":
            bar_colors.append("#FDE68A")
            edge_colors.append("#D97706")
            badges.append(("! Abort @5", "#B45309"))
        elif outcome == "commit-late":
            bar_colors.append("#FEF08A")
            edge_colors.append("#CA8A04")
            badges.append(("△ Late @5", "#A16207"))
        elif mid.startswith("rtxn"):
            bar_colors.append(BLUE if "sqlite" in mid else SKY)
            edge_colors.append("#004E7C")
            badges.append(("✓ Step 4", "#047857"))
        else:
            bar_colors.append(VERMILION)
            edge_colors.append("#9A3412")
            badges.append(("✓ Step 4", "#047857"))

    # Highlight background band for rtxn rows across Panels (b) and (c)
    rtxn_ys = [y for y, m in zip(y_positions, present_ids) if m.startswith("rtxn")]
    if rtxn_ys:
        ylo, yhi = min(rtxn_ys) - 0.44, max(rtxn_ys) + 0.44
        for ax in (ax_lat, ax_cost):
            ax.axhspan(ylo, yhi, color="#E0F2FE", alpha=0.75, zorder=0)

    # Subtle group dividers (between Missed / Commit-only / In-flight)
    for split_after in ("mq", "ctr"):
        if split_after in present_ids:
            idx = present_ids.index(split_after)
            y_sep = y_positions[idx] - 0.5
            for ax in (ax_lat, ax_cost):
                ax.axhline(y_sep, color="#94A3B8", linestyle="--", linewidth=0.7, zorder=1)

    # Panel (b): Total 5-step latency (log scale starting at 0.05 ms baseline)
    base_ms = 0.05
    ax_lat.barh(
        y_positions,
        latencies_ms,
        height=0.66,
        color=bar_colors,
        edgecolor=edge_colors,
        linewidth=0.8,
        zorder=3,
    )
    ax_lat.set_xscale("log")
    ax_lat.set_xlim(base_ms, 180_000_000)
    ax_lat.set_ylim(-0.68, len(present_ids) - 0.15)
    ax_lat.xaxis.set_major_locator(FixedLocator([0.1, 1, 10, 100, 1000, 10000, 100000]))
    ax_lat.xaxis.set_major_formatter(FuncFormatter(_time_tick_fmt))
    ax_lat.grid(True, axis="x", linestyle=":", linewidth=0.55, color="#CBD5E1", alpha=0.85)
    ax_lat.set_yticks(y_positions)
    ax_lat.set_yticklabels(labels_y)
    for tick_lbl, mid in zip(ax_lat.get_yticklabels(), present_ids):
        if mid.startswith("rtxn"):
            tick_lbl.set_fontweight("bold")
            tick_lbl.set_color("#004E7C")

    for y, ms, (btxt, bcol) in zip(y_positions, latencies_ms, badges):
        ax_lat.text(
            ms * 1.22,
            y,
            f"{_fmt_duration(ms)}  [{btxt}]",
            va="center",
            ha="left",
            fontsize=7.15,
            color=bcol if "Missed" in btxt else DARK,
            fontweight="bold" if ("Step 4" in btxt and ms < 2000) else "normal",
        )

    ax_lat.set_xlabel("Total 5-step check latency (log scale, lower is better)")
    ax_lat.set_title("(b) 5-Step Check Time & Staleness Outcome", loc="left", pad=8)

    # Panel (c): Total 5-step AI-credit scan cost (linear scale starting at 0!)
    plt.setp(ax_cost.get_yticklabels(), visible=False)
    ax_cost.tick_params(axis="y", length=0)

    # Reference band: cost of the coding session itself (1.8-6.2 credits in fig1_runs.csv)
    ax_cost.axvspan(1.8, 6.2, color="#DCFCE7", alpha=0.80, zorder=1)
    ax_cost.axvline(4.0, color=GREEN, linestyle=":", linewidth=1.0, zorder=2)

    ax_cost.barh(
        y_positions,
        credits_val,
        height=0.66,
        color=bar_colors,
        edgecolor=edge_colors,
        linewidth=0.8,
        zorder=3,
    )
    max_cr = max(credits_val + [20.0])
    ax_cost.set_xlim(0.0, max_cr * 1.48)
    ax_cost.grid(True, axis="x", linestyle=":", linewidth=0.55, color="#CBD5E1", alpha=0.85)

    # Top margin callout pointing to the 1.8-6.2 credit task band
    if y_positions:
        ax_cost.annotate(
            "Full coding task itself: 1.8–6.2 cr",
            xy=(4.0, y_positions[0] + 0.36),
            xytext=(max_cr * 0.48, y_positions[0] + 0.56),
            fontsize=6.9,
            color="#065F46",
            fontweight="bold",
            ha="center",
            va="center",
            arrowprops=dict(
                arrowstyle="->", color=GREEN, lw=0.85, connectionstyle="arc3,rad=-0.12"
            ),
            bbox=dict(boxstyle="round,pad=0.18", fc="#ECFDF5", ec=GREEN, lw=0.55, alpha=0.96),
            annotation_clip=False,
        )

    for y, mid, cr, tk in zip(y_positions, present_ids, credits_val, tokens_val):
        row = by_id[mid]
        false_cnt = int(float(row.get("pre_change_false_alarms", "0") or 0))
        pre_cnt = int(float(row.get("pre_change_checks", "0") or 0))
        if cr == 0.0:
            note = "0 cr (aborts work!)" if mid == "occ" else "0 cr (0 tokens)"
            ax_cost.text(
                7.0,
                y,
                note,
                va="center",
                ha="left",
                fontsize=7.05,
                color="#004E7C"
                if mid.startswith("rtxn")
                else ("#B45309" if mid == "occ" else "#475569"),
                fontweight="bold" if mid.startswith("rtxn") else "normal",
            )
            ax_cost.plot(
                [0.2, 6.5], [y, y], color="#94A3B8", linewidth=0.45, linestyle=":", zorder=2
            )
        else:
            extra = (
                f"  [{false_cnt}/{pre_cnt} false alarm]" if false_cnt > 0 and pre_cnt > 0 else ""
            )
            ax_cost.text(
                cr + max_cr * 0.018,
                y,
                f"{cr:.1f} cr ({tk // 1000:,}k tok){extra}",
                va="center",
                ha="left",
                fontsize=7.05,
                color="#9A3412",
                fontweight="bold",
            )

    ax_cost.set_xlabel("Total 5-step scan cost (Copilot AI credits, lower is better)")
    ax_cost.set_title("(c) 5-Step Scan Cost (AI Credits & Tokens)", loc="left", pad=8)

    for ax in (ax_step, ax_lat, ax_cost):
        ax.spines["top"].set_visible(False)
        ax.spines["right"].set_visible(False)

    fig.suptitle(
        "Database Metadata Lookup (rtxn) vs. Programmatic Baselines "
        "& Per-Step Active Model Scanning",
        fontsize=11.2,
        fontweight="bold",
        color=DARK,
        y=0.955,
    )
    fig.text(
        0.5,
        0.02,
        "16-file index repo, 5 execution steps (concurrent CSV update before Step 4); "
        "n=5 reps for programmatic/DB methods, "
        "n=3 live GitHub Copilot CLI 1.0.107 runs (15 step scans/model) for LLMs.",
        ha="center",
        fontsize=7.6,
        color="#475569",
    )

    os.makedirs(FIGURES, exist_ok=True)
    out_png = os.path.join(FIGURES, "scan_vs_baselines.png")
    out_pdf = os.path.join(FIGURES, "scan_vs_baselines.pdf")
    fig.savefig(out_png, dpi=320)
    fig.savefig(out_pdf)
    plt.close(fig)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
