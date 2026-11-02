# Running example (paper Section 2.1 and Section 5.1)

Two coding agents start from Git snapshot S0. Agent A changes `get_user(id)` to
`get_user(id, tenant_id)` and publishes S1, while agent B builds `service.py` on the
old signature.

Requirements: Python >= 3.9 (standard library only, `sqlite3` included) and
Git >= 2.28 (for the `reference-transaction` hook). Nothing is installed. Run from
the repository root:

```bash
python3 -B -m example all            # all six modes; exit code 1 if any check fails
python3 -B -m example reactive       # a single mode
python3 -B -m example all --workdir /tmp/rtxn   # keep repos and txn.db for inspection
make example                         # all six modes, recorded in logs/
```

| Mode | What it shows | Expected outcome |
|---|---|---|
| `naive` | Git worktrees + late three-way merge | Both branches pass their own tests and merge cleanly, but integration fails 2/5 (`TypeError: get_user() missing ... 'tenant_id'`) |
| `occ` | MVCC snapshots + OCC validation | B's commit is `ABORTED` (stale read of `users.py`); B restarts at S1 and publishes S2 (5/5) |
| `reactive` | Ours: OCC + notification + repair | A's commit notifies B; B receives the S0->S1 delta, keeps `formatting.py`, edits two lines of `service.py`, revalidates, publishes S2 (5/5) |
| `bypass` | Enforcement boundary | Force-push and raw `update-ref` rejected by the ref guard; writing `tests/` denied; commit ignoring the notification refused (`STALE`); unrepaired commit rejected by validation; main unchanged until the repaired commit |
| `recovery` | Crashes around the atomic publication point | Crash before the ref CAS: recovery redoes it. Crash after the CAS: metadata rolled forward. Recovery is idempotent |
| `phantom` | Predicate (search) dependency | B publishes a new caller first; A's earlier `search("get_user(")` result is stale; A migrates the new caller and publishes |

## Files

* `scenario.py` – the seed repository S0 and the two scripted agents.
* `schedules.py` – runs the agents under each mode and lists the expected
  outcomes (27 checks in all).
* `acceptance/` – hidden per-task acceptance tests. The validator runs them; the
  agents never see them.
* `__main__.py` – the command line above.

The agents are scripted stand-ins for LLM agents and run in-process, so the
tool-call and line counts in the summary are illustrative, not measurements. The
gateway, ref guard, coordinator, and validator are the real ones from
[`rtxn/`](../rtxn/); see its [scope and limitations](../rtxn/README.md#scope-and-limitations).
`tests/test_mcp.py` replays the reactive mode with each agent in its own MCP server
process.
