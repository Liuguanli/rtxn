"""Hidden acceptance tests for agent B's task (never visible to agents)."""
import unittest

from service import greet, greet_all


class GreetingService(unittest.TestCase):
    def test_greet(self):
        self.assertEqual(greet(123), "Hello, Ada!")

    def test_greet_all(self):
        self.assertEqual(greet_all([123, 456]), "Hello, Ada!; Hello, Grace!")
