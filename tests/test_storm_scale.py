"""bench.storm_scale: STORM's real Manager under concurrent agents (skipped where STORM's
multiagent_sync cannot load: no checkout, or Python older than 3.10)."""
from __future__ import annotations

import asyncio
import logging
import math
import os
import shutil
import unittest
from typing import Any

from bench import storm_scale as ss
from bench.realbench_agents import storm_manager


def storm_available() -> bool:
    try:
        storm_manager()
    except ImportError:
        return False
    return True


@unittest.skipUnless(storm_available(), "STORM's multiagent_sync cannot load here")
class StormScale(unittest.TestCase):
    def setUp(self) -> None:
        logging.disable(logging.INFO)
        self.addCleanup(logging.disable, logging.NOTSET)

    def test_runs_measure_every_metric(self) -> None:
        """Short runs fill every column; editor-only runs lose no edit and leave every file's
        record consistent: each version change is a whole write_file (manager.py:403-406)."""
        with ss.storm() as manager_class:
            for workload, agents in ((ss.W1, 2), (ss.W1, 8), (ss.W2, 8), (ss.W3, 8)):
                with self.subTest(workload=workload, agents=agents):
                    row = ss.run_point(ss.Config(workload, agents, 0, seconds=0.5),
                                       manager_class)
                    self.assertEqual(set(ss.FIELDS), set(row))
                    self.assertGreater(row["acked_edits"], 0)
                    for name in ss.METRICS:
                        value = float(row[name])
                        self.assertTrue(math.isnan(value) or value >= 0, name)
                    self.assertEqual("", row["error_kinds"])
                    if workload == ss.W1:
                        self.assertEqual(0, row["lost_edits"])
                        self.assertEqual(0, row["divergent_files"])
                        self.assertEqual(0, row["version_overcount"])

    def test_scripted_anomalies_are_counted(self) -> None:
        """A write inside another agent's command window is bumped twice and credited to the
        command's agent; an editor write erases a shell append the Manager never saw."""
        workspace = os.path.join(ss.ROOT, "build", f"storm_scale_test_{os.getpid()}")
        shutil.rmtree(workspace, ignore_errors=True)
        ss.build_workspace(workspace)
        self.addCleanup(shutil.rmtree, workspace, True)
        with ss.storm() as manager_class:
            run = asyncio.run(self.script(manager_class, workspace))
        self.assertEqual({"target": 1}, dict(run.rejected))
        self.assertEqual(1, run.spurious)
        got = ss.consistency(run)
        self.assertEqual(
            {"lost_edits": 0, "lost_shell_edits": 1, "version_overcount": 1,
             "version_undercount": 1, "misattributed": 1, "hash_divergent": 0,
             "version_divergent": 2, "owner_divergent": 1, "divergent_files": 2,
             "torn_lines": 0},
            {key: value for key, value in got.items() if key != "final_kb"})

    async def script(self, manager_class: Any, workspace: str) -> ss.Run:
        run = ss.Run(ss.Config(ss.W2, 2, 0), manager_class(workspace), workspace)
        manager = run.manager
        one, two = "f001.txt", "f002.txt"
        view = await manager.read_file("a00", one)
        command = asyncio.create_task(manager.execute_command("a01", "sleep 0.6"))
        await asyncio.sleep(0.2)
        line = "# tok a00 1"
        wrote = await manager.write_file("a00", one, f"{view.content}{line}\n", view.version,
                                         snapshot={one: view.version},
                                         base_content=view.content)
        self.assertTrue(wrote.success)
        run.acked.append((one, line))
        await command    # phase 3 bumps f001 again, for a01
        base = f"{view.content}{line}\n"
        again = await manager.write_file("a00", one, f"{base}# tok a00 2\n", wrote.new_version,
                                         snapshot={one: wrote.new_version}, base_content=base)
        self.assertFalse(again.success)
        run.reject(again, base, {one: base})
        view = await manager.read_file("a00", two)
        with open(os.path.join(workspace, two), "a", encoding="utf-8") as handle:
            handle.write("# sh a01 3\n")    # the product terminal path: not through the Manager
        run.shell.append((two, "# sh a01 3"))
        line = "# tok a00 4"
        wrote = await manager.write_file("a00", two, f"{view.content}{line}\n", view.version,
                                         snapshot={two: view.version},
                                         base_content=view.content)
        self.assertTrue(wrote.success)
        run.acked.append((two, line))
        return run


if __name__ == "__main__":
    unittest.main()
