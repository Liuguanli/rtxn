# /// script
# requires-python = ">=3.9,<3.14"
# dependencies = ["matplotlib==3.9.4"]
#
# [tool.uv]
# exclude-newer = "2026-11-01T00:00:00Z"
# ///
"""Draw the README figures from results/; they mirror the paper's Figures 5 and 6.

    uv run --script scripts/make_figures.py        (or: make figures)

Writes figures/overhead.png and figures/workload.png, plus figures/manifest.json
with the SHA-256 of every input CSV and output PNG, which lets
``scripts/update_readme.py --check`` detect stale figures without matplotlib.
The paper draws the same data with pgfplots, so the two never disagree on values.
"""
from __future__ import annotations

import csv
import hashlib
import json
import math
import os
import platform
import sys
from typing import Dict, List, Sequence, Tuple

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
from matplotlib.lines import Line2D  # noqa: E402
from matplotlib.ticker import NullLocator  # noqa: E402

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RESULTS = os.path.join(REPO, "results")
FIGURES = os.path.join(REPO, "figures")
INPUTS = ("overhead_repo_size.csv", "overhead_fanout.csv", "workload_conflict.csv",
          "workload_agents.csv", "workload_timing.csv", "workload_false.csv",
          "workload_raw.csv")

# Okabe-Ito palette, the same styles as the paper's pgfplots (rx, occ, ntf, nav, ser, rep).
BLUE, VERMILION, ORANGE, GREEN, PURPLE = "#0072B2", "#D55E00", "#CF8F00", "#009E73", "#CC79A7"
DASHED, DOTTED = (0, (4, 2)), (0, (1, 1.4))
STYLE: Dict[str, dict] = {
    "rtxn": dict(color=BLUE, marker="o", ms=4.2, lw=1.9, zorder=6),
    "occ": dict(color=VERMILION, marker="s", ms=3.8, lw=1.2, zorder=4),
    "notify": dict(color=ORANGE, marker="^", ms=4.6, lw=1.2, zorder=4),
    "naive": dict(color="#808080", ls=DASHED, marker="x", ms=5.0, mew=1.2, lw=1.2, zorder=3),
    "serial": dict(color="#262626", ls=DOTTED, lw=1.9, zorder=3),
    "repair": dict(color=BLUE, ls=DASHED, marker="o", ms=4.0, mfc="white", lw=1.2, zorder=5),
    "ctr": dict(color=GREEN, marker="v", ms=4.4, lw=1.2, zorder=5),
    "ctr_repair": dict(color=GREEN, ls=DASHED, marker="v", ms=4.0, mfc="white", lw=1.2,
                       zorder=5),
    "commit": dict(color="black", marker="D", ms=3.6, lw=1.2),
    "begin": dict(color=PURPLE, marker="p", ms=5.0, lw=1.2),
    "search": dict(color=GREEN, marker="*", ms=6.5, lw=1.2),
    "read": dict(color="#8C8C8C", ls=DASHED, marker="o", ms=3.8, mfc="white", lw=1.2),
}
STRATEGIES = (("serial", "serial", "serial"), ("naive", "naive", "naive Git"),
              ("occ", "occ", "MVCC+OCC"), ("notify", "notify", "OCC+notify (no repair)"),
              ("ctr", "ctr", "commit-time repair (CTR)"), ("reactive", "rtxn", "rtxn"))
UP, DOWN = "\u2191", "\u2193"
P_TRUE, P_FALSE = r"$p_{\mathrm{true}}$", r"$p_{\mathrm{false}}$"
Table = Dict[str, List[float]]


def workload_setup() -> Tuple[int, object]:
    """Number of seeds in the raw results and the default configuration of Benchmark C."""
    sys.path.insert(0, REPO)
    from bench.workload import BASE

    with open(os.path.join(RESULTS, "workload_raw.csv"), newline="", encoding="utf-8") as handle:
        seeds = {row["seed"] for row in csv.DictReader(handle)}
    return len(seeds), BASE


def load(name: str) -> Table:
    with open(os.path.join(RESULTS, name), newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))
    return {column: [float(row[column]) for row in rows] for column in rows[0]}


def sha256(path: str) -> str:
    with open(path, "rb") as handle:
        return hashlib.sha256(handle.read()).hexdigest()


def style_axes(ax, title: str, xlabel: str, ylabel: str = "") -> None:
    ax.set_title(title, fontsize=9, fontweight="bold", pad=5)
    ax.set_xlabel(xlabel)
    if ylabel:
        ax.set_ylabel(ylabel)
    for side in ("top", "right"):
        ax.spines[side].set_visible(False)
    ax.grid(axis="y", color="#E6E6E6", lw=0.6)
    ax.set_axisbelow(True)


def ticks(ax, axis: str, values: Sequence[float], labels: Sequence[str]) -> None:
    target = ax.xaxis if axis == "x" else ax.yaxis
    target.set_ticks(list(values))
    target.set_ticklabels(list(labels))
    target.set_minor_locator(NullLocator())


def ylimits(ax, low: float, high: float, series: Sequence[Sequence[float]], log=False) -> None:
    """The paper's y-range, widened if a re-run produced values outside it."""
    values = [v for s in series for v in s]
    if log:
        low, high = min(low, min(values) / 1.3), max(high, max(values) * 1.3)
    else:
        pad = 0.05 * (max(values) - min(values) or 1)
        low, high = min(low, min(values) - pad), max(high, max(values) + pad)
    ax.set_ylim(low, high)


def plot(ax, x: Sequence[float], y: Sequence[float], key: str, label: str = "") -> List[float]:
    ax.plot(x, y, label=label, **STYLE[key])
    return list(y)


def overhead_figure(path: str) -> None:
    size, fanout = load("overhead_repo_size.csv"), load("overhead_fanout.csv")
    fig, (left, right) = plt.subplots(1, 2, figsize=(8.0, 3.15))
    files = size["files"]
    series = [plot(left, files, size["commit_ms"], "commit", "commit (incl. validation)"),
              plot(left, files, size["begin_ms"], "begin", "begin"),
              plot(left, files, size["search_ms"], "search", "search"),
              plot(left, files, size["read_ms"], "read", "read"),
              plot(left, files, size["stale_full_ms"], "occ", "full dependency check"),
              plot(left, files, size["stale_delta_ms"], "rtxn", "delta dependency check (rtxn)")]
    left.set_xscale("log", base=2)
    left.set_yscale("log")
    ticks(left, "x", (1000, 4000, 16000, 64000), ("1k", "4k", "16k", "64k"))
    style_axes(left, "(a) latency vs. repository size", "files in repository", "latency (ms)")

    txns, full, delta = fanout["txns"], fanout["full_ms"], fanout["delta_ms"]
    series += [plot(right, txns, full, "occ"), plot(right, txns, delta, "rtxn")]
    right.set_xscale("log")
    right.set_yscale("log")
    ticks(right, "x", (10, 100, 1000, 10000), ("10", "100", "1k", "10k"))
    right.set_xlim(txns[0] / 1.6, txns[-1] * 1.6)
    style_axes(right, "(b) dependency check vs. active transactions", "active transactions")
    # Annotate the measured speed-up at the largest number of active transactions.
    x, top, bottom = txns[-1], full[-1], delta[-1]
    right.annotate("", xy=(x, top / 1.22), xytext=(x, bottom * 1.22),
                   arrowprops=dict(arrowstyle="<->", color="#595959", lw=0.9,
                                   shrinkA=0, shrinkB=0))
    right.text(x / 1.25, math.sqrt(top * bottom), f"{top / bottom:.0f}\u00d7", ha="right",
               va="center", fontsize=8.5, fontweight="bold", color="#404040")

    for ax in (left, right):
        ylimits(ax, 5, 30000, series, log=True)
        ticks(ax, "y", (10, 100, 1000, 10000), ("10", "100", "1k", "10k"))
    handles, labels = left.get_legend_handles_labels()
    fig.legend(handles, labels, loc="lower center", ncol=3, frameon=False,
               columnspacing=1.6, handlelength=2.4)
    fig.tight_layout(rect=(0, 0.13, 1, 1), w_pad=2.0)
    fig.savefig(path, dpi=200, metadata={"Software": None})
    plt.close(fig)


def strategy_lines(ax, table: Table, metric: str, keep: Sequence[str]) -> List[List[float]]:
    return [plot(ax, table["x"], table[f"{name}_{metric}"], key)
            for name, key, _ in STRATEGIES if name in keep]


def waste_panel(ax, table: Table, title: str, xlabel: str, low: float, high: float) -> None:
    """Wasted calls; rtxn and CTR waste none (overlapping lines), so show their repair calls."""
    series = strategy_lines(ax, table, "wasted", ("occ", "notify", "ctr", "reactive"))
    series.append(plot(ax, table["x"], table["ctr_repair"], "ctr_repair"))
    series.append(plot(ax, table["x"], table["reactive_repair"], "repair"))
    style_axes(ax, title, xlabel)
    ylimits(ax, low, high, series)


def workload_figure(path: str) -> None:
    conflict, agents = load("workload_conflict.csv"), load("workload_agents.csv")
    timing, false = load("workload_timing.csv"), load("workload_false.csv")
    fig, grid = plt.subplots(2, 3, figsize=(9.2, 5.7))
    shares, share_labels = (0, 0.25, 0.5, 0.75, 1), ("0", ".25", ".5", ".75", "1")

    ax = grid[0][0]
    series = strategy_lines(ax, conflict, "success",
                            ("serial", "naive", "occ", "notify", "ctr", "reactive"))
    style_axes(ax, f"(a) correct tasks (%) {UP}", P_TRUE)
    ylimits(ax, 40, 105, series)
    ax.text(1, 96.5, "all others", ha="right", va="top", fontsize=8, color="#666666")

    ax = grid[0][1]
    waste_panel(ax, conflict, f"(b) wasted calls {DOWN}", P_TRUE, -5, 105)

    ax = grid[0][2]
    series = strategy_lines(ax, agents, "makespan",
                            ("serial", "naive", "occ", "notify", "ctr", "reactive"))
    ax.set_xscale("log", base=2)
    ax.set_yscale("log")
    style_axes(ax, f"(c) makespan (rounds) {DOWN}", "agents N")
    ylimits(ax, 20, 1200, series, log=True)
    ticks(ax, "x", (4, 8, 16, 32), ("4", "8", "16", "32"))
    ticks(ax, "y", (30, 100, 300, 1000), ("30", "100", "300", "1k"))

    ax = grid[1][0]
    waste_panel(ax, timing, f"(d) wasted calls {DOWN}", "provider work (timing factor)", -5, 140)
    ax.set_xscale("log", base=2)
    ticks(ax, "x", (0.25, 0.5, 1, 2, 4), (".25", ".5", "1", "2", "4"))

    ax = grid[1][1]
    waste_panel(ax, false, f"(e) wasted calls {DOWN}", f"{P_FALSE} ({P_TRUE} = 0)", -3, 45)

    for ax in (grid[0][0], grid[0][1], grid[1][1]):
        ticks(ax, "x", shares, share_labels)

    legend = grid[1][2]
    legend.axis("off")
    handles = [Line2D([], [], **STYLE[key], label=label) for _, key, label in STRATEGIES]
    handles.append(Line2D([], [], **STYLE["ctr_repair"], label="repair calls of CTR"))
    handles.append(Line2D([], [], **STYLE["repair"], label="repair calls of rtxn"))
    legend.legend(handles=handles, loc="upper left", frameon=False, handlelength=2.6,
                  borderaxespad=0.0, labelspacing=0.42, fontsize=8)
    seeds, base = workload_setup()
    legend.text(0.02, -0.04,
                f"Scripted agents; means of {seeds} seeds.\n"
                f"Unless varied: N = {base.agents}, {P_TRUE} = {base.p_true:g},\n"
                f"{P_FALSE} = {base.p_false:g}, timing factor {base.timing:g}.\n"
                f"CTR and rtxn waste no calls (lines at 0).\n"
                f"{UP} / {DOWN}: higher / lower is better.",
                transform=legend.transAxes, fontsize=7.5, color="#404040", va="bottom",
                linespacing=1.45)
    fig.tight_layout(h_pad=1.6, w_pad=1.6)
    fig.savefig(path, dpi=200, metadata={"Software": None})
    plt.close(fig)


def main() -> None:
    plt.rcParams.update({
        "font.family": "DejaVu Sans", "font.size": 8.5, "axes.labelsize": 8.5,
        "xtick.labelsize": 8, "ytick.labelsize": 8, "legend.fontsize": 8.5,
        "axes.edgecolor": "#737373", "axes.linewidth": 0.8, "xtick.color": "#404040",
        "ytick.color": "#404040", "xtick.major.size": 2.5, "ytick.major.size": 2.5,
        "lines.solid_capstyle": "round", "path.simplify": False,
    })
    os.makedirs(FIGURES, exist_ok=True)
    outputs: List[Tuple[str, str]] = []
    for name, draw in (("overhead.png", overhead_figure), ("workload.png", workload_figure)):
        path = os.path.join(FIGURES, name)
        draw(path)
        outputs.append((f"figures/{name}", sha256(path)))
        print(f"wrote figures/{name}")
    manifest = {
        "generator": "scripts/make_figures.py",
        "matplotlib": matplotlib.__version__,
        "python": platform.python_version(),
        "inputs": {f"results/{n}": sha256(os.path.join(RESULTS, n)) for n in INPUTS},
        "outputs": dict(outputs),
    }
    with open(os.path.join(FIGURES, "manifest.json"), "w", encoding="utf-8") as handle:
        json.dump(manifest, handle, indent=2)
        handle.write("\n")
    print("wrote figures/manifest.json")


if __name__ == "__main__":
    main()
