"""README reporting preserves each store's complete-transaction count."""
from __future__ import annotations

import importlib.util
from pathlib import Path
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
_SPEC = importlib.util.spec_from_file_location(
    "update_readme", ROOT / "scripts" / "update_readme.py")
if _SPEC is None or _SPEC.loader is None:
    raise ImportError("Cannot load the README generator")
update_readme = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(update_readme)


class ReadmeReportingTest(unittest.TestCase):
    def test_complete_transactions_are_reported_per_store(self) -> None:
        for counts in ((0, 2), (0, 0)):
            with self.subTest(counts=counts):
                def table(name: str) -> list[dict[str, str]]:
                    if name == "machine.csv":
                        return [{"cores": "10"}]
                    if name != "scale.csv":
                        raise AssertionError(f"Unexpected table: {name}")
                    return [
                        {
                            "backend": backend, "version": backend,
                            "agents": "64", "reps": "3", "calls": "1500",
                            "txns": str(txns), "calls_per_s": "187.5",
                            "p50_ms": "100", "begin_p50_ms": "2700",
                            "acquire_share": "0.4", "publications": "1",
                            "publish_p50_ms": "2600", "notified": "0",
                            "refreshes": "0",
                        }
                        for backend, txns in zip(
                            ("sqlite", "postgresql"), counts)
                    ]

                with patch.object(update_readme, "table", side_effect=table), \
                        patch.object(update_readme.scale, "llm_pace",
                                     return_value=0.31):
                    rendered = "\n".join(update_readme.scale_section())
                self.assertIn(
                    f"{counts[0]} / {counts[1]} whole transactions", rendered)


if __name__ == "__main__":
    unittest.main()
