"""Write the 200 skew and phantom schedules: python3 -B -m bench.interleavings."""

from __future__ import annotations

import csv
import os
import sys
from contextlib import ExitStack
from itertools import combinations
from pathlib import Path
from tempfile import TemporaryDirectory

from bench.xfile import _write_pass_checks
from rtxn.coordinator import CTR, OCC, REACTIVE, Coordinator
from rtxn.env import bootstrap
from rtxn.gateway import Session
from rtxn.gitstore import MAIN_REF, Repo, git
from rtxn.validator import Validator

REF = "exp_ablation/"
OLD = r"2.1\times"
NEW = r"3.5\times"
TASKS = ("a", "b")
METHODS = ("git", "mq", OCC, CTR, REACTIVE)
SEEDS = {
    "skew": {"catalog.txt": REF + "\n", "conclusion.tex": "Conclusion\n"},
    "phantom": {"title.txt": "Appendix\n", "abstract.tex": OLD + "\n"},
}


class Branch:
    def __init__(self, repo: Repo, work: Path, name: str, queue: bool, checks: Path) -> None:
        self.repo = repo
        self.work = work
        self.name = name
        self.queue = queue
        self.validator = Validator(str(checks), str(work.parent / "validator"))

    def begin(self, task: str) -> None:
        git(
            ["worktree", "add", "-q", "-b", task, str(self.work), "main"], git_dir=self.repo.git_dir
        )

    def read(self, path: str) -> str:
        return (self.work / path).read_text()

    def search(self, pattern: str) -> list[str]:
        return git(["grep", "-l", "-F", "-e", pattern], cwd=str(self.work)).stdout.splitlines()

    def write(self, path: str, text: str) -> None:
        (self.work / path).write_text(text)

    def publish(self) -> str:
        main = str(self.work.parent / "main")
        git(["add", "-A"], cwd=str(self.work))
        git(["commit", "-qm", self.name, "--allow-empty"], cwd=str(self.work))
        if self.queue:
            git(["merge", "-q", "--no-edit", "main"], cwd=str(self.work))
        checks = TASKS if self.queue else (self.name,)
        report = self.validator.validate(self.repo, self.repo.resolve(self.name), checks)
        if not report.passed:
            raise RuntimeError(report.render())
        git(["merge", "-q", "--no-edit", self.name], cwd=main)
        return "PUBLISHED"


def setup(
    root: Path, case: str, method: str, stack: ExitStack
) -> tuple[Repo, list[Branch | Session]]:
    checks = root / "checks"
    _write_pass_checks(str(checks), TASKS)
    seed = SEEDS[case]
    if method in ("git", "mq"):
        main = root / "main"
        git(["init", "-q", "-b", "main", str(main)])
        for path, text in seed.items():
            (main / path).write_text(text)
        git(["add", "-A"], cwd=str(main))
        git(["commit", "-qm", "seed"], cwd=str(main))
        repo = Repo(str(main / ".git"))
        return repo, [Branch(repo, root / name, name, method == "mq", checks) for name in TASKS]
    env = bootstrap(str(root), seed, str(checks))
    stack.callback(env.store.close)
    coord = Coordinator(env, method)
    return env.repo, [Session(env, coord, name) for name in TASKS]


def observe(s: Branch | Session, case: str, who: int) -> dict[str, str]:
    s.begin(TASKS[who])
    if case == "skew":
        if who == 0:
            return {} if REF in s.read("conclusion.tex") else {"catalog.txt": ""}
        return {"conclusion.tex": REF + "\n"} if REF in s.read("catalog.txt") else {}
    if who == 0:
        return {"appendix.tex": s.read("title.txt") + OLD + "\n"}
    return {p: s.read(p).replace(OLD, NEW) for p in s.search(OLD)}


def valid(case: str, who: int, tree: dict[str, str]) -> bool:
    if case == "skew":
        return REF not in tree["conclusion.tex"] or REF in tree["catalog.txt"]
    return who == 0 or not any(OLD in text for text in tree.values())


def snapshot(repo: Repo) -> dict[str, str]:
    return {p: repo.get_blob(b) for p, b in repo.tree_map(repo.resolve(MAIN_REF)).items()}


def trial(case: str, method: str, order: tuple[int, ...]) -> tuple[str, ...]:
    with TemporaryDirectory(prefix="rtxn-litmus-") as tmp, ExitStack() as stack:
        repo, sessions = setup(Path(tmp).resolve(), case, method, stack)
        edits = {}
        outcomes = []
        expected = []
        for step, who in enumerate(order):
            session = sessions[who]
            action = order[:step].count(who)
            if action == 0:
                edits[who] = observe(session, case, who)
            elif action == 1:
                for path, text in edits[who].items():
                    session.write(path, text)
            else:
                before = snapshot(repo)
                candidate = {**before, **edits[who]}
                safe = valid(case, who, candidate)
                status = (
                    session.publish() if isinstance(session, Branch) else session.commit().status
                )
                if status not in ("PUBLISHED", "STALE", "ABORTED"):
                    raise RuntimeError(f"Unexpected {method} decision: {status}")
                if snapshot(repo) != (candidate if status == "PUBLISHED" else before):
                    raise RuntimeError(f"Decision disagrees with the tree: {case} {method} {order}")
                expected.append("accept" if safe else "block")
                outcomes.append(status)
        success = all((s == "PUBLISHED") == (v == "accept") for s, v in zip(outcomes, expected))
        return (
            case,
            method,
            "".join(TASKS[i] for i in order),
            *expected,
            *outcomes,
            str(int(success)),
        )


def main() -> None:
    if os.environ.get("RTXN_STORE"):
        raise SystemExit("Unset RTXN_STORE to use an isolated SQLite store.")
    writer = csv.writer(sys.stdout, lineterminator="\n")
    writer.writerow(
        ("case", "method", "order", "oracle1", "oracle2", "decision1", "decision2", "pass")
    )
    for case in SEEDS:
        for slots in combinations(range(6), 3):
            order = tuple(0 if t in slots else 1 for t in range(6))
            for method in METHODS:
                writer.writerow(trial(case, method, order))


if __name__ == "__main__":
    main()
