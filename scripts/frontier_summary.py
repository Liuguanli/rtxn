#!/usr/bin/env python3
"""Verify and summarize the 3-model frontier paper cohort alongside the 4-model archive.

    python3 -B scripts/frontier_summary.py          # print Markdown comparison tables
    python3 -B scripts/frontier_summary.py --check  # assert all paper & archive invariants

*Agent Inconsistency Is a Transaction and View Problem [Vision]* reports one frontier
model per provider (`claude-opus-5.5`, `gemini-4-carbon`, `gpt-6.2-sol`: 171 live runs /
333 CLI invocations, 99 hooked controlled sessions / 1,989 successful tool calls) while
retaining the exploratory `claude-haiku-4.5` cohort in `results/*.csv` and `logs/`
(228 live runs / 444 CLI invocations, 132 hooked controlled sessions / 3,274 calls).
Standard library only.
"""

from __future__ import annotations

import argparse
import collections
import csv
import json
import statistics
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
RESULTS_DIR = REPO_ROOT / "results"
LOGS_DIR = REPO_ROOT / "logs"

FRONTIER_MODELS: tuple[str, ...] = (
    "claude-opus-5.5",
    "gemini-4-carbon",
    "gpt-6.2-sol",
)
ALL_MODELS: tuple[str, ...] = (
    "claude-haiku-4.5",
    *FRONTIER_MODELS,
)


@dataclass(frozen=True)
class EqualGateCellStats:
    cell: str
    runs: int
    restarts: int
    blocked_stops: int
    median_tokens: float
    median_credits: float
    median_active_s: float


@dataclass(frozen=True)
class HookAuditStats:
    sessions: int
    controlled_runs: int
    successful_calls: int
    hook_matched_calls: int
    shell_calls: int


@dataclass(frozen=True)
class CohortSummary:
    label: str
    models: tuple[str, ...]
    total_runs: int
    total_invocations: int
    controlled_runs: int
    equal_gate_runs: int
    unbarriered_runs: int
    fig1_stale: dict[str, int]
    fig1_failed: dict[str, int]
    notes_stale: dict[str, int]
    cooper_failed: dict[str, int]
    cooper_broken: dict[str, int]
    equal_gate: dict[str, EqualGateCellStats]
    per_model_occ_token_reduction_pct: dict[str, float]
    unbarriered_rtxn_p1_consistent: int
    unbarriered_rtxn_p2_note_flagged: int
    hook_audit: HookAuditStats | None


def _read_csv(name: str) -> list[dict[str, str]]:
    with (RESULTS_DIR / f"{name}.csv").open(encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle))


def _compute_hook_audit(cohort_set: frozenset[str]) -> HookAuditStats | None:
    if not LOGS_DIR.exists():
        return None
    sessions = 0
    controlled_runs = 0
    succ_total = 0
    matched_total = 0
    shell_total = 0
    for sub in ("fig1", "notes", "cooper"):
        sub_dir = LOGS_DIR / sub
        if not sub_dir.exists() or not all((sub_dir / m).is_dir() for m in cohort_set):
            return None
        for mdir in sorted(sub_dir.iterdir()):
            if not mdir.is_dir() or mdir.name not in cohort_set:
                continue
            for rdir in sorted(mdir.iterdir()):
                if not rdir.is_dir():
                    continue
                hfiles = sorted(rdir.glob("*-hook.events.jsonl"))
                if not hfiles:
                    continue
                controlled_runs += 1
                for hfile in hfiles:
                    prefix = hfile.name[: -len("-hook.events.jsonl")]
                    efile = rdir / f"{prefix}-events.jsonl"
                    if not efile.is_file():
                        raise FileNotFoundError(
                            f"Missing CLI event log {efile} for hook log {hfile}"
                        )
                    hlines = [
                        json.loads(line)
                        for line in hfile.read_text(encoding="utf-8").splitlines()
                        if line.strip()
                    ]
                    post_events = [h for h in hlines if h.get("event") == "post"]
                    ev_objs = [
                        json.loads(line)
                        for line in efile.read_text(encoding="utf-8").splitlines()
                        if line.strip()
                    ]
                    start_name: dict[str, str] = {}
                    succ_ids: list[str] = []
                    for ev in ev_objs:
                        data = ev.get("data", {})
                        if ev.get("type") == "tool.execution_start":
                            cid = str(data.get("toolCallId", ""))
                            start_name[cid] = str(data.get("toolName", ""))
                        elif (
                            ev.get("type") == "tool.execution_complete"
                            and data.get("success") is True
                        ):
                            succ_ids.append(str(data.get("toolCallId", "")))
                    sessions += 1
                    succ_total += len(succ_ids)
                    hook_tools = [str(h.get("tool", "")) for h in post_events]
                    ev_tools = [start_name.get(cid, "") for cid in succ_ids]
                    if hook_tools == ev_tools:
                        matched_total += len(succ_ids)
                    shell_total += sum(
                        1
                        for cid in succ_ids
                        if start_name.get(cid) in ("bash", "shell", "powershell")
                    )
    if sessions == 0:
        return None
    return HookAuditStats(
        sessions=sessions,
        controlled_runs=controlled_runs,
        successful_calls=succ_total,
        hook_matched_calls=matched_total,
        shell_calls=shell_total,
    )


def compute_cohort(label: str, models: Sequence[str]) -> CohortSummary:
    cohort_tuple = tuple(models)
    cohort_set = frozenset(cohort_tuple)

    fig1 = [r for r in _read_csv("fig1_runs") if r["model"] in cohort_set]
    notes = [r for r in _read_csv("notes_runs") if r["model"] in cohort_set]
    cooper = [r for r in _read_csv("cooper_runs") if r["model"] in cohort_set]
    eg = [r for r in _read_csv("equal_gate_runs") if r["model"] in cohort_set]
    unb = [r for r in _read_csv("unbarriered_runs") if r["model"] in cohort_set]

    expected_cells: tuple[tuple[list[dict[str, str]], set[str]], ...] = (
        (fig1, {"git", "mq", "rtxn", "shared", "storm"}),
        (notes, {"git", "rtxn"}),
        (cooper, {"baseline", "ctr", "mq", "occ", "reactive", "storm"}),
        (eg, {"ctr", "mq", "occ", "rtxn"}),
        (unb, {"git", "rtxn"}),
    )
    expected_per_cell = dict.fromkeys(cohort_tuple, 3)
    for suite_rows, req_cells in expected_cells:
        actual_cells = {r["cell"] for r in suite_rows}
        if actual_cells != req_cells:
            raise AssertionError(
                f"Expected cells {sorted(req_cells)}, got {sorted(actual_cells)}"
            )
        for cell in sorted(req_cells):
            group = [r for r in suite_rows if r["cell"] == cell]
            counts = collections.Counter(r["model"] for r in group)
            if counts != expected_per_cell:
                raise AssertionError(f"Unexpected cell balance for {cell}: {counts}")

    fig1_stale = {
        c: sum(r["analysis"] == "stale" for r in fig1 if r["cell"] == c)
        for c in sorted({r["cell"] for r in fig1})
    }
    fig1_failed = {
        c: sum(r["correct"] == "0" for r in fig1 if r["cell"] == c)
        for c in sorted({r["cell"] for r in fig1})
    }
    notes_stale = {
        c: sum(r["stale"] == "1" for r in notes if r["cell"] == c)
        for c in sorted({r["cell"] for r in notes})
    }
    cooper_failed = {
        c: sum(r["correct"] == "0" for r in cooper if r["cell"] == c)
        for c in sorted({r["cell"] for r in cooper})
    }
    cooper_broken = {
        c: sum(
            r["correct"] == "0"
            and (r["conflict"] == "semantic" or (c == "storm" and r["semantic"] == "1"))
            for r in cooper
            if r["cell"] == c
        )
        for c in sorted({r["cell"] for r in cooper})
    }

    equal_gate_map: dict[str, EqualGateCellStats] = {}
    for cell in ("mq", "occ", "ctr", "rtxn"):
        group = [r for r in eg if r["cell"] == cell]
        if any(r["passed_gate"] != "1" or r["stale_published"] != "0" for r in group):
            raise AssertionError(f"Equal-gate invariant failed in {cell}")
        equal_gate_map[cell] = EqualGateCellStats(
            cell=cell,
            runs=len(group),
            restarts=sum(int(r["b_restarts"]) for r in group),
            blocked_stops=sum(int(r["b_blocked_stops"]) for r in group),
            median_tokens=statistics.median(float(r["b_tokens"]) for r in group),
            median_credits=statistics.median(float(r["b_credits"]) for r in group),
            median_active_s=statistics.median(float(r["b_active_s"]) for r in group),
        )

    per_model_occ_pct: dict[str, float] = {}
    for m in cohort_tuple:
        r_tok = statistics.median(
            float(r["b_tokens"]) for r in eg if r["cell"] == "rtxn" and r["model"] == m
        )
        o_tok = statistics.median(
            float(r["b_tokens"]) for r in eg if r["cell"] == "occ" and r["model"] == m
        )
        per_model_occ_pct[m] = round(100.0 * (1.0 - r_tok / o_tok), 1)

    rtxn_unb = [r for r in unb if r["cell"] == "rtxn"]
    p1_ok = sum(
        r["schedule_class"] == "P1_overlap" and r["eval_consistent_main"] == "1"
        for r in rtxn_unb
    )
    p2_flagged = sum(
        r["schedule_class"] == "P2_b_first" and r["p2_note_flagged_main"] == "1"
        for r in rtxn_unb
    )

    controlled_runs = len(fig1) + len(notes) + len(cooper)
    total_runs = controlled_runs + len(eg) + len(unb)
    eg_invocations = sum(2 + int(r["b_restarts"]) for r in eg)
    total_invocations = (
        len(fig1) * 2 + len(notes) + len(cooper) * 2 + eg_invocations + len(unb) * 2
    )

    return CohortSummary(
        label=label,
        models=cohort_tuple,
        total_runs=total_runs,
        total_invocations=total_invocations,
        controlled_runs=controlled_runs,
        equal_gate_runs=len(eg),
        unbarriered_runs=len(unb),
        fig1_stale=fig1_stale,
        fig1_failed=fig1_failed,
        notes_stale=notes_stale,
        cooper_failed=cooper_failed,
        cooper_broken=cooper_broken,
        equal_gate=equal_gate_map,
        per_model_occ_token_reduction_pct=per_model_occ_pct,
        unbarriered_rtxn_p1_consistent=p1_ok,
        unbarriered_rtxn_p2_note_flagged=p2_flagged,
        hook_audit=_compute_hook_audit(cohort_set),
    )


def verify_paper_invariants(frontier: CohortSummary, archive: CohortSummary) -> None:
    if (frontier.total_runs, frontier.total_invocations) != (171, 333):
        raise AssertionError(f"Expected 171/333 frontier runs, got {frontier}")
    if (
        frontier.controlled_runs,
        frontier.equal_gate_runs,
        frontier.unbarriered_runs,
    ) != (117, 36, 18):
        raise AssertionError("Unexpected frontier suite split")
    if (archive.total_runs, archive.total_invocations) != (228, 444):
        raise AssertionError(f"Expected 228/444 archive runs, got {archive}")

    if frontier.fig1_stale != {"git": 9, "mq": 9, "rtxn": 0, "shared": 0, "storm": 4}:
        raise AssertionError(f"Unexpected frontier fig1 stale: {frontier.fig1_stale}")
    if frontier.fig1_failed != {"git": 9, "mq": 9, "rtxn": 0, "shared": 0, "storm": 4}:
        raise AssertionError(f"Unexpected frontier fig1 failed: {frontier.fig1_failed}")
    if frontier.notes_stale != {"git": 0, "rtxn": 0}:
        raise AssertionError(f"Unexpected frontier notes stale: {frontier.notes_stale}")
    if frontier.cooper_failed != {
        "baseline": 9,
        "ctr": 0,
        "mq": 0,
        "occ": 0,
        "reactive": 0,
        "storm": 0,
    }:
        raise AssertionError(
            f"Unexpected frontier cooper failed: {frontier.cooper_failed}"
        )
    if frontier.cooper_broken != {
        "baseline": 5,
        "ctr": 0,
        "mq": 0,
        "occ": 0,
        "reactive": 0,
        "storm": 0,
    }:
        raise AssertionError(
            f"Unexpected frontier cooper broken: {frontier.cooper_broken}"
        )

    baselines = ("occ", "ctr", "mq")
    rtxn_eg = frontier.equal_gate["rtxn"]
    tok_reds = [
        round(
            100.0 * (1.0 - rtxn_eg.median_tokens / frontier.equal_gate[k].median_tokens)
        )
        for k in baselines
    ]
    cred_reds = [
        round(
            100.0
            * (1.0 - rtxn_eg.median_credits / frontier.equal_gate[k].median_credits)
        )
        for k in baselines
    ]
    time_reds = [
        round(
            100.0
            * (1.0 - rtxn_eg.median_active_s / frontier.equal_gate[k].median_active_s)
        )
        for k in baselines
    ]
    if (min(tok_reds), max(tok_reds)) != (19, 30):
        raise AssertionError(f"Expected 19-30% token reduction, got {tok_reds}")
    if (min(cred_reds), max(cred_reds)) != (8, 28):
        raise AssertionError(f"Expected 8-28% credit reduction, got {cred_reds}")
    if (min(time_reds), max(time_reds)) != (2, 26):
        raise AssertionError(f"Expected 2-26% time reduction, got {time_reds}")
    if frontier.equal_gate["occ"].restarts != 9:
        raise AssertionError("Expected 9 cold restarts (1 per run) for 3-model OCC")

    if (
        frontier.unbarriered_rtxn_p1_consistent,
        frontier.unbarriered_rtxn_p2_note_flagged,
    ) != (8, 1):
        raise AssertionError("Unexpected frontier unbarriered split")

    if frontier.hook_audit is not None:
        ha = frontier.hook_audit
        if (
            ha.sessions,
            ha.controlled_runs,
            ha.successful_calls,
            ha.hook_matched_calls,
            ha.shell_calls,
        ) != (99, 54, 1989, 1989, 486):
            raise AssertionError(f"Unexpected frontier hook audit: {ha}")
    if archive.hook_audit is not None:
        ha4 = archive.hook_audit
        if (
            ha4.sessions,
            ha4.controlled_runs,
            ha4.successful_calls,
            ha4.hook_matched_calls,
            ha4.shell_calls,
        ) != (132, 72, 3274, 3274, 1261):
            raise AssertionError(f"Unexpected 4-model hook audit: {ha4}")


def format_markdown(frontier: CohortSummary, archive: CohortSummary) -> str:
    r_eg = frontier.equal_gate["rtxn"]
    lines = [
        "### Frontier 3-Model Cohort (PVLDB Vision Paper) vs. 4-Model Archive",
        "",
        (
            f"- **3-model frontier cohort (`{', '.join(frontier.models)}`)**: "
            f"`{frontier.total_runs}` runs (`{frontier.controlled_runs}` controlled + "
            f"`{frontier.equal_gate_runs}` equal-gate + `{frontier.unbarriered_runs}` unbarriered; "
            f"`{frontier.total_invocations}` CLI invocations)."
        ),
        (
            f"- **4-model full archive (`+ claude-haiku-4.5`)**: "
            f"`{archive.total_runs}` runs (`{archive.total_invocations}` CLI invocations)."
        ),
        "",
        (
            "| Equal-Gate Method (3-Model, 9 runs/cell) | Restarts | "
            "Blocked Stops | Pooled Median B Tokens | Pooled Median B Credits | "
            "Pooled Median B Active (s) |"
        ),
        "|---|---:|---:|---:|---:|---:|",
    ]
    for cell in ("mq", "occ", "ctr", "rtxn"):
        st = frontier.equal_gate[cell]
        lines.append(
            f"| `{cell}` | {st.restarts} | {st.blocked_stops} | "
            f"{st.median_tokens:,.0f} | {st.median_credits:.2f} | "
            f"{st.median_active_s:.2f} |"
        )
    lines.append("")
    per_m = ", ".join(
        f"`{m}` {pct:.1f}%"
        for m, pct in frontier.per_model_occ_token_reduction_pct.items()
    )
    pooled_occ = 100.0 * (
        1.0 - r_eg.median_tokens / frontier.equal_gate["occ"].median_tokens
    )
    lines.append(
        f"- **Consumer token reduction (`rtxn` vs. `occ`)**: pooled 9-run median "
        f"`{pooled_occ:.1f}%` (per-model medians: {per_m})."
    )
    if frontier.hook_audit is not None and frontier.hook_audit.successful_calls > 0:
        ha = frontier.hook_audit
        pct = 100.0 * ha.shell_calls / ha.successful_calls
        lines.append(
            f"- **3-model hook audit**: `{ha.hook_matched_calls} / "
            f"{ha.successful_calls}` successful calls observed across "
            f"`{ha.sessions}` hooked CLI sessions (`{ha.controlled_runs}` "
            f"controlled runs); `{ha.shell_calls}` (`{pct:.1f}%`) shell calls."
        )
    return "\n".join(lines) + "\n"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check",
        action="store_true",
        help="Verify all 3-model paper and 4-model archive invariants",
    )
    args = parser.parse_args(argv)

    frontier = compute_cohort("3-model-frontier", FRONTIER_MODELS)
    archive = compute_cohort("4-model-archive", ALL_MODELS)
    verify_paper_invariants(frontier, archive)

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if args.check:
        sys.stdout.write(
            f"frontier_summary: {frontier.total_runs} frontier / "
            f"{archive.total_runs} archive runs, 0 violation(s)\n"
        )
    else:
        sys.stdout.write(format_markdown(frontier, archive))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
