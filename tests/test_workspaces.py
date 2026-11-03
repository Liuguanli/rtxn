"""Transaction begin under concurrency: private worktrees and transaction ids.

Every begin registers a private Git worktree in the shared staging clone. Git does not
serialize worktree registration: a concurrent ``git worktree add`` or ``remove`` lists
the registered worktrees and dies if it reads one whose metadata is half written
("failed to read .git/worktrees/<id>/commondir"). Benchmark D hit this with 32 agents.
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time
import unittest

from rtxn.coordinator import REACTIVE, Coordinator
from rtxn.env import bootstrap
from rtxn.gateway import Session

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PROCESSES = 16
CYCLES = 20
WAIT_S = 120
SEED = {"a.py": "A = 1\n"}
WORKER = r"""
import os, sys, time
from rtxn.coordinator import REACTIVE, Coordinator
from rtxn.env import open_environment
from rtxn.gateway import Session
from rtxn.gitstore import MAIN_REF


def checked_out(path):
    with open(os.path.join(path, "a.py"), encoding="utf-8") as handle:
        return handle.read() == "A = 1\n"


root, agent, cycles = sys.argv[1], sys.argv[2], int(sys.argv[3])
env = open_environment(root, os.path.join(root, "acceptance"))
session = Session(env, Coordinator(env, REACTIVE), agent)
main = env.repo.resolve(MAIN_REF)
while not os.path.exists(os.path.join(root, "go")):  # start together
    time.sleep(0.001)
session.begin("t")  # every agent begins at once ...
workspace = session.workspace
assert checked_out(workspace), "workspace not checked out"
session.abort()
env.remove_workspace(workspace)
for i in range(cycles):  # ... then adds and removes worktrees as fast as it can
    path = os.path.join(env.ws_root, f"{agent}-{i}")
    env.add_workspace(path, main)
    assert checked_out(path), "workspace not checked out"
    env.remove_workspace(path)
"""


class ConcurrentBegin(unittest.TestCase):
    def test_processes_begin_and_churn_worktrees_at_once(self) -> None:
        with tempfile.TemporaryDirectory(prefix="rtxn-test-ws-") as root:
            acceptance = os.path.join(root, "acceptance")
            os.makedirs(acceptance)
            env = bootstrap(root, SEED, acceptance)
            env.store.close()
            workers = [subprocess.Popen(
                [sys.executable, "-B", "-c", WORKER, root, f"a{i:02d}t", str(CYCLES)],
                cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                for i in range(PROCESSES)]
            time.sleep(0.5)  # let the workers attach before releasing them
            open(os.path.join(root, "go"), "w").close()
            failures = []
            for i, proc in enumerate(workers):
                _, err = proc.communicate(timeout=WAIT_S)
                if proc.returncode != 0:
                    failures.append(f"a{i:02d}t: {err.strip().splitlines()[-1:]}")
            self.assertEqual(failures, [])
            listed = subprocess.run(["git", "worktree", "list", "--porcelain"],
                                    cwd=env.staging, capture_output=True, text=True,
                                    check=True).stdout
            self.assertEqual(listed.count("worktree "), 1)  # only the staging clone

    def test_transaction_ids_stay_unique_when_agent_names_end_in_digits(self) -> None:
        with tempfile.TemporaryDirectory(prefix="rtxn-test-ids-") as root:
            acceptance = os.path.join(root, "acceptance")
            os.makedirs(acceptance)
            env = bootstrap(root, SEED, acceptance)
            try:
                coordinator = Coordinator(env, REACTIVE)
                a11 = Session(env, coordinator, "a11")
                taken = a11.begin("t")  # a111, also a1's eleventh id under <agent><n>
                a1 = Session(env, coordinator, "a1")
                ids = []
                for _ in range(11):
                    ids.append(a1.begin("t"))
                    a1.abort()
                self.assertEqual(taken, "a111")
                self.assertEqual(len(set(ids + [taken])), 12)
            finally:
                env.store.close()


if __name__ == "__main__":
    unittest.main()
