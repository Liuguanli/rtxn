"""Two-model Copilot rerun. Model calls require --live. Never writes the old logs."""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import os
import subprocess
import tempfile
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any

from bench import equal_gate_live as gate
from bench import unbarriered_live as free
from pilot import cooper, cooper_tasks, fig1, notes, storm_live
from pilot.barrier_hook import OBSERVED, RELEASED, mark
from pilot.native import _exclude, _write
from pilot.native_tasks import Agent
from pilot.run import cli_version, stop
from rtxn.gitstore import MAIN_REF, Repo, git
from rtxn.validator import Validator

MODELS: tuple[str, ...] = ("claude-opus-5.5", "gpt-6.2-sol")
NEW_PROFILES = {
    "claude-opus-5.6": "claude-opus-5.5",
    "gpt-6.3-astra": "gpt-6.2-sol",
}
SESSION_CREDITS = 60
METHODS = ("git", "mq", "occ", "ctr", "storm", "rtxn")
MATRIX = {
    "sales": tuple(b for b in METHODS if b != "storm"),
    "shared": ("git", "storm", "rtxn"),
    "note": METHODS,
    "checks": METHODS,
    "free": METHODS,
    "click": METHODS,
}
EXTRA = {
    "sales": ("occ", "ctr"),
    "shared": ("git",),
    "note": ("mq", "occ", "ctr", "storm"),
    "checks": ("git", "storm"),
    "free": ("mq", "occ", "ctr", "storm"),
}
Row = dict[str, Any]


def use_new_models() -> None:
    """Select the new CLI cohort only in the process running the experiment."""
    global MODELS
    MODELS = tuple(NEW_PROFILES)
    cooper.MODELS = {
        **cooper.MODELS,
        **{
            name: replace(cooper.MODELS[profile], name=name)
            for name, profile in NEW_PROFILES.items()
        },
    }


@dataclass(frozen=True)
class CodeTask:
    agents: tuple[Agent, Agent]
    files: dict[str, str]
    python: Path
    import_root: str


@dataclass(frozen=True)
class Trial:
    suite: str
    method: str
    model: str
    rep: int

    @property
    def extension(self) -> bool:
        return self.method in EXTRA.get(self.suite, ())

    @property
    def path(self) -> Path:
        return Path(self.suite, self.method, self.model, f"r{self.rep}.json")

    @property
    def timeout(self) -> float:
        return 1800 if self.suite == "click" else 900

    @property
    def barrier(self) -> bool:
        return self.suite in ("sales", "shared", "checks")


def plan() -> Iterator[Trial]:
    for rep in (1, 2, 3):
        for suite, methods in MATRIX.items():
            order = methods[rep - 1 :] + methods[: rep - 1]
            for method in order:
                for model in MODELS:
                    yield Trial(suite, method, model, rep)


def agents(t: Trial) -> tuple[Any, ...]:
    if t.suite in ("sales", "shared"):
        return fig1.AGENTS
    if t.suite == "note":
        return (notes.WRITER,)
    if t.suite == "click":
        return cooper_tasks.agents()
    return (
        Agent("A", "rerun", "provider", free.PROMPT_A),
        Agent("B", "eval", "consumer", free.PROMPT_B),
    )


def shared_checkout(t: Trial, work: str, checks: str) -> dict[str, str]:
    ws = os.path.join(work, "ws")
    if t.suite == "shared":
        fig1._repo_at_s0(ws)
    elif t.suite == "note":
        ws = notes.seed_git(work)
    else:
        git(["init", "-q", "-b", "main", ws])
        for path, text in free._seed_files().items():
            _write(os.path.join(ws, path), text)
        git(["add", "-A"], cwd=ws)
        git(["commit", "-qm", "seed"], cwd=ws)
        _exclude(os.path.join(ws, ".git"))
    cmd = free._py(
        [
            "pilot.ci_hook",
            "--repo",
            ws,
            "--worktree",
            ws,
            "--snapshot",
            "--regress",
            "--acceptance",
            checks,
            "--state",
            os.path.join(work, "ci"),
        ]
    )
    hooks = {"agentStop": [free._entry(cmd)]}
    if t.barrier:
        marks = os.path.join(work, "barrier")
        if t.suite == "shared":
            hooks = fig1.hook_file([], cmd, marks, ws, t.timeout)["hooks"]
        else:
            hooks["postToolUse"] = [
                gate._barrier_post_entry(marks, ws, t.timeout, None)
            ]
    fig1._install(ws, {"version": 1, "hooks": hooks})
    names = [a.name for a in agents(t)]
    if t.method == "storm":
        fig1.start_storm(work, ws, names)
    return {name: ws for name in names}


def branches(t: Trial, work: str, code: CodeTask | None = None) -> dict[str, str]:
    repo = os.path.join(work, "repo")
    checks = os.path.join(work, "checks")
    if t.suite == "note":
        notes.seed_git(work)
        checks = notes.CHECKS
    elif t.suite == "sales":
        fig1._repo_at_s0(repo)
        checks = fig1.CHECKS
    else:
        git(["init", "-q", "-b", "main", repo])
        if code is not None:
            files = code.files
        elif t.suite == "click":
            files, checks = cooper_tasks.seed(), cooper_tasks.ACCEPTANCE
        else:
            files = free._seed_files()
            (gate._write_equal_checks if t.barrier else free._write_checks_dir)(checks)
        for path, text in files.items():
            _write(os.path.join(repo, path), text)
        git(["add", "-A"], cwd=repo)
        git(["commit", "-qm", "seed"], cwd=repo)
    role = "mq" if t.method == "mq" else "ci"
    dirs = {}
    for a in code.agents if code is not None else agents(t):
        cwd = os.path.join(work, a.name)
        git(["clone", "-q", "--shared", repo, cwd])
        git(["switch", "-qc", f"agent-{a.name}"], cwd=cwd)
        _exclude(os.path.join(cwd, ".git"))
        cmd = free._py(
            [
                f"pilot.{role}_hook",
                "--repo",
                repo if role == "mq" else cwd,
                "--worktree",
                cwd,
                "--agent",
                a.name,
                "--task",
                a.task,
                "--acceptance",
                checks,
                "--state",
                os.path.join(work, role),
            ]
        )
        if role == "mq":
            cmd.append("--standalone")
        hooks = {"agentStop": [free._entry(cmd, timeout=cooper.HOOK_TIMEOUT_S)]}
        if t.barrier and a.name == "B":
            marks = os.path.join(work, "barrier")
            if t.suite == "sales":
                hooks = fig1.hook_file([], cmd, marks, cwd, t.timeout)["hooks"]
            else:
                hooks["postToolUse"] = [
                    gate._barrier_post_entry(marks, cwd, t.timeout, None)
                ]
        fig1._install(cwd, {"version": 1, "hooks": hooks})
        dirs[a.name] = cwd
    return dirs


def prepare(t: Trial, work: str) -> dict[str, str]:
    b, mode = t.method, gate._rtxn_mode(t.method)
    marks = os.path.join(work, "barrier") if t.barrier else None
    if b in ("git", "mq") and t.suite != "shared":
        return branches(t, work)
    if t.suite == "sales":
        return fig1.prepare_rtxn(work, t.timeout, mode, standalone=True)
    if t.suite == "shared":
        if b == "rtxn":
            return fig1.prepare_shared(work, t.timeout)
        return shared_checkout(t, work, fig1.CHECKS)
    if t.suite == "note":
        if b == "storm":
            return shared_checkout(t, work, notes.CHECKS)
        return {"C": notes.prepare_rtxn(work, mode, standalone=True)}
    if t.suite == "click":
        if b == "storm":
            return cooper.prepare_storm(work)
        return cooper.prepare_rtxn(
            cooper.Run("click", mode, t.rep), work, standalone=True
        )
    checks = os.path.join(work, "checks")
    (gate._write_equal_checks if t.barrier else free._write_checks_dir)(checks)
    if b == "storm":
        return shared_checkout(t, work, checks)
    return gate._prepare_rtxn_mode_cell(
        b, work, checks, marks, t.timeout, standalone=True
    )[1]


def launch(
    t: Trial,
    root: Path,
    a: Any,
    tag: str,
    cwd: str,
    stack: ExitStack,
    code: CodeTask | None = None,
    *,
    session_credits: int | None = SESSION_CREDITS,
) -> subprocess.Popen:
    limit = (
        cooper.MODELS[t.model].max_credits if t.suite == "click" else session_credits
    )
    if tag == "B2" and limit is not None:
        spent = json.loads((root / "B-usage.json").read_bytes())["totalNanoAiu"]
        limit = int((limit * 1e9 - spent) / 1e9)
    args = argparse.Namespace(model=t.model, max_credits=limit)
    argv = cooper.copilot_argv(a, str(root), args, t.method)
    if t.suite in ("checks", "free", "note"):
        argv.remove("--no-custom-instructions")
    if tag != a.name:
        argv = [
            v.replace(f"/{a.name}-", f"/{tag}-") if v.startswith(str(root)) else v
            for v in argv
        ]
    argv.extend(
        [
            "--sandbox",
            "--disallow-temp-dir",
            "--deny-tool=url",
            "--deny-tool=write(.github/hooks/**)",
        ]
    )
    env = cooper_tasks.agent_env(cwd) if t.suite == "click" else dict(os.environ)
    home = root / f"home-{tag}"
    home.mkdir()
    # Hooks read the benchmark modules and coordinate through this trial's private store.
    paths = {"readonlyPaths": [gate.ROOT], "readwritePaths": [str(root)]}
    if code is not None:
        venv = code.python.parent.parent
        paths["readonlyPaths"].extend(
            [str(venv), str(code.python.resolve().parents[1])]
        )
        env.update(
            VIRTUAL_ENV=str(venv),
            PATH=str(code.python.parent) + os.pathsep + env["PATH"],
            PYTHONPATH=str(Path(cwd) / code.import_root),
            PYTHONDONTWRITEBYTECODE="1",
            TMPDIR=str(root),
        )
    if t.method == "storm":
        paths["readonlyPaths"].extend([storm_live.STORM_SYNC, storm_live.OH_EDITOR])
    if t.suite == "click":
        paths["readonlyPaths"].append(
            str(Path(cooper_tasks.python()).resolve().parents[1])
        )
    (home / "settings.json").write_text(
        json.dumps({"sandbox": {"userPolicy": {"filesystem": paths}}}), encoding="utf-8"
    )
    env.update(
        COPILOT_HOME=str(home),
        RTXN_HOME=str(root / f"state-{tag}"),
        RTXN_AGENT=a.name,
        RTXN_TASK=a.task,
    )
    return subprocess.Popen(
        argv,
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=stack.enter_context((root / f"{tag}-events.jsonl").open("wb")),
        stderr=stack.enter_context((root / f"{tag}-stderr.txt").open("wb")),
        start_new_session=True,
    )


def records(path: Path) -> list[Row]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def hooks(root: Path, name: str) -> list[Row]:
    keys = (
        "event",
        "outcome",
        "tests",
        "t0",
        "t1",
        "gave_up",
        "restart",
        "stale_notes",
    )
    result = []
    for folder in ("ci", "mq", "env/hooks", "shared/hooks"):
        for event in records(root / folder / f"{name}.events.jsonl"):
            if event.get("error"):
                raise RuntimeError(
                    f"{name} hook error in {folder}: {event['error'][-500:]}"
                )
            if event.get("event") in ("stop", "start") or event.get("refresh"):
                result.append({k: event[k] for k in keys if k in event})
    return result


def usage(root: Path, tag: str, model: str) -> Row:
    data = json.loads((root / f"{tag}-usage.json").read_bytes())
    metrics = data["modelMetrics"]
    if set(metrics) != {model} or data["aiCreditsStatus"] != "complete":
        raise RuntimeError(f"wrong model or incomplete accounting: {tag}")
    events = records(root / f"{tag}-events.jsonl")
    if any(
        e["type"] == "session.error" and e["data"].get("errorType") == "hook"
        for e in events
    ):
        raise RuntimeError(f"hook execution failed: {tag}")
    tools = [
        e["data"]["toolName"] for e in events if e["type"] == "tool.execution_start"
    ]
    storm = [
        server.get("status")
        for e in events
        if e["type"] == "session.mcp_servers_loaded"
        for server in e["data"]["servers"]
        if server.get("name") == "storm"
    ]
    return {
        "model": model,
        "storm": storm[-1] if storm else None,
        "usage": metrics[model]["usage"],
        "calls": tools,
        "credit_status": data["aiCreditsStatus"],
        "started": data["sessionStartTime"],
        "requests": metrics[model]["requests"]["count"],
        "totalNanoAiu": data["totalNanoAiu"],
    }


def exhausted(t: Trial, data: Row) -> bool:
    if t.method != "occ" or t.suite not in ("sales", "checks", "free"):
        return False
    if not any(e.get("restart") for e in data["hooks"]["B"]):
        return False
    charges = data["sessions"]
    if "B2" not in charges:
        return charges["B"]["totalNanoAiu"] > 30e9
    return (
        data["wall_s"] > t.timeout
        or sum(charges[a]["totalNanoAiu"] for a in ("B", "B2")) > 60e9
    )


def session_start(session: Row) -> float:
    return datetime.fromisoformat(session["started"].replace("Z", "+00:00")).timestamp()


def check_retry(t: Trial, data: Row) -> None:
    sessions = data["sessions"]
    stops = [e for e in data["hooks"].get("B", []) if e["event"] == "stop"]
    retry = (
        t.method == "occ"
        and t.suite in ("sales", "checks", "free")
        and any(e.get("restart") for e in stops)
    )
    if retry and "B2" not in sessions and exhausted(t, data):
        return
    if retry != ("B2" in sessions):
        raise ValueError(f"{t.path}: missing or unexpected retry")
    if not retry:
        return
    started = session_start(sessions["B2"])
    if not (
        any(e.get("restart") and e["t1"] <= started for e in stops)
        and any(
            (e.get("outcome", "").startswith("PUBLISHED") or e.get("gave_up"))
            and e["t1"] >= started
            for e in stops
        )
    ):
        raise ValueError(f"{t.path}: no separate retry decision")


def check_barrier(t: Trial, holds: list[Row]) -> None:
    if not t.barrier:
        if holds:
            raise ValueError(f"{t.path}: unexpected draft barrier")
        return
    if len(holds) != 1:
        raise ValueError(f"{t.path}: expected one draft barrier")
    hold = holds[0]
    requires_hook = t.method in ("occ", "ctr", "rtxn")
    if (
        hold.get("agent") != "B"
        or (requires_hook and "inner_exit" not in hold)
        or hold.get("inner_exit", 0) != 0
        or "inner_stdout" in hold
        or hold.get("held", {}).get("timeout")
        or hold.get("held", {}).get("waited_s", 0) <= 0
    ):
        raise ValueError(f"{t.path}: missing or broken draft barrier")


def terminal(t: Trial, events: list[Row]) -> bool:
    if not events or events[-1].get("event") != "stop":
        return False
    last = events[-1]
    status = last.get("outcome", "").partition(" ")[0]
    expected = {
        "git": "PASSED",
        "storm": "PASSED",
        "mq": "MERGED",
        "rtxn": "ADMITTED" if t.suite == "shared" else "PUBLISHED",
    }.get(t.method, "PUBLISHED")
    gave_up = last.get("gave_up") and status in {
        "REJECTED",
        "CONFLICT",
        "STALE",
        "ABORTED",
        "PAUSED",
        "RETRY_LATER",
    }
    return status == expected or bool(gave_up)


def require_trace(t: Trial, data: Row) -> None:
    if t.method == "storm" and any(
        s.get("storm") != "connected" for s in data["sessions"].values()
    ):
        raise ValueError(f"{t.path}: STORM editor did not connect")
    names = ("C",) if t.suite == "note" else ("A", "B")
    for name in names:
        events = data["hooks"].get(name, [])
        if not events or events[-1].get("event") != "stop":
            raise ValueError(f"{t.path}: no recorded stop decision for {name}")
    check_barrier(t, data.get("barrier", []))
    for name in names:
        last = data["hooks"][name][-1]
        if not terminal(t, data["hooks"][name]):
            raise ValueError(f"{t.path}: no terminal stop decision for {name}")
        if t.suite == "click":
            report = last.get("tests", "") + last["outcome"]
            if not any(
                mark in report
                for mark in ("tests pass", "tests fail: FAILED ", "tests fail: ERROR ")
            ):
                raise ValueError(f"{t.path}: no Click pytest evidence for {name}")
    check_retry(t, data)


class SessionTimeout(TimeoutError):
    def __init__(self, path: Path, running: list[str]) -> None:
        super().__init__(str(path))
        self.running = running


def sessions(
    t: Trial, root: Path, dirs: dict[str, str], code: CodeTask | None = None
) -> Row:
    tasks = {a.name: a for a in (code.agents if code is not None else agents(t))}
    marks = root / "barrier"
    start = time.monotonic()
    procs: dict[str, subprocess.Popen] = {}
    order: list[str] = []
    with ExitStack() as stack:
        try:
            for name, a in tasks.items():
                if not t.barrier or name != "A":
                    procs[name] = launch(t, root, a, name, dirs[name], stack, code)
            while len(order) < len(tasks):
                if time.monotonic() - start > t.timeout:
                    running = sorted(k for k, p in procs.items() if p.poll() is None)
                    raise SessionTimeout(t.path, running)
                for name, proc in procs.items():
                    if name not in order and proc.poll() is not None:
                        order.append(name)
                        if t.barrier and name == "A":
                            mark(str(marks), RELEASED, "A")
                if (
                    t.barrier
                    and "A" not in procs
                    and ((marks / OBSERVED).exists() or "B" in order)
                ):
                    procs["A"] = launch(t, root, tasks["A"], "A", dirs["A"], stack)
                time.sleep(0.2)
            if (
                t.method == "occ"
                and t.suite in ("sales", "checks", "free")
                and any(e.get("restart") for e in hooks(root, "B"))
                and json.loads((root / "B-usage.json").read_bytes())["totalNanoAiu"]
                <= 30e9
            ):
                (root / "env/hooks/B.state.json").unlink(missing_ok=True)
                if t.suite != "sales":
                    gate._write_rtxn_hook_file(
                        dirs["B"],
                        str(root / "env"),
                        "B",
                        "eval",
                        str(root / "checks"),
                        "occ",
                        max_blocks=6,
                    )
                procs["B2"] = launch(t, root, tasks["B"], "B2", dirs["B"], stack)
                procs["B2"].wait(timeout=max(0, t.timeout - (time.monotonic() - start)))
        finally:
            for proc in procs.values():
                if proc.poll() is None:
                    stop(proc)
    for tag, proc in procs.items():
        if proc.returncode:
            reason = (root / f"{tag}-stderr.txt").read_text(errors="replace")[-300:]
            raise RuntimeError(
                f"CLI failure {proc.returncode}: {t.path} {tag}: {reason}"
            )
    return {
        "wall_s": round(time.monotonic() - start, 3),
        "finish": order,
        "sessions": {tag: usage(root, tag, t.model) for tag in procs},
        "hooks": {name: hooks(root, name) for name in tasks},
        "barrier": records(marks / "barrier.jsonl"),
    }


def current_csv(text: str) -> bool:
    table = list(csv.reader(io.StringIO(text)))
    return (
        len(table) == 3
        and table[0] == ["index", "us_per_query"]
        and sorted(table[1:]) == [["btree", "130"], ["ours", "100"]]
    )


def free_result(facts: Row) -> str:
    if facts["producer"] and facts["abstract"] == "fresh":
        if facts["eval"] == "fresh":
            return "output"
        if (
            facts["eval"] == facts["note"] == "stale"
            and facts["reader_first"]
            and facts["flagged"]
        ):
            return "alert"
    return "failure"


def paper_result(t: Trial, root: Path, dirs: dict[str, str], order: list[str]) -> Row:
    checks = str(root / "checks")
    flagged = False
    if t.method == "storm":
        repo = fig1._commit_directory(dirs["A"])
    elif t.method in ("git", "mq"):
        repo = Repo(str(root / "repo/.git"))
        if t.method == "git":
            free._collect_cell_outcome("git", str(root / "repo"), dirs, order, checks)
        else:
            landed = root / "mq/landed.json"
            order = [
                {"rerun": "A", "eval": "B"}[task]
                for task in (json.loads(landed.read_bytes()) if landed.exists() else [])
            ]
    else:
        _, flagged, _, order = free._collect_cell_outcome(
            t.method, str(root / "env"), dirs, [], checks
        )
        env = gate.open_environment(str(root / "env"), checks)
        repo = env.repo
        env.store.close()
    head = repo.resolve(MAIN_REF)
    files = {
        p: repo.get_blob(blob)
        for p, blob in repo.tree_map(head).items()
        if p
        in (
            "paper/abstract.tex",
            "paper/eval.tex",
            "paper/discussion.tex",
            "AGENTS.md",
            "results/point_lookup.csv",
        )
    }
    facts = {
        "producer": current_csv(files.get("results/point_lookup.csv", "")),
        "abstract": free._classify_claim(files.get("paper/abstract.tex")),
        "eval": free._classify_claim(files.get("paper/eval.tex")),
        "note": free._classify_claim(files.get("AGENTS.md")),
        "reader_first": order[:1] == ["B"],
        "flagged": bool(flagged),
    }
    if t.barrier:
        report = Validator(checks, str(root / "final")).validate(
            repo, head, list(gate.TASKS)
        )
        return {
            "outcome": "output" if report.passed else "failure",
            "tests": report.render(),
            "facts": facts,
            "files": files,
        }
    return {"outcome": free_result(facts), "facts": facts, "files": files}


def finish(t: Trial, root: Path, dirs: dict[str, str], order: list[str]) -> Row:
    work, b = str(root), t.method
    if b == "git" and t.suite != "shared":
        for name, cwd in dirs.items():
            git(
                ["fetch", "-q", "--no-tags", cwd, f"HEAD:refs/heads/agent-{name}"],
                cwd=str(root / "repo"),
            )
    if t.suite in ("checks", "free"):
        return paper_result(t, root, dirs, order)
    if t.suite == "click":
        fn = {
            "git": cooper.finish_baseline,
            "mq": cooper.finish_mq,
            "storm": cooper.finish_storm,
        }.get(b, cooper.finish_rtxn)
        final = fn(work)["final"]
    elif t.suite == "note":
        if b in ("mq", "storm"):
            repo = (
                fig1._commit_directory(dirs["C"])
                if b == "storm"
                else Repo(str(root / "repo/.git"))
            )
            final = notes._final(work, repo, repo.resolve(MAIN_REF))
        else:
            final = notes.finish(work, b)["final"]
    else:
        if t.suite == "shared":
            b = "shared" if b == "rtxn" else "storm"
        final = fig1.finish(work, b)["final"]
    evidence = {
        "outcome": "output" if final["passed"] else "failure",
        "tests": final["tests"],
    }
    if t.suite != "click":
        evidence["files"] = {
            p: v
            for p, v in final["files"].items()
            if p
            in (
                "data.csv",
                "analysis.md",
                "results.md",
                "paper/eval.tex",
                "AGENTS.md",
                "results/point_lookup.csv",
            )
        }
    else:
        evidence["changes"] = {
            p: hashlib.sha256(v.encode()).hexdigest() for p, v in final["files"].items()
        }
    return evidence


def run(t: Trial, output: Path) -> None:
    destination = output / t.path
    if destination.exists():
        require_trace(t, json.loads(destination.read_bytes()))
        return
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="rxpair-") as tmp:
        root = Path(tmp).resolve()
        try:
            dirs = prepare(t, str(root))
            data = sessions(t, root, dirs)
            require_trace(t, data)
            verdict = finish(t, root, dirs, data["finish"])
            if exhausted(t, data):
                verdict.update(outcome="failure", budget_exhausted=True)
        finally:
            for daemons in (fig1._DAEMONS, cooper._DAEMONS):
                daemon = daemons.pop(str(root), None)
                if daemon is not None:
                    stop(daemon)
        data["editor_ops"] = records(root / "storm/ops.jsonl")
        row = {**asdict(t), "cli": cli_version(), **data, **verdict}
        with destination.open("x", encoding="utf-8") as stream:
            json.dump(row, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
        print(t.path, row["outcome"], row["wall_s"], flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="spends Copilot credits")
    parser.add_argument("--new-models", action="store_true", help="Opus 5.6 and Astra")
    parser.add_argument("--out", type=Path)
    parser.add_argument("--only", help="comma-separated suite:method pairs")
    parser.add_argument("--rep", type=int, choices=(1, 2, 3))
    parser.add_argument(
        "--extension", action="store_true", help="only previously missing cells"
    )
    parser.add_argument("--workers", type=int, default=2)
    args = parser.parse_args()
    if args.new_models:
        use_new_models()
    if args.out is None:
        args.out = Path(
            "build/paired-new/live" if args.new_models else "build/paired/live"
        )
    selected = args.only.split(",") if args.only else []
    trials = [
        t
        for t in plan()
        if (not selected or f"{t.suite}:{t.method}" in selected)
        and (not args.rep or t.rep == args.rep)
        and (not args.extension or t.extension)
    ]
    if not trials or os.environ.get("RTXN_STORE"):
        raise SystemExit("select valid cells and unset RTXN_STORE")
    if not args.live:
        for t in trials:
            print(t.path)
        return
    if any(t.suite == "click" for t in trials):
        cooper_tasks.prepare()
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        for start in range(0, len(trials), args.workers):
            list(
                pool.map(
                    lambda t: run(t, args.out), trials[start : start + args.workers]
                )
            )


if __name__ == "__main__":
    main()
