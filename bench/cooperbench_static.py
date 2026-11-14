"""Static pass over CooperBench's gold patches: what regime would a study on it face?

    python3 -B -m bench.cooperbench_static [--dataset DIR]

For every pair of features of one task, CooperBench's own ``gold_conflict_report.json``
says whether the two gold patches conflict under ``git merge``. This script adds what
rtxn's dependency model (M2) would see, without running any test or model:

textual    the report says the two patches conflict
unverified the report says they do not, but its checker could not apply one patch, so it
           merged nothing (react_hook_form task 85: the repository's pre-commit hook stops
           the checker's commits); ``bench.cooperbench_gold`` finds that these pairs conflict
samefile   the two patches edit at least one common file, so each agent's recorded read
           of that file (an agent reads a file before editing it) is invalidated by the
           other's publication: rtxn notifies, whether or not Git reports a conflict
crossref   the patches touch disjoint files, but code one adds refers to a symbol the
           other defines or whose definition line it changes (A and B in the paper's
           code example): Git is silent; rtxn catches it iff the reader read or
           searched that file
disjoint   neither

Writes ``results/cooperbench_pairs.csv`` (one row per pair) and
``results/cooperbench_summary.csv``. The dataset is the CooperBench checkout that
``eval/setup.sh`` installs (``EVAL_ROOT``, default ``~/Projects/metamirror-eval``).
This is a static proxy: it does not say whether a clean merge passes both features'
tests, which needs the task's container; ``bench.cooperbench_gold`` runs them.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import statistics
import sys
from collections import Counter
from typing import Dict, List, Mapping, Optional, Sequence, Set, Tuple

from .common import write_csv

DEFAULT_DATASET = os.path.join(os.environ.get("EVAL_ROOT", os.path.expanduser("~/Projects/metamirror-eval")),
                               "CooperBench", "dataset")
# Definition lines in the dataset's four languages (Python, Go, TypeScript, Rust).
DEF_RES = [
    re.compile(r"^\s*(?:async\s+)?def\s+([A-Za-z_]\w*)\s*\("),
    re.compile(r"^\s*class\s+([A-Za-z_]\w*)\b"),
    re.compile(r"^func\s+(?:\([^)]*\)\s*)?([A-Za-z_]\w*)\s*[\(\[]"),
    re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?(?:unsafe\s+)?fn\s+([A-Za-z_]\w*)"),
    re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:struct|enum|trait|type)\s+([A-Za-z_]\w*)"),
    re.compile(r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s*\*?\s*([A-Za-z_$]\w*)"),
    re.compile(r"^\s*(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$]\w*)\s*[=:]"),
    re.compile(r"^\s*(?:export\s+)?(?:interface|type|enum)\s+([A-Za-z_$]\w*)\b"),
    re.compile(r"^([A-Z][A-Z0-9_]{3,})\s*="),
]
STOP = {"self", "main", "test", "init", "setup", "none", "true", "false", "this", "that",
        "type", "name", "value", "data", "result", "error", "args", "kwargs", "default"}
TRIVIAL = ("__init__.py", "index.ts", "mod.rs")
LANGUAGE = {"go_chi_task": "go", "typst_task": "rust", "react_hook_form_task": "ts"}

Patch = Dict[str, Dict[str, object]]  # file -> {"add": [...], "rem": [...]}


def defs_in(line: str) -> Set[str]:
    names = set()
    for rx in DEF_RES:
        m = rx.match(line)
        if m and len(m.group(1)) >= 4 and m.group(1).lower() not in STOP \
                and not m.group(1).startswith("__"):
            names.add(m.group(1))
    return names


def parse_patch(path: str) -> Patch:
    files: Patch = {}
    current: Optional[str] = None
    with open(path, encoding="utf-8", errors="replace") as handle:
        for raw in handle:
            line = raw.rstrip("\n")
            if line.startswith("diff --git "):
                m = re.match(r"diff --git a/(.*?) b/(.*)$", line)
                current = m.group(2) if m else line
                files.setdefault(current, {"add": [], "rem": []})
            elif current is None or line[:3] in ("+++", "---", "@@ ") or line.startswith("@@"):
                continue
            elif line.startswith("+"):
                files[current]["add"].append(line[1:])  # type: ignore[union-attr]
            elif line.startswith("-"):
                files[current]["rem"].append(line[1:])  # type: ignore[union-attr]
    return files


def symbols(files: Patch) -> Tuple[Set[str], Set[str]]:
    """Names the patch defines, and names whose definition line it changes."""
    defined, changed = set(), set()
    for d in files.values():
        added = {n: ln.strip() for ln in d["add"] for n in defs_in(ln)}  # type: ignore[union-attr]
        removed = {n: ln.strip() for ln in d["rem"] for n in defs_in(ln)}  # type: ignore[union-attr]
        defined |= set(added)
        changed |= {n for n, ln in added.items() if n in removed and removed[n] != ln}
    return defined, changed


def references(files: Patch, exclude: Set[str], names: Set[str]) -> Set[str]:
    """Names in ``names`` that the patch's added code mentions outside ``exclude``."""
    if not names:
        return set()
    rx = re.compile(r"\b(" + "|".join(re.escape(n) for n in sorted(names, key=len, reverse=True)) + r")\b")
    hits = set()
    for path, d in files.items():
        if path in exclude:
            continue
        for ln in d["add"]:  # type: ignore[union-attr]
            if not ln.lstrip().startswith(("#", "//", "*", "/*")):
                hits.update(m.group(1) for m in rx.finditer(ln))
    return hits


def classify(dataset: str) -> List[Dict[str, object]]:
    with open(os.path.join(dataset, "gold_conflict_report.json"), encoding="utf-8") as handle:
        report = json.load(handle)
    cache: Dict[Tuple[str, int, int], Tuple[Patch, Set[str], Set[str]]] = {}

    def load(repo: str, task: int, feature: int):
        key = (repo, task, feature)
        if key not in cache:
            files = parse_patch(os.path.join(dataset, repo, f"task{task}", f"feature{feature}",
                                             "feature.patch"))
            cache[key] = (files, *symbols(files))
        return cache[key]

    rows = []
    for r in report["all_results"]:
        repo, task, a, b = r["repo"], r["task_id"], r["f1"], r["f2"]
        fa, defa, chga = load(repo, task, a)
        fb, defb, chgb = load(repo, task, b)
        shared = sorted(set(fa) & set(fb))
        cross_any = references(fb, set(fa), defa) | references(fa, set(fb), defb)
        cross_sig = references(fb, set(fa), chga) | references(fa, set(fb), chgb)
        apply_failed = bool(r.get("patch1_apply_failed") or r.get("patch2_apply_failed"))
        if r["has_conflict"]:
            cls = "textual"
        elif apply_failed:
            cls = "unverified"
        elif shared:
            cls = "samefile"
        elif cross_any:
            cls = "crossref"
        else:
            cls = "disjoint"
        rows.append(dict(repo=repo, task=task, f1=a, f2=b, language=LANGUAGE.get(repo, "python"),
                         has_conflict=int(r["has_conflict"]), apply_failed=int(apply_failed),
                         files1=len(fa), files2=len(fb),
                         shared_files=len(shared),
                         shared_code_files=sum(not p.endswith(TRIVIAL) for p in shared),
                         shared=";".join(shared), crossref_sig=";".join(sorted(cross_sig)),
                         crossref_any=";".join(sorted(cross_any)), cls=cls))
    return rows


def summarize(rows: Sequence[Mapping[str, object]]) -> List[Dict[str, object]]:
    n = len(rows)
    counts = Counter(str(r["cls"]) for r in rows)
    clean = [r for r in rows if r["cls"] not in ("textual", "unverified")]
    features = {}
    for r in rows:
        features[(r["repo"], r["task"], r["f1"])] = r["files1"]
        features[(r["repo"], r["task"], r["f2"])] = r["files2"]
    sizes = sorted(int(v) for v in features.values())  # type: ignore[arg-type]
    out = [{"measure": f"pairs_{k}", "value": counts[k], "share": 100.0 * counts[k] / n}
           for k in ("textual", "unverified", "samefile", "crossref", "disjoint")]
    out += [
        {"measure": "clean_sharing_code_file", "value": sum(int(r["shared_code_files"]) > 0 for r in clean),  # type: ignore[call-overload]
         "share": 100.0 * sum(int(r["shared_code_files"]) > 0 for r in clean) / max(1, len(clean))},  # type: ignore[call-overload]
        {"measure": "clean_sharing_only_init_or_index", "value": sum(int(r["shared_code_files"]) == 0 for r in clean),  # type: ignore[call-overload]
         "share": 100.0 * sum(int(r["shared_code_files"]) == 0 for r in clean) / max(1, len(clean))},  # type: ignore[call-overload]
        {"measure": "pairs_with_crossref_any", "value": sum(bool(r["crossref_any"]) for r in rows),
         "share": 100.0 * sum(bool(r["crossref_any"]) for r in rows) / n},
        {"measure": "features", "value": len(sizes), "share": float("nan")},
        {"measure": "files_per_feature_median", "value": statistics.median(sizes), "share": float("nan")},
        {"measure": "files_per_feature_max", "value": sizes[-1], "share": float("nan")},
        {"measure": "tasks", "value": len({(r["repo"], r["task"]) for r in rows}), "share": float("nan")},
    ]
    return out


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Static pass over CooperBench gold-patch pairs")
    parser.add_argument("--dataset", default=DEFAULT_DATASET, help="CooperBench/dataset directory")
    args = parser.parse_args(argv)
    if not os.path.isfile(os.path.join(args.dataset, "gold_conflict_report.json")):
        print(f"no CooperBench dataset at {args.dataset}; run eval/setup.sh cooperbench", file=sys.stderr)
        return 2
    rows = classify(args.dataset)
    summary = summarize(rows)
    write_csv("cooperbench_pairs.csv", rows, list(rows[0]))
    write_csv("cooperbench_summary.csv", summary, ["measure", "value", "share"])
    for s in summary:
        share = "" if s["share"] != s["share"] else f" ({s['share']:.1f}%)"  # NaN check
        print(f"{s['measure']:>34}: {s['value']}{share}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
