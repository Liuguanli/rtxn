"""Derive the CooperBench-pair tables from the evidence in logs/cooper/.

    python3 -B -m pilot.cooper_summary [--logs logs/cooper] [--out results]

writes ``results/cooper_runs.csv`` (one row per run), ``results/cooper.csv`` (per
cell), and ``results/cooper_traces.md`` (both agents' tool calls, notices, and stop
outcomes in every run). All numbers come from the recorded logs, as in
``pilot.native_summary``: the Copilot CLI session events, its usage file, the hooks'
own logs (rtxn's; the baseline's per-branch CI; the merge queue's; or, for STORM, its
Manager's operation log and the CI on the shared workspace), and the re-validation of
the final main with each task's hidden tests (``final.json``). For the baseline,
``conflict`` classifies the merge as in CooperBench: ``textual`` (Git reported a
conflict), ``semantic`` (both branches passed their own tests and merged cleanly, but
main fails), ``branch`` (a branch failed its own tests), or ``none``. ``semantic`` marks
a run in which the features' interaction showed up: a semantic conflict on the
baseline's main, feature 2's cross-feature test
``test_shell_completion_resolve_context_with_on_exit`` failing on another cell's main,
or a check that failed that test after the other agent's changes had reached it
(published by rtxn, merged by the queue, or written to STORM's shared workspace); a
failure because feature 2 is absent is no interaction.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from typing import Any, Dict, List, Optional

from .cooper import (BASELINE, CELLS, LOGS, MODELS, MQ, RTXN_CELLS, STORM, STORM_TOOL, TASKS,
                     storm_id)
from .native_summary import (_brief, _jsonl, _status, captured, conflict_signal, outcomes,
                             profile_problems, session)
from .run import ROOT, TABLES
from .summarize import _stat, load, usage, write_csv

RESULTS = os.path.join(ROOT, "results")
SEMANTIC_TEST = "test_shell_completion_resolve_context_with_on_exit"
# The test resolves a completion context with an on_exit callback, so it exercises both
# features; it fails with "assert 1 == 0" when a callback ran during completion, or with a
# TypeError when one feature changed _resolve_context. Without feature 2 it fails because
# Context has no on_exit parameter, which is no interaction.
_SEMANTIC_FAILURE = re.compile(r"FAILED \S+::" + SEMANTIC_TEST + r" - ([^\n;]*)")
_FEATURE_2_ABSENT = "unexpected keyword argument 'on_exit'"
FEATURE_2 = "onexit"
AGENT_NAMES = ("A", "B")
# The stop-hook log of each cell without rtxn, and the mark its messages start with.
CHECK_LOG = {BASELINE: "ci", MQ: "mq", STORM: "ci"}
MARKS = {"hook": "[rtxn]", "ci": "[ci]", "mq": "[merge queue]"}
EDITOR_WRITES = ("create", "str_replace", "insert")  # STORM's editor commands that write
# A shell command that writes a file under src/, which STORM's Manager does not see (a
# heuristic: Python's write calls, sed -i, a redirection or tee into src/, or a patch).
_SHELL_WRITE = re.compile(r"\.write\(|write_text\(|sed -i|perl -pi|>>?\s*src/|tee\s+(-a\s+)?src/"
                          r"|git apply|patch -p")

Entry = Dict[str, Any]


def _interaction(report: str) -> bool:
    """The cross-feature test failed while feature 2 was present."""
    return any(_FEATURE_2_ABSENT not in m for m in _SEMANTIC_FAILURE.findall(report))


def conflict(final: Entry) -> str:
    """The baseline's merge, classified as in CooperBench."""
    merges, branches = final.get("merges") or [], final.get("branches") or {}
    if any(not m.get("clean") for m in merges):
        return "textual"
    if not all(b.get("own_passed") for b in branches.values()):
        return "branch"
    return "none" if final.get("passed") else "semantic"


def _interaction_on_main(final: Entry, cell: str) -> bool:
    """A semantic conflict on the baseline's main, or the interaction on another cell's."""
    if cell == BASELINE:
        return conflict(final) == "semantic"
    return _interaction(str((final.get("tests") or {}).get(FEATURE_2, "")))


def _editor_writes(ops: List[Entry], agent: str) -> List[Entry]:
    """The agent's writes that STORM's Manager applied."""
    return [o for o in ops if o.get("agent") == storm_id(agent) and o.get("command") in
            EDITOR_WRITES and not o.get("rejected") and not o.get("error")]


def _shell_writes(calls: List[Any]) -> int:
    return sum(1 for _, name, args in calls if name == "bash" and isinstance(args, dict)
               and "src/" in str(args.get("command", ""))
               and _SHELL_WRITE.search(str(args.get("command", ""))) is not None)


def _landed(cell: str, logs: Dict[str, List[Entry]], ops: List[Entry]) -> Dict[str, Any]:
    """When each agent's changes first reached the other's checks: published by rtxn,
    merged by the queue, or, in STORM's shared workspace, written through its editor or
    (as agents also write with the shell, which the Manager does not see) present when
    the agent's own check passed (None: never)."""
    status = ("PUBLISHED" if cell in RTXN_CELLS else "MERGED" if cell == MQ
              else "PASSED" if cell == STORM else None)
    landed = {agent: min((e["t1"] for e in entries if e.get("event") == "stop"
                          and _status(e) == status), default=None)
              for agent, entries in logs.items()}
    if cell == STORM:
        for agent in AGENT_NAMES:
            times = [t for t in [landed.get(agent)] + [o["t1"] for o in _editor_writes(ops, agent)]
                     if t is not None]
            landed[agent] = min(times, default=None)
    return landed


def _interaction_at_check(logs: Dict[str, List[Entry]], landed: Dict[str, Any]) -> bool:
    """A check rejected the interaction after the other agent's changes had reached it."""
    for agent, entries in logs.items():
        others = [t for a, t in landed.items() if a != agent and t is not None]
        for entry in entries:
            reason = str((entry.get("reply") or {}).get("reason") or "")
            if (entry.get("event") == "stop" and _status(entry) == "REJECTED" and others
                    and min(others) < entry["t0"] and _interaction(reason)):
                return True
    return False


def _seen(run_dir: str, agent: str, mark: str) -> int:
    """How many tool results or user messages carried a hook text starting with ``mark``."""
    seen = 0
    for event in _jsonl(os.path.join(run_dir, f"{agent}-events.jsonl")):
        kind, data = event.get("type"), event.get("data") or {}
        if kind == "tool.execution_complete":
            seen += mark in json.dumps(data.get("result"), ensure_ascii=False)
        elif kind == "user.message":
            seen += mark in json.dumps(data.get("content"), ensure_ascii=False)
    return seen


def _publication_order(tables: Dict[str, List[Entry]]) -> str:
    agent_of = {row["id"]: row["agent"] for row in tables.get("txn", [])}
    rows = sorted((r for r in tables.get("publication", []) if r.get("state") == "PUBLISHED"),
                  key=lambda r: r["id"])
    return ">".join(str(agent_of.get(r["txn"], "?")) for r in rows)


def _agent_cols(run_dir: str, name: str, info: Dict[str, Any], log: List[Entry], cell: str,
                ops: List[Entry], cap: float) -> Dict[str, Any]:
    rtxn, kind = cell in RTXN_CELLS, _log_kind(cell)
    calls = session(run_dir, name)["calls"]
    use = usage(run_dir, name)
    hooks = log if rtxn else []
    signal = conflict_signal(hooks) if rtxn else None
    stops = outcomes(hooks) if rtxn else [e.get("outcome", "?") for e in log]
    p = name.lower()
    return {
        f"{p}_outcomes": ">".join(stops),
        f"{p}_notified": int(signal is not None),
        f"{p}_seen": _seen(run_dir, name, MARKS[kind]),
        f"{p}_restarts": stops.count("ABORTED"),
        f"{p}_rejected": stops.count("REJECTED"),
        # The queue found a textual conflict with main; STORM's Manager applied or
        # rejected an edit (a write based on a stale view of the file).
        f"{p}_queue_conflicts": stops.count("CONFLICT") if cell == MQ else "",
        f"{p}_editor_writes": len(_editor_writes(ops, name)) if cell == STORM else "",
        f"{p}_editor_rejected": (sum(bool(o.get("rejected")) for o in ops
                                     if o.get("agent") == storm_id(name))
                                 if cell == STORM else ""),
        f"{p}_shell_writes": _shell_writes(calls) if cell == STORM else "",
        f"{p}_calls": len(calls),
        f"{p}_calls_after_signal": sum(t > signal["t1"] for t, _, _ in calls) if signal else 0,
        f"{p}_reads": captured(hooks, "reads") if rtxn else "",
        f"{p}_writes": captured(hooks, "writes") if rtxn else "",
        f"{p}_requests": use["requests"],
        f"{p}_tokens": use["input"] + use["output"],
        f"{p}_credits": round(use["credits"], 3),
        # A session stopped by its limit exits non-zero (a problem); near 1, raise the limit.
        f"{p}_cap_share": round(use["credits"] / cap, 2) if cap else "",
        f"{p}_active_s": round(info.get("end", 0.0) - info.get("start", 0.0), 1),
    }


def _log_kind(cell: str) -> str:
    return "hook" if cell in RTXN_CELLS else CHECK_LOG[cell]


def run_row(run_dir: str) -> Dict[str, Any]:
    meta = load(os.path.join(run_dir, "run.json"))
    final, agents = load(os.path.join(run_dir, "final.json")), meta.get("agents", {})
    cell = str(meta.get("cell"))
    rtxn, kind = cell in RTXN_CELLS, _log_kind(cell)
    logs = {a: _jsonl(os.path.join(run_dir, f"{a}-{kind}.events.jsonl")) for a in AGENT_NAMES}
    ops = _jsonl(os.path.join(run_dir, "storm-ops.jsonl")) if cell == STORM else []
    problems = [f"{n}:timeout" for n, i in agents.items() if i.get("timed_out")]
    problems += [f"{n}:exit{i.get('exit')}" for n, i in agents.items() if i.get("exit")]
    problems += [f"{n}:credits-{usage(run_dir, n)['credit_status']}" for n in AGENT_NAMES
                 if usage(run_dir, n)["credit_status"] != "complete"]
    for name in AGENT_NAMES:
        problems += profile_problems(name, session(run_dir, name), logs[name], rtxn,
                                     allowed=meta.get("tools"),
                                     servers=("storm",) if cell == STORM else ())
        if not rtxn:
            if not logs[name]:
                problems.append(f"{name}:no-{kind}-hook")
            problems += [f"{name}:{kind}-error" for e in logs[name] if e.get("error")][:1]
    tests = final.get("tests") or {}
    tables = load(os.path.join(run_dir, "metadata.json"))
    branches = final.get("branches") or {}
    landed = _landed(cell, logs, ops)
    semantic = _interaction_on_main(final, cell) or _interaction_at_check(logs, landed)
    published = (_publication_order(tables) if rtxn else
                 ">".join(a for _, a in sorted((t, a) for a, t in landed.items() if t))
                 if cell == MQ else "")
    row: Dict[str, Any] = {
        "run": meta.get("run"), "cell": meta.get("cell"), "rep": meta.get("rep"),
        "model": meta.get("model"), "cli": str(meta.get("cli", "")).rstrip("."),
        "task": meta.get("task"), "max_credits": meta.get("max_ai_credits"),
        "timeout_min": round(meta.get("timeout_s", 0) / 60, 1),
        "correct": int(bool(final.get("passed"))),
        **{f"{t}_main": (tests.get(t) or "").split("\n", 1)[0] for t in TASKS},
        "conflict": conflict(final) if cell == BASELINE else "",
        "semantic": int(semantic),
        "published": published,
        "merges": ",".join("clean" if m.get("clean") else "conflict"
                           for m in final.get("merges") or []),
        "branches_pass_own": ",".join(f"{a}:{int(bool(b.get('own_passed')))}"
                                      for a, b in sorted(branches.items())),
        "gave_up": sum(bool(e.get("gave_up")) for h in logs.values() for e in h),
    }
    for name in AGENT_NAMES:
        row.update(_agent_cols(run_dir, name, agents.get(name, {}), logs[name], cell, ops,
                               float(meta.get("max_ai_credits") or 0)))
    row.update({"wall_s": round(meta.get("wall_s", 0.0), 1),
                **{f"rows_{t}": len(tables.get(t, [])) if rtxn else "" for t in TABLES},
                "problems": ";".join(problems) or "none"})
    return row


def _total(group: List[Dict[str, Any]], field: str) -> Any:
    """Both agents' ``field`` summed over the runs; blank where it does not apply."""
    values = [r[f"{p}_{field}"] for r in group for p in ("a", "b")]
    return "" if all(v == "" for v in values) else sum(int(v or 0) for v in values)


def aggregate(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    out = []
    for model, cell in ((m, c) for m in _models(rows) for c in CELLS):
        group = [r for r in rows if r["model"] == model and r["cell"] == cell]
        if not group:
            continue
        stat = {f: _stat([float(r[f]) for r in group]) for f in (
            "a_calls", "b_calls", "a_tokens", "b_tokens", "a_credits", "b_credits", "wall_s")}
        out.append({"model": model, "cell": cell, "runs": len(group),
                    "correct": sum(r["correct"] for r in group),
                    "semantic": sum(r["semantic"] for r in group),
                    "notified": sum(r["a_notified"] + r["b_notified"] for r in group),
                    "restarts": sum(r["a_restarts"] + r["b_restarts"] for r in group),
                    "rejected": sum(r["a_rejected"] + r["b_rejected"] for r in group),
                    "queue_conflicts": _total(group, "queue_conflicts"),
                    "editor_rejected": _total(group, "editor_rejected"),
                    "shell_writes": _total(group, "shell_writes"),
                    "gave_up": sum(r["gave_up"] for r in group),
                    "with_problems": sum(r["problems"] != "none" for r in group),
                    "max_cap_share": max(max(float(r["a_cap_share"] or 0),
                                             float(r["b_cap_share"] or 0)) for r in group),
                    **stat})
    return out


def trace(run_dir: str) -> str:
    """Each agent's tool calls, with notices, stop outcomes, and gate or CI messages."""
    meta = load(os.path.join(run_dir, "run.json"))
    final = load(os.path.join(run_dir, "final.json"))
    first = {t: (r or "").split("\n", 1)[0] for t, r in (final.get("tests") or {}).items()}
    lines = [f"- `{meta.get('model')}/{meta.get('run')}`: main {json.dumps(first)}"]
    for agent, info in sorted(meta.get("agents", {}).items()):
        cwd, parts = info.get("cwd", ""), []
        hooks = _jsonl(os.path.join(run_dir, f"{agent}-hook.events.jsonl"))
        if hooks:
            for entry in hooks:
                reply = entry.get("reply") or {}
                if entry.get("event") == "stop":
                    item = f"**stop -> {_status(entry) or '?'}**"
                else:
                    item = _brief(entry.get("tool"), entry.get("args") or {}, cwd)
                if reply.get("additionalContext") and entry.get("refresh"):
                    item += " [notice]"
                if reply.get("decision") == "block":
                    item += f" [blocked: {reply.get('reason', '')[:160]}]"
                parts.append(item)
        else:
            kind = _log_kind(str(meta.get("cell")))
            label = "queue" if kind == "mq" else "CI"
            calls = [(t, _brief(f"storm:{a.get('command')}" if n == STORM_TOOL
                                and isinstance(a, dict) else n, a, cwd))
                     for t, n, a in session(run_dir, agent)["calls"]]
            stops = [(e["t0"], f"**{label} -> {e.get('outcome', '?')}**"
                      + (f" [blocked: {e['reply'].get('reason', '')[:160]}]"
                         if (e.get("reply") or {}).get("decision") == "block" else ""))
                     for e in _jsonl(os.path.join(run_dir, f"{agent}-{kind}.events.jsonl"))]
            rejected = [(o["t0"], "[STORM rejected the write]")
                        for o in _jsonl(os.path.join(run_dir, "storm-ops.jsonl"))
                        if o.get("agent") == storm_id(agent) and o.get("rejected")]
            parts = [text for _, text in sorted(calls + stops + rejected, key=lambda x: x[0])]
        lines.append(f"  - {agent} ({info.get('task')}): " + "; ".join(parts))
    return "\n".join(lines)


def _models(rows: List[Dict[str, Any]]) -> List[str]:
    order = list(MODELS)
    return sorted({r["model"] for r in rows}, key=lambda m: (m not in order,
                                                              order.index(m) if m in order else 0,
                                                              m))


def recorded_runs(logs: str) -> List[str]:
    """Run directories under ``logs/<model>/``, by model, repetition, and cell."""
    found = []
    models = [m for m in sorted(os.listdir(logs)) if os.path.isdir(os.path.join(logs, m))] \
        if os.path.isdir(logs) else []
    for model in models:
        for run in sorted(os.listdir(os.path.join(logs, model))):
            if os.path.exists(os.path.join(logs, model, run, "run.json")):
                rep, cell = run.rsplit("-r", 1)[-1], run.rsplit("-r", 1)[0]
                found.append((model, rep, CELLS.index(cell), os.path.join(logs, model, run)))
    order = list(MODELS)
    found.sort(key=lambda x: (order.index(x[0]) if x[0] in order else len(order), x[0],
                              x[1], x[2]))
    return [path for *_, path in found]


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--logs", default=LOGS,
                        help="recorded runs, one directory per model (default: logs/cooper)")
    parser.add_argument("--out", default=RESULTS, help="output directory (default: results)")
    args = parser.parse_args(argv)
    runs = recorded_runs(args.logs)
    if not runs:
        sys.stderr.write(f"no recorded runs in {args.logs}/<model>/\n")
        return 1
    rows = [run_row(r) for r in runs]
    os.makedirs(args.out, exist_ok=True)
    write_csv(os.path.join(args.out, "cooper_runs.csv"), rows)
    write_csv(os.path.join(args.out, "cooper.csv"), aggregate(rows))
    with open(os.path.join(args.out, "cooper_traces.md"), "w", encoding="utf-8") as handle:
        handle.write("# CooperBench-pair traces (pallets_click_task 2800, features 1 and 2)\n\n"
                     "Generated by `python3 -B -m pilot.cooper_summary` from `logs/cooper/`.\n"
                     "Tool calls as seen by rtxn's hooks; in the other cells they come from "
                     "the session events, merged in time with the stop checks (per-branch "
                     "CI, the merge queue, or CI on STORM's shared workspace) and STORM's "
                     "write rejections. [notice]: a post-tool hook delivered a refresh "
                     "notice; [blocked]: the stop hook kept the agent working, with the "
                     "start of its message.\n\n")
        handle.write("\n".join(trace(r) for r in runs) + "\n")
    for row in aggregate(rows):
        sys.stdout.write(json.dumps(row) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
