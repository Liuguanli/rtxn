"""A real CooperBench pair for unmodified agent products (``pilot.cooper``).

Two feature requests for the Click library from CooperBench's ``pallets_click_task``
2800, at Click's commit ``d8763b9`` (the task's Docker image):

* feature 1 (agent A, task ``close``): close the contexts that shell completion
  creates, so that ``click.File`` options do not leak open files;
* feature 2 (agent B, task ``onexit``): an ``on_exit`` callback for
  ``make_context`` that runs when the context exits.

With CooperBench's reference patches, Git merges the two cleanly (both edit
``src/click/core.py``), but on the merged tree feature 2's hidden test
``test_shell_completion_resolve_context_with_on_exit`` fails: once completion
closes its contexts, it also runs their ``on_exit`` callbacks.

Each agent gets its feature's ``feature.md`` in CooperBench's SWE-agent template;
neither prompt mentions rtxn, Git, or the other agent. The hidden tests are the
task's ``tests.patch`` files, run like the task's ``run_tests.sh``: pytest on
``tests/test_shell_completion.py`` and ``tests/test_context.py`` after the patch is
applied to Click's own tests. ``prepare()`` builds, idempotently and outside the
repository's tracked files (``build/cooper/``): a checkout of Click, a Python 3.11
virtualenv with Click's pinned test requirements, and the acceptance directory.
"""
from __future__ import annotations

import filecmp
import functools
import json
import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from typing import Dict, List, Tuple

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EVAL_ROOT = os.environ.get("EVAL_ROOT", os.path.expanduser("~/Projects/metamirror-eval"))
DATASET = os.environ.get("COOPERBENCH_DATASET",
                         os.path.join(EVAL_ROOT, "CooperBench", "dataset"))
REPO_NAME, TASK_ID = "pallets_click_task", 2800
URL = "https://github.com/pallets/click.git"
BASE = "d8763b93021c416549b5f8b4b5497234619410db"  # the task's Dockerfile
BUILD = os.path.join(ROOT, "build", "cooper")
CHECKOUT = os.path.join(BUILD, "click")
VENV = os.path.join(BUILD, "venv")
ACCEPTANCE = os.path.join(BUILD, "acceptance")
PYTHON = "3.11"  # the task's image: python:3.11-slim
TEST_REQUIREMENTS = ("pytest==8.3.3", "iniconfig==2.0.0", "packaging==24.1",
                     "pluggy==1.5.0")  # Click's requirements/tests.txt at BASE
TEST_FILES = ("tests/test_shell_completion.py", "tests/test_context.py")  # run_tests.sh
TEST_TIMEOUT_S = 120  # per task; both files run in about a second
FEATURES = (("A", "close", 1), ("B", "onexit", 2))  # agent, task id, CooperBench feature
TASKS = tuple(task for _, task, _ in FEATURES)
WATCHED = "src/click/core.py"  # the file both features edit

PROMPT = """\
Consider the following PR description:

<pr_description>
{spec}
</pr_description>

Implement the changes to the repository in the current directory so that the \
requirements in the <pr_description> are met. The tests for these requirements are \
already taken care of, so you do not have to modify any tests: make the minimal \
changes to non-test files. The development environment is ready: \
`python -m pytest tests` runs the test suite."""


@dataclass(frozen=True)
class Agent:
    name: str
    task: str
    feature: int
    prompt: str
    role: str = "none"


def task_dir() -> str:
    return os.path.join(DATASET, REPO_NAME, f"task{TASK_ID}")


def _feature(feature: int, name: str) -> str:
    return os.path.join(task_dir(), f"feature{feature}", name)


@functools.lru_cache(maxsize=None)
def agents() -> Tuple[Agent, ...]:
    """The two agents, with their prompts from the dataset's ``feature.md`` files."""
    def make(name: str, task: str, feature: int) -> Agent:
        with open(_feature(feature, "feature.md"), encoding="utf-8") as handle:
            spec = handle.read().strip()
        return Agent(name, task, feature, PROMPT.format(spec=spec))
    return tuple(make(*spec) for spec in FEATURES)


def _run(argv: List[str], cwd: str = ROOT) -> str:
    return subprocess.run(argv, cwd=cwd, check=True, capture_output=True,
                          text=True).stdout


def seed() -> Dict[str, str]:
    """Click's tracked text files at BASE (its five images are left out)."""
    files: Dict[str, str] = {}
    for path in _run(["git", "ls-files", "-z"], cwd=CHECKOUT).split("\0"):
        if not path:
            continue
        try:
            with open(os.path.join(CHECKOUT, path), encoding="utf-8", newline="") as handle:
                files[path] = handle.read()
        except UnicodeDecodeError:
            continue
    return files


def python() -> str:
    return os.path.join(VENV, "bin", "python")


def agent_env(cwd: str) -> Dict[str, str]:
    """The agent's process environment: the virtualenv, importing Click from ``cwd``."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTHON")}
    env.update(PATH=os.path.join(VENV, "bin") + os.pathsep + os.environ.get("PATH", ""),
               VIRTUAL_ENV=VENV, PYTHONPATH=os.path.join(cwd, "src"))
    return env


def _has_pytest() -> bool:
    return os.path.exists(python()) and subprocess.run(
        [python(), "-c", "import pytest"], capture_output=True).returncode == 0


def prepare() -> None:
    """Build the checkout, the virtualenv, and the acceptance directory if missing."""
    if not os.path.isdir(os.path.join(CHECKOUT, ".git")):
        os.makedirs(BUILD, exist_ok=True)
        _run(["git", "clone", "-q", URL, CHECKOUT])
        _run(["git", "checkout", "-q", BASE], cwd=CHECKOUT)
    head = _run(["git", "rev-parse", "HEAD"], cwd=CHECKOUT).strip()
    if head != BASE or _run(["git", "status", "--porcelain"], cwd=CHECKOUT).strip():
        raise RuntimeError(f"{CHECKOUT} is not a clean checkout of {BASE}")
    if not os.path.exists(python()):
        _run(["uv", "venv", "-q", "--python", PYTHON, VENV])
    if not _has_pytest():  # also repairs a virtualenv whose install failed
        _run(["uv", "pip", "install", "-q", "--python", python(), *TEST_REQUIREMENTS])
    staged = tempfile.mkdtemp(dir=BUILD, prefix="acceptance.")
    shutil.copytree(os.path.join(CHECKOUT, "tests"), os.path.join(staged, "base", "tests"),
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".pytest_cache"))
    for agent in agents():
        shutil.copy(_feature(agent.feature, "tests.patch"),
                    os.path.join(staged, f"task_{agent.task}.patch"))
    with open(os.path.join(staged, "suite.json"), "w", encoding="utf-8") as handle:
        json.dump({"python": python(), "base": "base", "reset": ["tests"],
                   "args": list(TEST_FILES), "pythonpath": "src",
                   "timeout_s": TEST_TIMEOUT_S}, handle, indent=1)
    if os.path.isdir(ACCEPTANCE) and _same_tree(staged, ACCEPTANCE):
        shutil.rmtree(staged)  # keep the directory that runs of other models may be using
        return
    shutil.rmtree(ACCEPTANCE, ignore_errors=True)
    os.replace(staged, ACCEPTANCE)


def _same_tree(a: str, b: str) -> bool:
    cmp = filecmp.dircmp(a, b)
    if cmp.left_only or cmp.right_only or cmp.funny_files:
        return False
    _, mismatch, errors = filecmp.cmpfiles(a, b, cmp.common_files, shallow=False)
    return not mismatch and not errors and all(
        _same_tree(os.path.join(a, d), os.path.join(b, d)) for d in cmp.common_dirs)
