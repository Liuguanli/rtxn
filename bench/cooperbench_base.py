"""Base and per-feature contents of every file CooperBench's gold patches touch.

    python3 -B -m bench.cooperbench_base [--dataset DIR]

Each task's Dockerfile clones its repository and checks out a pinned commit. This script
reads both from the Dockerfile, downloads from raw.githubusercontent.com only the files
that some ``feature.patch`` of the task modifies, applies every feature patch to them
with ``git apply``, and caches the result as ``logs/realbench_base/<repo>_<task>.json``:

    {"repo", "task", "url", "sha",
     "base": {path: text},                       # files at the pinned commit
     "features": {"1": {path: text | null}, ...}, # each feature's version (null: deleted)
     "failed": {"3": "why"}}                       # features whose patch did not apply

``bench.realbench`` replays these versions; nothing here runs a test or a model.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from typing import Dict, List, Optional, Tuple

from .cooperbench_static import DEFAULT_DATASET

CACHE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                     "logs", "realbench_base")
_CLONE = re.compile(r"git clone (https://github\.com/[^\s]+?)(?:\.git)?\s")
_SHA = re.compile(r"(?:checkout|reset --hard)\s+([0-9a-f]{40})")


def pinned(task_dir: str) -> Tuple[str, str]:
    """``(owner/repo, sha)`` from the task's Dockerfile."""
    with open(os.path.join(task_dir, "Dockerfile"), encoding="utf-8") as handle:
        text = handle.read()
    url, sha = _CLONE.search(text), _SHA.search(text)
    if not url or not sha:
        raise ValueError(f"no pinned clone in {task_dir}/Dockerfile")
    return url.group(1).split("github.com/")[1].rstrip("/"), sha.group(1)


def patch_files(patch: str) -> Dict[str, str]:
    """``{path: 'modify' | 'create' | 'delete'}`` for one patch file."""
    files: Dict[str, str] = {}
    current: Optional[str] = None
    with open(patch, encoding="utf-8", errors="replace") as handle:
        for line in handle:
            m = re.match(r"diff --git a/(.*?) b/(.*)$", line.rstrip("\n"))
            if m:
                current = m.group(2)
                files[current] = "modify"
            elif current and line.startswith("new file mode"):
                files[current] = "create"
            elif current and line.startswith("deleted file mode"):
                files[current] = "delete"
    return files


def features(task_dir: str) -> List[str]:
    return sorted((d[len("feature"):] for d in os.listdir(task_dir)
                   if d.startswith("feature") and os.path.isfile(
                       os.path.join(task_dir, d, "feature.patch"))), key=int)


_ABSENT, _BINARY = "absent", "binary"


def _fetch(repo: str, sha: str, path: str) -> Tuple[str, Optional[str]]:
    """``('ok', text)``, ``('absent', None)`` (404 at the pinned commit) or ``('binary', None)``."""
    url = f"https://raw.githubusercontent.com/{repo}/{sha}/{path}"
    for _ in range(3):
        try:
            with urllib.request.urlopen(url, timeout=30) as response:
                return "ok", response.read().decode("utf-8")
        except UnicodeDecodeError:
            return _BINARY, None
        except urllib.error.HTTPError as err:
            if err.code == 404:
                return _ABSENT, None
        except OSError:
            continue
    raise OSError(f"could not fetch {url}")


def _apply(base: Dict[str, str], patch: str, touched: Dict[str, str]
           ) -> Tuple[Optional[Dict[str, Optional[str]]], str]:
    with tempfile.TemporaryDirectory() as tmp:
        for path, text in base.items():
            target = os.path.join(tmp, path)
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with open(target, "w", encoding="utf-8", newline="") as handle:
                handle.write(text)
        proc = subprocess.run(["git", "apply", "--whitespace=nowarn", patch],
                              cwd=tmp, capture_output=True, text=True)
        if proc.returncode != 0:
            return None, proc.stderr.strip()[:300]
        out: Dict[str, Optional[str]] = {}
        for path in touched:
            target = os.path.join(tmp, path)
            if not os.path.exists(target):
                out[path] = None
                continue
            try:
                with open(target, encoding="utf-8", newline="") as handle:
                    out[path] = handle.read()
            except UnicodeDecodeError:
                return None, f"binary result {path}"
    return out, ""


def build(task_dir: str, repo_task: str, task: str) -> Dict[str, object]:
    repo, sha = pinned(task_dir)
    feats = features(task_dir)
    touched = {f: patch_files(os.path.join(task_dir, f"feature{f}", "feature.patch"))
               for f in feats}
    wanted = sorted({p for t in touched.values() for p, kind in t.items() if kind != "create"})
    with ThreadPoolExecutor(8) as pool:
        fetched = dict(zip(wanted, pool.map(lambda p: _fetch(repo, sha, p), wanted)))
    base = {p: text for p, (status, text) in fetched.items() if text is not None}
    binary = {p for p, (status, _) in fetched.items() if status == _BINARY}
    versions: Dict[str, Dict[str, Optional[str]]] = {}
    failed: Dict[str, str] = {}
    for f in feats:
        if any(p in binary for p in touched[f]):
            failed[f] = "touches a binary file"
            continue
        after, err = _apply(base, os.path.join(task_dir, f"feature{f}", "feature.patch"),
                            touched[f])
        if after is None:
            failed[f] = err
        else:
            versions[f] = after
    return {"repo": repo_task, "task": task, "url": repo, "sha": sha,
            "base": base, "features": versions, "failed": failed}


def load(repo_task: str, task: str) -> Dict[str, object]:
    with open(os.path.join(CACHE, f"{repo_task}_{task}.json"), encoding="utf-8") as handle:
        return json.load(handle)


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--dataset", default=DEFAULT_DATASET)
    args = parser.parse_args(argv)
    os.makedirs(CACHE, exist_ok=True)
    total = bad = 0
    for repo_task in sorted(os.listdir(args.dataset)):
        repo_dir = os.path.join(args.dataset, repo_task)
        if not os.path.isdir(repo_dir):
            continue
        for task_name in sorted(os.listdir(repo_dir)):
            task_dir = os.path.join(repo_dir, task_name)
            if not task_name.startswith("task") or not os.path.isfile(
                    os.path.join(task_dir, "Dockerfile")):
                continue
            task = task_name[len("task"):]
            out = os.path.join(CACHE, f"{repo_task}_{task}.json")
            if not os.path.exists(out):
                data = build(task_dir, repo_task, task)
                with open(out, "w", encoding="utf-8") as handle:
                    json.dump(data, handle)
            data = load(repo_task, task)
            n, failed = len(data["features"]) + len(data["failed"]), data["failed"]
            total += n
            bad += len(failed)
            print(f"{repo_task}/{task}: {len(data['base'])} files, "
                  f"{n - len(failed)}/{n} feature patches apply"
                  + (f" (failed: {failed})" if failed else ""))
    print(f"{total - bad}/{total} feature patches apply to the fetched base files")
    return 0 if bad == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
