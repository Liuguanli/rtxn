"""Hidden acceptance tests for agent C's task in the stress cases (never visible to agents)."""
import unittest

import users
from api import handle_get_user


class RenamedDefaultTenant(unittest.TestCase):
    def test_constant_is_renamed(self):
        self.assertEqual(users.DEFAULT_TENANT_ID, "acme")
        self.assertFalse(hasattr(users, "DEFAULT_TENANT"))

    def test_api_still_defaults_to_acme(self):
        self.assertEqual(handle_get_user({"id": 123}), {"name": "Ada"})
