"""A commit racing another agent's publication, forced into one fixed interleaving.

Two trusted processes (simulated by two threads, each with its own environment) share
the protected repository, the metadata database, and the publication lock. Events force
A's publication to happen while B commits: B leaves its first hold of the lock; A moves
main to S1 by CAS but has not yet marked its task committed; B validates; A finalizes;
B takes the lock again. A publication must still run the hidden tests of every task
whose commit is in main, here A's.
"""
from __future__ import annotations

import os
import tempfile
import threading
import unittest
from contextlib import contextmanager
from typing import Dict, Iterator, List

from rtxn.coordinator import REACTIVE, Coordinator
from rtxn.env import Environment, bootstrap, open_environment
from rtxn.gateway import Session
from rtxn.gitstore import MAIN_REF

WAIT_S = 60
SEED = {
    "prices.py": 'PRICES = {"apple": 3, "pear": 4}\n',
    "cart.py": "from prices import PRICES\n\n\ndef total(items):\n"
               "    return sum(PRICES[item] for item in items)\n",
}
CART_A = ("from prices import PRICES\n\n\ndef total(items):\n"  # A: bulk discount
          "    full = sum(PRICES[item] for item in items)\n"
          "    return full - 1 if len(items) >= 2 else full\n")
PRICES_B = 'PRICES = {"apple": 5, "pear": 4}\n'  # B: new apple price, in a file A never read
HIDDEN = {  # A's test assumes the prices A saw, so B's change breaks it
    "task_a.py": "import unittest\n\nfrom cart import total\n\n\n"
                 "class BulkDiscount(unittest.TestCase):\n"
                 "    def test_two_items_get_one_off(self):\n"
                 "        self.assertEqual(total(['apple', 'pear']), 6)\n",
    "task_b.py": "import unittest\n\nfrom prices import PRICES\n\n\n"
                 "class ApplePrice(unittest.TestCase):\n"
                 "    def test_apple_costs_five(self):\n"
                 "        self.assertEqual(PRICES['apple'], 5)\n",
}


class Interleaving:
    def __init__(self) -> None:
        self.b_released = threading.Event()    # B left its first hold of the lock
        self.a_moved_main = threading.Event()  # A's CAS is done, its finalize is not
        self.b_validated = threading.Event()   # B validated and wants the lock again
        self.a_done = threading.Event()        # A's commit returned
        self.events: List[str] = []

    def wait(self, event: threading.Event) -> None:
        if not event.wait(WAIT_S):
            raise AssertionError(f"interleaving stalled after {self.events}")

    def release(self) -> None:
        for event in (self.b_released, self.a_moved_main, self.b_validated, self.a_done):
            event.set()


class FinalizeAfterB(Coordinator):
    """A: between its ref CAS and finalize, waits until B has validated."""

    def __init__(self, env: Environment, gate: Interleaving) -> None:
        super().__init__(env, REACTIVE)
        self.gate = gate

    def finalize(self, pub: int):
        self.gate.events.append("A: CAS moves main to S1; A is not yet committed")
        self.gate.a_moved_main.set()
        self.gate.wait(self.gate.b_validated)
        notified = super().finalize(pub)
        self.gate.events.append("A: committed")
        return notified


class LockAroundA(Coordinator):
    """B: lets A publish right after B's first hold; retakes the lock once A is done."""

    def __init__(self, env: Environment, gate: Interleaving) -> None:
        super().__init__(env, REACTIVE)
        self.gate = gate
        self.holds = 0

    @contextmanager
    def _publication_lock(self) -> Iterator[None]:
        self.holds += 1
        hold = self.holds
        if hold == 2:
            self.gate.b_validated.set()
            self.gate.wait(self.gate.a_done)
        with super()._publication_lock():
            yield
        if hold == 1:
            self.gate.b_released.set()
            self.gate.wait(self.gate.a_moved_main)


def _agent_b(root: str, acceptance: str, s0: str, gate: Interleaving, out: Dict) -> None:
    env = open_environment(root, acceptance)  # SQLite connections stay in their thread
    try:
        validate = env.validator.validate

        def logged(repo, commit, tasks):
            base = "S0" if repo.resolve(f"{commit}^") == s0 else "S1"
            gate.events.append(f"B: validates a candidate on {base} "
                               f"with the hidden tests of {sorted(set(tasks))}")
            return validate(repo, commit, tasks)

        env.validator.validate = logged
        b = Session(env, LockAroundA(env, gate), "B")
        b.begin("b")
        b.read("prices.py")
        b.write("prices.py", PRICES_B)
        out["b"] = b.commit()
        gate.events.append(f"B: {out['b'].status}")
    except BaseException as exc:  # re-raised by the test thread
        out["error"] = exc
        gate.release()
    finally:
        env.store.close()


class PublicationGate(unittest.TestCase):
    def test_validation_includes_a_task_whose_publication_is_not_yet_finalized(self) -> None:
        with tempfile.TemporaryDirectory(prefix="rtxn-test-gate-") as root:
            acceptance = os.path.join(root, "acceptance")
            os.makedirs(acceptance)
            for name, text in HIDDEN.items():
                with open(os.path.join(acceptance, name), "w", encoding="utf-8") as handle:
                    handle.write(text)
            env = bootstrap(root, SEED, acceptance)
            try:
                s0 = env.repo.resolve(MAIN_REF)
                gate, out = Interleaving(), {}
                a = Session(env, FinalizeAfterB(env, gate), "A")
                a.begin("a")
                a.read("cart.py")
                a.write("cart.py", CART_A)
                b = threading.Thread(target=_agent_b, args=(root, acceptance, s0, gate, out))
                b.start()
                try:
                    gate.wait(gate.b_released)
                    published = a.commit()
                finally:
                    gate.release()
                    b.join(WAIT_S)
                if "error" in out:
                    raise out["error"]
                self.assertEqual(published.status, "PUBLISHED")
                self.assertEqual(gate.events, [
                    "A: CAS moves main to S1; A is not yet committed",
                    "B: validates a candidate on S0 with the hidden tests of ['b']",
                    "A: committed",
                    "B: validates a candidate on S1 with the hidden tests of ['a', 'b']",
                    "B: REJECTED",
                ])
                self.assertEqual(env.repo.resolve(MAIN_REF), published.commit)
            finally:
                env.store.close()


if __name__ == "__main__":
    unittest.main()
