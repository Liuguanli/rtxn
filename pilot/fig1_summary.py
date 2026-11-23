"""Derive the Figure-1 tables from the evidence in logs/fig1/.

    python3 -B -m pilot.fig1_summary [--logs logs/fig1] [--out results]

writes ``results/fig1_runs.csv`` (one row per run), ``results/fig1.csv`` (per model and
cell), and ``results/fig1_traces.md`` (both agents' tool calls with the cells' messages).
All numbers come from the recorded logs, as in ``pilot.cooper_summary``: the Copilot CLI
session events and usage files, the barrier's log, the cells' hook logs (CI, the merge
queue, rtxn, or rtxn's shared-directory mode) and STORM's operation log, and the hidden
tests on the final main (``final.json``).

``a_reloaded`` is 1 if the final ``data.csv`` holds the new orders (A's task done).
``analysis`` classifies the final ``analysis.md``: ``fresh`` (the new total, $600, above
the target), ``stale`` (the old total, $300, or below the target), ``missing``, or
``other``; ``data-unchanged`` if A never reloaded the data, so no analysis could be stale. ``b_told`` counts the messages in which the cell told B that something it
relied on had changed or failed: a notice or a blocked stop from its hooks, or a write
that STORM's Manager rejected. ``b_reread`` is 1 if B looked at ``data.csv`` again after
the barrier released it.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from typing import Any, Dict, List, Optional

from .fig1 import CELL_LOGS, CELLS, CONSUMER, LIMITS, LOGS, RTXN, SHARED, STORM, TASKS
from .native_summary import _brief, _jsonl, _status, profile_problems, session
from .native_tasks import SEED
from .run import ROOT
from .summarize import _stat, load, usage, write_csv

RESULTS = os.path.join(ROOT, "results")
AGENT_NAMES = ("A", "B")
OLD_TOTAL, NEW_TOTAL = 300.0, 600.0
_TOTAL = re.compile(r"Total sales:[*_\s]*\$\s*([\d,]+(?:\.\d+)?)", re.I)
_STATUS = re.compile(r"Status:[*_\s]*(above|below)\s+target", re.I)

Entry = Dict[str, Any]


def analysis_state(text: Optional[str]) -> str:
    if text is None:
        return "missing"
    total, status = _TOTAL.search(text), _STATUS.search(text)
    value = float(total.group(1).replace(",", "")) if total else None
    word = status.group(1).lower() if status else None
    if value == NEW_TOTAL and word == "above":
        return "fresh"
    if value == OLD_TOTAL or word == "below":
        return "stale"
    return "other"


def _kind(cell: str) -> str:
    return CELL_LOGS[cell][1]


def _told(cell: str, entries: List[Entry], ops: List[Entry]) -> int:
    """Messages from the cell to the agent: hook notices and blocked stops, or writes
    STORM's Manager rejected."""
    told = sum(bool((e.get("reply") or {}).get("additionalContext"))
               or (e.get("reply") or {}).get("decision") == "block" for e in entries)
    if cell == STORM:
        told += sum(bool(o.get("rejected")) for o in ops if o.get("agent") == "agent-B")
    return told


def _stops(cell: str, entries: List[Entry]) -> List[str]:
    if cell in (RTXN, SHARED):
        return [_status(e) for e in entries if e.get("event") == "stop" and e.get("outcome")]
    return [str(e.get("outcome", "?")) for e in entries]


def run_row(run_dir: str) -> Dict[str, Any]:
    meta = load(os.path.join(run_dir, "run.json"))
    final = load(os.path.join(run_dir, "final.json"))
    cell, agents = str(meta.get("cell")), meta.get("agents", {})
    logs = {a: _jsonl(os.path.join(run_dir, f"{a}-{_kind(cell)}.events.jsonl"))
            for a in AGENT_NAMES}
    ops = _jsonl(os.path.join(run_dir, "storm-ops.jsonl")) if cell == STORM else []
    barrier = meta.get("barrier") or {}
    observed, released = barrier.get("observed"), barrier.get("released")
    holds = _jsonl(os.path.join(run_dir, "barrier.jsonl"))
    problems = [f"{n}:timeout" for n, i in agents.items() if i.get("timed_out")]
    problems += [f"{n}:exit{i.get('exit')}" for n, i in agents.items() if i.get("exit")]
    problems += [f"{n}:not-started" for n in AGENT_NAMES if n not in agents]
    for name in AGENT_NAMES:
        if name not in agents:
            continue
        status = usage(run_dir, name)["credit_status"]
        if status != "complete":
            problems.append(f"{name}:credits-{status}")
        problems += profile_problems(name, session(run_dir, name), logs[name],
                                     cell in (RTXN, SHARED), allowed=meta.get("tools"),
                                     servers=("storm",) if cell == STORM else ())
        if cell not in (RTXN, SHARED) and not logs[name]:
            problems.append(f"{name}:no-{_kind(cell)}-hook")
        problems += [f"{name}:hook-error" for e in logs[name] if e.get("error")][:1]
    if not observed:
        problems.append("B:never-held")  # B never wrote analysis.md before stopping
    elif any((h.get("held") or {}).get("timeout") for h in holds):
        problems.append("B:hold-timeout")
    if observed and "A" in agents and agents["A"]["start"] < observed["t"]:
        problems.append("A:started-before-hold")
    files = final.get("files") or {}
    tests = final.get("tests") or {}
    reloaded = files.get("data.csv") == SEED["source/orders.csv"]
    b_calls = session(run_dir, "B")["calls"] if "B" in agents else []
    release_t = released["t"] if released else float("inf")
    b_cwd = (agents.get("B") or {}).get("cwd", "")
    reread = any("data.csv" in _brief(n, a, b_cwd) or "data.csv" in json.dumps(a)
                 for t, n, a in b_calls if t > release_t)
    row: Dict[str, Any] = {
        "run": meta.get("run"), "cell": cell, "rep": meta.get("rep"),
        "model": meta.get("model"), "cli": str(meta.get("cli", "")).rstrip("."),
        "max_credits": meta.get("max_ai_credits"),
        "timeout_min": round(float(meta.get("timeout_s", 0)) / 60, 1),
        "correct": int(bool(final.get("passed"))),
        **{f"{t}_main": str(tests.get(t, "")).split("\n", 1)[0] for t in TASKS},
        "a_reloaded": int(reloaded),
        "analysis": analysis_state(files.get("analysis.md")) if reloaded else "data-unchanged",
        "b_held_s": round(sum((h.get("held") or {}).get("waited_s", 0) for h in holds), 1),
        "b_told": _told(cell, logs["B"], ops),
        "b_reread": int(reread),
        "b_calls_after_release": sum(t > release_t for t, _, _ in b_calls),
        "a_outcomes": ">".join(_stops(cell, logs["A"])),
        "b_outcomes": ">".join(_stops(cell, logs["B"])),
        "gave_up": sum(bool(e.get("gave_up")) for h in logs.values() for e in h),
    }
    for name in AGENT_NAMES:
        p = name.lower()
        info = agents.get(name, {})
        use = usage(run_dir, name)
        cap = float(meta.get("max_ai_credits") or 0)
        row.update({
            f"{p}_calls": len(session(run_dir, name)["calls"]) if info else 0,
            f"{p}_requests": use["requests"], f"{p}_tokens": use["input"] + use["output"],
            f"{p}_credits": round(use["credits"], 3),
            f"{p}_cap_share": round(use["credits"] / cap, 2) if cap else "",
            f"{p}_active_s": round(info.get("end", 0.0) - info.get("start", 0.0), 1),
        })
    row.update({"wall_s": round(float(meta.get("wall_s", 0.0)), 1),
                "problems": ";".join(problems) or "none"})
    return row


def aggregate(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    out = []
    for model in _models(rows):
        for cell in CELLS:
            group = [r for r in rows if r["model"] == model and r["cell"] == cell]
            if not group:
                continue
            stat = {f: _stat([float(r[f]) for r in group]) for f in (
                "a_calls", "b_calls", "a_credits", "b_credits", "b_held_s", "wall_s")}
            out.append({"model": model, "cell": cell, "runs": len(group),
                        "correct": sum(r["correct"] for r in group),
                        "stale": sum(r["analysis"] == "stale" for r in group),
                        "a_not_reloaded": sum(not r["a_reloaded"] for r in group),
                        "b_told": sum(r["b_told"] > 0 for r in group),
                        "b_reread": sum(r["b_reread"] for r in group),
                        "gave_up": sum(r["gave_up"] for r in group),
                        "with_problems": sum(r["problems"] != "none" for r in group),
                        "credits_per_run": round(sum(float(r["a_credits"]) + float(r["b_credits"])
                                                     for r in group) / len(group), 2),
                        **stat})
    return out


def trace(run_dir: str) -> str:
    """Each agent's tool calls, merged in time with the cell's messages and B's hold."""
    meta = load(os.path.join(run_dir, "run.json"))
    final = load(os.path.join(run_dir, "final.json"))
    cell = str(meta.get("cell"))
    first = {t: str(r).split("\n", 1)[0] for t, r in (final.get("tests") or {}).items()}
    files = final.get("files") or {}
    state = (analysis_state(files.get("analysis.md"))
             if files.get("data.csv") == SEED["source/orders.csv"] else "data-unchanged")
    lines = [f"- `{meta.get('model')}/{meta.get('run')}`: main {json.dumps(first)}; "
             f"analysis {state}"]
    released = ((meta.get("barrier") or {}).get("released") or {}).get("t")
    for agent, info in sorted(meta.get("agents", {}).items()):
        cwd = info.get("cwd", "")
        items = [(t, _brief(f"storm:{a.get('command')}" if n == "storm-file_editor"
                            and isinstance(a, dict) else n, a, cwd))
                 for t, n, a in session(run_dir, agent)["calls"]]
        for entry in _jsonl(os.path.join(run_dir, f"{agent}-{_kind(cell)}.events.jsonl")):
            reply = entry.get("reply") or {}
            if entry.get("event") == "post" and not reply.get("additionalContext"):
                continue
            label = (f"**stop -> {entry.get('outcome') or '?'}**"
                     if entry.get("event") in ("stop", None) else "[notice]")
            text = reply.get("reason") or reply.get("additionalContext") or ""
            if text:
                label += f" ({str(text)[:140]})"
            items.append((entry.get("t0", 0.0), label.replace("\n", " ")))
        if cell == STORM:
            items += [(o["t0"], "[STORM rejected the write]")
                      for o in _jsonl(os.path.join(run_dir, "storm-ops.jsonl"))
                      if o.get("agent") == f"agent-{agent}" and o.get("rejected")]
        if agent == CONSUMER.name:
            items += [(h["t0"], f"**held {h['held'].get('waited_s', 0):.0f} s**")
                      for h in _jsonl(os.path.join(run_dir, "barrier.jsonl"))]
            if released:
                items.append((released, "**released**"))
        lines.append(f"  - {agent} ({info.get('task')}): "
                     + "; ".join(text for _, text in sorted(items, key=lambda x: x[0])))
    return "\n".join(lines)


def _models(rows: List[Dict[str, Any]]) -> List[str]:
    order = list(LIMITS)
    return sorted({r["model"] for r in rows},
                  key=lambda m: (order.index(m) if m in order else len(order), m))


def recorded_runs(logs: str) -> List[str]:
    """Run directories under ``logs/<model>/``, by model, repetition, and cell."""
    found = []
    order = list(LIMITS)
    for model in sorted(os.listdir(logs)) if os.path.isdir(logs) else []:
        base = os.path.join(logs, model)
        if not os.path.isdir(base):
            continue
        for run in sorted(os.listdir(base)):
            if os.path.exists(os.path.join(base, run, "run.json")):
                cell, rep = run.rsplit("-r", 1)
                found.append(((order.index(model) if model in order else len(order)), model,
                              rep, CELLS.index(cell), os.path.join(base, run)))
    return [path for *_, path in sorted(found)]


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--logs", default=LOGS,
                        help="recorded runs, one directory per model (default: logs/fig1)")
    parser.add_argument("--out", default=RESULTS, help="output directory (default: results)")
    args = parser.parse_args(argv)
    runs = recorded_runs(args.logs)
    if not runs:
        sys.stderr.write(f"no recorded runs in {args.logs}/<model>/\n")
        return 1
    rows = [run_row(r) for r in runs]
    os.makedirs(args.out, exist_ok=True)
    write_csv(os.path.join(args.out, "fig1_runs.csv"), rows)
    write_csv(os.path.join(args.out, "fig1.csv"), aggregate(rows))
    with open(os.path.join(args.out, "fig1_traces.md"), "w", encoding="utf-8") as handle:
        handle.write("# Figure-1 traces (two Copilot CLI agents; B held after its first "
                     "analysis until A has ended)\n\n"
                     "Generated by `python3 -B -m pilot.fig1_summary` from `logs/fig1/`. "
                     "Tool calls from the session events, merged in time with the cells' "
                     "messages: [notice] a post-tool notice; **stop -> X** a stop check and "
                     "its outcome, with the start of its message; B's hold and release.\n\n")
        handle.write("\n".join(trace(r) for r in runs) + "\n")
    for row in aggregate(rows):
        sys.stdout.write(json.dumps(row) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
