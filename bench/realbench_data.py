"""Real CooperBench features as replayable agent plans, plus the recorded-test oracle.

Each feature's gold patch, applied to the files of its task's pinned upstream commit
(``bench.cooperbench_base``), becomes the plan of one scripted agent: read every file
the feature touches, then make one edit call per diff hunk. The Docker gold run
(``results/cooperbench_gold_pairs.csv``) records which feature pairs merge cleanly yet
fail their tests and which feature breaks; ``Oracle`` replays that record on any tree.
"""
from __future__ import annotations

import csv
import difflib
import functools
import os
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from typing import Dict, FrozenSet, Iterable, List, Mapping, Optional, Tuple

from . import cooperbench_base
from .common import RESULTS

Tree = Mapping[str, Optional[str]]
REPAIR_DIR = "_repairs"     # one marker file per repaired semantic conflict
PRESENT = 0.9               # share of a feature's distinctive lines that marks it present
MIN_LINE = 8                # shorter added lines are not distinctive
CONTEXT = 3                 # diff context lines; one hunk = one edit call
# Claim Plane's sources in the checkout that ``eval/setup.sh baselines`` pins.
CLAIM_PLANE_SRC = os.path.join(
    os.environ.get("EVAL_ROOT", os.path.expanduser("~/Projects/metamirror-eval")),
    "baselines", "claim-plane", "src")


@dataclass(frozen=True)
class Feature:
    """One CooperBench feature: its files after 0..h hunks and its distinctive lines."""

    task: str                                        # "<repo_task>/<task>"
    n: int
    partial: Mapping[str, Tuple[Optional[str], ...]]
    regions: Mapping[str, Tuple[Tuple[int, int], ...]]  # base line range of each hunk
    distinctive: FrozenSet[str]

    @property
    def name(self) -> str:
        return f"f{self.n}"

    @property
    def files(self) -> Tuple[str, ...]:
        return tuple(sorted(self.partial))

    def hunks(self, path: str) -> int:
        return len(self.partial[path]) - 1

    @property
    def steps(self) -> Tuple[Tuple[str, int], ...]:
        return tuple((p, k) for p in self.files for k in range(1, self.hunks(p) + 1))

    @property
    def reads(self) -> Tuple[str, ...]:
        return tuple(p for p in self.files if self.partial[p][0] is not None)

    def base(self, path: str) -> Optional[str]:
        return self.partial[path][0]

    def after(self, path: str) -> Optional[str]:
        return self.partial[path][-1]

    def present(self, tree: Tree) -> bool:
        if not self.distinctive:
            return all(tree.get(p) == self.after(p) for p in self.files)
        lines = {line.strip() for p in self.files for line in (tree.get(p) or "").splitlines()}
        return len(self.distinctive & lines) >= PRESENT * len(self.distinctive)


@dataclass(frozen=True)
class Task:
    key: str
    base: Mapping[str, Optional[str]]
    features: Mapping[int, Feature]
    semantic: Mapping[Tuple[int, int], FrozenSet[int]]  # clean-merging pair -> broken features
    textual: FrozenSet[Tuple[int, int]]                  # pairs whose gold merge conflicts


def _hunks(base: str, after: str) -> Tuple[Tuple[str, ...], Tuple[Tuple[int, int], ...]]:
    """Contents after the first 0..h diff hunks, and each hunk's base line range."""
    a, b = base.splitlines(keepends=True), after.splitlines(keepends=True)
    matcher = difflib.SequenceMatcher(None, a, b, autojunk=False)
    ops = list(matcher.get_opcodes())  # copy: get_grouped_opcodes trims the cached list
    groups = list(matcher.get_grouped_opcodes(CONTEXT))
    owner = {op[1:]: g for g, group in enumerate(groups, 1) for op in group if op[0] != "equal"}
    versions = []
    for k in range(len(groups) + 1):
        parts: List[str] = []
        for tag, i1, i2, j1, j2 in ops:
            mine = tag != "equal" and owner[(i1, i2, j1, j2)] <= k
            parts.extend(b[j1:j2] if mine else a[i1:i2])
        versions.append("".join(parts))
    regions = tuple((g[0][1] + 1, max(g[0][1] + 1, g[-1][2])) for g in groups)
    return tuple(versions), regions


def _feature(task: str, n: int, base: Tree, after: Tree) -> Feature:
    partial: Dict[str, Tuple[Optional[str], ...]] = {}
    regions: Dict[str, Tuple[Tuple[int, int], ...]] = {}
    added, removed = set(), set()
    for path, text in after.items():
        old = base.get(path)
        if old is None or text is None:     # a created file is one write call
            partial[path], regions[path] = (old, text), ()
        else:
            partial[path], regions[path] = _hunks(old, text)
        added |= {line.strip() for line in (text or "").splitlines()}
        removed |= {line.strip() for line in (old or "").splitlines()}
    distinctive = frozenset(x for x in added - removed if len(x) >= MIN_LINE)
    return Feature(task, n, partial, regions, distinctive)


def _gold() -> Dict[Tuple[str, str, int, int], Tuple[str, FrozenSet[int]]]:
    out = {}
    with open(os.path.join(RESULTS, "cooperbench_gold_pairs.csv"), newline="") as handle:
        for row in csv.DictReader(handle):
            f1, f2 = int(row["f1"]), int(row["f2"])
            broken = frozenset(f for f, s in ((f1, row["f1_state"]), (f2, row["f2_state"]))
                               if s == "broken")
            out[(row["repo"], row["task"], min(f1, f2), max(f1, f2))] = (row["verdict"], broken)
    return out


def pairs() -> List[Tuple[str, str, int, int]]:
    """The 652 CooperBench feature pairs (repo, task, f1, f2)."""
    with open(os.path.join(RESULTS, "cooperbench_pairs.csv"), newline="") as handle:
        return [(r["repo"], r["task"], int(r["f1"]), int(r["f2"])) for r in csv.DictReader(handle)]


@functools.lru_cache(maxsize=None)
def task(repo: str, number: str) -> Task:
    raw = cooperbench_base.load(repo, number)
    base: Dict[str, Optional[str]] = raw["base"]
    key = f"{repo}/{number}"
    features = {int(f): _feature(key, int(f), base, files)
                for f, files in raw["features"].items()}
    gold = _gold()
    semantic, textual = {}, set()
    for (r, t, f1, f2), (verdict, broken) in gold.items():
        if (r, t) != (repo, number):
            continue
        if verdict == "semantic_conflict":
            semantic[(f1, f2)] = broken
    for f1 in features:
        for f2 in features:
            if f1 < f2 and conflicts(features[f1], features[f2]):
                textual.add((f1, f2))
    return Task(key, base, features, semantic, frozenset(textual))


def conflicts(x: Feature, y: Feature) -> bool:
    """Whether Git's three-way merge of the two gold patches conflicts."""
    for path in set(x.files) & set(y.files):
        base = x.base(path) or ""
        if merge3(base, x.after(path) or "", y.after(path) or "")[1]:
            return True
    return False


@functools.lru_cache(maxsize=1 << 16)
def merge3(base: str, ours: str, theirs: str) -> Tuple[str, int]:
    """``git merge-file`` of one file: the merged text (conflicts resolved by union, the
    agent's repair) and the number of conflicting regions."""
    if ours == theirs or theirs == base:
        return ours, 0
    if ours == base:
        return theirs, 0
    with tempfile.TemporaryDirectory(prefix="rtxn-m3-") as tmp:
        names = []
        for name, text in (("ours", ours), ("base", base), ("theirs", theirs)):
            path = os.path.join(tmp, name)
            with open(path, "w", encoding="utf-8", newline="") as handle:
                handle.write(text)
            names.append(path)
        plain = subprocess.run(["git", "merge-file", "-p", *names], capture_output=True)
        if not 0 <= plain.returncode <= 127:
            raise RuntimeError(plain.stderr.decode())
        if plain.returncode == 0:
            return plain.stdout.decode("utf-8"), 0
        union = subprocess.run(["git", "merge-file", "-p", "--union", *names],
                               capture_output=True, check=True)
        return union.stdout.decode("utf-8"), plain.returncode


def marker(x: int, y: int) -> str:
    return f"{REPAIR_DIR}/f{min(x, y)}+f{max(x, y)}"


@dataclass(frozen=True)
class Oracle:
    """Replays the recorded Docker test outcomes: a tree that contains both features of a
    clean-merging pair whose gold merge failed its tests, without that pair's repair,
    breaks the recorded features. Only the features of one run (``members``) take part."""

    task: Task
    members: FrozenSet[int]

    def unrepaired(self, tree: Tree) -> List[Tuple[int, int]]:
        present = {n for n in self.members if self.task.features[n].present(tree)}
        return [(x, y) for (x, y) in self.task.semantic
                if x in present and y in present and tree.get(marker(x, y)) is None]

    def broken(self, tree: Tree, among: Iterable[int]) -> FrozenSet[int]:
        """The features in ``among`` whose recorded tests fail on ``tree``."""
        out = set()
        for pair in self.unrepaired(tree):
            out |= self.task.semantic[pair]
        return frozenset(out & set(among))


# ------------------------------------------------------------------ Claim Plane
def claim_plane():
    """Claim Plane's ChangeIntent and AdmissionEngine. Raises ImportError if its checkout is
    missing or Python is older than 3.10, which it needs."""
    if sys.version_info < (3, 10):
        raise ImportError("Claim Plane needs Python 3.10 or later")
    if not os.path.isdir(os.path.join(CLAIM_PLANE_SRC, "claim_plane")):
        raise ImportError(f"no Claim Plane checkout at {CLAIM_PLANE_SRC}: "
                          "run bash eval/setup.sh baselines")
    if CLAIM_PLANE_SRC not in sys.path:
        sys.path.insert(0, CLAIM_PLANE_SRC)
    from claim_plane import ChangeIntent
    from claim_plane.coordination.admission import AdmissionEngine
    return ChangeIntent, AdmissionEngine


def claim_intent(feature: Feature, owner: str):
    """The feature's declaration with gold-exact per-hunk line regions (best case)."""
    change_intent, _ = claim_plane()
    ops = []
    for path in feature.files:
        resource = {"kind": "file", "identifier": path}
        if not feature.regions[path]:
            ops.append({"access": "write", "resource": resource})
        for start, end in feature.regions[path]:
            ops.append({"access": "write",
                        "resource": dict(resource, region=f"lines:{start}-{end}")})
    return change_intent.from_dict({
        "intent_id": owner, "task_id": owner, "owner": owner, "base_revision": "HEAD",
        "base_commit": None, "operations": ops})


def admitted(incoming, active: Iterable) -> bool:
    """Claim Plane's admission engine: may ``incoming`` run beside ``active`` intents?"""
    _, engine = claim_plane()
    active = tuple(active)
    return engine().evaluate(incoming, active, {i.intent_id for i in active}).allowed


def main() -> int:
    """Check that Git's merges of the gold patches reproduce CooperBench's labels."""
    textual = clean = semantic = 0
    for repo, number, f1, f2 in pairs():
        t = task(repo, number)
        if (min(f1, f2), max(f1, f2)) in t.textual:
            textual += 1
        else:
            clean += 1
            semantic += (min(f1, f2), max(f1, f2)) in t.semantic
    print(f"{textual + clean} pairs: {textual} textual conflicts, {clean} clean merges "
          f"({semantic} of them fail the recorded tests)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
