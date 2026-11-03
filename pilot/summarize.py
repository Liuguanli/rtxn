"""Derive the pilot tables from the evidence in logs/pilot/.

    python3 -B -m pilot.summarize [--logs logs/pilot] [--out results]
writes ``results/pilot_runs.csv`` (one row per run), ``results/pilot.csv`` (per pair
and strategy), and ``results/pilot_traces.md`` (agent B's tool calls in every run).
All numbers come from the recorded logs: the barrier proxy's JSON-RPC log (tool
calls), the Copilot CLI usage file (model requests, tokens, AI credits), and the
independent re-validation of the final main (``final.json``). Each row also records
the run's settings (model, CLI version, credit cap per agent, time limit in minutes),
and each agent's session events are checked against the fixed profile: the model was
offered exactly the gateway tools, rtxn was the only enabled MCP server, and every
tool call was a gateway call that the proxy logged. The ``problems`` column lists
any deviation, timeout, non-zero exit, or incomplete credit accounting.
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import statistics
import sys
from dataclasses import dataclass, replace
from typing import Any, Dict, List, Optional, Tuple

from rtxn.agent_config import COPILOT_TOOLS

from .run import LOGS, ROOT

RESULTS = os.path.join(ROOT, "results")
# Tool calls with which agent B starts to handle a concurrent change.
REACTIONS = ("notifications", "refresh", "abort", "begin")
WRITES = ("write", "edit")
FOOTER = "pending notification"


@dataclass(frozen=True)
class Call:
    t: float
    name: str
    args: Dict[str, Any]
    text: str = ""       # first content item of the response
    footer: bool = False  # the response carried a pending-notification footer
    error: bool = False
    done: Optional[float] = None


def read_proxy_log(path: str) -> Tuple[List[Call], List[Dict[str, Any]]]:
    """The agent's tool calls in request order, and the barrier's events."""
    calls: List[Call] = []
    events: List[Dict[str, Any]] = []
    pending: Dict[Any, int] = {}
    if not os.path.exists(path):
        return calls, events
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            rec = json.loads(line)
            msg = rec["msg"]
            if rec["dir"] == "barrier":
                events.append(dict(msg, t=rec["t"]))
            elif not isinstance(msg, dict):
                continue
            elif rec["dir"] == "c2s" and msg.get("method") == "tools/call":
                params = msg.get("params") or {}
                pending[msg.get("id")] = len(calls)
                calls.append(Call(rec["t"], str(params.get("name")),
                                  params.get("arguments") or {}))
            elif rec["dir"] == "s2c" and msg.get("id") in pending:
                index = pending.pop(msg["id"])
                result = msg.get("result") or {}
                content = [c for c in result.get("content") or [] if isinstance(c, dict)]
                text = content[0].get("text", "") if content else json.dumps(msg.get("error"))
                calls[index] = replace(
                    calls[index], text=text, done=rec["t"],
                    footer=any(FOOTER in c.get("text", "") for c in content[1:]),
                    error=bool(result.get("isError")) or "error" in msg)
    return calls, events


def outcome(call: Call) -> str:
    return call.text.split()[0].rstrip(":") if call.text.strip() else "none"


def commits(calls: List[Call]) -> List[str]:
    return [outcome(c) for c in calls if c.name == "commit"]


def held(events: List[Dict[str, Any]]) -> float:
    return sum(e.get("waited_s", 0.0) for e in events
               if e.get("event") in ("release", "timeout", "client-gone"))


def load(path: str) -> Dict[str, Any]:
    if not os.path.exists(path):
        return {}
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


def usage(run_dir: str, agent: str) -> Dict[str, float]:
    data = load(os.path.join(run_dir, f"{agent}-usage.json"))
    models = list((data.get("modelMetrics") or {}).values())
    tokens = models[0].get("usage", {}) if models else {}
    return {"requests": sum(m.get("requests", {}).get("count", 0) for m in models),
            "input": tokens.get("inputTokens", 0), "output": tokens.get("outputTokens", 0),
            "cache_read": tokens.get("cacheReadTokens", 0),
            "credits": data.get("totalNanoAiu", 0) / 1e9,
            "api_s": data.get("totalApiDurationMs", 0) / 1000.0,
            "credit_status": data.get("aiCreditsStatus", "missing")}


def profile_problems(run_dir: str, agent: str, logged_calls: int) -> List[str]:
    """How an agent's session events deviate from the fixed Copilot profile."""
    offered: List[List[str]] = []
    servers: List[Dict[str, Any]] = []
    called: List[str] = []
    path = os.path.join(run_dir, f"{agent}-events.jsonl")
    if os.path.exists(path):
        with open(path, encoding="utf-8") as handle:
            for line in handle:
                if not line.strip():
                    continue
                event = json.loads(line)
                kind, data = event.get("type"), event.get("data") or {}
                if kind == "session.usage_checkpoint" and "tools" in data:
                    offered.append(sorted(data["tools"]))
                elif kind == "session.mcp_servers_loaded":
                    servers.append(data)
                elif kind == "tool.execution_start":
                    called.append(str(data.get("toolName")))
    problems = []
    if not offered or any(tools != sorted(COPILOT_TOOLS) for tools in offered):
        problems.append(f"{agent}:offered-tools")
    if not servers or any([s.get("name") for s in d.get("servers", [])] != ["rtxn"]
                          or set(d.get("others", [])) - {"disabled"} for d in servers):
        problems.append(f"{agent}:mcp-servers")
    problems += [f"{agent}:called-{name}" for name in sorted(set(called) - set(COPILOT_TOOLS))]
    if len(called) != logged_calls:
        problems.append(f"{agent}:calls-{len(called)}-proxy-{logged_calls}")
    return problems


def reaction_split(calls: List[Call], t_pub: Optional[float]) -> Tuple[int, int]:
    """B's calls after A's publication: before it reacted, and from its reaction on."""
    after = [c for c in calls if t_pub is not None and c.t > t_pub]
    first = next((i for i, c in enumerate(after) if c.name in REACTIONS), len(after))
    return first, len(after) - first


def rework(calls: List[Call], t_pub: Optional[float]) -> Tuple[int, int]:
    """Whether B reacted to A's publication before its next commit, and how many files
    it had written before that reaction it wrote again afterwards."""
    after = [i for i, c in enumerate(calls) if t_pub is not None and c.t > t_pub]
    react = next((i for i in after if calls[i].name in REACTIONS), None)
    if react is None:
        return 0, 0
    commit = next((i for i in after if calls[i].name == "commit"), len(calls))
    before = {c.args.get("path") for c in calls[:react] if c.name in WRITES}
    again = {c.args.get("path") for c in calls[react:] if c.name in WRITES}
    return int(react < commit), len(before & again)


def run_row(run_dir: str) -> Dict[str, Any]:
    meta = load(os.path.join(run_dir, "run.json"))
    final = meta.get("final", {})
    t_pub = (meta.get("barrier", {}).get("published") or {}).get("t")
    b_calls, b_events = read_proxy_log(os.path.join(run_dir, "B-mcp.jsonl"))
    a_calls, a_events = read_proxy_log(os.path.join(run_dir, "A-mcp.jsonl"))
    a_use, b_use = usage(run_dir, "A"), usage(run_dir, "B")
    before, after = reaction_split(b_calls, t_pub)
    early, rewritten = rework(b_calls, t_pub)
    agents = meta.get("agents", {})
    b_info = agents.get("B", {})
    b_session = b_info.get("end", 0.0) - b_info.get("start", 0.0)
    problems = [f"{n}:timeout" for n, i in agents.items() if i.get("timed_out")]
    problems += [f"{n}:exit{i.get('exit')}" for n, i in agents.items() if i.get("exit")]
    problems += [f"{n}:credits-{u['credit_status']}" for n, u in (("A", a_use), ("B", b_use))
                 if n in agents and u["credit_status"] != "complete"]
    for name in sorted(agents):
        logged = len(read_proxy_log(os.path.join(run_dir, f"{name}-mcp.jsonl"))[0])
        problems += profile_problems(run_dir, name, logged)
    barrier = [f"{e.get('event')}:{e.get('what')}" for e in a_events + b_events
               if e.get("event") in ("timeout", "client-gone") and e.get("what")]
    return {
        "run": meta.get("run"), "pair": meta.get("pair") or "adversarial",
        "strategy": meta.get("strategy"), "rep": meta.get("rep"),
        "model": meta.get("model"), "cli": str(meta.get("cli", "")).rstrip("."),
        "max_credits": meta.get("max_ai_credits"),
        "timeout_min": (meta["timeout_s"] / 60 if isinstance(meta.get("timeout_s"), (int, float))
                        else None),
        "correct": int(bool(final.get("passed"))), "main": final.get("main"),
        "tests": final.get("tests"),
        "a_published": int("PUBLISHED" in commits(a_calls)),
        "b_published": int("PUBLISHED" in commits(b_calls)),
        "b_commits": ">".join(commits(b_calls)) or "none",
        "a_calls": len(a_calls), "b_calls": len(b_calls),
        "b_denied": sum(c.text.startswith("DENIED") for c in b_calls),
        "b_rejected": sum(outcome(c) == "REJECTED" for c in b_calls),
        "b_notified": int(any(c.footer for c in b_calls)),
        "b_calls_before_reaction": before, "b_calls_from_reaction": after,
        "b_early": early, "b_rewritten": rewritten,
        "a_requests": a_use["requests"], "b_requests": b_use["requests"],
        "b_input_tokens": b_use["input"], "b_cache_read_tokens": b_use["cache_read"],
        "b_output_tokens": b_use["output"], "b_tokens": b_use["input"] + b_use["output"],
        "a_credits": round(a_use["credits"], 3), "b_credits": round(b_use["credits"], 3),
        "b_api_s": round(b_use["api_s"], 1),
        "b_hold_s": round(held(b_events), 1),
        "b_active_s": round(b_session - held(b_events), 1),
        "wall_s": round(meta.get("wall_s", 0.0), 1),
        "barrier": ";".join(barrier) or "ok", "problems": ";".join(problems) or "none",
    }


def _stat(values: List[float]) -> str:
    if not values:
        return ""
    mean = statistics.mean(values)
    return (f"{mean:.1f}" if min(values) == max(values)
            else f"{mean:.1f} [{min(values):g}-{max(values):g}]")


def aggregate(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    out = []
    keys = sorted({(r["pair"], r["strategy"]) for r in rows},
                  key=lambda k: (["dep", "unrelated", "none", "adversarial"].index(k[0]),
                                 ["reactive", "ctr", "occ"].index(k[1])))
    for pair, strategy in keys:
        group = [r for r in rows if (r["pair"], r["strategy"]) == (pair, strategy)]
        stat = {f: _stat([float(r[f]) for r in group]) for f in (
            "b_calls", "b_calls_before_reaction", "b_calls_from_reaction", "b_rewritten",
            "b_requests", "b_tokens", "b_credits", "a_credits", "b_active_s", "wall_s")}
        out.append({"pair": pair, "strategy": strategy, "runs": len(group),
                    "correct": sum(r["correct"] for r in group),
                    "b_published": sum(r["b_published"] for r in group),
                    "b_notified": sum(r["b_notified"] for r in group),
                    "b_early": sum(r["b_early"] for r in group),
                    "with_problems": sum(r["problems"] != "none" or r["barrier"] != "ok"
                                         for r in group), **stat})
    return out


def trace(run_dir: str) -> str:
    """One line per run: B's calls, A's publication point, holds, and notices."""
    meta = load(os.path.join(run_dir, "run.json"))
    t_pub = (meta.get("barrier", {}).get("published") or {}).get("t")
    calls, events = read_proxy_log(os.path.join(run_dir, "B-mcp.jsonl"))
    holds = {round(e["t"], 3): e for e in events if e.get("event") == "hold"}
    parts: List[str] = []
    shown = False
    for call in calls:
        if t_pub is not None and not shown and call.t > t_pub:
            parts.append("**[A publishes]**")
            shown = True
        arg = call.args.get("path") or call.args.get("needle") or ""
        item = f"{call.name} {arg}".strip()
        if call.name == "commit" or call.error:
            item += f" -> {outcome(call)}"
        if call.done and any(call.t <= t <= call.done for t in holds):
            item += " (held)"
        if call.footer:
            item += " [notice]"
        parts.append(item)
    return f"- `{meta.get('run')}` ({meta.get('final', {}).get('tests')}): " + "; ".join(parts)


def write_csv(path: str, rows: List[Dict[str, Any]]) -> None:
    with open(path, "w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--logs", default=LOGS, help="recorded runs (default: logs/pilot)")
    parser.add_argument("--out", default=RESULTS, help="output directory (default: results)")
    args = parser.parse_args(argv)
    runs = sorted(d for d in os.listdir(args.logs)
                  if os.path.exists(os.path.join(args.logs, d, "run.json"))) \
        if os.path.isdir(args.logs) else []
    if not runs:
        sys.stderr.write(f"no recorded runs in {args.logs}\n")
        return 1
    rows = [run_row(os.path.join(args.logs, r)) for r in runs]
    os.makedirs(args.out, exist_ok=True)
    write_csv(os.path.join(args.out, "pilot_runs.csv"), rows)
    write_csv(os.path.join(args.out, "pilot.csv"), aggregate(rows))
    with open(os.path.join(args.out, "pilot_traces.md"), "w", encoding="utf-8") as handle:
        handle.write("# Pilot traces: agent B's tool calls\n\n"
                     "Generated by `python3 -B -m pilot.summarize` from `logs/pilot/`.\n"
                     "(held): the barrier delayed the response; [notice]: the response "
                     "carried a pending-notification footer.\n\n")
        handle.write("\n".join(trace(os.path.join(args.logs, r)) for r in runs) + "\n")
    for row in aggregate(rows):
        sys.stdout.write(json.dumps(row) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
