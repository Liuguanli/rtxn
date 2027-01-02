"""Live Copilot comparison on the two-worker AsynCodeBench v0.3 tasks.

This is an adaptation, not an official AsynCodeBench protocol. The four
publication gates use the same syntax check. The upstream evaluator scores
the final integrated checkout, never a draft missing the other assignment.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import subprocess
import tarfile
import tempfile
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from pathlib import Path

from bench import paired_live as live
from bench import paired_summary as audit
from bench import paper_replay
from pilot.native import begin_task
from rtxn.coordinator import Coordinator
from rtxn.env import bootstrap, file_lock, open_environment
from rtxn.gateway import Session
from rtxn.gitstore import MAIN_REF, Repo, git

TASKS = ("cachetools", "deprecated", "portalocker", "tinydb", "wcwidth")
METHODS = ("mq", "occ", "ctr", "rtxn")
MANIFESTS = Path("manifests/pilot/v0.3")
NANO = 1_000_000_000
RESERVE_PER_TRIAL = 2 * live.SESSION_CREDITS * 1.25
PROTECTION = """
(version 1)
(allow default)
(deny network*)
(deny file-read* (subpath "/Users") (subpath "/private/tmp") (subpath "/private/var/folders"))
(deny file-write*)
(allow file-read* (subpath (param "PY")) (subpath (param "ENV")) (subpath (param "WORK")))
(allow file-write* (subpath (param "WORK")) (literal "/dev/null"))
"""


def plan() -> Iterator[live.Trial]:
    for rep in (1, 2, 3):
        for i, task in enumerate(TASKS):
            offset = (i + rep - 1) % len(METHODS)
            for method in METHODS[offset:] + METHODS[:offset]:
                for model in live.NEW_PROFILES:
                    yield live.Trial(task, method, model, rep)


def pending(out: Path) -> Iterator[live.Trial]:
    return (trial for trial in plan() if not (out / trial.path).exists())


def charge(model: str, sessions: dict) -> int:
    if set(sessions) != {"A", "B"}:
        raise ValueError("incomplete worker receipts")
    for s in sessions.values():
        usage = s.get("usage", {})
        if (
            s.get("model") != model
            or s.get("credit_status") != "complete"
            or s.get("requests", 0) <= 0
            or s.get("totalNanoAiu", 0) <= 0
            or usage.get("inputTokens", 0) <= 0
            or usage.get("outputTokens", -1) < 0
        ):
            raise ValueError("invalid worker receipt")
    return sum(s["totalNanoAiu"] for s in sessions.values())


def spent(out: Path) -> int:
    return sum(
        charge(path.parent.name, json.loads(path.read_bytes())["sessions"])
        for path in out.glob("*/*/*/r*.json")
    )


def assignments(statement: str, roles: list[dict]) -> tuple[live.Agent, live.Agent]:
    if len(roles) != 2:
        raise ValueError("expected two workers")
    left, right = (set(r["writable_paths"]) for r in roles)
    if not left or not right or left & right:
        raise ValueError("expected disjoint worker assignments")
    if any(Path(p).is_absolute() or ".." in Path(p).parts for p in left | right):
        raise ValueError("invalid worker path")

    def agent(name: str, role: dict) -> live.Agent:
        prompt = (
            f"{statement}\n\nYour assignment: {role['role']}. "
            f"Edit only: {', '.join(role['writable_paths'])}. "
            "Another specialist handles the other assignment. Do not edit tests, "
            "commit, install packages, or access external sources. The checkout "
            "contains unfinished APIs. Use the preconfigured Python environment. "
            f"Primary tests: {', '.join(role['primary_test_targets'])}. "
            "Run relevant tests with python -m pytest -o addopts= -q. "
            "Finish your assignment even if other modules are still incomplete."
        )
        return live.Agent(name, role["agent_id"], "none", prompt)

    return agent("A", roles[0]), agent("B", roles[1])


@dataclass(frozen=True)
class Case:
    task: live.CodeTask
    sha: str
    paths: dict[str, list[str]]
    evaluator: list[str]
    probes: dict[str, list[str]]
    expected: dict


def seed(data: Path, name: str, sha: str) -> dict[str, str]:
    src = data / "repos" / name
    bench = data / "AsynCodeBench"
    overlays = json.loads(
        (bench / "configs/tasks/commit0_curated_tasks.v0.3.json").read_bytes()
    )
    archive = subprocess.check_output(["git", "archive", sha], cwd=src)
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
            tar.extractall(root, members=[m for m in tar if m.isfile()], filter="data")
        for item in overlays["tasks"]:
            if item["repository"] != name:
                continue
            if item["base_sha"] != sha:
                raise ValueError("overlay base mismatch")
            for patch in item["overlays"]:
                file = bench / patch["path"]
                if hashlib.sha256(file.read_bytes()).hexdigest() != patch["sha256"]:
                    raise ValueError("modified bootstrap patch")
                git(["apply", str(file.resolve())], cwd=tmp)
        files = {}
        for file in sorted(root.rglob("*")):
            if file.is_file():
                try:
                    files[file.relative_to(root).as_posix()] = (
                        file.read_bytes().decode()
                    )
                except UnicodeDecodeError:
                    if file.suffix not in (".bz2", ".jpg", ".jpeg", ".png"):
                        raise
        return files


def load(data: Path, name: str) -> Case:
    if name not in TASKS:
        raise ValueError("not a two-worker task")
    directory = data / "AsynCodeBench" / MANIFESTS

    def record(kind: str, suffix: str = "") -> dict:
        return json.loads(
            (directory / kind / f"commit0_{name}{suffix}.json").read_bytes()
        )

    task = record("tasks")
    scenarios = record("scenarios")["scenarios"]
    (scenario,) = [s for s in scenarios if s["execution_mode"] == "async_private"]
    if scenario["agent_count"] != 2 or scenario["task_id"] != task["task_id"]:
        raise ValueError("wrong scenario")
    roles = scenario["assignments"]
    agents = assignments(task["problem_statement"], roles)
    paths = {a.name: r["writable_paths"] for a, r in zip(agents, roles)}
    sha = task["upstream_version"]
    files = seed(data, name, sha)
    if any(path not in files for group in paths.values() for path in group):
        raise ValueError("missing assignment source")
    python = data.resolve() / "py3104" / name / "bin/python"
    code = live.CodeTask(agents, files, python, "src" if name == "cachetools" else ".")
    points = record("metrics", "_async_metrics")["dependency_points"]
    probes = {p["dependency_id"]: p["integrated_probe_tests"] for p in points}
    expected = record("quality")["evaluation_snapshots"][-2]
    return Case(code, sha, paths, task["evaluator_command"][1:], probes, expected)


def test_report(
    code: int, text: str, total: int, probes: dict[str, list[str]], stderr: str = ""
) -> dict:
    if (code == 4 and "ImportError while loading conftest" in stderr) or (
        code == 2
        and re.search(r"ERROR collecting|\b\d+ errors? during collection\b", text)
        and "KeyboardInterrupt" not in text + stderr
    ):
        return {
            "passed": False,
            "exit": code,
            "collection_error": True,
            "counts": {},
            "probes": {},
        }
    summary = text.strip().splitlines()[-1] if text.strip() else ""
    counts = {
        k.rstrip("s"): int(n)
        for n, k in re.findall(r"(\d+) (passed|failed|errors?|skipped)\b", summary)
    }
    if code not in (0, 1) or not counts:
        raise ValueError(f"missing evaluator evidence (exit {code}): {summary[:160]}")
    if code == 0 and (
        sum(counts.values()) != total
        or not counts.get("passed")
        or counts.get("failed")
        or counts.get("error")
    ):
        raise ValueError("incomplete passing suite")
    status: dict[str, set[str]] = {}
    for state, node in re.findall(
        r"^(PASSED|ERROR|FAILED) ([^ \n\[]+)", text, re.MULTILINE
    ):
        status.setdefault(node, set()).add(state)
    if code == 0 and any(p not in status for tests in probes.values() for p in tests):
        raise ValueError("missing dependency test")
    results = {
        key: all(status.get(p) == {"PASSED"} for p in tests)
        for key, tests in probes.items()
    }
    return {"passed": code == 0, "exit": code, "counts": counts, "probes": results}


def evaluate(case: Case, files: dict[str, str]) -> dict:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp).resolve()
        workspace = root / "project"
        for path, text in files.items():
            live._write(str(workspace / path), text)
        py = case.task.python
        env = {
            "HOME": str(root),
            "TMPDIR": str(root),
            "PATH": f"{py.parent}:/usr/bin:/bin",
            "PYTHONPATH": str(workspace / case.task.import_root),
            "PYTHONDONTWRITEBYTECODE": "1",
            "COLUMNS": "500",
        }
        args = [
            "/usr/bin/sandbox-exec",
            "-D",
            f"PY={py.resolve().parents[1]}",
            "-D",
            f"ENV={py.parent.parent}",
            "-D",
            f"WORK={root}",
            "-p",
            PROTECTION,
            str(py),
            *case.evaluator,
            "--tb=no",
            "--disable-warnings",
            "-rA",
        ]
        try:
            result = subprocess.run(
                args,
                cwd=workspace,
                env=env,
                capture_output=True,
                text=True,
                timeout=180,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return {"passed": False, "timeout": True, "counts": {}, "probes": {}}
        return test_report(
            result.returncode,
            result.stdout,
            case.expected["collected"],
            case.probes,
            result.stderr,
        )


def preflight(case: Case) -> None:
    check = (
        "import importlib.metadata as m, json, sys; "
        "print(json.dumps([sys.version.split()[0], {p:m.version(p) for p in sys.argv[1:]}]))"
    )
    packages = case.expected["dependency_versions"]
    runtime = subprocess.check_output([str(case.task.python), "-c", check, *packages])
    if json.loads(runtime) != [case.expected["python_version"], packages]:
        raise ValueError("wrong interpreter or packages")
    score = evaluate(case, case.task.files)
    for key in ("passed", "failed", "errors", "skipped"):
        if score["counts"].get(key.rstrip("s"), 0) != case.expected[key]:
            raise ValueError(f"seed test mismatch: {key} {score['counts']}")


def prepare(t: live.Trial, root: Path, case: Case) -> dict[str, str]:
    checks = root / "checks"
    folder = checks / "base" / "_gate"
    folder.mkdir(parents=True)
    paths = [path for group in case.paths.values() for path in group]
    (folder / "test_syntax.py").write_text(
        "from pathlib import Path\n\ndef test_syntax():\n"
        f"    for p in {paths!r}:\n"
        "        compile(Path(p).read_bytes(), p, 'exec')\n"
    )
    spec = {
        "python": str(case.task.python),
        "reset": ["_gate"],
        "args": ["--noconftest", "-o", "addopts=", "_gate/test_syntax.py"],
    }
    (checks / "suite.json").write_text(json.dumps(spec))
    if t.method == "mq":
        return live.branches(t, str(root), case.task)
    mode = live.gate._rtxn_mode(t.method)
    env = bootstrap(str(root / "env"), case.task.files, str(checks))
    dirs = {}
    try:
        live._exclude(str(Path(env.staging) / ".git"))
        for agent in case.task.agents:
            session = Session(env, Coordinator(env, mode), agent.name)
            begin_task(session, agent.task, True)
            cwd = session.workspace
            if not cwd:
                raise RuntimeError("missing private workspace")
            live.gate._write_rtxn_hook_file(
                cwd, env.root, agent.name, agent.task, str(checks), mode, max_blocks=6
            )
            dirs[agent.name] = cwd
    finally:
        env.store.close()
    return dirs


def publications(t: live.Trial, root: Path) -> tuple[Repo, dict[str, list[str]]]:
    if t.method == "mq":
        repo = Repo(str(root / "repo/.git"))
        return repo, {
            tag: sorted(repo.changed(e["main"], e["candidate"]))
            for tag in ("A", "B")
            for e in live.records(root / "mq" / f"{tag}.events.jsonl")
            if e.get("outcome") == "MERGED"
        }
    env = open_environment(str(root / "env"), str(root / "checks"))
    try:
        commits = env.store.conn.execute(
            "SELECT agent,commit_oid FROM txn WHERE state='COMMITTED'"
        )
        return env.repo, {
            agent: sorted(env.repo.changed(f"{oid}^", oid)) for agent, oid in commits
        }
    finally:
        env.store.close()


def finish(t: live.Trial, root: Path, case: Case) -> dict:
    repo, published = publications(t, root)
    head = repo.resolve(MAIN_REF)
    illegal = {
        a: sorted(set(paths) - set(case.paths[a])) for a, paths in published.items()
    }
    # Reconstruct from the trusted seed, never from worker-provided tests or config.
    files = dict(case.task.files)
    hashes = {}
    for group in case.paths.values():
        for path in group:
            files[path] = repo.get_blob(repo.blob_at(head, path))
            hashes[path] = hashlib.sha256(files[path].encode()).hexdigest()
    report = evaluate(case, files)
    ok = (
        report["passed"]
        and published.keys() == case.paths.keys()
        and not any(illegal.values())
    )
    return {
        "outcome": "output" if ok else "failure",
        "tests": report,
        "published": published,
        "out_of_scope": illegal,
        "files_sha256": hashes,
    }


def cutoff_workers(t: live.Trial, row: dict) -> list[str]:
    """An exhausted worker cannot excuse a missing decision from its peer."""
    if not row.get("cutoff"):
        live.require_trace(t, row)
        return []
    unfinished = [a for a in ("A", "B") if not live.terminal(t, row["hooks"][a])]
    if not unfinished:
        raise ValueError("cutoff without an unfinished worker")
    if (
        row["cutoff"] == "timeout"
        and row["wall_s"] >= t.timeout
        and row.get("running_at_deadline") == unfinished
    ):
        return unfinished
    if row["cutoff"] == "credits" and all(
        row["sessions"][a]["totalNanoAiu"] >= live.SESSION_CREDITS * NANO
        for a in unfinished
    ):
        return unfinished
    raise ValueError("missing stop without a matching worker cutoff")


def measure(
    t: live.Trial, root: Path, dirs: dict[str, str], code: live.CodeTask
) -> dict:
    start = time.monotonic()
    try:
        data = live.sessions(t, root, dirs, code)
        live.require_trace(t, data)
        return data
    except (live.SessionTimeout, RuntimeError, ValueError) as exc:
        elapsed = time.monotonic() - start
        if set(dirs) != {"A", "B"} or not all(
            (root / f"{name}-usage.json").is_file() for name in dirs
        ):
            raise
        cutoff = (
            {"cutoff": "timeout", "running_at_deadline": exc.running}
            if isinstance(exc, live.SessionTimeout)
            else {"cutoff": "credits"}
        )
        return {
            "wall_s": round(elapsed, 3),
            **cutoff,
            "sessions": {name: live.usage(root, name, t.model) for name in dirs},
            "hooks": {name: live.hooks(root, name) for name in dirs},
            "barrier": [],
        }


def run(t: live.Trial, out: Path, case: Case) -> None:
    dest = out / t.path
    if dest.exists():
        raise FileExistsError(dest)
    dest.parent.mkdir(exist_ok=True, parents=True)
    with tempfile.TemporaryDirectory(prefix="rx-asyn-") as tmp:
        root = Path(tmp).resolve()
        dirs = prepare(t, root, case)
        marker = dest.with_suffix(".diagnostic")
        with marker.open("x") as stream:
            json.dump({"reserved_credits": RESERVE_PER_TRIAL}, stream)
        try:
            data = measure(t, root, dirs, case.task)
            charge(t.model, data["sessions"])
            if data.get("cutoff"):
                data = {**data, "cutoff_workers": cutoff_workers(t, data)}
            audit.check_timing(t, data)
            verdict = finish(t, root, case)
            if data.get("cutoff"):
                verdict = {**verdict, "outcome": "failure"}
        except Exception as exc:
            receipts = {}
            for p in root.glob("*-usage.json"):
                try:
                    receipts[p.name] = json.loads(p.read_bytes())["totalNanoAiu"]
                except (OSError, ValueError, KeyError, TypeError):
                    receipts[p.name] = None
            marker.write_text(
                json.dumps({"error": type(exc).__name__, "receipts": receipts})
            )
            raise
    row = {
        **asdict(t),
        "cli": live.cli_version(),
        "source": case.sha,
        **data,
        **verdict,
    }
    with dest.open("x", encoding="utf-8") as stream:
        json.dump(row, stream, ensure_ascii=False)
        stream.write("\n")
    marker.unlink()


def catalog(cases: dict[str, Case]) -> dict:
    return {
        name: {
            "source": case.sha,
            "paths": case.paths,
            "probes": sorted(case.probes),
            "tests": case.expected["collected"],
            "skipped": case.expected["skipped"],
            "python": case.expected["python_version"],
            "packages": case.expected["dependency_versions"],
            "prompts": {
                a.name: hashlib.sha256(a.prompt.encode()).hexdigest()
                for a in case.task.agents
            },
        }
        for name, case in cases.items()
    }


def execute(args: argparse.Namespace) -> None:
    if any(args.out.rglob("*.diagnostic")):
        raise SystemExit("unresolved infrastructure diagnostic, no automatic retries")
    todo = [
        t
        for t in pending(args.out)
        if (not args.task or args.task == t.suite)
        and (not args.rep or args.rep == t.rep)
    ]
    cases = {name: load(args.data, name) for name in TASKS}
    for name in dict.fromkeys(t.suite for t in todo):
        case = cases[name]
        preflight(case)
        print(
            name,
            case.expected["collected"],
            "seed tests, trials:",
            sum(t.suite == name for t in todo),
        )
    if not args.live:
        return
    metadata = args.out / "tasks.json"
    payload = json.dumps(catalog(cases), indent=2, sort_keys=True) + "\n"
    if metadata.exists():
        if metadata.read_text() != payload:
            raise SystemExit("task definitions changed since the previous batch")
    else:
        metadata.write_text(payload)
    live.use_new_models()
    with ThreadPoolExecutor(max_workers=4) as pool:
        for i in range(0, len(todo), 4):
            batch = todo[i : i + 4]
            reserve = len(batch) * RESERVE_PER_TRIAL * NANO
            if spent(args.out) + reserve > args.budget * NANO:
                raise SystemExit(
                    "stopped before the next batch: insufficient credit reserve"
                )
            list(pool.map(lambda t: run(t, args.out, cases[t.suite]), batch))
            print(
                i + len(batch),
                "completed; total credits",
                spent(args.out) / NANO,
                flush=True,
            )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--task", choices=TASKS)
    parser.add_argument("--rep", type=int, choices=(1, 2, 3))
    parser.add_argument("--live", action="store_true", help="spends Copilot credits")
    parser.add_argument(
        "--budget", type=int, help="cumulative credits for this output directory"
    )
    args = parser.parse_args()
    if args.live and (not args.budget or args.budget < 1 or os.getenv("RTXN_STORE")):
        parser.error("live runs require a positive budget and SQLite")
    bench = args.data / "AsynCodeBench"
    paper_replay.contracts(bench)
    if git(["status", "--porcelain"], cwd=str(bench)).stdout:
        parser.error("use the clean pinned AsynCodeBench checkout")
    if args.live:
        args.out.mkdir(parents=True, exist_ok=True)
        with file_lock(str(args.out / ".lock")):
            execute(args)
    else:
        execute(args)


if __name__ == "__main__":
    main()
