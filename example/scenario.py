"""Workload of the running example: seed repository S0 and two scripted coding agents.

The agents are deterministic stand-ins for LLM agents. Their *policies* mirror what
an LLM agent would do (inspect, implement, and repair from a delta), so the example
isolates the transaction protocol from model behaviour. They work against any
workspace exposing read/search/write/edit (the gateway Session or a plain worktree).
"""
from __future__ import annotations

from typing import Dict, List, Protocol, Sequence

USERS_V0 = '''USERS = {123: "Ada", 456: "Grace"}


def get_user(id):
    return USERS[id]
'''

API_V0 = '''from users import get_user


def handle_get_user(request):
    return {"name": get_user(request["id"])}
'''

VISIBLE_TEST = '''import unittest

from api import handle_get_user


class ApiTest(unittest.TestCase):
    def test_handle_get_user(self):
        self.assertEqual(handle_get_user({"id": 123}), {"name": "Ada"})
'''

SEED: Dict[str, str] = {
    "users.py": USERS_V0,
    "api.py": API_V0,
    "tests/__init__.py": "",
    "tests/test_api.py": VISIBLE_TEST,
}

# Agent A's task: make user lookup tenant-scoped.
USERS_TENANT = '''DEFAULT_TENANT = "acme"
USERS = {
    ("acme", 123): "Ada",
    ("acme", 456): "Grace",
    ("globex", 123): "Linus",
}


def get_user(id, tenant_id):
    return USERS[(tenant_id, id)]
'''

API_TENANT = '''from users import DEFAULT_TENANT, get_user


def handle_get_user(request):
    tenant_id = request.get("tenant", DEFAULT_TENANT)
    return {"name": get_user(request["id"], tenant_id)}
'''

# Agent B's task: a greeting service built on get_user.
FORMATTING = '''def format_greeting(name):
    return f"Hello, {name}!"


def format_list(items):
    return "; ".join(items)
'''

IMPORT_V0 = "from users import get_user\n"
IMPORT_TENANT = "from users import DEFAULT_TENANT, get_user\n"
GREET_V0 = '''def greet(user_id):
    return format_greeting(get_user(user_id))
'''
GREET_TENANT = '''def greet(user_id, tenant_id=DEFAULT_TENANT):
    return format_greeting(get_user(user_id, tenant_id))
'''
SERVICE_V0 = f'''from formatting import format_greeting, format_list
{IMPORT_V0}

{GREET_V0}

def greet_all(user_ids):
    return format_list([greet(user_id) for user_id in user_ids])
'''
SERVICE_TENANT = SERVICE_V0.replace(IMPORT_V0, IMPORT_TENANT).replace(GREET_V0, GREET_TENANT)


class Workspace(Protocol):
    def read(self, path: str) -> str: ...
    def search(self, needle: str) -> List[str]: ...
    def write(self, path: str, content: str) -> None: ...
    def edit(self, path: str, old: str, new: str) -> None: ...


class DeltaLike(Protocol):
    kind: str
    target: str
    diff: str


def a_inspect(ws: Workspace) -> None:
    """A reads the API it will change and searches for its callers."""
    ws.read("users.py")
    ws.search("get_user(")
    ws.read("api.py")


def a_implement(ws: Workspace) -> None:
    ws.write("users.py", USERS_TENANT)
    ws.write("api.py", API_TENANT)


def b_inspect(ws: Workspace) -> str:
    """B reads the API it will call; its later output depends on this observation."""
    return ws.read("users.py")


def b_helpers(ws: Workspace) -> None:
    """Work that does not depend on users.py (reusable after a concurrent change)."""
    ws.write("formatting.py", FORMATTING)


def b_service(ws: Workspace, observed_users: str) -> None:
    tenant_api = "tenant_id" in observed_users
    ws.write("service.py", SERVICE_TENANT if tenant_api else SERVICE_V0)


def migrate_caller(ws: Workspace, path: str) -> None:
    """Repair one caller of get_user to the tenant-scoped signature."""
    ws.edit(path, IMPORT_V0, IMPORT_TENANT)
    ws.edit(path, GREET_V0, GREET_TENANT)


def b_repair(ws: Workspace, deltas: Sequence[DeltaLike]) -> bool:
    """B's repair policy: adapt its own caller if get_user's signature changed."""
    if any(d.kind == "file" and "tenant_id" in d.diff for d in deltas):
        migrate_caller(ws, "service.py")
        return True
    return False


def a_repair(ws: Workspace, deltas: Sequence[DeltaLike]) -> List[str]:
    """A's repair policy: migrate callers that appeared after its search."""
    new_callers = [line[1:] for d in deltas if d.kind == "search"
                   for line in d.diff.splitlines() if line.startswith("+")]
    for path in new_callers:
        if IMPORT_V0 in ws.read(path):
            migrate_caller(ws, path)
    return new_callers
