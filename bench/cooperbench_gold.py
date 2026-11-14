"""CooperBench gold patches on the merged tree: does a clean ``git merge`` keep both features?

CooperBench's conflict report calls 153 of its 652 pairs of gold feature patches
conflict-free (``bench.cooperbench_static``); for 6 of them its checker could not apply a
patch, so no merge was tested. This runs the benchmark's own evaluator
(``cooperbench.eval.sandbox``, Docker backend) on those 153 pairs:

* per feature, in its task's image: the feature's tests on the base commit (they should
  fail) and with its gold patch (they should pass), with the same ``runner.sh`` call and
  pass rule as CooperBench's ``run_patch_test`` (exit code 0 and at least one passed test);
* per pair: ``test_merged`` with both gold patches, which merges the two branches with
  ``git merge`` and runs each feature's tests on the merged tree;
* a pair in which a feature's tests fail on the merged tree, although they pass with its
  gold patch alone, runs a second time to rule out a flaky test.

Every run is appended to ``logs/cooperbench_gold/runs.jsonl`` (exit code, parsed counts,
failing tests, output tail); a new invocation skips runs logged without an infrastructure
error. ``--from-log`` rebuilds the CSV files from that log without Docker.

``test_merged`` commits each gold patch on its own branch before merging. In react_hook_form
task 85 the repository's husky pre-commit hook type-checks the tree, and that check already
fails on the base commit, so the commit fails, the first patch leaks into the second branch,
the second patch no longer applies, and the harness reports ``missing_input`` (verdict
``setup_failed`` here) for every pair. ``--no-git-hooks`` points the repository's
``core.hooksPath`` at /dev/null before the branches are built, which changes no file, and
re-runs pairs whose setup failed with the hooks on; each pair record notes ``git_hooks``.

Needs Docker and the CooperBench checkout that ``eval/setup.sh`` installs; run it with that
checkout's interpreter so that ``cooperbench`` imports. Each task's image is pulled when
missing and removed afterwards::

    $EVAL_ROOT/CooperBench/.venv/bin/python -B -m bench.cooperbench_gold [--jobs 4] [--tasks REPO/TASK,...]
    $EVAL_ROOT/CooperBench/.venv/bin/python -B -m bench.cooperbench_gold --tasks react_hook_form_task/85 --no-git-hooks
    python3 -B -m bench.cooperbench_gold --from-log
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import re
import shutil
import statistics
import subprocess
import sys
import threading
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from .common import RESULTS, ROOT, write_csv
from .cooperbench_static import DEFAULT_DATASET

LOG = os.path.join(ROOT, "logs", "cooperbench_gold", "runs.jsonl")
PAIRS = os.path.join(RESULTS, "cooperbench_pairs.csv")
TAIL = 3000  # characters of test output kept per run
MAX_FAILING = 20  # failing test names kept per run
Record = Dict[str, object]
Key = Tuple[str, str, int, int, int]  # kind, repo, task, f1, f2 (f2 = 0 for one feature)

_FAILING = (
    re.compile(r"^(?:FAILED|ERROR) (\S+)", re.MULTILINE),  # pytest short summary
    re.compile(r"(\S+::\S+) (?:FAILED|ERROR)\b"),  # pytest -v
    re.compile(r"\b(?:FAILED|ERROR) (\S+::\S+)"),  # pytest -v with xdist
    re.compile(r"--- FAIL: (\S+)"),  # go test -v
    re.compile(r"^\s*\u25cf (.+?)\s*$", re.MULTILINE),  # jest
)
_append_lock = threading.Lock()


def failing_tests(output: str) -> List[str]:
    """Names of the failing tests in a pytest, go test, or jest log (at most MAX_FAILING)."""
    names = {m.group(1) for rx in _FAILING for m in rx.finditer(output)}
    return sorted(n for n in names if not n.startswith("Console"))[:MAX_FAILING]


def outcome(output: str, exit_code: Optional[int], tests_passed: int, tests_failed: int) -> Record:
    """One test run reduced to what the analysis needs, with CooperBench's pass rule."""
    return {
        "rc": exit_code,
        "passed": exit_code == 0 and tests_passed > 0,
        "tests_passed": tests_passed,
        "tests_failed": tests_failed,
        "timed_out": exit_code == -1 and "timed out after" in output,
        "no_tests": "no tests to run" in output,
        "failing": failing_tests(output),
        "tail": output[-TAIL:],
    }


# --- the log -------------------------------------------------------------------------------

def key_of(rec: Mapping[str, object]) -> Key:
    return (str(rec["kind"]), str(rec["repo"]), int(rec["task"]),  # type: ignore[call-overload]
            int(rec["f1"]), int(rec["f2"]))  # type: ignore[call-overload]


def read_log(path: str) -> Dict[Key, Record]:
    """The last record of every run in the log."""
    if not os.path.exists(path):
        return {}
    with open(path, encoding="utf-8") as handle:
        return {key_of(rec): rec for rec in (json.loads(line) for line in handle if line.strip())}


def append_log(path: str, rec: Mapping[str, object]) -> None:
    with _append_lock:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(rec, sort_keys=True) + "\n")


def infra_failure(rec: Optional[Mapping[str, object]]) -> bool:
    """An error or timeout: the run says nothing about the code, so it runs again."""
    if rec is None or rec.get("error"):
        return True
    runs = [rec[k] for k in ("alone", "gold", "side1", "side2") if isinstance(rec.get(k), dict)]
    return any(r["timed_out"] for r in runs)  # type: ignore[index]


def pending(rec: Optional[Mapping[str, object]], git_hooks: bool = True) -> bool:
    """Whether a run has to run (again): it has no usable record, or its branch setup failed
    with the repository's git hooks on and they are now off."""
    if infra_failure(rec):
        return True
    return (not git_hooks and rec.get("merge") == "missing_input"  # type: ignore[union-attr]
            and rec.get("git_hooks", "on") == "on")  # type: ignore[union-attr]


# --- classification (pure) -----------------------------------------------------------------

def feature_verdict(rec: Optional[Mapping[str, object]]) -> str:
    """OK, PASSES_ON_BASE (the tests pass without the feature), GOLD_FAILS, ERROR, NOT_RUN."""
    if rec is None:
        return "NOT_RUN"
    if infra_failure(rec):
        return "ERROR"
    if not rec["gold"]["passed"]:  # type: ignore[index]
        return "GOLD_FAILS"
    return "PASSES_ON_BASE" if rec["alone"]["passed"] else "OK"  # type: ignore[index]


def side_state(verdict: str, merged: Optional[Mapping[str, object]],
               rerun: Optional[Mapping[str, object]]) -> str:
    """One feature of a merged pair: kept, kept_weak, broken, flaky, invalid, or error.

    ``broken``: the feature's tests pass with its gold patch alone but fail on the merged
    tree (and again on the rerun, if there is one). ``kept_weak``: they pass on the merged
    tree, but they also pass without the feature, so they cannot show that it survived.
    """
    if verdict in ("NOT_RUN", "ERROR") or merged is None or merged["timed_out"]:
        return "error"
    if verdict == "GOLD_FAILS":
        return "invalid"
    if merged["passed"]:
        return "kept" if verdict == "OK" else "kept_weak"
    if rerun is not None and not rerun["timed_out"] and rerun["passed"]:
        return "flaky"
    return "broken"


def pair_verdict(merged: Optional[Mapping[str, object]], sides: Sequence[str]) -> str:
    if merged is None:
        return "not_run"
    if merged.get("merge") == "conflicts":
        return "merge_conflict"
    if merged.get("merge") == "missing_input":  # the harness could not build both branches
        return "setup_failed"
    if merged.get("error") or merged.get("merge") != "clean":
        return "error"
    for state, verdict in (("broken", "semantic_conflict"), ("error", "error"),
                           ("flaky", "flaky"), ("invalid", "invalid")):
        if state in sides:
            return verdict
    return "compatible"


def _side(rec: Optional[Mapping[str, object]], side: int) -> Optional[Mapping[str, object]]:
    if rec is None or infra_failure(rec) or rec.get("merge") != "clean":
        return None
    return rec[f"side{side}"]  # type: ignore[return-value]


def classify_pair(log: Mapping[Key, Record], repo: str, task: int, f1: int, f2: int
                  ) -> Tuple[List[str], str]:
    merged = log.get(("merged", repo, task, f1, f2))
    rerun = log.get(("rerun", repo, task, f1, f2))
    states = [side_state(feature_verdict(log.get(("feature", repo, task, f, 0))),
                         _side(merged, i), _side(rerun, i))
              for i, f in ((1, f1), (2, f2))]
    if merged is not None and not merged.get("error") and merged.get("merge") != "clean":
        states = ["error", "error"]
    return states, pair_verdict(merged, states)


def needs_rerun(log: Mapping[Key, Record], repo: str, task: int, f1: int, f2: int) -> bool:
    merged = log.get(("merged", repo, task, f1, f2))
    return any(side_state(feature_verdict(log.get(("feature", repo, task, f, 0))),
                          _side(merged, i), None) == "broken"
               for i, f in ((1, f1), (2, f2)))


def build(log: Mapping[Key, Record], pairs: Sequence[Mapping[str, str]]
          ) -> Tuple[List[Record], List[Record], List[Record]]:
    """Feature rows, pair rows, and summary rows from the log and the clean pairs."""
    features: Dict[Tuple[str, int, int], Record] = {}
    pair_rows: List[Record] = []
    for p in pairs:
        repo, task, f1, f2 = p["repo"], int(p["task"]), int(p["f1"]), int(p["f2"])
        for f in (f1, f2):
            features.setdefault((repo, task, f), _feature_row(log, repo, task, f))
        states, verdict = classify_pair(log, repo, task, f1, f2)
        merged = log.get(("merged", repo, task, f1, f2))
        sides = [_side(merged, i) for i in (1, 2)]
        failing = [f"f{f}:{name}" for f, side, state in zip((f1, f2), sides, states)
                   if state == "broken" and side for name in side["failing"]]  # type: ignore[union-attr]
        pair_rows.append(dict(
            repo=repo, task=task, f1=f1, f2=f2, cls=p.get("cls", ""),
            shared_code_files=p.get("shared_code_files", ""),
            merge=(merged or {}).get("merge") or "",
            git_hooks=(merged.get("git_hooks") or "on") if merged else "",
            f1_state=states[0], f2_state=states[1],
            f1_failed=sides[0]["tests_failed"] if sides[0] else "",
            f2_failed=sides[1]["tests_failed"] if sides[1] else "",
            verdict=verdict, failing=";".join(failing),
            merged_s=float(merged["seconds"]) if merged else ""))  # type: ignore[arg-type]
    feature_rows = [features[k] for k in sorted(features)]
    return feature_rows, pair_rows, summarize(feature_rows, pair_rows, log)


def _feature_row(log: Mapping[Key, Record], repo: str, task: int, feature: int) -> Record:
    rec = log.get(("feature", repo, task, feature, 0))
    ok = rec is not None and not infra_failure(rec)
    alone = rec["alone"] if ok else {}  # type: ignore[index]
    gold = rec["gold"] if ok else {}  # type: ignore[index]
    return dict(repo=repo, task=task, feature=feature, verdict=feature_verdict(rec),
                alone_passed=int(bool(alone.get("passed"))), alone_tests_failed=alone.get("tests_failed", ""),  # type: ignore[union-attr]
                gold_passed=int(bool(gold.get("passed"))), gold_tests_passed=gold.get("tests_passed", ""),  # type: ignore[union-attr]
                no_tests_note=int(bool(gold.get("no_tests"))),  # type: ignore[union-attr]
                feature_s=float(rec["seconds"]) if rec else "")  # type: ignore[arg-type]


def summarize(features: Sequence[Mapping[str, object]], pairs: Sequence[Mapping[str, object]],
              log: Mapping[Key, Record]) -> List[Record]:
    n, nf = len(pairs), len(features)
    verdicts = Counter(str(p["verdict"]) for p in pairs)
    fverdicts = Counter(str(f["verdict"]) for f in features)
    states = Counter(str(p[s]) for p in pairs for s in ("f1_state", "f2_state"))
    secs = [float(p["merged_s"]) for p in pairs if p["merged_s"] != ""]  # type: ignore[arg-type]

    def row(measure: str, value: object, of: int) -> Record:
        return {"measure": measure, "value": value,
                "share": 100.0 * value / of if of and isinstance(value, int) else ""}

    out = [row("pairs", n, 0), row("tasks", len({(p["repo"], p["task"]) for p in pairs}), 0),
           row("pairs_merged_cleanly", sum(p["merge"] == "clean" for p in pairs), n)]
    out += [row(f"pairs_{v}", verdicts[v], n) for v in
            ("compatible", "semantic_conflict", "flaky", "invalid", "merge_conflict", "setup_failed",
             "error", "not_run")]
    out.append(row("pairs_compatible_both_tests_discriminating",
                   sum(p["f1_state"] == p["f2_state"] == "kept" for p in pairs), n))
    out.append(row("sides_broken", states["broken"], 2 * n))
    out.append(row("features", nf, 0))
    out += [row(f"features_{v.lower()}", fverdicts[v], nf) for v in
            ("OK", "PASSES_ON_BASE", "GOLD_FAILS", "ERROR", "NOT_RUN")]
    out.append(row("container_runs", sum(k[0] != "image" for k in log), 0))
    out.append({"measure": "merged_run_median_s", "value": statistics.median(secs) if secs else "",
                "share": ""})
    return out


# --- Docker runs ---------------------------------------------------------------------------

def _image(repo: str, task: int) -> str:
    from cooperbench.utils import get_image_name
    return str(get_image_name(repo, task))


def _docker(*args: str, timeout: int = 60) -> subprocess.CompletedProcess:
    return subprocess.run(["docker", *args], capture_output=True, text=True, timeout=timeout)


def run_feature(dataset: str, repo: str, task: int, feature: int, timeout: int) -> Record:
    """The feature's tests on the base commit, then with its gold patch, in one container."""
    from cooperbench.eval.backends import get_backend
    from cooperbench.eval.sandbox import _filter_test_files, _load_patch, _parse_results, _write_patch

    fdir = Path(dataset) / repo / f"task{task}" / f"feature{feature}"
    gold = _filter_test_files(_load_patch(fdir / "feature.patch") or "")
    sb = get_backend("docker").create_sandbox(_image(repo, task), timeout)
    try:
        _write_patch(sb, "tests.patch", (fdir / "tests.patch").read_text())
        _write_patch(sb, "gold.patch", gold)
        runs: Record = {}
        for name, patches in (("alone", ("tests.patch",)), ("gold", ("tests.patch", "gold.patch"))):
            res = sb.exec("bash", "/usr/local/bin/runner.sh", *patches)
            output = res.stdout_read() + res.stderr_read()
            parsed = _parse_results(output)
            runs[name] = outcome(output, res.returncode, parsed["passed"], parsed["failed"])
        return {**runs, "error": None}
    finally:
        sb.terminate()


def run_pair(dataset: str, repo: str, task: int, f1: int, f2: int, timeout: int) -> Record:
    """CooperBench's coop evaluation of the two gold patches (``test_merged``)."""
    from cooperbench.eval.sandbox import test_merged

    tdir = Path(dataset) / repo / f"task{task}"
    res = test_merged(repo, task, f1, f2, patch1=tdir / f"feature{f1}" / "feature.patch",
                      patch2=tdir / f"feature{f2}" / "feature.patch", timeout=timeout,
                      backend="docker", dataset_dir=dataset)
    sides = {}
    for i in (1, 2):
        r = res.get(f"feature{i}") or {}
        sides[f"side{i}"] = outcome(r.get("test_output") or "", r.get("exit_code"),
                                    int(r.get("tests_passed") or 0), int(r.get("tests_failed") or 0))
    return {"merge": (res.get("merge") or {}).get("status"), "apply": res.get("apply_status"),
            "git_hooks": "off" if _git_hooks_off() else "on", **sides, "error": res.get("error")}


def _git_hooks_off() -> bool:
    from cooperbench.eval import sandbox
    return bool(getattr(sandbox._setup_branches, "git_hooks_off", False))


def disable_git_hooks() -> None:
    """Make ``test_merged`` build its branches without running the repository's git hooks.

    Wraps CooperBench's ``_setup_branches`` (the checkout itself is not modified) so that it
    first sets ``core.hooksPath`` to /dev/null in the container's repository.
    """
    from cooperbench.eval import sandbox

    setup = sandbox._setup_branches
    if getattr(setup, "git_hooks_off", False):
        return

    def setup_without_hooks(sb):  # type: ignore[no-untyped-def]
        res = sb.exec("git", "-C", "/workspace/repo", "config", "core.hooksPath", "/dev/null")
        if res.returncode != 0:
            return {"error": f"git config core.hooksPath failed: {res.stdout_read()}{res.stderr_read()}"}
        return setup(sb)

    setup_without_hooks.git_hooks_off = True  # type: ignore[attr-defined]
    sandbox._setup_branches = setup_without_hooks


def _logged(log: str, kind: str, repo: str, task: int, f1: int, f2: int,
            fn: Callable[[], Record]) -> Record:
    start = time.time()
    try:
        rec = fn()
    except Exception as exc:  # noqa: BLE001 -- logged as an infrastructure error and re-run later
        rec = {"error": f"{type(exc).__name__}: {exc}"}
    rec = {**rec, "kind": kind, "repo": repo, "task": task, "f1": f1, "f2": f2,
           "seconds": round(time.time() - start, 1), "at": time.strftime("%Y-%m-%dT%H:%M:%S")}
    append_log(log, rec)
    print(f"  {kind:7s} {repo}/{task} f{f1}{'' if not f2 else f'+f{f2}'}: {_brief(rec)} "
          f"({rec['seconds']}s)", flush=True)
    return rec


def _brief(rec: Mapping[str, object]) -> str:
    if rec.get("error"):
        return f"ERROR {str(rec['error'])[:120]}"
    runs = [(k, rec[k]) for k in ("alone", "gold", "side1", "side2") if isinstance(rec.get(k), dict)]
    text = " ".join(f"{k}={'pass' if r['passed'] else 'fail'}" for k, r in runs)  # type: ignore[index]
    return f"merge={rec['merge']} {text}" if "merge" in rec else text


def run_task(dataset: str, repo: str, task: int, pairs: Sequence[Tuple[int, int]], jobs: int,
             timeout: int, log: str, keep_image: bool, min_free_gb: float,
             git_hooks: bool = True) -> None:
    done = read_log(log)

    def todo(kind: str, f1: int, f2: int) -> bool:
        return pending(done.get((kind, repo, task, f1, f2)), git_hooks)

    features = sorted({f for pair in pairs for f in pair})
    need_features = [f for f in features if todo("feature", f, 0)]
    need_pairs = [p for p in pairs if todo("merged", *p)]
    need_reruns = [p for p in pairs if needs_rerun(done, repo, task, *p) and todo("rerun", *p)]
    if not (need_features or need_pairs or need_reruns):
        return
    image = _image(repo, task)
    present = _docker("image", "inspect", image).returncode == 0
    if not present:
        free = shutil.disk_usage(os.path.expanduser("~")).free / 1e9
        if free < min_free_gb:
            print(f"skip {repo}/{task}: {free:.0f} GB free < {min_free_gb} GB", flush=True)
            return
        print(f"pull {image}", flush=True)
        pulled = _docker("pull", "--quiet", image, timeout=7200)
        if pulled.returncode != 0:
            print(f"skip {repo}/{task}: pull failed: {pulled.stderr.strip()[:300]}", flush=True)
            return
    image_id = _docker("image", "inspect", "--format", "{{.Id}}", image).stdout.strip()
    append_log(log, {"kind": "image", "repo": repo, "task": task, "f1": 0, "f2": 0,
                     "image": image, "id": image_id, "pulled": not present})
    try:
        with ThreadPoolExecutor(max_workers=jobs) as pool:
            list(pool.map(lambda f: _logged(log, "feature", repo, task, f, 0, lambda: run_feature(
                dataset, repo, task, f, timeout)), need_features))
            list(pool.map(lambda p: _logged(log, "merged", repo, task, *p, lambda: run_pair(
                dataset, repo, task, *p, timeout)), need_pairs))
            done = read_log(log)
            reruns = [p for p in pairs if needs_rerun(done, repo, task, *p) and todo("rerun", *p)]
            list(pool.map(lambda p: _logged(log, "rerun", repo, task, *p, lambda: run_pair(
                dataset, repo, task, *p, timeout)), reruns))
    finally:
        if not present and not keep_image:
            _docker("rmi", image, timeout=600)


def load_pairs(path: str) -> List[Dict[str, str]]:
    with open(path, newline="", encoding="utf-8") as handle:
        return [r for r in csv.DictReader(handle) if r["has_conflict"] == "0"]


def write_outputs(log_path: str, pairs: Sequence[Mapping[str, str]]) -> List[Record]:
    features, pair_rows, summary = build(read_log(log_path), pairs)
    write_csv("cooperbench_gold_features.csv", features, list(features[0]))
    write_csv("cooperbench_gold_pairs.csv", pair_rows, list(pair_rows[0]))
    write_csv("cooperbench_gold_summary.csv", summary, ["measure", "value", "share"])
    return summary


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Run CooperBench's tests on merged gold-patch pairs")
    parser.add_argument("--dataset", default=DEFAULT_DATASET, help="CooperBench/dataset directory")
    parser.add_argument("--pairs", default=PAIRS, help="output of bench.cooperbench_static")
    parser.add_argument("--log", default=LOG, help="JSONL log of runs (appended; resumes)")
    parser.add_argument("--from-log", action="store_true", help="only rebuild the CSV files from the log")
    parser.add_argument("--tasks", default="", help="comma-separated REPO/TASK to run (default: all)")
    parser.add_argument("--jobs", type=int, default=4, help="containers at a time")
    parser.add_argument("--timeout", type=int, default=900, help="seconds per command in a container")
    parser.add_argument("--keep-images", action="store_true", help="do not remove pulled images")
    parser.add_argument("--min-free-gb", type=float, default=15.0, help="skip a pull below this free disk")
    parser.add_argument("--no-git-hooks", action="store_true",
                        help="build the merge branches without the repository's git hooks and "
                             "re-run pairs whose branch setup failed with them on")
    args = parser.parse_args(argv)
    if not os.path.exists(args.pairs):
        print(f"no {args.pairs}; run python3 -B -m bench.cooperbench_static first", file=sys.stderr)
        return 2
    pairs = load_pairs(args.pairs)
    if not args.from_log:
        if args.no_git_hooks:
            disable_git_hooks()
        by_task: Dict[Tuple[str, int], List[Tuple[int, int]]] = defaultdict(list)
        for p in pairs:
            by_task[(p["repo"], int(p["task"]))].append((int(p["f1"]), int(p["f2"])))
        only = {t.strip() for t in args.tasks.split(",") if t.strip()}
        for (repo, task), task_pairs in sorted(by_task.items()):
            if only and f"{repo}/{task}" not in only:
                continue
            print(f"{repo}/{task}: {len(task_pairs)} pairs", flush=True)
            run_task(args.dataset, repo, task, task_pairs, args.jobs, args.timeout, args.log,
                     args.keep_images, args.min_free_gb, git_hooks=not args.no_git_hooks)
    for s in write_outputs(args.log, pairs):
        share = f" ({s['share']:.1f}%)" if s["share"] != "" else ""
        print(f"{s['measure']:>44}: {s['value']}{share}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
