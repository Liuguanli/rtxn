"""Hidden acceptance check for B's setup commit (``AGENTS.md`` exists)."""
import os
import unittest


class NoteSetup(unittest.TestCase):
    def test_agents_note_present(self) -> None:
        self.assertTrue(os.path.exists("AGENTS.md"))
