"""Evidence checks that need neither model calls nor Django downloads."""

import unittest

from bench import stale
from bench import stale_summary as summary
from tests.test_stale import example


class EvidenceTests(unittest.TestCase):
    def test_a_block_is_not_delivery_or_a_post_exit_warning(self) -> None:
        row = {
            "phase": "retired",
            "method": "mq",
            "update": "breaking",
            "covering_test": True,
            "first": "MERGED",
            "first_tests": "2/2 tests pass",
            "second": "REJECTED",
            "second_tests": "1/3 tests fail",
            "pending_before_stop": None,
            "both_published": False,
            "flagged": None,
            "final_ok": None,
        }
        summary.check_decision(row)
        for field in ("both_published", "flagged", "final_ok", "pending_before_stop"):
            with self.subTest(field=field), self.assertRaises(ValueError):
                summary.check_decision({**row, field: True})

    def test_repair_at_stop_is_not_an_early_refresh(self) -> None:
        row = {
            "hooks": {
                "B": [
                    {"event": "stop", "t0": 1, "t1": 2, "outcome": "STALE"},
                    {"event": "post", "t0": 3, "t1": 4, "outcome": ""},
                    {
                        "event": "stop",
                        "t0": 5,
                        "t1": 6,
                        "outcome": "PUBLISHED",
                        "tests": "3/3 tests pass",
                    },
                ]
            },
            "first_stop": "STALE",
            "stops": 2,
            "early_refresh": False,
            "changed": ["client.py"],
            "published_client_sha256": "d" * 64,
            "held_out_pass": True,
            "outcome": "output",
        }
        summary.check_output(row)
        for change in (
            {"early_refresh": True},
            {"first_stop": "PUBLISHED"},
            {"changed": ["client.py", "provider.py"]},
            {"published_client_sha256": None},
            {"held_out_pass": False},
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                summary.check_output({**row, **change})

    def test_incomplete_population_cannot_be_reported(self) -> None:
        with self.assertRaisesRegex(ValueError, "population"):
            summary.check([], [], [])

    def test_deduplicated_clients_match_the_published_bytes(self) -> None:
        client = example().caller(True)
        key = stale.digest(client)
        rows = [{"published_client_sha256": key}] * 2
        summary.check_clients(rows, {key: client})
        for catalog in ({}, {key: example().caller()}, {key: client, "other": client}):
            with self.assertRaises(ValueError):
                summary.check_clients(rows, catalog)
