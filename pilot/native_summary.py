"""Derive the native-agent pilot tables from the evidence in logs/native/.

    python3 -B -m pilot.native_summary [--logs logs/native] [--out results]

writes ``results/native_runs.csv`` (one row per run), ``results/native.csv`` (per
cell), and ``results/native_traces.md`` (both agents' tool calls in every run). All
numbers come from the recorded logs: the Copilot CLI session events (tool calls, and
whether a hook's text reached the model), the CLI usage file (tokens, AI credits),
the hooks' own log (reads and writes captured, barrier holds, refreshes, and stop
outcomes), and the independent re-validation of the final main (``final.json``).
Each session is checked against the fixed profile: the model was offered exactly
the product's own tools, no MCP server was enabled, every tool call used one of
those tools, and (with rtxn) every tool call ran the post-tool hook. The
``problems`` column lists any deviation, timeout, non-zero exit, hook error, or
incomplete credit accounting.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from datetime import datetime
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .native import BASELINE, CELLS, LOGS, TOOLS
from .run import ROOT, TABLES
from .summarize import _stat, load, usage, write_csv

RESULTS = os.path.join(ROOT, "results")
MARK = "[rtxn]"  # every text the hooks add to the agent's context starts with this
CONFLICTS = ("STALE", "ABORTED")  # stop outcomes caused by another agent's publication

Entry = Dict[str, Any]


def _epoch(stamp: str) -> float:
    return datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()


def _jsonl(path: str) -> List[Entry]:
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]


def session(run_dir: str, agent: str) -> Dict[str, Any]:
    """The agent's tool calls, hook texts that reached the model, and its profile."""
    calls: List[Tuple[float, str, Entry]] = []
    offered: List[List[str]] = []
    servers: List[Entry] = []
    names: Dict[str, str] = {}
    nonexistent: Dict[str, int] = {}  # calls the CLI refused: no tool of that name
    seen = failed = 0
    for event in _jsonl(os.path.join(run_dir, f"{agent}-events.jsonl")):
        kind, data = event.get("type"), event.get("data") or {}
        if kind == "tool.execution_start":
            calls.append((_epoch(event["timestamp"]), str(data.get("toolName")),
                          data.get("arguments") or {}))
            names[str(data.get("toolCallId"))] = str(data.get("toolName"))
        elif kind in ("tool.execution_complete", "user.message"):
            seen += MARK in json.dumps(data.get("result") if kind != "user.message"
                                       else data.get("content"), ensure_ascii=False)
            failed += kind == "tool.execution_complete" and data.get("success") is False
            name = names.get(str(data.get("toolCallId")), "")
            if (kind == "tool.execution_complete" and data.get("success") is False and name
                    and f"Tool '{name}' does not exist" in json.dumps(data.get("result"))):
                nonexistent[name] = nonexistent.get(name, 0) + 1
        elif kind == "session.usage_checkpoint" and "tools" in data:
            offered.append(sorted(data["tools"]))
        elif kind == "session.mcp_servers_loaded":
            servers.append(data)
    return {"calls": calls, "failed": failed, "seen": seen, "offered": offered,
            "servers": servers, "nonexistent": nonexistent}


def profile_problems(agent: str, info: Dict[str, Any], hooks: List[Entry], rtxn: bool,
                     allowed: Optional[Sequence[str]] = None,
                     servers: Sequence[str] = ()) -> List[str]:
    """Deviations from the profile: exactly ``TOOLS`` offered, or, with ``allowed`` (a
    run's allowlist, as models get different subsets of it), nothing outside it; and
    connected MCP servers: exactly ``servers`` (none but a baseline's own, e.g. STORM's)."""
    problems = []
    tools = set(allowed if allowed is not None else TOOLS)
    if not info["offered"] or any((set(t) - tools) if allowed is not None else t != sorted(tools)
                                  for t in info["offered"]):
        problems.append(f"{agent}:offered-tools")
    expected = {name: "connected" for name in servers}
    if not info["servers"] or any(
            {s.get("name"): s.get("status") for s in d.get("servers") or []} != expected
            or set(d.get("others", [])) - {"disabled"} for d in info["servers"]):
        problems.append(f"{agent}:mcp-servers")
    # A call outside the profile that ran; the CLI refuses a tool name that does not
    # exist (a model's slip, e.g. "str_replace"), which gives the agent nothing.
    called: Dict[str, int] = {}
    for _, name, _ in info["calls"]:
        called[name] = called.get(name, 0) + 1
    refused = info.get("nonexistent", {})
    problems += [f"{agent}:called-{name}" for name in sorted(set(called) - tools)
                 if refused.get(name, 0) < called[name]]
    if rtxn:
        # The CLI runs the post-tool hook only for calls that succeed; a failed call
        # (e.g. an edit without a path) reads and writes nothing.
        posts = sum(e.get("event") == "post" for e in hooks)
        succeeded = len(info["calls"]) - info.get("failed", 0)
        if posts != succeeded:
            problems.append(f"{agent}:post-hooks-{posts}-succeeded-calls-{succeeded}")
        if not any(e.get("event") == "stop" for e in hooks):
            problems.append(f"{agent}:no-stop-hook")
        problems += [f"{agent}:hook-error" for e in hooks if e.get("error")][:1]
    return problems


def _status(entry: Entry) -> str:
    return str(entry.get("outcome") or "").split(" ", 1)[0]


def outcomes(hooks: List[Entry]) -> List[str]:
    return [_status(e) for e in hooks if e.get("event") == "stop" and e.get("outcome")]


def conflict_signal(hooks: List[Entry]) -> Optional[Entry]:
    """The first hook reply that told the agent about the concurrent change: a
    refresh notice after a tool call, or a stop held back as STALE or ABORTED."""
    for entry in hooks:
        reply = entry.get("reply") or {}
        noticed = entry.get("event") == "post" and bool(entry.get("refresh")) and bool(reply)
        blocked = reply.get("decision") == "block" and _status(entry) in CONFLICTS
        if noticed or blocked:
            return entry
    return None


def captured(hooks: List[Entry], key: str) -> int:
    paths = set()
    for entry in hooks:
        value = entry.get(key) or []
        paths.update(value if isinstance(value, list) else list(value))
    return len(paths)


def run_row(run_dir: str) -> Dict[str, Any]:
    meta = load(os.path.join(run_dir, "run.json"))
    final, agents = meta.get("final", {}), meta.get("agents", {})
    rtxn = meta.get("cell") != BASELINE
    hooks = {a: _jsonl(os.path.join(run_dir, f"{a}-hook.events.jsonl")) for a in agents}
    info = {a: session(run_dir, a) for a in agents}
    use = {a: usage(run_dir, a) for a in agents}
    problems = [f"{n}:timeout" for n, i in agents.items() if i.get("timed_out")]
    problems += [f"{n}:exit{i.get('exit')}" for n, i in agents.items() if i.get("exit")]
    problems += [f"{n}:credits-{u['credit_status']}" for n, u in use.items()
                 if u["credit_status"] != "complete"]
    for name in sorted(agents):
        problems += profile_problems(name, info[name], hooks[name], rtxn)
    signal = conflict_signal(hooks.get("B", []))
    after = (sum(t > signal["t1"] for t, _, _ in info["B"]["calls"]) if signal else 0)
    holds = [e["barrier"].get("waited_s", 0.0) for e in hooks.get("B", [])
             if isinstance(e.get("barrier"), dict) and e["barrier"].get("until") == "published"]
    b_info = agents.get("B", {})
    b_session = b_info.get("end", 0.0) - b_info.get("start", 0.0)
    tables = load(os.path.join(run_dir, "metadata.json"))
    merges = final.get("merges") or []
    return {
        "run": meta.get("run"), "cell": meta.get("cell"), "rep": meta.get("rep"),
        "model": meta.get("model"), "cli": str(meta.get("cli", "")).rstrip("."),
        "max_credits": meta.get("max_ai_credits"),
        "timeout_min": round(meta.get("timeout_s", 0) / 60, 1),
        "correct": int(bool(final.get("passed"))), "main": final.get("main"),
        "tests": final.get("tests"),
        "merges": ",".join("clean" if m.get("clean") else "conflict" for m in merges),
        "a_outcomes": ">".join(outcomes(hooks.get("A", []))),
        "b_outcomes": ">".join(outcomes(hooks.get("B", []))),
        "b_hold_s": round(sum(holds), 1),
        "b_notified": int(signal is not None), "b_seen": info["B"]["seen"],
        "b_restarts": outcomes(hooks.get("B", [])).count("ABORTED"),
        "rejected": sum(outcomes(h).count("REJECTED") for h in hooks.values()),
        "gave_up": sum(bool(e.get("gave_up")) for h in hooks.values() for e in h),
        "a_calls": len(info["A"]["calls"]), "b_calls": len(info["B"]["calls"]),
        "b_calls_after_signal": after,
        "b_reads": captured(hooks.get("B", []), "reads"),
        "b_writes": captured(hooks.get("B", []), "writes"),
        "a_requests": use["A"]["requests"], "b_requests": use["B"]["requests"],
        "a_tokens": use["A"]["input"] + use["A"]["output"],
        "b_tokens": use["B"]["input"] + use["B"]["output"],
        "b_cache_read_tokens": use["B"]["cache_read"],
        "a_credits": round(use["A"]["credits"], 3), "b_credits": round(use["B"]["credits"], 3),
        "b_active_s": round(b_session - sum(holds), 1),
        "wall_s": round(meta.get("wall_s", 0.0), 1),
        **{f"rows_{t}": len(tables.get(t, [])) if rtxn else "" for t in TABLES},
        "problems": ";".join(problems) or "none",
    }


def aggregate(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    out = []
    for cell in CELLS:
        group = [r for r in rows if r["cell"] == cell]
        if not group:
            continue
        stat = {f: _stat([float(r[f]) for r in group]) for f in (
            "a_calls", "b_calls", "b_calls_after_signal", "b_hold_s", "b_requests", "a_tokens",
            "b_tokens", "a_credits", "b_credits", "b_active_s", "wall_s")}
        out.append({"cell": cell, "runs": len(group),
                    "correct": sum(r["correct"] for r in group),
                    "clean_merges": sum(r["merges"] == "clean,clean" for r in group)
                    if cell == BASELINE else "",
                    "b_notified": sum(r["b_notified"] for r in group),
                    "b_restarts": sum(r["b_restarts"] for r in group),
                    "rejected": sum(r["rejected"] for r in group),
                    "gave_up": sum(r["gave_up"] for r in group),
                    "with_problems": sum(r["problems"] != "none" for r in group), **stat})
    return out


def _brief(tool: Any, args: Any, cwd: str) -> str:
    if not isinstance(args, dict):  # e.g. apply_patch, whose argument is the patch text
        files = re.findall(r"^\*\*\* (?:Update|Add|Delete) File: (.+)$", str(args), re.M)
        args = {"path": ", ".join(files) or str(args).split("\n", 1)[0]}
    value = str(args.get("path") or args.get("command") or args.get("pattern") or "")
    if cwd and (value == cwd or value.startswith(cwd + os.sep)):
        value = os.path.relpath(value, cwd)
    return f"{tool} {value[:60]}".strip()


def trace(run_dir: str) -> str:
    """Each agent's tool calls (from the hook log) with holds, notices, and outcomes."""
    meta = load(os.path.join(run_dir, "run.json"))
    lines = [f"- `{meta.get('run')}` ({meta.get('final', {}).get('tests')})"]
    for agent, info in sorted(meta.get("agents", {}).items()):
        parts = []
        for entry in _jsonl(os.path.join(run_dir, f"{agent}-hook.events.jsonl")):
            reply = entry.get("reply") or {}
            item = (f"stop -> {_status(entry) or '?'}" if entry.get("event") == "stop"
                    else _brief(entry.get("tool"), entry.get("args") or {}, info.get("cwd", "")))
            barrier = entry.get("barrier")
            if isinstance(barrier, dict) and barrier.get("waited_s", 0) >= 0.5:
                item += f" (held {barrier['waited_s']:.0f} s)"
            if reply.get("additionalContext") and entry.get("refresh"):
                item += " [notice]"
            if reply.get("decision") == "block":
                item += " [blocked]"
            parts.append(item)
        if not parts:
            parts = [_brief(name, args, info.get("cwd", ""))
                     for _, name, args in session(run_dir, agent)["calls"]]
        lines.append(f"  - {agent}: " + "; ".join(parts))
    return "\n".join(lines)


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--logs", default=LOGS, help="recorded runs (default: logs/native)")
    parser.add_argument("--out", default=RESULTS, help="output directory (default: results)")
    args = parser.parse_args(argv)
    runs = sorted((d for d in os.listdir(args.logs)
                   if os.path.exists(os.path.join(args.logs, d, "run.json"))),
                  key=lambda d: (d.rsplit("-r", 1)[-1], CELLS.index(d.rsplit("-r", 1)[0]))) \
        if os.path.isdir(args.logs) else []
    if not runs:
        sys.stderr.write(f"no recorded runs in {args.logs}\n")
        return 1
    rows = [run_row(os.path.join(args.logs, r)) for r in runs]
    os.makedirs(args.out, exist_ok=True)
    write_csv(os.path.join(args.out, "native_runs.csv"), rows)
    write_csv(os.path.join(args.out, "native.csv"), aggregate(rows))
    with open(os.path.join(args.out, "native_traces.md"), "w", encoding="utf-8") as handle:
        handle.write("# Native-agent pilot traces\n\n"
                     "Generated by `python3 -B -m pilot.native_summary` from `logs/native/`.\n"
                     "Tool calls as seen by the hooks (the baseline has no hooks: tool names "
                     "only). (held): the barrier delayed the hook; [notice]: the hook's reply "
                     "carried a refresh notice; [blocked]: the stop hook kept the agent "
                     "working.\n\n")
        handle.write("\n".join(trace(os.path.join(args.logs, r)) for r in runs) + "\n")
    for row in aggregate(rows):
        sys.stdout.write(json.dumps(row) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
