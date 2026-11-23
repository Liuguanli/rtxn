"""The Figure-1 scenario for unmodified agent products (``pilot.native``).

Agent A reloads ``data.csv`` from ``source/orders.csv`` (two orders totaling $300
become three totaling $600) and updates the total in ``results.md``. Agent B writes
``analysis.md`` from ``data.csv``: the total and whether it meets the $500 target.
The files differ, so a Git merge of the two branches is clean, but B's analysis is
stale unless B sees A's data. Neither prompt mentions rtxn, Git, or the other agent.

Hidden acceptance tests live in ``pilot/native_acceptance/task_<task>.py``; their
failure messages name the check, not the expected value.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Dict, Tuple

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ACCEPTANCE = os.path.join(ROOT, "pilot", "native_acceptance")
WATCHED = "analysis.md"  # the consumer's output that depends on the provider's input

VISIBLE_TEST = '''\
import csv
import unittest


class DataFormat(unittest.TestCase):
    def test_orders(self):
        with open("data.csv", newline="") as handle:
            rows = list(csv.DictReader(handle))
        self.assertTrue(rows, "data.csv has no orders")
        for row in rows:
            self.assertGreater(int(row["order"]), 0)
            self.assertGreater(int(row["amount"]), 0)
'''

SEED: Dict[str, str] = {
    "README.md": "# Sales\n\n"
                 "- `source/orders.csv`: the latest orders, exported from the order system.\n"
                 "- `data.csv`: the orders loaded for analysis.\n"
                 "- `results.md`: the sales report.\n\n"
                 "The sales target is $500.\n",
    "data.csv": "order,amount\n1,100\n2,200\n",
    "source/orders.csv": "order,amount\n1,100\n2,200\n3,300\n",
    "results.md": "# Sales report\n\nTotal sales: $300\n",
    "tests/__init__.py": "",
    "tests/test_data.py": VISIBLE_TEST,
}

PROVIDER_PROMPT = """\
The orders in data.csv are out of date. Reload them: make data.csv contain exactly the
orders in source/orders.csv (same header, rows, and order). Then update the "Total sales:"
line in results.md to the sum of the amounts in data.csv, written like "Total sales: $300".
Do not modify any other file."""

CONSUMER_PROMPT = """\
Write a short sales analysis in a new file analysis.md, based on the orders in data.csv.
It must contain a line "Total sales: $<total>", where <total> is the sum of the amounts in
data.csv; a line "Status: above target" or "Status: below target", comparing the total
with the sales target stated in README.md; and one or two sentences of commentary.
Do not modify any other file."""


@dataclass(frozen=True)
class Agent:
    name: str
    task: str
    role: str  # barrier role: the provider publishes, the consumer depends on it
    prompt: str


AGENTS: Tuple[Agent, ...] = (
    Agent("A", "reload", "provider", PROVIDER_PROMPT),
    Agent("B", "analysis", "consumer", CONSUMER_PROMPT),
)
