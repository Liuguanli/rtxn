"""Delta validation and fan-out agree with full re-validation on random histories.

Run with the other tests: ``python3 -B -m unittest discover -s tests -t .``.
"""
from __future__ import annotations

import os
import random
import tempfile
import unittest
from typing import Dict, List, Sequence, Tuple

from rtxn.deps import DELTA, FULL, DependencyTracker
from rtxn.gitstore import NULL_OID, Repo, git
from rtxn.store import BaseStore as Store, new_store

_LINES = ("def get_user(uid):", "    return USERS[uid]", "get_user(123)", "tenant_id = 7",
          "x = 1", "y = 2", "pass")
# The last pattern spans lines: git grep splits it into alternatives (full-grep fallback).
_PATTERNS = ("get_user", "get_user(123)", "tenant", "x = 1\ny = 2")
_PATHS = tuple(f"pkg/m{i}.py" for i in range(16)) + ("README.md", "docs/说明 a.md")
_VERSIONS = 7


class _History:
    """A bare repository with a linear sequence of random snapshots."""

    def __init__(self, root: str, rng: random.Random) -> None:
        git(["init", "-q", "--bare", os.path.join(root, "r.git")])
        self.repo = Repo(os.path.join(root, "r.git"))
        self.rng = rng
        self._blobs: Dict[str, str] = {}
        files = {p: self._content() for p in _PATHS if rng.random() < 0.7}
        self.commits: List[str] = []
        for _ in range(_VERSIONS):
            self.commits.append(self._commit(files))
            files = dict(files)
            for path in rng.sample(_PATHS, 3):  # modify, add, or delete a few paths
                if path in files and rng.random() < 0.25:
                    del files[path]
                else:
                    files[path] = self._content()

    def _content(self) -> str:
        return "\n".join(self.rng.choice(_LINES) for _ in range(self.rng.randint(1, 5))) + "\n"

    def _commit(self, files: Dict[str, str]) -> str:
        for text in files.values():
            if text not in self._blobs:
                self._blobs[text] = self.repo.put_blob(text)
        info = "".join(f"100644 {self._blobs[text]}\t{path}\n"
                       for path, text in sorted(files.items()))
        with tempfile.TemporaryDirectory() as tmp:
            env = {"GIT_INDEX_FILE": os.path.join(tmp, "index")}
            self.repo.run(["update-index", "--index-info"], stdin=info, extra_env=env)
            tree = self.repo.run(["write-tree"], extra_env=env).stdout.strip()
        return self.repo.run(["commit-tree", tree, "-m", "v"]).stdout.strip()


def _register(history: _History, stores: Sequence[Store], name: str, snapshot: str) -> None:
    """Begin a transaction at ``snapshot`` with random reads, writes, and searches."""
    rng, repo = history.rng, history.repo
    tree = repo.tree_map(snapshot)
    reads = [(name, p, tree.get(p, NULL_OID)) for p in rng.sample(_PATHS, rng.randint(0, 4))]
    writes = [(name, p, tree.get(p, NULL_OID), NULL_OID)
              for p in rng.sample(_PATHS, rng.randint(0, 2))]
    searches = [(name, pattern, "\n".join(repo.grep(snapshot, pattern)))
                for pattern in rng.sample(_PATTERNS, rng.randint(0, 2))]
    for store in stores:
        with store.tx() as c:
            c.execute("INSERT INTO txn(id, agent, task, snapshot, state, workspace) "
                      "VALUES (?, ?, 't', ?, 'ACTIVE', '-')", (name, name, snapshot))
            c.executemany("INSERT INTO read_set(txn, path, blob) VALUES (?,?,?)", reads)
            c.executemany("INSERT INTO write_set(txn, path, base_blob, new_blob) "
                          "VALUES (?,?,?,?)", writes)
            c.executemany("INSERT INTO predicate_read(txn, pattern, result) VALUES (?,?,?)",
                          searches)


def _publish(tracker: DependencyTracker, store: Store, old: str, new: str) -> int:
    """The coordinator's fan-out for one publication; returns #transactions inspected."""
    with store.tx() as c:
        candidates = tracker.affected(c, old, new)
        for txn in candidates:
            tracker.notify(c, txn, new, tracker.stale(c, txn, new))
    return len(candidates)


def _queued(store: Store) -> List[Tuple[str, ...]]:
    return sorted(tuple(row) for row in store.conn.execute(
        "SELECT txn, cause, kind, target, old_value, new_value FROM notification"))


class DeltaMatchesFull(unittest.TestCase):
    def test_validation_and_notifications_match_on_random_histories(self) -> None:
        for seed in range(4):
            with self.subTest(seed=seed), tempfile.TemporaryDirectory(prefix="rtxn-deps-") as root:
                history = _History(root, random.Random(seed))
                trackers = (DependencyTracker(history.repo, FULL),
                            DependencyTracker(history.repo, DELTA))
                stores = (new_store(root, "full"), new_store(root, "delta"))
                try:
                    inspected = [0, 0]
                    txns: List[str] = []
                    for i, commit in enumerate(history.commits):
                        if i:
                            for k in range(2):
                                inspected[k] += _publish(trackers[k], stores[k],
                                                         history.commits[i - 1], commit)
                            for txn in txns:
                                self.assertEqual(trackers[1].stale(stores[1].conn, txn, commit),
                                                 trackers[0].stale(stores[0].conn, txn, commit))
                        for k in range(2):
                            txns.append(f"T{i}.{k}")
                            _register(history, stores, txns[-1], commit)
                    self.assertTrue(_queued(stores[0]))
                    self.assertEqual(_queued(stores[1]), _queued(stores[0]))
                    self.assertLess(inspected[1], inspected[0])
                finally:
                    stores[0].close()
                    stores[1].close()


if __name__ == "__main__":
    unittest.main()
