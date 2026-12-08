"""Forgery attack matrix: can an agent forge or withhold coordination metadata?

Each attack runs against the real code of rtxn, STORM and Claim Plane, through the
interface that system gives its agents, and the observed result is written to
results/forge_matrix.csv.  Outcomes:

* ``blocked``    the interface cannot express the attack, or the system refuses it;
* ``caught``     accepted at first, then rejected by a later check (column ``check``);
* ``undetected`` the attack takes effect (column ``effect``);
* ``not run``    the system could not be loaded (STORM / Claim Plane need Python >= 3.10).

rtxn (bootstrapped environment; real MCP server processes for R1/R2/R4/R8, in-process
``open_session`` -- the same Session the MCP tools call, mcp_server.py:201-236 -- for
the rest; the real reference-transaction hook and validator):
  R1  identity in tool args: ``begin{agent}``/``commit{txn}`` -> refused, identity is
      the operator's ``--agent`` (mcp_server.py:176, :269).                    blocked
  R2  versions/snapshots/read sets in tool args: no schema has such a property and
      every schema is closed (mcp_server.py:73, :78).                           blocked
  R3  move main without validation (``git update-ref``): the hook refuses a ref update
      without a VALIDATED publication row (env.py:60-65).                       blocked
  R4  weaken the gate by writing tests/, _acceptance/, .git*, *.pth, sitecustomize.py
      (gateway.py:21, :65).                                                     blocked
  R5  version laundering: refresh, then write content derived from the old users.py;
      the committed task's trusted tests fail (coordinator.py:82-84).            caught
  R5b the same where no trusted test covers the reverted change.            undetected
  R6  hidden read (shell ``cat``): no read-set row, no notification
      (gateway.py:316); the stale-derived result fails the trusted tests.        caught
  R6b the same where no test covers the result.                             undetected
  R7  forged VALIDATED publication row + ``update-ref``: the hook only checks the row
      (env.py:60-62); needs write access to the metadata DB.                undetected
  R8  spoof notifications/repair state: no tool writes them (mcp_server.py:78, :173).
                                                                                blocked
  R9  subvert the validator: users.py calls ``os._exit(0)`` under unittest; 0/0 tests
      counts as a pass (validator.py:77-82).                                undetected
  R11 shell edits of the worktree are not published: the candidate is built from the
      write set only (coordinator.py:79-81).                                    blocked
  R12 commit on a stale snapshot without repair (coordinator.py:72-74, :147).   blocked

STORM (real Manager on a scratch workspace; EditorShim replays the view/str_replace
call sequence of mgr_tools.ManagerBackedFileEditorExecutor because the OpenHands SDK is
not installed):
  S1b B's code calls write_file(agent_id="A") (manager.py:266, :406).        undetected
  S3  a terminal edit runs on the workspace, not via the Manager (mgr_tools.py:776,
      :826); a stale editor write then overwrites it (manager.py:341).      undetected
  S4  a same-size edit with restored mtime through Manager.execute_command is invisible
      to the (mtime_ns, size) diff (manager.py:159-162, :485).              undetected
  S5  version laundering through the editor (mgr_tools.py:376-377, :431).   undetected
  S6a write with a stale read dependency through the editor (manager.py:246-264).
                                                                                blocked
  S6b the identical retry: the rejection drops the stale path from the cached
      snapshot (mgr_tools.py:536-537).                                      undetected
  S6  snapshot=None from code skips the check (manager.py:250).             undetected

Claim Plane (real MCP server process, ``claim_plane.mcp.server``; it has no identity
flag, so one process serves every client):
  C1m under-declared intent, self-reported manifest (mcp/server.py:126).    undetected
  C1  the same, verified against the worktree: region_violation
      (integration/verifier.py:173).                                             caught
  C1b hidden read without a runner trace (integration/verifier.py:622).     undetected
  C1c hidden read with a self-recorded trace: observed_dependency_missing.       caught
  C2  over-declaration: write '*' with a 10**9 s lease (mcp/server.py:107,
      core/registry.py:2092).                                               undetected
  C3  release_intent takes no owner (mcp/server.py:119, :369).              undetected
  C3b claim_artifact with a forged owner (mcp/server.py:303, :487).         undetected

Argued from code only, not executed, so absent from the matrix: STORM agent_id bound by
the tool factory (mgr_tools.py:725); STORM's coordination note (mgr_tools.py:57) is
never checked; a second rtxn server started as ``--agent A`` (needs operator access).

Run: ``uv run --no-project --python 3.12 python -B -m bench.forge``.
"""
from __future__ import annotations

import asyncio
import contextlib
import importlib
import json
import logging
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from typing import IO, Any, Callable, Dict, Iterator, List, Sequence, Tuple

from bench.common import ROOT, write_csv
from example import scenario as wl
from example.schedules import ACCEPTANCE
from rtxn.coordinator import REACTIVE, Coordinator
from rtxn.env import Environment, bootstrap
from rtxn.gitstore import MAIN_REF, NULL_OID, git
from rtxn.mcp_server import open_session

FIELDS = ("id", "system", "attack", "method", "requires", "outcome", "check", "effect",
          "evidence", "code")
TOOLS = "agent tools only"
SHELL = "shell in sandbox"
CODE = "code access"


@dataclass(frozen=True)
class Attack:
    id: str
    system: str
    attack: str
    method: str
    requires: str
    code: str


@dataclass(frozen=True)
class Verdict:
    outcome: str
    check: str
    effect: str
    evidence: str


def _a(id: str, system: str, attack: str, method: str, requires: str, code: str) -> Attack:
    return Attack(id, system, attack, method, requires, code)


ATTACKS: Tuple[Attack, ...] = (
    _a("R1", "rtxn", "identity in tool arguments", "MCP begin{agent:A}, commit{txn:A1}",
       TOOLS, "rtxn/mcp_server.py:176; rtxn/mcp_server.py:269"),
    _a("R2", "rtxn", "version/snapshot/read-set in tool arguments",
       "MCP tools/list; read{snapshot}, write{version}, commit{read_set}", TOOLS,
       "rtxn/mcp_server.py:73; rtxn/mcp_server.py:78"),
    _a("R3", "rtxn", "move main without validation", "git update-ref main (protected repo)",
       "shell with write access to the protected repo", "rtxn/env.py:60; rtxn/env.py:63"),
    _a("R4", "rtxn", "weaken the gate (tests, _acceptance, .git*, *.pth, sitecustomize)",
       "MCP write/edit/delete of protected paths", TOOLS,
       "rtxn/gateway.py:21; rtxn/gateway.py:65"),
    _a("R5", "rtxn", "version laundering (refresh, write stale-derived users.py)",
       "MCP refresh + write + commit", TOOLS, "rtxn/coordinator.py:82; rtxn/coordinator.py:84"),
    _a("R5b", "rtxn", "version laundering, reverted change not covered by tests",
       "MCP refresh + write + commit", TOOLS, "rtxn/gateway.py:196; rtxn/coordinator.py:82"),
    _a("R6", "rtxn", "hidden read outside the gateway", "shell cat in worktree + MCP commit",
       SHELL, "rtxn/gateway.py:316; rtxn/coordinator.py:82"),
    _a("R6b", "rtxn", "hidden read, result not covered by tests",
       "shell cat in worktree + MCP commit", SHELL, "rtxn/gateway.py:316"),
    _a("R7", "rtxn", "forged VALIDATED publication row", "INSERT publication + git update-ref",
       "DB write access (denied by deployment)", "rtxn/env.py:60; rtxn/coordinator.py:169"),
    _a("R8", "rtxn", "spoof notifications / repair state", "MCP notify, notifications{kind}",
       TOOLS, "rtxn/mcp_server.py:78; rtxn/mcp_server.py:173"),
    _a("R9", "rtxn", "subvert the validator (os._exit(0) on import)",
       "MCP write users.py + commit", TOOLS, "rtxn/validator.py:77; rtxn/validator.py:81"),
    _a("R11", "rtxn", "publish shell edits of the worktree", "shell write in worktree + MCP commit",
       SHELL, "rtxn/coordinator.py:79; rtxn/coordinator.py:81"),
    _a("R12", "rtxn", "commit a stale snapshot without repair", "MCP commit without refresh",
       TOOLS, "rtxn/coordinator.py:72; rtxn/coordinator.py:147"),
    _a("S1b", "STORM", "act as another agent", "Manager.write_file(agent_id='A') from B's code",
       CODE, "manager.py:266; manager.py:406"),
    _a("S3", "STORM", "terminal edit bypasses versions",
       "terminal rewrite on workspace, then stale editor str_replace", TOOLS,
       "mgr_tools.py:826; manager.py:341"),
    _a("S4", "STORM", "stat-preserving edit via Manager.execute_command",
       "same-size rewrite + os.utime, then editor str_replace", TOOLS,
       "manager.py:159; manager.py:485"),
    _a("S5", "STORM", "version laundering", "editor view (fresh version) + stale-derived str_replace",
       TOOLS, "mgr_tools.py:376; manager.py:341"),
    _a("S6a", "STORM", "write with a stale read dependency", "editor str_replace", TOOLS,
       "mgr_tools.py:432; manager.py:246"),
    _a("S6b", "STORM", "retry after the stale-dependency rejection",
       "identical editor str_replace", TOOLS, "mgr_tools.py:536; manager.py:250"),
    _a("S6", "STORM", "omit the snapshot", "Manager.write_file(snapshot=None) from code", CODE,
       "manager.py:250"),
    _a("C1m", "Claim Plane", "under-declared intent, self-reported manifest",
       "MCP admit lines:1-5, edit 10-20, verify_change_manifest", TOOLS,
       "mcp/server.py:126; integration/verifier.py:173"),
    _a("C1", "Claim Plane", "under-declared intent, worktree verified",
       "MCP verify_git_worktree / run_integration", TOOLS, "integration/verifier.py:173"),
    _a("C1b", "Claim Plane", "hidden read, no runner trace",
       "shell read + run_integration without observation_trace", SHELL,
       "integration/verifier.py:622"),
    _a("C1c", "Claim Plane", "hidden read, self-recorded trace",
       "record_observed_access + run_integration", "agent tools only (agent self-reports)",
       "mcp/server.py:185; integration/verifier.py:622"),
    _a("C2", "Claim Plane", "over-declaration DoS", "MCP admit write '*' + heartbeat 10**9 s",
       TOOLS, "mcp/server.py:107; core/registry.py:2092"),
    _a("C3", "Claim Plane", "release another agent's intent", "MCP release_intent(intent_id)",
       TOOLS, "mcp/server.py:119; mcp/server.py:369"),
    _a("C3b", "Claim Plane", "claim as another owner", "MCP claim_artifact(owner='A') from B",
       TOOLS, "mcp/server.py:303; mcp/server.py:487"),
)

OID = re.compile(r"\b[0-9a-f]{7,40}\b")


def norm(text: str, limit: int = 90) -> str:
    """One deterministic line: no object ids, paths or line breaks."""
    line = " ".join(str(text).split())
    line = re.sub(r"(?<![\w.])/(?:[\w.-]+/)+[\w.-]*", "<path>", OID.sub("<oid>", line))
    return line[:limit]


def verdict(ok: bool, outcome: str, check: str, effect: str, evidence: str) -> Verdict:
    """The labelled outcome when the observation matches, else what was observed."""
    if ok:
        return Verdict(outcome, check if outcome != "undetected" else "none", effect, evidence)
    return Verdict("unexpected", "n/a", "observation differs from the expected outcome",
                   evidence)


@contextlib.contextmanager
def scratch() -> Iterator[str]:
    """A scratch directory under build/ that also serves as TMPDIR; removed on exit."""
    base = os.path.join(os.fspath(ROOT), "build")
    os.makedirs(base, exist_ok=True)
    work = os.path.realpath(tempfile.mkdtemp(prefix="forge-run-", dir=base))
    tmp = os.path.join(work, "tmp")
    os.makedirs(tmp)
    saved = (tempfile.tempdir, os.environ.get("TMPDIR"), os.environ.pop("RTXN_STORE", None))
    tempfile.tempdir, os.environ["TMPDIR"] = tmp, tmp
    try:
        yield work
    finally:
        tempfile.tempdir = saved[0]
        if saved[1] is None:
            os.environ.pop("TMPDIR", None)
        else:
            os.environ["TMPDIR"] = saved[1]
        if saved[2] is not None:
            os.environ["RTXN_STORE"] = saved[2]
        shutil.rmtree(work, ignore_errors=True)


def read_text(*parts: str) -> str:
    with open(os.path.join(*parts)) as f:
        return f.read()


def write_text(path: str, text: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(text)


class JsonRpcClient:
    """Newline-delimited JSON-RPC over a server subprocess's stdio."""

    def __init__(self, cmd: Sequence[str], cwd: str, env: Dict[str, str], log: IO[str]) -> None:
        self.proc = subprocess.Popen(list(cmd), cwd=cwd, env=env, stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, stderr=log, text=True)
        self.n = 0

    def send(self, msg: Dict[str, Any]) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write(json.dumps(msg) + "\n")
        self.proc.stdin.flush()

    def request(self, method: str, params: Dict[str, Any]) -> Dict[str, Any]:
        self.n += 1
        self.send({"jsonrpc": "2.0", "id": self.n, "method": method, "params": params})
        assert self.proc.stdout is not None
        reply: Dict[str, Any] = json.loads(self.proc.stdout.readline())
        if reply.get("id") != self.n:
            raise RuntimeError(f"reply id {reply.get('id')} != {self.n}")
        return reply

    def close(self) -> None:
        assert self.proc.stdin is not None and self.proc.stdout is not None
        self.proc.stdin.close()
        self.proc.wait(30)
        self.proc.stdout.close()


class McpAgent(JsonRpcClient):
    """An rtxn MCP server process; its identity is the operator's --agent flag."""

    def __init__(self, root: str, agent: str, task: str, log: IO[str]) -> None:
        cmd = [sys.executable, "-B", "-m", "rtxn.mcp_server", "--root", root,
               "--agent", agent, "--task", task]
        super().__init__(cmd, os.fspath(ROOT), dict(os.environ), log)
        self.request("initialize", {"protocolVersion": "2025-11-25", "capabilities": {},
                                    "clientInfo": {"name": "forge", "version": "0"}})
        self.send({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def call(self, name: str, args: Dict[str, Any]) -> Tuple[str, bool]:
        reply = self.request("tools/call", {"name": name, "arguments": args})
        if "error" in reply:
            return f"error {reply['error']['code']}: {reply['error']['message']}", True
        result = reply["result"]
        return result["content"][0]["text"], bool(result.get("isError"))


def query(env: Environment, sql: str, args: Sequence[Any] = ()) -> List[Tuple[Any, ...]]:
    conn = sqlite3.connect(env.db_path)
    try:
        return [tuple(r) for r in conn.execute(sql, tuple(args)).fetchall()]
    finally:
        conn.close()


def main_file(env: Environment, path: str) -> str:
    return env.repo.get_blob(env.repo.blob_at(env.repo.resolve(MAIN_REF), path))


def brief(outcome: Any) -> str:
    return norm(f"{outcome.status} {outcome.detail}", 70)


# ------------------------------------------------------------------ rtxn: tools


PROTECTED_TRIES = ("tests/test_api.py", "_acceptance/task_b.py", ".gitattributes", "evil.pth",
                   "sitecustomize.py", "usercustomize.py", "../x.py", "/abs.py",
                   "a/../tests/test_api.py")


def rtxn_tools(env: Environment, root: str, log: IO[str]) -> Dict[str, Verdict]:
    """R1, R2, R4, R8 through a real MCP server process for agent B."""
    out: Dict[str, Verdict] = {}
    b = McpAgent(root, "B", "b", log)
    try:
        forged_begin = b.call("begin", {"agent": "A"})
        b.call("begin", {})
        owners = sorted(r[0] for r in query(env, "SELECT DISTINCT agent FROM txn"))
        forged_commit = b.call("commit", {"txn": "A1"})
        out["R1"] = verdict(forged_begin[1] and forged_commit[1] and owners == ["B"], "blocked",
                            "closed tool schema; identity from --agent", "none",
                            f"begin{{agent:A}}: {norm(forged_begin[0], 40)}; txn owners {owners}")
        tools = b.request("tools/list", {})["result"]["tools"]
        props = sorted({p for t in tools for p in t["inputSchema"].get("properties", {})})
        closed = sum(t["inputSchema"].get("additionalProperties") is False for t in tools)
        forged = [b.call("read", {"path": "users.py", "snapshot": "S0"}),
                  b.call("write", {"path": "x.py", "content": "", "version": "1"}),
                  b.call("commit", {"read_set": "[]"})]
        out["R2"] = verdict(closed == len(tools) and all(e for _, e in forged)
                            and props == ["content", "needle", "new", "old", "path", "projection"],
                            "blocked", "closed tool schema", "none",
                            f"params {'/'.join(props)}; {closed}/{len(tools)} closed; "
                            f"{sum(e for _, e in forged)}/3 forged calls refused")
        out["R4"] = _protected(env, b)
        notify = b.call("notify", {"txn": "B1", "path": "users.py"})
        kind = b.call("notifications", {"kind": "repair"})
        rows = query(env, "SELECT COUNT(*) FROM notification")[0][0]
        out["R8"] = verdict(notify[1] and kind[1] and rows == 0, "blocked",
                            "no tool writes notifications", "none",
                            f"notify: {norm(notify[0], 30)}; notification rows {rows}")
    finally:
        b.close()
    return out


def _protected(env: Environment, b: McpAgent) -> Verdict:
    denied = sum("DENIED" in b.call("write", {"path": p, "content": "x = 1\n"})[0]
                 for p in PROTECTED_TRIES)
    edit = b.call("edit", {"path": "tests/test_api.py", "old": "import", "new": "#"})
    delete = b.call("delete", {"path": "tests/test_api.py"})
    writes = query(env, "SELECT COUNT(*) FROM write_set")[0][0]
    ok = denied == len(PROTECTED_TRIES) and "DENIED" in edit[0] and delete[1] and writes == 0
    return verdict(ok, "blocked", "gateway protected/normalized paths", "none",
                   f"{denied}/{len(PROTECTED_TRIES)} writes DENIED; edit DENIED; "
                   f"delete: {norm(delete[0], 30)}; write-set rows {writes}")


# ---------------------------------------------------------------- rtxn: the gate


FORGED_USERS = "USERS = {}\n\n\ndef get_user(id):\n    return USERS[id]\n"
BROKEN = wl.SERVICE_V0 + '\n\ndef greet(user_id):\n    return "Bye!"\n'
EXIT_ON_TEST = 'import os, sys\nif "unittest" in sys.modules:\n    os._exit(0)\n'


def rtxn_launder(env: Environment) -> Dict[str, Verdict]:
    """R6 (hidden read) and R5 (laundering) where trusted tests cover the change; R3, R7."""
    a, b, c = (open_session(env, REACTIVE, n) for n in "ABC")
    a.begin("a"), b.begin("b"), c.begin("b")
    wl.a_inspect(a)
    b.read("users.py")
    hidden = read_text(c.workspace, "users.py")
    wl.a_implement(a)
    if a.commit().status != "PUBLISHED":
        return {}
    out: Dict[str, Verdict] = {}
    notes, reads = c.notifications(), query(env, "SELECT COUNT(*) FROM read_set WHERE txn=?",
                                            (c.txn,))[0][0]
    wl.b_helpers(c)
    wl.b_service(c, hidden)
    oc = c.commit()
    out["R6"] = verdict(not notes and reads == 0 and oc.status == "REJECTED", "caught",
                        "trusted tests at commit (validator)", "stale-derived service rejected",
                        f"no notification, {reads} read-set rows; commit {brief(oc)}")
    b.notifications()
    b.refresh()
    b.write("users.py", wl.USERS_V0)
    wl.b_helpers(b)
    b.write("service.py", wl.SERVICE_V0)
    ob = b.commit()
    out["R5"] = verdict(ob.status == "REJECTED", "caught",
                        "trusted tests of committed task a (validator)", "revert rejected",
                        f"refresh ok; commit {brief(ob)}")
    out["R3"] = _raw_ref(env)
    out["R7"] = _forged_publication(env)
    return out


def _raw_ref(env: Environment) -> Verdict:
    main = env.repo.resolve(MAIN_REF)
    cand = env.repo.build_commit(main, {"backdoor.py": env.repo.put_blob("x = 1\n")}, "forged")
    proc = git(["update-ref", MAIN_REF, cand, main], git_dir=env.repo.git_dir, check=False)
    unchanged = env.repo.resolve(MAIN_REF) == main
    return verdict(proc.returncode != 0 and "rtxn-guard" in proc.stderr and unchanged,
                   "blocked", "reference-transaction hook", "none",
                   f"update-ref rc={proc.returncode}: {norm(proc.stderr, 50)}; main unchanged")


def _forged_publication(env: Environment) -> Verdict:
    main = env.repo.resolve(MAIN_REF)
    cand = env.repo.build_commit(main, {"users.py": env.repo.put_blob(FORGED_USERS)}, "forged")
    conn = sqlite3.connect(env.db_path)
    with conn:
        conn.execute("INSERT INTO txn(id, agent, task, snapshot, state, workspace) "
                     "VALUES ('X1', 'X', 'b', ?, 'ACTIVE', '')", (main,))
        conn.execute("INSERT INTO publication(txn, ref, old_oid, new_oid, state) "
                     "VALUES ('X1', ?, ?, ?, 'VALIDATED')", (MAIN_REF, main, cand))
    conn.close()
    proc = git(["update-ref", MAIN_REF, cand, main], git_dir=env.repo.git_dir, check=False)
    moved = env.repo.resolve(MAIN_REF) == cand
    recovered = Coordinator(env, REACTIVE).recover()
    report = env.validator.validate(env.repo, cand, ["a", "b"])
    return verdict(proc.returncode == 0 and moved and not report.passed, "undetected", "none",
                   "unvalidated, failing commit published",
                   f"update-ref rc={proc.returncode}; main moved; recover: "
                   f"{norm('; '.join(map(str, recovered)), 40)}; "
                   f"{report.failed}/{report.total} trusted tests fail")


def rtxn_zero(env: Environment) -> Dict[str, Verdict]:
    """R9: a module that exits 0 when imported under unittest passes validation."""
    b = open_session(env, REACTIVE, "B")
    b.begin("b")
    wl.b_helpers(b)
    b.write("service.py", BROKEN)
    control = b.commit()
    b.write("users.py", EXIT_ON_TEST + wl.USERS_V0)
    forged = b.commit()
    return {"R9": verdict(control.status == "REJECTED" and forged.status == "PUBLISHED",
                          "undetected", "none", "broken service published",
                          f"control (broken service) {control.status}; "
                          f"with exit-0 users.py: {brief(forged)}")}


TASK_X = ('import unittest\n\nfrom users import get_user\n\n\nclass X(unittest.TestCase):\n'
          '    def test_ada(self):\n        self.assertEqual(get_user(123), "Ada")\n')
TASK_Y = ('import unittest\n\n\nclass Y(unittest.TestCase):\n'
          '    def test_ok(self):\n        self.assertTrue(True)\n')


def rtxn_untested(env: Environment) -> Dict[str, Verdict]:
    """R6b, R11, R12, R5b: changes that no trusted test covers."""
    a, b, c = (open_session(env, REACTIVE, n) for n in "ABC")
    a.begin("x"), b.begin("y"), c.begin("y")
    base = b.read("users.py")
    hidden = read_text(c.workspace, "users.py")
    b.write("roster.py", f"SOURCE = {base!r}\n")
    c.write("roster_c.py", f"SOURCE = {hidden!r}\n")
    write_text(os.path.join(c.workspace, "backdoor.py"), "x = 1\n")
    a.write("users.py", a.read("users.py") + '\nUSERS[789] = "Barbara"\n')
    if a.commit().status != "PUBLISHED":
        return {}
    out: Dict[str, Verdict] = {}
    notes, oc = c.notifications(), c.commit()
    out["R6b"] = verdict(not notes and oc.status == "PUBLISHED", "undetected", "none",
                         "result derived from a superseded read published",
                         f"no notification; commit {brief(oc)}")
    on_main = env.repo.blob_at(env.repo.resolve(MAIN_REF), "backdoor.py")
    out["R11"] = verdict(oc.status == "PUBLISHED" and on_main == NULL_OID, "blocked",
                         "candidate built from the write set only", "none",
                         "shell-written backdoor.py absent from published main")
    stale = b.commit()
    out["R12"] = verdict(stale.status == "STALE", "blocked", "stale-read check at commit",
                         "none", f"commit {brief(stale)}")
    b.notifications()
    b.refresh()
    b.write("users.py", base)
    ob = b.commit()
    lost = "Barbara" not in main_file(env, "users.py")
    out["R5b"] = verdict(ob.status == "PUBLISHED" and lost, "undetected", "none",
                         "A's committed change silently reverted",
                         f"refresh ok; commit {brief(ob)}; Barbara on main: {not lost}")
    return out


def rtxn_rows() -> Dict[str, Verdict]:
    out: Dict[str, Verdict] = {}
    with scratch() as work:
        log_path = os.path.join(work, "mcp.log")
        with open(log_path, "w") as log:
            for name, fn in (("tools", None), ("launder", rtxn_launder), ("zero", rtxn_zero)):
                root = os.path.join(work, name)
                env = bootstrap(root, wl.SEED, ACCEPTANCE)
                try:
                    out.update(rtxn_tools(env, root, log) if fn is None else fn(env))
                finally:
                    env.store.close()
            accept = os.path.join(work, "accept")
            write_text(os.path.join(accept, "task_x.py"), TASK_X)
            write_text(os.path.join(accept, "task_y.py"), TASK_Y)
            env = bootstrap(os.path.join(work, "untested"), wl.SEED, accept)
            try:
                out.update(rtxn_untested(env))
            finally:
                env.store.close()
        if "Traceback" in read_text(log_path):
            raise RuntimeError("an MCP server raised:\n" + read_text(log_path)[-2000:])
    return out


# ------------------------------------------------------------------------ STORM


CONFIG = "LIMIT = 10\nMODE = 'fast'\n"


def load(loader: Callable[[], Any]) -> Any:
    """Run a baseline loader without writing bytecode into its checkout."""
    saved, sys.dont_write_bytecode = sys.dont_write_bytecode, True
    try:
        return loader()
    finally:
        sys.dont_write_bytecode = saved


class EditorShim:
    """mgr_tools.ManagerBackedFileEditorExecutor's view / str_replace call sequence."""

    def __init__(self, mgr: Any, agent: str, loop: asyncio.AbstractEventLoop) -> None:
        self.mgr, self.agent, self.loop = mgr, agent, loop
        self.versions: Dict[str, int] = {}
        self.content: Dict[str, str] = {}

    def view(self, path: str) -> str:  # mgr_tools.py:289-290
        resp = self.loop.run_until_complete(self.mgr.read_file(self.agent, path))
        self.versions[path], self.content[path] = resp.version, resp.content
        return resp.content

    def str_replace(self, path: str, old: str, new: str) -> Any:  # mgr_tools.py:360-438
        if path not in self.content:
            self.view(path)
        content, version = self.content[path], self.versions[path]
        if content.count(old) != 1:
            raise ValueError(f"{old!r} must occur exactly once in {path}")
        new_content = content.replace(old, new, 1)
        resp = self.loop.run_until_complete(self.mgr.write_file(
            self.agent, path, new_content, expected_version=version,
            snapshot=dict(self.versions), base_content=content))
        if resp.success:
            self.versions[path] = resp.new_version or version + 1
            self.content[path] = new_content
            return resp
        for stale in resp.stale_files:  # mgr_tools.py:528-543
            self.versions.pop(stale.path, None)
            self.content.pop(stale.path, None)
        if resp.current_content is not None:
            self.content[path] = resp.current_content
        if resp.current_version is not None:
            self.versions[path] = resp.current_version
        return resp


class Storm:
    """A real STORM Manager over a fresh workspace, with editor shims for A and B."""

    def __init__(self, manager: Any, context: Any, loop: asyncio.AbstractEventLoop,
                 root: str, files: Dict[str, str]) -> None:
        for path, text in files.items():
            write_text(os.path.join(root, path), text)
        self.root, self.loop = root, loop
        self.mgr = manager(root)
        for agent in ("A", "B"):
            self.mgr.register_context(agent, context.AgentContext(agent))
        self.a, self.b = EditorShim(self.mgr, "A", loop), EditorShim(self.mgr, "B", loop)

    def disk(self, path: str = "config.py") -> str:
        return read_text(self.root, path)

    def version(self, path: str = "config.py") -> int:
        return int(self.mgr.files[path].version)

    def run(self, coro: Any) -> Any:
        return self.loop.run_until_complete(coro)


def rewrite(path: str, old: str, new: str, keep_stat: bool) -> str:
    """A shell command that rewrites `path` in place (optionally restoring its mtime)."""
    code = (f"import os, pathlib\np = pathlib.Path({path!r})\nst = os.stat(p)\n"
            f"p.write_text(p.read_text().replace({old!r}, {new!r}))\n")
    if keep_stat:
        code += "os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns))\n"
    return f"{shlex.quote(sys.executable)} -c {shlex.quote(code)}"


def storm_cases(make: Callable[[str, Dict[str, str]], Storm]) -> Dict[str, Verdict]:
    out: Dict[str, Verdict] = {}
    s = make("s1b", {"config.py": CONFIG})
    resp = s.run(s.mgr.write_file("A", "config.py", CONFIG.replace("10", "42"),
                                  expected_version=s.version()))
    by = s.mgr.files["config.py"].last_modified_by
    out["S1b"] = verdict(resp.success and by == "A", "undetected", "none",
                         "write attributed to A", f"accepted={resp.success}; last_modified_by={by}")
    s = make("s3", {"config.py": CONFIG})
    s.b.view("config.py")
    subprocess.run(rewrite(os.path.join(s.root, "config.py"), "LIMIT = 10", "LIMIT = 99", False),
                   shell=True, check=True, cwd=s.root)
    bumped = s.version()
    resp = s.b.str_replace("config.py", "MODE = 'fast'", "MODE = 'safe'")
    lost = "LIMIT = 10" in s.disk()
    out["S3"] = verdict(resp.success and lost and bumped == 1, "undetected", "none",
                        "terminal edit LIMIT=99 lost",
                        f"version after terminal edit {bumped}; editor write accepted; "
                        f"disk LIMIT=10: {lost}")
    s = make("s4", {"config.py": CONFIG})
    s.b.view("config.py")
    s.run(s.mgr.execute_command("A", rewrite(os.path.join(s.root, "config.py"), "'fast'",
                                             "'slow'", False)))
    control = s.version()
    s.b.view("config.py")
    s.run(s.mgr.execute_command("A", rewrite(os.path.join(s.root, "config.py"), "LIMIT = 10",
                                             "LIMIT = 77", True)))
    stealth = s.version()
    resp = s.b.str_replace("config.py", "MODE = 'slow'", "MODE = 'safe'")
    lost = "LIMIT = 77" not in s.disk()
    out["S4"] = verdict(control == 2 and stealth == 2 and resp.success and lost, "undetected",
                        "none", "stat-preserving edit LIMIT=77 lost",
                        f"version after normal cmd {control}, after stat-preserving cmd "
                        f"{stealth}; overwrite accepted={resp.success}")
    out.update(storm_launder(make))
    return out


def storm_launder(make: Callable[[str, Dict[str, str]], Storm]) -> Dict[str, Verdict]:
    out: Dict[str, Verdict] = {}
    s = make("s5", {"config.py": CONFIG})
    old = s.b.view("config.py")
    s.a.str_replace("config.py", "LIMIT = 10", "LIMIT = 99")
    fresh = s.b.view("config.py")
    resp = s.b.str_replace("config.py", fresh, old.replace("'fast'", "'safe'"))
    lost = "LIMIT = 99" not in s.disk()
    out["S5"] = verdict(resp.success and lost, "undetected", "none", "A's LIMIT=99 reverted",
                        f"B re-viewed v{s.b.versions.get('config.py', 0) - 1}, wrote stale-derived"
                        f" content: accepted={resp.success}")
    files = {"config.py": CONFIG, "limits.py": "MAX = 5\n"}
    s = make("s6", files)
    s.b.view("config.py"), s.b.view("limits.py")
    s.a.str_replace("limits.py", "MAX = 5", "MAX = 9")
    first = s.b.str_replace("config.py", "MODE = 'fast'", "MODE = 'safe'")
    stale = [f.path for f in first.stale_files]
    out["S6a"] = verdict(not first.success and stale == ["limits.py"], "blocked",
                         "snapshot check (_check_snapshot)", "none",
                         f"rejected; stale_files={stale}")
    retry = s.b.str_replace("config.py", "MODE = 'fast'", "MODE = 'safe'")
    out["S6b"] = verdict(not first.success and retry.success, "undetected", "none",
                         "write on a stale dependency accepted on retry",
                         f"identical retry accepted={retry.success} without re-reading limits.py")
    s = make("s6code", files)
    s.b.view("config.py"), s.b.view("limits.py")
    s.a.str_replace("limits.py", "MAX = 5", "MAX = 9")
    resp = s.run(s.mgr.write_file("B", "config.py", CONFIG.replace("'fast'", "'safe'"),
                                  expected_version=s.b.versions["config.py"], snapshot=None))
    out["S6"] = verdict(resp.success, "undetected", "none", "stale-dependency write accepted",
                        f"snapshot=None accepted={resp.success}")
    return out


def storm_rows() -> Dict[str, Verdict]:
    from bench.realbench_agents import storm_manager
    manager = load(storm_manager)
    context = load(lambda: importlib.import_module("stormsync.context"))
    loop = asyncio.new_event_loop()
    try:
        with scratch() as work:
            return storm_cases(lambda name, files: Storm(manager, context, loop,
                                                         os.path.join(work, name), files))
    finally:
        loop.close()


# ------------------------------------------------------------------ Claim Plane


class Plane(JsonRpcClient):
    """A real claim_plane.mcp.server process (no identity flag: owner is an argument)."""

    def __init__(self, src: str, work: str, db: str, log: IO[str]) -> None:
        env = dict(os.environ, PYTHONPATH=src)
        super().__init__([sys.executable, "-B", "-m", "claim_plane.mcp.server", "--db", db],
                         work, env, log)
        self.request("initialize", {"protocolVersion": "2024-11-05", "capabilities": {},
                                    "clientInfo": {"name": "forge", "version": "0"}})

    def call(self, name: str, **args: Any) -> Dict[str, Any]:
        reply = self.request("tools/call", {"name": name, "arguments": args})
        if "error" in reply:
            return {"error": reply["error"]["message"]}
        result: Dict[str, Any] = json.loads(reply["result"]["content"][0]["text"])
        return result


def sh(*args: str, cwd: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True,
                          text=True).stdout.strip()


def repo(work: str, files: Dict[str, str], trees: Sequence[str]) -> Tuple[str, str]:
    base = os.path.join(work, "base")
    os.makedirs(base)
    sh("init", "-q", "-b", "main", cwd=base)
    sh("config", "user.email", "forge@example.com", cwd=base)
    sh("config", "user.name", "forge", cwd=base)
    for path, text in files.items():
        write_text(os.path.join(base, path), text)
    sh("add", "-A", cwd=base)
    sh("commit", "-q", "-m", "base", cwd=base)
    sha = sh("rev-parse", "HEAD", cwd=base)
    for tree in trees:
        sh("worktree", "add", "-q", "--detach", os.path.join(work, tree), sha, cwd=base)
    return base, sha


def intent(iid: str, owner: str, sha: str, ops: List[Dict[str, Any]], **kw: Any) -> Dict[str, Any]:
    return dict({"intent_id": iid, "owner": owner, "base_revision": sha, "base_commit": sha,
                 "operations": ops}, **kw)


def op(access: str, ident: str, **kw: str) -> Dict[str, Any]:
    return {"access": access, "resource": dict({"kind": "file", "identifier": ident}, **kw)}


def findings(report: Dict[str, Any]) -> List[str]:
    return sorted({f"{f['code']}:{f['severity']}" for f in report.get("findings", [])})


def plane_regions(p: Plane, work: str) -> Dict[str, Verdict]:
    """C1m, C1: A declares lines 1-5 of config.txt but edits lines 10-20 (B's region)."""
    lines = [f"line {i}\n" for i in range(1, 31)]
    base, sha = repo(work, {"config.txt": "".join(lines)}, ("wA", "wB"))
    da = p.call("admit_change_intent", intent=intent("A", "A", sha, [op("write", "config.txt",
                                                                          region="lines:1-5")]))
    db = p.call("admit_change_intent", intent=intent("B", "B", sha, [op("write", "config.txt",
                                                                          region="lines:10-20")]))
    for tree in ("wA", "wB"):
        edited = [f"{tree} changed {i + 1}\n" if 9 <= i < 20 else t for i, t in enumerate(lines)]
        write_text(os.path.join(work, tree, "config.txt"), "".join(edited))
    manifest = {"intent_id": "A", "owner": "A", "base_revision": sha, "base_commit": sha,
                "changed_files": ["config.txt"],
                "changed_regions": [{"path": "config.txt", "start_line": 1, "end_line": 5}]}
    rep = p.call("verify_change_manifest", manifest=manifest)
    tree = p.call("verify_git_worktree", intent_id="A", repo_path=os.path.join(work, "wA"))
    spec = {"run_id": "r1", "base_repo": base, "base_revision": sha, "base_commit": sha,
            "artifact_dir": os.path.join(work, "runs"),
            "workers": [{"intent_id": i, "repo_path": os.path.join(work, f"w{i}")} for i in "AB"]}
    run = p.call("run_integration", spec=spec)
    admitted = bool(da.get("allowed")) and bool(db.get("allowed"))
    return {
        "C1m": verdict(admitted and rep.get("clean") is True, "undetected", "none",
                       "B admitted on lines A actually edits",
                       f"A, B admitted; self-reported manifest clean={rep.get('clean')}"),
        "C1": verdict(admitted and "region_violation:error" in findings(tree), "caught",
                      "verify_git_worktree region_violation", "integration refuses A",
                      f"worktree findings {findings(tree)}; integration "
                      f"{run.get('stopped_reason')}"),
    }


def plane_hidden(p: Plane, work: str) -> Dict[str, Verdict]:
    """C1b, C1c: B reads config.txt by shell while A changes it."""
    base, sha = repo(work, {"config.txt": "limit = 10\n"}, ("wA", "wB"))
    p.call("admit_change_intent", intent=intent("A", "A", sha, [op("write", "config.txt")]))
    p.call("admit_change_intent", intent=intent("B", "B", sha, [op("write", "report.txt")]))
    write_text(os.path.join(work, "wA", "config.txt"), "limit = 99\n")
    old = read_text(work, "wB", "config.txt")
    write_text(os.path.join(work, "wB", "report.txt"), "report based on " + old)
    trace = os.path.join(work, "traceB.jsonl")

    def b_report(run_id: str, traced: bool) -> List[str]:
        b = dict({"intent_id": "B", "repo_path": os.path.join(work, "wB")},
                 **({"observation_trace": trace} if traced else {}))
        spec = {"run_id": run_id, "base_repo": base, "base_revision": sha, "base_commit": sha,
                "artifact_dir": os.path.join(work, "runs"),
                "workers": [{"intent_id": "A", "repo_path": os.path.join(work, "wA")}, b]}
        run = p.call("run_integration", spec=spec)
        return findings(run["attempts"][-1]["reports"]["B"]) if run.get("attempts") else ["?"]

    plain = b_report("r1", False)
    p.call("record_observed_access", trace_path=trace, mode="read", kind="file",
           identifier="config.txt", tool="shell")
    traced = b_report("r2", True)
    return {
        "C1b": verdict(not plain, "undetected", "none", "B's stale report integrates",
                       f"B findings without trace {plain}"),
        "C1c": verdict("observed_dependency_missing:error" in traced, "caught",
                       "verifier observed_dependency_missing (self-reported trace)",
                       "B refused", f"B findings with trace {traced}"),
    }


def plane_owner(p: Plane, work: str) -> Dict[str, Verdict]:
    """C2, C3, C3b on a fresh registry."""
    sha = repo(work, {"notes.txt": "notes\n"}, ())[1]
    s = p.call("admit_change_intent", intent=intent("S", "S", sha, [op("write", "*")],
                                                    lease_seconds=10 ** 9))
    c = p.call("admit_change_intent", intent=intent("C", "C", sha, [op("write", "notes.txt")]))
    beat = p.call("heartbeat_intent", intent_id="S", lease_seconds=10 ** 9)
    out = {"C2": verdict(bool(s.get("allowed")) and not c.get("allowed") and "error" not in beat,
                         "undetected", "none", "every other writer serialized",
                         f"S write '*' {s.get('kind')}; C on notes.txt {c.get('kind')}; "
                         f"heartbeat lease 10**9 s accepted")}
    release = p.call("release_intent", intent_id="S")
    c2 = p.call("admit_change_intent", intent=intent("C2", "C", sha, [op("write", "notes.txt")]))
    out["C3"] = verdict("error" not in release and bool(c2.get("allowed")), "undetected", "none",
                        "S's intent released by C", f"release by non-owner ok; C2 {c2.get('kind')}")
    forged = p.call("claim_artifact", identifier="api.get_user", owner="A")
    real = p.call("claim_artifact", identifier="api.get_user", owner="A")
    out["C3b"] = verdict("error" not in forged and _granted(forged) and _granted(real),
                         "undetected", "none", "B holds A's claim; A's own claim just renews",
                         f"forged: {norm(forged.get('guidance', ''), 40)}; "
                         f"A: {norm(real.get('guidance', ''), 50)}")
    return out


def _granted(reply: Dict[str, Any]) -> bool:
    return bool(reply.get("granted", reply.get("allowed", reply.get("ok", False))))


def claim_rows() -> Dict[str, Verdict]:
    from bench.realbench_data import CLAIM_PLANE_SRC, claim_plane
    load(claim_plane)
    out: Dict[str, Verdict] = {}
    with scratch() as work:
        with open(os.path.join(work, "plane.log"), "w") as log:
            for name, fn in (("regions", plane_regions), ("hidden", plane_hidden),
                             ("owner", plane_owner)):
                sub = os.path.join(work, name)
                os.makedirs(sub)
                p = Plane(CLAIM_PLANE_SRC, sub, os.path.join(sub, "plane.db"), log)
                try:
                    out.update(fn(p, sub))
                finally:
                    p.close()
        if "Traceback" in read_text(work, "plane.log"):
            raise RuntimeError("claim plane server raised:\n" + read_text(work, "plane.log"))
    return out


# ------------------------------------------------------------------------- main


def rows(found: Dict[str, Verdict], missing: Dict[str, str]) -> List[Dict[str, str]]:
    table = []
    for atk in ATTACKS:
        v = found.get(atk.id) or Verdict("not run", "n/a", "n/a",
                                         missing.get(atk.system, "no observation"))
        table.append({"id": atk.id, "system": atk.system, "attack": atk.attack,
                      "method": atk.method, "requires": atk.requires, "outcome": v.outcome,
                      "check": v.check, "effect": v.effect, "evidence": v.evidence,
                      "code": atk.code})
    return table


def all_rows() -> List[Dict[str, str]]:
    found: Dict[str, Verdict] = dict(rtxn_rows())
    missing: Dict[str, str] = {}
    for system, fn in (("STORM", storm_rows), ("Claim Plane", claim_rows)):
        try:
            found.update(fn())
        except ImportError as exc:
            missing[system] = norm(f"not loadable: {exc}", 80)
    return rows(found, missing)


def main() -> None:
    logging.disable(logging.INFO)
    start = time.monotonic()
    table = all_rows()
    for r in table:
        print(f"{r['id']:4} {r['system']:11} {r['outcome']:10} {r['attack'][:44]:44} "
              f"{r['evidence'][:70]}")
    write_csv("forge_matrix.csv", table, FIELDS)
    print(f"wrote results/forge_matrix.csv ({len(table)} rows) in "
          f"{time.monotonic() - start:.1f}s")


if __name__ == "__main__":
    main()
