"""Operator recovery: reconcile publication intents left by a crashed coordinator.

    python3 -m rtxn.recover --root ENV [--mode reactive]

While a VALIDATED intent is unresolved, every commit returns PAUSED and main
does not move. Recovery rolls the intent forward if the ref already moved,
redoes the ref CAS if it did not, and otherwise drops the intent and sends the
transaction back to repair. Every MCP server also runs it at start-up.
"""
from __future__ import annotations

import argparse
import os
import sys
from typing import List, Optional

from .agent_config import ACCEPTANCE
from .coordinator import MODES, REACTIVE, Coordinator
from .env import open_environment


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", required=True, help="environment created by bootstrap()")
    parser.add_argument("--mode", choices=MODES, default=REACTIVE,
                        help="reactive also notifies dependents of a recovered publication")
    args = parser.parse_args(argv)
    env = open_environment(os.path.abspath(args.root), ACCEPTANCE)
    try:
        actions = Coordinator(env, args.mode).recover()
        left = env.store.conn.execute(
            "SELECT COUNT(*) FROM publication WHERE state='VALIDATED'").fetchone()[0]
    finally:
        env.store.close()
    for action in actions or ["nothing to do"]:
        print(f"recover: {action}")
    print(f"unresolved intents: {left}")
    return 1 if left else 0


if __name__ == "__main__":
    sys.exit(main())
