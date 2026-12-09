"""Generate the per-agent configuration that routes a coding agent through rtxn.

    python3 -m rtxn.agent_config --root ENV --agent B --task b [--mode reactive]

writes ``ENV/agents/B/`` with ``mcp.json`` (starts this agent's MCP server),
``settings.json`` (permission rules and sandbox), and the ``rtxn-shared-repo``
skill for Claude Code, plus ``copilot-mcp.json`` for GitHub Copilot CLI, whose
profile exposes only the rtxn tools (no shell, file, or web tools), then logs
the commands that start the agent there. The configuration is
the cooperation layer: it steers a well-behaved agent to the transaction tools
and closes the obvious side doors. Publication integrity does not depend on it;
the coordinator, the reference-transaction hook, and the validator enforce it.
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import re
import shlex
import shutil
import subprocess
import sys
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from .coordinator import MODES, REACTIVE
from .mcp_server import TOOLS

logger = logging.getLogger("rtxn.agent_config")

# Trusted code: this package, the agent skill, and the example's hidden acceptance tests.
CODE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ACCEPTANCE = os.path.join(CODE_DIR, "example", "acceptance")
SKILL_NAME = "rtxn-shared-repo"
SKILL_SOURCE = os.path.join(CODE_DIR, "agent", "SKILL.md")
_IDENTIFIER = re.compile(r"[A-Za-z0-9_-]{1,32}")
COPILOT_TOOLS = tuple(f"rtxn-{tool.name}" for tool in TOOLS)
_TOOL_TIMEOUT_MS = 600000  # a tool call may wait for a publication in flight


@dataclass(frozen=True)
class AgentConfig:
    home: str
    mcp_config: str
    settings: str
    skill: str
    copilot_mcp_config: str

    def launch_command(self, prompt: str) -> str:
        if os.name == "nt":
            q_home = "'" + self.home.replace("'", "''") + "'"
            q_prompt = "'" + prompt.replace("'", "''") + "'"
            return (
                f"Set-Location {q_home}; claude -p {q_prompt} "
                "--mcp-config mcp.json --strict-mcp-config --settings settings.json"
            )
        return (f"cd {shlex.quote(self.home)} && claude -p {shlex.quote(prompt)} "
                "--mcp-config mcp.json --strict-mcp-config --settings settings.json")

    def copilot_argv(self, prompt: str, model: str) -> List[str]:
        """Copilot CLI restricted to the rtxn tools; built-in tools and MCPs are off."""
        return ["copilot", "-p", prompt, "--model", model,
                "--additional-mcp-config", "@" + self.copilot_mcp_config,
                "--available-tools", *COPILOT_TOOLS, "--allow-all-tools",
                "--disable-builtin-mcps", "--no-custom-instructions", "--no-ask-user",
                "--no-auto-update"]


def mcp_servers(root: str, agent: str, task: str, mode: str,
                acceptance: str) -> Dict[str, Any]:
    """One stdio server per agent; the operator, not the agent, fixes its identity."""
    return {"mcpServers": {"rtxn": {
        "command": sys.executable,
        "args": ["-B", "-m", "rtxn.mcp_server", "--root", root, "--agent", agent,
                 "--task", task, "--mode", mode, "--acceptance", acceptance],
        "env": {"PYTHONPATH": CODE_DIR}}}}


def copilot_mcp_servers(root: str, agent: str, task: str, mode: str,
                        acceptance: str) -> Dict[str, Any]:
    server = mcp_servers(root, agent, task, mode, acceptance)["mcpServers"]["rtxn"]
    return {"mcpServers": {"rtxn": dict(server, type="local", tools=["*"],
                                        timeout=_TOOL_TIMEOUT_MS)}}


def agent_settings(root: str, acceptance: str) -> Dict[str, Any]:
    """Permission rules for the built-in tools plus an OS sandbox for shell commands."""
    # Absolute paths in permission rules start with "//".
    deny: List[str] = ["Edit", "Write", "NotebookEdit",
                       f"Read(/{root}/**)", f"Read(/{acceptance}/**)"]
    return {
        "permissions": {"allow": ["mcp__rtxn__*"], "deny": deny},
        "sandbox": {
            "enabled": True,
            "failIfUnavailable": True,
            "allowUnsandboxedCommands": False,
            "filesystem": {"denyWrite": [root, CODE_DIR],
                           "denyRead": [acceptance, os.path.join(root, "validator")]},
        },
    }


def write_agent_config(root: str, agent: str, task: str, mode: str = REACTIVE,
                       acceptance: str = ACCEPTANCE) -> AgentConfig:
    for label, value in (("agent", agent), ("task", task)):
        if not _IDENTIFIER.fullmatch(value):
            raise ValueError(f"{label} must match {_IDENTIFIER.pattern}: {value!r}")
    if mode not in MODES:
        raise ValueError(f"unknown mode: {mode!r}")
    root, acceptance = os.path.realpath(root), os.path.realpath(acceptance)
    if not os.path.isdir(os.path.join(root, "protected.git")):
        raise ValueError(f"not an rtxn environment (no protected.git): {root}")
    home = os.path.join(root, "agents", agent)
    skill_dir = os.path.join(home, ".claude", "skills", SKILL_NAME)
    os.makedirs(skill_dir, exist_ok=True)
    config = AgentConfig(home, os.path.join(home, "mcp.json"),
                         os.path.join(home, "settings.json"),
                         os.path.join(skill_dir, "SKILL.md"),
                         os.path.join(home, "copilot-mcp.json"))
    _dump(config.mcp_config, mcp_servers(root, agent, task, mode, acceptance))
    _dump(config.copilot_mcp_config, copilot_mcp_servers(root, agent, task, mode, acceptance))
    _dump(config.settings, agent_settings(root, acceptance))
    shutil.copyfile(SKILL_SOURCE, config.skill)
    return config


def _dump(path: str, data: Dict[str, Any]) -> None:
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(data, handle, indent=2, ensure_ascii=False)
        handle.write("\n")


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", required=True, help="environment created by bootstrap()")
    parser.add_argument("--agent", required=True, help="agent identity, e.g. B")
    parser.add_argument("--task", required=True, help="task id; selects acceptance tests")
    parser.add_argument("--mode", choices=MODES, default=REACTIVE)
    parser.add_argument("--acceptance", default=ACCEPTANCE)
    args = parser.parse_args(argv)
    logging.basicConfig(stream=sys.stderr, level=logging.INFO, format="%(message)s")
    try:
        config = write_agent_config(args.root, args.agent, args.task, args.mode,
                                    args.acceptance)
    except ValueError as exc:
        parser.error(str(exc))
    logger.info("wrote %s\n      %s\n      %s\n      %s", config.mcp_config, config.settings,
                config.skill, config.copilot_mcp_config)
    logger.info("start the agent with:\n  %s", config.launch_command("<task description>"))
    copilot_cmd = (
        subprocess.list2cmdline(config.copilot_argv("<task description>", "<model>"))
        if os.name == "nt"
        else " ".join(shlex.quote(a) for a in config.copilot_argv("<task description>", "<model>"))
    )
    logger.info("or with Copilot CLI (from %s):\n  %s", config.home, copilot_cmd)
    return 0


if __name__ == "__main__":
    sys.exit(main())
