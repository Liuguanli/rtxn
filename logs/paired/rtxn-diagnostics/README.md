# Four failure-only reruns without the per-session credit flag

These are diagnostics, **not replacement Figure 4 results**. The selection is
every `rtxn` failure in the [120 original trials](../asyn-live/trials.jsonl).
Each selected task/model/repetition gets one fresh two-worker run. No other
policy is rerun. The four new runs cost 430.77990 AI credits in total.

| Opus 5.6 task | Original tests passed | Rerun tests passed | Rerun worker B credits |
|---|---:|---:|---:|
| Portalocker 1 | 38/40 | 38/40 | 69.38468 |
| Portalocker 2 | 38/40 | 38/40 | 63.08142 |
| Portalocker 3 | 38/40 | 38/40 | 71.17214 |
| TinyDB 1 | 44/201 | 201/201 | 71.81746 |

Both workers publish in every new run. B refreshes during execution in all
four. The original TinyDB run ends without a publication by B. A fresh run
can produce different code, so this is not an isolated estimate of the
effect of raising the budget.

## Portalocker

The [failure excerpts](failures.txt) show the same two parameterizations of
`test_exclusive_processes` in each rerun: `flock-False` and `lockf-False`.
All three dependency probe groups pass. Both child processes report no
exception. The test expects a `LockException` from one of them and instead
passes `None` to `issubclass` at `portalocker_tests/tests.py:383`. This
does not show that both processes hold an exclusive lock simultaneously.

The generated `LockBase._timeout_generator` in B's `portalocker/utils.py`
checks the clock before sleeping but yields another attempt immediately
after waking. The test holds the lock for 50 ms and sets a 100 ms timeout.
In separate offline traces the retry interval is 250 ms and the six wakeups
occur 100.473–110.044 ms after the start. The contender can acquire the
released lock after its deadline instead of reporting the timeout.

The [offline controls](controls.json) use the same tests and no model calls.
The reference modules come from Portalocker 2.10.1, obtained only after
all workers exit. For each of the three reruns:

| A: lock backend | B: utilities | Tests passed |
|---|---|---:|
| Generated | Generated | 38/40 |
| Reference | Generated | 38/40 |
| Generated | Reference | 40/40 |
| Generated | Generated, with deadline recheck | 40/40 |

The last row changes only the offline copy, inserting the following
immediately after `time.sleep(...)` and before yielding another attempt:

```python
if time.perf_counter() - start_time >= f_timeout:
    return
```

The three new Portalocker file pairs differ from the old hashes. The old
archive lacks failed node IDs and candidate contents. This identifies the
cause in **the reruns**, not necessarily in each original failure.

## Measurement details

The [trial records](trials.jsonl) retain actual model usage, original IDs,
hook decisions, final file hashes and probe results. The starting point is
[`4a7e78d`](https://github.com/Liuguanli/rtxn/tree/4a7e78d982019a7b1262ab4454c553f05c5b9478/bench).
Use the same [task manifests](../asyn-live/tasks.json), private checkouts,
SQLite, 900-second timeout and test environments as the original cohort.
For these four IDs only, the launcher omits `--max-ai-credits` and retains
`--usage-output-file`. The evaluator uses `--tb=short` to capture diagnostics.
Separate offline rescoring with the unchanged original `--tb=no` evaluator
reproduces all four verdicts, counts and dependency probe results.
