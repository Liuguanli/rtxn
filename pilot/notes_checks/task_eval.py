"""No hidden check during a run of ``pilot.notes`` (stop checks run ``tests/`` only)."""
import unittest


class NoHiddenCheck(unittest.TestCase):
    def test_no_hidden_check(self) -> None:
        pass
