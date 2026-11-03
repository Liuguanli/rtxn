"""Hidden acceptance tests for the provider task of pair ``none`` (agent A)."""
import unittest

from billing import invoice_total


class Billing(unittest.TestCase):
    def test_invoice_total(self):
        self.assertEqual(invoice_total([{"price": 2}, {"price": 3}]), 5)
        self.assertEqual(invoice_total([]), 0)
