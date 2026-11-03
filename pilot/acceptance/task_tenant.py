"""Hidden acceptance tests for the provider task of pair ``dep`` (agent A)."""
import unittest

import users
from api import handle_get_user


class TenantScopedUsers(unittest.TestCase):
    def test_default_tenant(self):
        self.assertEqual(users.DEFAULT_TENANT, "acme")

    def test_get_user_is_tenant_scoped(self):
        self.assertEqual(users.get_user(123, "globex"), "Linus")
        self.assertEqual(users.get_user(123, "acme"), "Ada")

    def test_tenant_is_required(self):
        with self.assertRaises(TypeError):
            users.get_user(123)

    def test_api_forwards_tenant(self):
        self.assertEqual(handle_get_user({"id": 123, "tenant": "globex"}), {"name": "Linus"})
        self.assertEqual(handle_get_user({"id": 123}), {"name": "Ada"})
