"""Hidden acceptance tests for agent A's task (never visible to agents)."""
import unittest

from api import handle_get_user
from users import get_user


class TenantScopedUsers(unittest.TestCase):
    def test_get_user_is_tenant_scoped(self):
        self.assertEqual(get_user(123, "globex"), "Linus")
        self.assertEqual(get_user(123, "acme"), "Ada")

    def test_api_forwards_tenant(self):
        self.assertEqual(handle_get_user({"id": 123, "tenant": "globex"}), {"name": "Linus"})
