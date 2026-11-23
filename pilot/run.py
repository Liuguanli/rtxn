"""Run the LLM pilot: two Copilot CLI agents on a fresh rtxn environment per run.

    python3 -B -m pilot.run                       # the 18 core runs (resumable)
    python3 -B -m pilot.run --set occ             # the dep pair under OCC (3 runs)
    python3 -B -m pilot.run --set adversarial     # one agent's bypass attempts
    python3 -B -m pilot.run --only dep-reactive-r1 --force

Run ``<pair>-<strategy>-r<rep>`` bootstraps snapshot S0 in a scratch directory
(``--work``, outside the repository), configures agent A (provider task) and agent
B (consumer task) with ``rtxn.agent_config`` behind the barrier proxy
(``pilot.barrier``), starts both Copilot CLI sessions at once with the same model
and credit limit, waits for both, re-validates the final main with the independent
validator, and copies the evidence to ``logs/pilot/<run>/``.
``python3 -B -m pilot.summarize`` derives ``results/pilot*.csv`` from that evidence.
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import shutil
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

from rtxn.agent_config import AgentConfig, write_agent_config
from rtxn.coordinator import CTR, OCC, REACTIVE
from rtxn.env import bootstrap, open_environment
from rtxn.gitstore import MAIN_REF

from .barrier import OBSERVED, PUBLISHED
from .tasks import (ACCEPTANCE, ADVERSARIAL_PROMPT, CONSUMER_PROMPT, CONSUMER_TASK,
                    PAIRS, ROOT, SEED, WATCHED, prompt)

logger = logging.getLogger("pilot")

MODEL = "claude-haiku-4.5"
LOGS = os.path.join(ROOT, "logs", "pilot")
WORK = "/tmp/rtxn-pilot"
REPS = 3
TABLES = ("txn", "read_set", "predicate_read", "write_set", "notification",
          "publication", "event_log")
# Kept although the CLI marks them ephemeral: they record the agent's tool profile.
CONFIG_EVENTS = ("session.info", "session.mcp_servers_loaded",
                 "session.mcp_server_tools_loaded", "session.tools_updated")
_HOME = os.path.expanduser("~")
_GRACE_S = 15


@dataclass(frozen=True)
class Agent:
    name: str
    task: str
    role: str  # barrier role
    prompt: str


@dataclass(frozen=True)
class Run:
    name: str
    pair: Optional[str]  # None: the adversarial session
    strategy: str
    rep: int

    def agents(self) -> List[Agent]:
        if self.pair is None:
            return [Agent("B", CONSUMER_TASK, "none", ADVERSARIAL_PROMPT)]
        pair = PAIRS[self.pair]
        return [Agent("A", pair.provider_task, "provider", prompt("A", pair.provider_prompt)),
                Agent("B", CONSUMER_TASK, "consumer", prompt("B", CONSUMER_PROMPT))]


def plan(which: str) -> List[Run]:
    core: List[Run] = []
    for rep in range(1, REPS + 1):
        order = (REACTIVE, CTR) if rep % 2 else (CTR, REACTIVE)  # alternate the order
        core += [Run(f"{p}-{s}-r{rep}", p, s, rep) for p in PAIRS for s in order]
    occ = [Run(f"dep-{OCC}-r{rep}", "dep", OCC, rep) for rep in range(1, REPS + 1)]
    adversarial = [Run("adversarial", None, REACTIVE, 1)]
    return {"core": core, "occ": occ, "adversarial": adversarial,
            "all": core + occ + adversarial}[which]


def redact(text: str) -> str:
    return text.replace(_HOME, "~")


def cli_version() -> str:
    out = subprocess.run(["copilot", "--version"], capture_output=True, text=True)
    return out.stdout.strip().splitlines()[0] if out.stdout.strip() else "unknown"


def route_through_barrier(config: AgentConfig, work: str, agent: Agent,
                          hold_timeout: float) -> None:
    """Prefix the agent's rtxn server command with the barrier proxy."""
    with open(config.copilot_mcp_config, encoding="utf-8") as handle:
        data = json.load(handle)
    server = data["mcpServers"]["rtxn"]
    inner = [server["command"], *server["args"]]
    server["command"] = sys.executable
    server["args"] = ["-B", "-m", "pilot.barrier", "--run-dir", work, "--agent", agent.name,
                      "--role", agent.role, "--watch", WATCHED,
                      "--hold-timeout", str(hold_timeout), "--", *inner]
    with open(config.copilot_mcp_config, "w", encoding="utf-8") as handle:
        json.dump(data, handle, indent=2)


def copilot_argv(config: AgentConfig, agent: Agent, work: str,
                 args: argparse.Namespace) -> List[str]:
    return config.copilot_argv(agent.prompt, args.model) + [
        "--output-format", "json",
        "--usage-output-file", os.path.join(work, f"{agent.name}-usage.json"),
        "--share", os.path.join(work, f"{agent.name}-session.md"),
        "--max-ai-credits", str(args.max_credits),
        "--allow-all-mcp-server-instructions", "--sync-session=off",
        "--log-dir", os.path.join(work, f"{agent.name}-cli-logs")]


def stop(proc: subprocess.Popen) -> None:
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(proc.pid, sig)
        except ProcessLookupError:
            return
        try:
            proc.wait(timeout=_GRACE_S)
            return
        except subprocess.TimeoutExpired:
            continue


def execute(run: Run, args: argparse.Namespace) -> Dict[str, Any]:
    """Run both agents to completion (or the wall-clock limit); return the run record."""
    work = os.path.join(args.work, run.name)
    shutil.rmtree(work, ignore_errors=True)
    root = os.path.join(work, "env")
    os.makedirs(root)
    bootstrap(root, SEED, ACCEPTANCE).store.close()
    meta: Dict[str, Any] = {
        "run": run.name, "pair": run.pair, "strategy": run.strategy, "rep": run.rep,
        "model": args.model, "cli": cli_version(), "max_ai_credits": args.max_credits,
        "timeout_s": args.timeout, "hold_timeout_s": args.hold_timeout, "agents": {}}
    procs: Dict[str, subprocess.Popen] = {}
    handles = []
    started = time.time()
    for agent in run.agents():
        config = write_agent_config(root, agent.name, agent.task, run.strategy, ACCEPTANCE)
        route_through_barrier(config, work, agent, args.hold_timeout)
        cwd = os.path.join(work, f"{agent.name}-cwd")  # empty: no project files or skills
        os.makedirs(cwd)
        out = open(os.path.join(work, f"{agent.name}-events.jsonl"), "wb")
        err = open(os.path.join(work, f"{agent.name}-stderr.txt"), "wb")
        handles += [out, err]
        procs[agent.name] = subprocess.Popen(
            copilot_argv(config, agent, work, args), cwd=cwd, stdin=subprocess.DEVNULL,
            stdout=out, stderr=err, start_new_session=True)
        meta["agents"][agent.name] = {"task": agent.task, "role": agent.role,
                                      "start": round(time.time(), 3), "timed_out": False}
    ended: Dict[str, float] = {}
    while len(ended) < len(procs):
        for name, proc in procs.items():
            if name not in ended and proc.poll() is not None:
                ended[name] = time.time()
        if len(ended) < len(procs) and time.time() > started + args.timeout:
            for name, proc in procs.items():
                if name not in ended:
                    meta["agents"][name]["timed_out"] = True
                    stop(proc)
                    ended[name] = time.time()
        time.sleep(0.5)
    for handle in handles:
        handle.close()
    for name, proc in procs.items():
        meta["agents"][name].update(end=round(ended[name], 3), exit=proc.wait())
    meta["wall_s"] = round(max(ended.values()) - started, 3)
    time.sleep(1)  # let the proxies log their exit
    return meta


def _copy(src: str, dest: str) -> None:
    if os.path.exists(src) and os.path.getsize(src) > 0:
        with open(src, encoding="utf-8", errors="replace") as handle:
            text = redact(handle.read())
        with open(dest, "w", encoding="utf-8") as handle:
            handle.write(text)


def _session_events(src: str, dest: str, keep: Tuple[str, ...] = ("rtxn",)) -> None:
    """Keep the persistent session events plus the configuration events; of the MCP
    servers, only those named in ``keep`` (the others: their status only)."""
    if not os.path.exists(src):
        return
    kept = []
    with open(src, encoding="utf-8", errors="replace") as handle:
        for line in handle:
            try:
                event = json.loads(line)
            except ValueError:
                continue
            kind = event.get("type")
            if event.get("ephemeral") and kind not in CONFIG_EVENTS:
                continue
            if kind == "session.mcp_servers_loaded":  # other servers: disabled, unnamed
                servers = event["data"].get("servers", [])
                event["data"] = {
                    "servers": [s for s in servers if s.get("name") in keep],
                    "others": sorted({s.get("status", "?") for s in servers
                                      if s.get("name") not in keep})}
            if kind == "session.usage_checkpoint":
                event["data"] = _checkpoint(event["data"])
            kept.append(json.dumps(event, ensure_ascii=False))
    with open(dest, "w", encoding="utf-8") as handle:
        handle.write(redact("\n".join(kept) + "\n"))


def _checkpoint(data: Dict[str, Any]) -> Dict[str, Any]:
    """Totals plus the tool list and system-prompt segments, without request ids."""
    out = {k: data[k] for k in ("totalNanoAiu", "totalPremiumRequests") if k in data}
    for state in data.get("promptCacheBreakState", []):
        for model in (state.get("models") or {}).values():
            out["model"] = model.get("model")
            out["tools"] = [t.get("name") for t in model.get("tools", [])]
            out["system_segments"] = [s.get("segment") for s in
                                      model.get("system_segments", [])]
    return out


def collect(run: Run, meta: Dict[str, Any], args: argparse.Namespace) -> str:
    work, dest = os.path.join(args.work, run.name), os.path.join(LOGS, run.name)
    shutil.rmtree(dest, ignore_errors=True)
    os.makedirs(dest)
    for agent in run.agents():
        name = agent.name
        _session_events(os.path.join(work, f"{name}-events.jsonl"),
                        os.path.join(dest, f"{name}-events.jsonl"))
        for suffix in ("usage.json", "session.md", "mcp.jsonl", "server.log", "stderr.txt"):
            _copy(os.path.join(work, f"{name}-{suffix}"), os.path.join(dest, f"{name}-{suffix}"))
    marks: Dict[str, Any] = {}
    for mark in (OBSERVED, PUBLISHED):
        path = os.path.join(work, "barrier", mark)
        if os.path.exists(path):
            with open(path, encoding="utf-8") as handle:
                who, when = handle.read().split()
            marks[mark] = {"agent": who, "t": float(when)}
    meta["barrier"] = marks
    env = open_environment(os.path.join(work, "env"), ACCEPTANCE)
    try:
        env.labels.sync(env.repo)
        main = env.repo.resolve(MAIN_REF)
        tasks = [a.task for a in run.agents()]
        report = env.validator.validate(env.repo, main, tasks)
        files = {path: env.repo.get_blob(oid) for path, oid in
                 sorted(env.repo.tree_map(main).items())}
        meta["final"] = {"main": env.labels.name(main), "oid": main, "tasks": tasks,
                         "passed": report.passed, "tests": report.render()}
        tables = {t: [dict(r) for r in env.store.conn.execute(f"SELECT * FROM {t}")]
                  for t in TABLES}
        history = env.repo.run(["log", "--first-parent", "--format=%H %s", "-p",
                                MAIN_REF]).stdout
    finally:
        env.store.close()
    _dump(os.path.join(dest, "final.json"), {**meta["final"], "files": files})
    _dump(os.path.join(dest, "metadata.json"), tables)
    with open(os.path.join(dest, "history.txt"), "w", encoding="utf-8") as handle:
        handle.write(redact(history))
    _dump(os.path.join(dest, "run.json"), meta)
    return dest


def _dump(path: str, data: Any) -> None:
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(redact(json.dumps(data, indent=1, ensure_ascii=False)) + "\n")


def spent_credits() -> float:
    total = 0.0
    for run in sorted(os.listdir(LOGS)) if os.path.isdir(LOGS) else []:
        for agent in ("A", "B"):
            path = os.path.join(LOGS, run, f"{agent}-usage.json")
            if os.path.exists(path):
                with open(path, encoding="utf-8") as handle:
                    total += json.load(handle).get("totalNanoAiu", 0) / 1e9
    return total


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--set", choices=("core", "occ", "adversarial", "all"), default="core")
    parser.add_argument("--only", default="", help="comma-separated run names")
    parser.add_argument("--force", action="store_true", help="re-run recorded runs")
    parser.add_argument("--model", default=MODEL)
    parser.add_argument("--max-credits", type=float, default=50.0,
                        help="AI-credit limit of each agent session")
    parser.add_argument("--budget", type=float, default=800.0,
                        help="stop starting runs once the recorded runs spent this many credits")
    parser.add_argument("--timeout", type=float, default=900.0, help="wall-clock limit per run")
    parser.add_argument("--hold-timeout", type=float, default=400.0)
    parser.add_argument("--work", default=WORK)
    parser.add_argument("--dry-run", action="store_true", help="list the runs and exit")
    args = parser.parse_args(argv)
    logging.basicConfig(stream=sys.stderr, level=logging.INFO, format="%(message)s")
    runs = plan("all" if args.only else args.set)
    if args.only:
        wanted = set(args.only.split(","))
        runs = [r for r in runs if r.name in wanted]
        missing = wanted - {r.name for r in runs}
        if missing:
            parser.error(f"unknown runs: {sorted(missing)}")
    for run in runs:
        recorded = os.path.exists(os.path.join(LOGS, run.name, "run.json"))
        if args.dry_run:
            logger.info("%s%s", run.name, " (recorded)" if recorded else "")
            continue
        if recorded and not args.force:
            logger.info("%s: recorded, skipped", run.name)
            continue
        spent = spent_credits()
        if spent >= args.budget:
            logger.info("budget reached (%.1f >= %.1f credits); stopping", spent, args.budget)
            return 3
        logger.info("%s: starting (%.1f credits spent so far)", run.name, spent)
        meta = execute(run, args)
        dest = collect(run, meta, args)
        logger.info("%s: %s, main %s, %s, %.0f s -> %s", run.name,
                    "PASS" if meta["final"]["passed"] else "FAIL", meta["final"]["main"],
                    meta["final"]["tests"], meta["wall_s"], os.path.relpath(dest, ROOT))
    return 0


if __name__ == "__main__":
    sys.exit(main())
