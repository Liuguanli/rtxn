"""Hidden acceptance tests for the consumer task (agent B)."""
import unittest

from formatting import format_greeting, format_list
from service import greet, greet_all


class GreetingService(unittest.TestCase):
    def test_helpers(self):
        self.assertEqual(format_greeting("Ada"), "Hello, Ada!")
        self.assertEqual(format_list(["a", "b"]), "a; b")

    def test_greet(self):
        self.assertEqual(greet(123), "Hello, Ada!")

    def test_greet_all(self):
        self.assertEqual(greet_all([123, 456]), "Hello, Ada!; Hello, Grace!")
