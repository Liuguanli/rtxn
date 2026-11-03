"""Hidden acceptance tests for the provider task of pair ``unrelated`` (agent A)."""
import unittest

from users import get_user, user_ids


class UserIds(unittest.TestCase):
    def test_user_ids(self):
        self.assertEqual(user_ids(), [123, 456])

    def test_get_user_unchanged(self):
        self.assertEqual(get_user(123), "Ada")
