"""No hidden check during a run of ``pilot.fig1``.

Under the experiment's protocol, the checks at stop (CI, the merge queue, and rtxn's
admission) run only the repository's own tests (``tests/``); the hidden tests in
``pilot/native_acceptance/`` judge only the final result. The validator expects one
file per task, so this one holds a test that always passes.
"""
import unittest


class NoHiddenCheck(unittest.TestCase):
    def test_no_hidden_check(self):
        pass
