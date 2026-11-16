"""Synthetic repositories for the scaling benchmarks.

File ``i`` is ``pkg<i//100>/mod<i%100>.py`` and calls ``fn_<i%50>(``, so each of
the 50 search patterns matches 2% of the files. ``change`` rewrites a set of
files; the first rewritten file also gains a call to the next pattern, which
creates a phantom for transactions that searched for that pattern.
"""
from __future__ import annotations

import os
from typing import List, Mapping, Sequence

from rtxn.deps import DELTA
from rtxn.env import Environment, adopt
from rtxn.gitstore import Repo, git

PATTERNS = 50
_COMMITTER = "rtxn <rtxn@example.org> 1798761600 +0000"  # fixed clock: reproducible ids
_SMOKE = "import unittest\n\n\nclass Smoke(unittest.TestCase):\n" \
         "    def test_ok(self):\n        self.assertTrue(True)\n"


def path_of(i: int) -> str:
    return f"pkg{i // 100:04d}/mod{i % 100:03d}.py"


def pattern_of(j: int) -> str:
    return f"fn_{j % PATTERNS:03d}("


def content_of(i: int, version: int = 0, phantom: bool = False) -> str:
    text = (f"from lib import fn_{i % PATTERNS:03d}\n\n\n"
            f"def f_{i}(x):\n    return {pattern_of(i)}x) + {i + version}\n")
    if phantom:
        text += f"\n\ndef g_{i}(x):\n    return {pattern_of(i + 1)}x)\n"
    return text


def files_of(count: int) -> List[str]:
    return [path_of(i) for i in range(count)]


def spread(count: int, k: int) -> List[int]:
    """``k`` file ids spread evenly over the repository (one per region)."""
    step = count // k
    return [m * step + step // 2 for m in range(k)]


def _stream(files: Mapping[str, str]) -> str:
    """A ``git fast-import`` stream creating one commit on main (ASCII content)."""
    paths = sorted(files)
    parts = [f"blob\nmark :{n}\ndata {len(files[p])}\n{files[p]}\n"
             for n, p in enumerate(paths, 1)]
    message = "S0: synthetic seed"
    parts.append(f"commit refs/heads/main\ncommitter {_COMMITTER}\n"
                 f"data {len(message)}\n{message}\n")
    parts.extend(f"M 100644 :{n} {p}\n" for n, p in enumerate(paths, 1))
    return "".join(parts) + "\n"


def build(root: str, count: int, acceptance_tasks: Sequence[str] = ("x",),
          strategy: str = DELTA) -> Environment:
    """A protected repository with ``count`` modules plus a smoke test, under management."""
    return build_files(root, {path_of(i): content_of(i) for i in range(count)},
                       acceptance_tasks, strategy)


def build_files(root: str, seed: Mapping[str, str], acceptance_tasks: Sequence[str] = ("x",),
                strategy: str = DELTA) -> Environment:
    """A protected repository with ``seed``'s files plus a smoke test, under management."""
    files = dict(seed)
    files.update({"tests/__init__.py": "", "tests/test_smoke.py": _SMOKE})
    protected = os.path.join(root, "protected.git")
    git(["init", "-q", "--bare", "-b", "main", protected])
    git(["fast-import", "--quiet"], git_dir=protected, stdin=_stream(files))
    acceptance = os.path.join(root, "acceptance")
    os.makedirs(acceptance)
    for task in acceptance_tasks:
        with open(os.path.join(acceptance, f"task_{task}.py"), "w", encoding="utf-8") as h:
            h.write(_SMOKE)
    return adopt(root, Repo(protected), acceptance, strategy)


def change(repo: Repo, base: str, ids: Sequence[int]) -> str:
    """An unpublished commit on top of ``base`` that rewrites files ``ids``."""
    files = {path_of(i): repo.put_blob(content_of(i, 1, phantom=(n == 0)))
             for n, i in enumerate(ids)}
    return repo.build_commit(base, files, f"rewrite {len(ids)} files")
