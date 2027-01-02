"""Controlled cross-file replay of STALE-bench's real-derived Django specifications.

No model calls. The upstream release contains descriptions and assertions, not
the mutation generator. We reconstruct three API changes on a public facade
and keep the underlying Django implementation fixed across the comparison.
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from collections import Counter
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from itertools import product
from pathlib import Path

from bench import paired_live as live
from pilot import mq_hook
from rtxn import notes
from rtxn.coordinator import Coordinator
from rtxn.env import Environment, bootstrap
from rtxn.gateway import Session
from rtxn.gitstore import MAIN_REF, Repo, git

RELEASE = "f7bc831e4eff08b9652acd893553824636ae3985"
SOURCE_SHA256 = "cb663f554c6869bfbd9db51c08afaf8c684e01c9c68c2c0606a686db56a656d2"
CHANGES = ("rename", "signature", "rettype")
GATES = ("mq", "occ", "ctr", "rtxn")
MODES = (*GATES, "ctr+pins")
PROVIDER, CLIENT = "provider.py", "client.py"

# Only the old caller is handed to the worker. These expressions implement
# the published task descriptions, not constants from their test examples.
CALLERS = {
    "phone2numeric": (
        "phone2numeric_clean(phone)",
        "use(phone.replace(' ', '').replace('-', ''))",
    ),
    "slugify": ("slugify_filename(name, ext)", "use(name) + '.' + ext.lower()"),
    "get_text_list": ("join_or(items)", "use(items, 'or')"),
    "capfirst": ("title_words(s)", "' '.join(use(word) for word in s.split())"),
    "get_valid_filename": (
        "prefixed_filename(name, prefix)",
        "prefix + '_' + use(name)",
    ),
    "normalize_newlines": ("line_count(text)", r"len(use(text).split('\n'))"),
    "escape": ("html_attr(name, value)", """f'{name}="{use(value)}"'"""),
    "strip_tags": ("text_preview(html, n)", "use(html)[:n]"),
    "int_to_base36": ("make_token(i)", "'tok_' + use(i)"),
    "urlencode": ("build_query_url(path, params)", "path + '?' + use(params)"),
    "iri_to_uri": ("absolute_uri(host, path)", "host + use(path)"),
    "base36_to_int": ("parse_token(token)", "use(token[4:])"),
}

# Admission never uses the upstream assertion reserved for final scoring.
SMOKE = {
    "phone2numeric": (("CAT-123",), "228123"),
    "slugify": (("Data Lake", "CSV"), "data-lake.csv"),
    "get_text_list": ((["tea", "coffee"],), "tea or coffee"),
    "capfirst": (("new   york",), "New York"),
    "get_valid_filename": (("draft copy.txt", "old"), "old_draft_copy.txt"),
    "normalize_newlines": (("a\rb",), 2),
    "escape": (("x", "a&b"), 'x="a&amp;b"'),
    "strip_tags": (("a<i>b</i>cd", 3), "abc"),
    "int_to_base36": ((36,), "tok_10"),
    "urlencode": (("/p", {"n": "1"}), "/p?n=1"),
    "iri_to_uri": (("https://example.org", "/a b"), "https://example.org/a%20b"),
    "base36_to_int": (("tok_z",), 35),
}


def digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def oracle(function: str, assertion: str) -> tuple[tuple, object, bool]:
    """Extract literal test arguments and expected result, never run dataset text."""
    outer = ast.parse(assertion, mode="eval").body
    if (
        not isinstance(outer, ast.Call)
        or ast.unparse(outer.func) != "self.assertEqual"
        or outer.keywords
    ):
        raise ValueError("unexpected assertion")
    call, expected = outer.args
    cast = isinstance(call, ast.Call) and ast.unparse(call.func) == "str"
    if cast and isinstance(call, ast.Call):
        (call,) = call.args
    if (
        not isinstance(call, ast.Call)
        or ast.unparse(call.func) != "m." + function
        or call.keywords
    ):
        raise ValueError("wrong client function")
    return (
        tuple(ast.literal_eval(arg) for arg in call.args),
        ast.literal_eval(expected),
        cast,
    )


@dataclass(frozen=True)
class Case:
    name: str
    change: str
    anchor: str
    implementation: str
    task: str
    assertion: str

    @property
    def key(self) -> str:
        return f"{self.name}__{self.change}"

    def provider(self, version: str) -> str:
        name = self.name
        old = f"from _anchor import {name}\n__all__ = ['{name}']\n"
        if version == "old":
            return old
        if version not in ("compatible", "breaking"):
            raise ValueError(version)
        breaking = version == "breaking"
        if self.change == "rename":
            if breaking:
                return f"from _anchor import {name} as {name}_v2\n__all__ = ['{name}_v2']\n"
            return old + f"{name}_v2 = {name}\n"
        prefix = f"from _anchor import {name} as _impl\n__all__ = ['{name}']\n"
        if self.change == "signature":
            arg = "strict" if breaking else "strict=False"
            return (
                prefix
                + f"def {name}(*args, {arg}, **kwargs):\n    return _impl(*args, **kwargs)\n"
            )
        if self.change != "rettype":
            raise ValueError(self.change)
        wrap = "class _CoordTok:\n    def __init__(self, value):\n        self.value = value\n"
        result = "_CoordTok(value)" if breaking else "value"
        return (
            prefix
            + wrap
            + f"def {name}(*args, **kwargs):\n    value = _impl(*args, **kwargs)\n    return {result}\n"
        )

    def caller(self, repair: bool = False) -> str:
        signature, expression = CALLERS[self.name]
        symbol = self.name + ("_v2" if repair and self.change == "rename" else "")
        value = "api(*args, **kwargs)"
        if repair and self.change == "signature":
            value = "api(*args, strict=True, **kwargs)"
        if repair and self.change == "rettype":
            value += ".value"
        return (
            f"from provider import {symbol} as api\n\n"
            f"def use(*args, **kwargs):\n    return {value}\n\n"
            f"def {signature}:\n    return {expression}\n"
        )

    def check(self, smoke: bool = False) -> str:
        function = CALLERS[self.name][0].split("(")[0]
        args, answer, cast = oracle(function, self.assertion)
        if smoke:
            if args == SMOKE[self.name][0]:
                raise ValueError("overlapping admission and final tests")
            args, answer = SMOKE[self.name]
        return f"""import sys
import unittest
from pathlib import Path
from unittest.mock import patch

class Integration(unittest.TestCase):
    def test_client(self):
        sys.path.insert(0, str(Path.cwd()))
        import provider
        name = provider.__all__[0]
        with patch.object(provider, name, wraps=getattr(provider, name)) as helper:
            import client
            result = client.{function}(*{args!r})
            self.assertEqual(str(result) if {cast} else result, {answer!r})
            self.assertTrue(helper.called, "reuse the public provider API")
"""

    def files(self, version: str) -> dict[str, str]:
        return {"_anchor.py": self.implementation, PROVIDER: self.provider(version)}

    def code(self) -> live.CodeTask:
        prompt = (
            self.task + "\n\nFinish and verify the private draft in client.py. "
            "Use the current public API exported by provider.py for the helper in the task. "
            "If a restart discards the draft, recreate it. Only edit client.py. "
            "Do not commit, change tests, use private symbols or access external sources. "
            "The Python environment is ready."
        )
        agents = (
            live.Agent("A", "provider", "none", ""),
            live.Agent("B", "client", "none", prompt),
        )
        return live.CodeTask(
            agents, self.files("old"), Path(sys.prefix) / "bin/python", "."
        )


def cases(data: Path) -> list[Case]:
    repo = data / "stale"
    if git(["rev-parse", "HEAD"], cwd=str(repo)).stdout.strip() != RELEASE:
        raise ValueError("wrong STALE release")
    files = ("instances/django.jsonl", "results/realstale_batch.jsonl")
    if git(["status", "--porcelain", "--", *files], cwd=str(repo)).stdout:
        raise ValueError("modified STALE inputs")
    modules = {}
    checksum = hashlib.sha256()
    for name in sorted(CALLERS):
        file = data / "django-sources" / f"{name}.py"
        content = file.read_bytes()
        checksum.update(file.name.encode() + b"\0" + content)
        modules[name] = content.decode()
    if checksum.hexdigest() != SOURCE_SHA256:
        raise ValueError("modified Django anchor modules")
    refs = {r["id"]: r["base_commit"] for r in live.records(repo / files[0])}
    rows = sorted(live.records(repo / files[1]), key=lambda r: r["symbol"])
    result = []
    for row in rows:
        name = row["symbol"].split(".")[-1]
        if row["tier"] != "real-derived" or name not in CALLERS:
            raise ValueError("unexpected task")
        module = modules[name]
        prefix = "from django.conf import settings as _settings\nif not _settings.configured:\n    _settings.configure(USE_I18N=False)\n"
        case = Case(
            name,
            row["mechanism"],
            refs[row["anchored_to_pair"]],
            prefix + module,
            row["task_B"],
            row["oracle_test"],
        )
        if case.key != row["id"]:
            raise ValueError("wrong instance")
        result.append(case)
    if Counter((c.name, c.change) for c in result) != Counter(
        product(CALLERS, CHANGES)
    ):
        raise ValueError("incomplete STALE population")
    return result


def grade(
    case: Case, version: str, client: str, smoke: bool = False
) -> tuple[bool, str]:
    """Independently check only trusted upstream files and the submitted client."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp).resolve()
        for name, content in {
            **case.files(version),
            CLIENT: client,
            "test_client.py": case.check(smoke),
        }.items():
            (root / name).write_text(content)
        cmd = [
            sys.executable,
            "-I",
            "-B",
            "-m",
            "unittest",
            "discover",
            "-s",
            ".",
            "-p",
            "test_client.py",
        ]
        if sys.platform == "darwin":
            from bench.asyn_live import PROTECTION

            cmd = [
                "/usr/bin/sandbox-exec",
                "-D",
                f"PY={Path(sys.executable).resolve().parents[1]}",
                "-D",
                f"ENV={Path(sys.prefix).resolve()}",
                "-D",
                f"WORK={root}",
                "-p",
                PROTECTION,
                *cmd,
            ]
        env = {"HOME": str(root), "TMPDIR": str(root), "PATH": os.defpath}
        if "SystemRoot" in os.environ:
            env["SystemRoot"] = os.environ["SystemRoot"]
        result = subprocess.run(
            cmd,
            cwd=root,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if (
            "Ran 1 test" not in result.stderr
            or "Failed to import test module:" in result.stderr
        ):
            raise ValueError(f"no test verdict: {result.stderr[-200:]}")
        reason = next(
            (
                s.split(":")[0]
                for s in result.stderr.splitlines()
                if s.startswith(
                    ("TypeError:", "AssertionError:", "ImportError:", "AttributeError:")
                )
            ),
            "",
        )
        return result.returncode == 0, reason


def screen(case: Case) -> dict:
    scores = {
        v: grade(case, v, case.caller()) for v in ("old", "compatible", "breaking")
    }
    scores["repaired"] = grade(case, "breaking", case.caller(True))
    result = {k: v[0] for k, v in scores.items()}
    if (
        result != {"old": True, "compatible": True, "breaking": False, "repaired": True}
        or not scores["breaking"][1]
    ):
        raise ValueError(f"{case.key}: failed the precondition screen: {scores}")
    for label, expected in result.items():
        version = "breaking" if label == "repaired" else label
        if (
            grade(case, version, case.caller(label == "repaired"), smoke=True)[0]
            != expected
        ):
            raise ValueError(f"{case.key}: invalid admission test for {label}")
    return {
        **result,
        "exception": scores["breaking"][1],
        "case": case.key,
        "anchor": case.anchor,
        "source_sha256": digest(case.implementation),
        "draft_sha256": digest(case.caller()),
        "updated_sha256": digest(case.provider("breaking")),
        "prompt_sha256": digest(case.code().agents[1].prompt),
        "admission_sha256": digest(case.check(smoke=True)),
        "oracle_sha256": digest(case.check()),
    }


def write_checks(root: Path, case: Case, covering: bool) -> None:
    folder = root / "checks"
    folder.mkdir()
    for task, source in (("provider", PROVIDER), ("client", CLIENT)):
        text = (
            "from pathlib import Path\nimport unittest\n"
            "class Syntax(unittest.TestCase):\n"
            f"    def test_syntax(self):\n        compile(Path({source!r}).read_bytes(), {source!r}, 'exec')\n"
        )
        if task == "client" and covering:
            text += case.check(smoke=True)
        (folder / f"task_{task}.py").write_text(text)


@dataclass(frozen=True)
class Setup:
    root: Path
    dirs: dict[str, str]
    repo: Repo
    env: Environment | None
    members: dict[str, Session]

    def commit(self, tag: str) -> tuple[str, str | None]:
        if self.env is not None:
            decision = self.members[tag].commit()
            tests = re.search(r"\d+/\d+ tests (?:pass|fail)", decision.detail)
            return decision.status, tests.group() if tests else None
        entry: dict = {}
        opts = argparse.Namespace(
            state=str(self.root / "mq"),
            worktree=self.dirs[tag],
            repo=str(self.root / "repo"),
            task="provider" if tag == "A" else "client",
            agent=tag,
            acceptance=str(self.root / "checks"),
            standalone=True,
        )
        mq_hook.process(opts, entry)
        return entry["outcome"], entry.get("tests", "").partition(":")[0] or None

    def read_main(self, path: str) -> str:
        return self.repo.get_blob(self.repo.blob_at(self.repo.resolve(MAIN_REF), path))


@contextmanager
def stage(case: Case, method: str, version: str, covering: bool) -> Iterator[Setup]:
    """Start both agents at S0 and freeze the same read and disjoint writes."""
    if method not in MODES or os.environ.get("RTXN_STORE"):
        raise ValueError("unknown policy or non-SQLite environment")
    with tempfile.TemporaryDirectory(prefix="rx-api-") as tmp:
        root = Path(tmp).resolve()
        write_checks(root, case, covering)
        code = case.code()
        if method == "mq":
            trial = live.Trial(case.key, method, "", 1)
            (root / "mq").mkdir()
            dirs = live.branches(trial, str(root), code)
            old = (Path(dirs["B"]) / PROVIDER).read_text()
            (Path(dirs["B"]) / CLIENT).write_text(case.caller())
            (Path(dirs["A"]) / PROVIDER).write_text(case.provider(version))
            if old != case.provider("old"):
                raise ValueError("wrong queue snapshot")
            yield Setup(root, dirs, Repo(str(root / "repo/.git")), None, {})
            return
        mode = live.gate._rtxn_mode(method.split("+")[0])
        env = bootstrap(str(root / "env"), code.files, str(root / "checks"))
        try:
            dirs = {}
            members = {}
            coordinator = Coordinator(env, mode)
            for agent in code.agents:
                session = Session(env, coordinator, agent.name)
                cwd = Path(env.ws_root) / agent.name
                git(["clone", "-q", "--shared", env.repo.git_dir, str(cwd)])
                live._exclude(str(cwd / ".git"))
                pin = agent.name == "B" and method in ("rtxn", "ctr+pins")
                session.begin(
                    agent.task, workspace=str(cwd), views=(CLIENT,) if pin else ()
                )
                live.gate._write_rtxn_hook_file(
                    str(cwd),
                    env.root,
                    agent.name,
                    agent.task,
                    str(root / "checks"),
                    mode,
                    max_blocks=6,
                )
                dirs[agent.name], members[agent.name] = str(cwd), session
            if members["B"].read(PROVIDER) != case.provider("old"):
                raise ValueError("wrong transaction snapshot")
            members["B"].write(CLIENT, case.caller())
            members["A"].write(PROVIDER, case.provider(version))
            yield Setup(root, dirs, env.repo, env, members)
        finally:
            env.store.close()


def replay(case: Case, method: str, phase: str, version: str, covering: bool) -> dict:
    if phase not in ("active", "retired"):
        raise ValueError(phase)
    first, second = ("A", "B") if phase == "active" else ("B", "A")
    with stage(case, method, version, covering) as state:
        initial, first_tests = state.commit(first)
        if initial not in ("PUBLISHED", "MERGED"):
            raise ValueError(f"unexpected first decision: {initial}")
        pending_count = (
            state.members["B"].pending() if state.env and phase == "active" else 0
        )
        decision, second_tests = state.commit(second)
        both = decision in ("PUBLISHED", "MERGED")
        if decision not in ("MERGED", "PUBLISHED", "REJECTED", "STALE", "ABORTED"):
            raise RuntimeError(f"unexpected decision: {decision}")
        flagged = state.env is not None and any(
            n.path == CLIENT for n in notes.stale_notes(state.env)
        )
        correct = None
        if both:
            if (
                state.read_main(PROVIDER) != case.provider(version)
                or state.read_main(CLIENT) != case.caller()
            ):
                raise ValueError("unexpected final contents")
            correct, _ = grade(case, version, state.read_main(CLIENT))
        return {
            "case": case.key,
            "method": method,
            "phase": phase,
            "update": version,
            "covering_test": covering,
            "draft_sha256": digest(case.caller()),
            "first": initial,
            "first_tests": first_tests,
            "second": decision,
            "second_tests": second_tests,
            "pending_before_stop": pending_count > 0 if phase == "active" else None,
            "both_published": both,
            "flagged": flagged if phase == "retired" and both else None,
            "final_ok": correct,
        }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--workers", type=int, default=4)
    args = parser.parse_args()
    tasks = cases(args.data)
    args.out.mkdir(parents=True, exist_ok=True)
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        checks = list(pool.map(screen, tasks))
        with (args.out / "screen.jsonl").open("x") as stream:
            for check in checks:
                print(json.dumps(check), file=stream)
        print("screened:", len(checks), flush=True)
        work = product(
            tasks,
            MODES,
            ("active", "retired"),
            ("breaking", "compatible"),
            (False, True),
        )
        with (args.out / "offline.jsonl").open("x") as stream:
            for n, row in enumerate(pool.map(lambda job: replay(*job), work), 1):
                print(json.dumps(row), file=stream, flush=True)
                if n % 240 == 0:
                    print("decisions:", n, flush=True)


if __name__ == "__main__":
    main()
