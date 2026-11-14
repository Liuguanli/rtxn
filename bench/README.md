# Benchmarks (paper Section 5)

Run from the repository root. Each command regenerates CSV files in
[`results/`](../results/), which the paper's plots read through copies;
`results/machine.csv` records the machine. The `make` targets in the top-level
README run the same commands and record each run in `logs/`.

| Command | `make` target | Paper | Writes to `results/` |
|---|---|---|---|
| `python3 -B -m example all` | `make example` | Table 2, top (Section 5.1) | nothing; checks 27 expected outcomes |
| `python3 -B -m example.stress all --out results/stress.csv` | `make stress` | Table 2, bottom (Section 5.1) | `stress.csv`; checks 37 expected outcomes |
| `python3 -B -m bench.overhead` | `make bench-overhead` | Figure 4 (Benchmarks A and B) | `overhead_repo_size.csv`, `overhead_fanout.csv`, their `_raw` files, `machine.csv` |
| `python3 -B -m bench.workload --seeds 3 --jobs 4` | `make bench-workload` | Figure 5 (Benchmark C) | `workload_{conflict,agents,timing,false}.csv`, `workload_raw.csv` |
| `python3 -B -m bench.cooperbench_static` | — | Section 5.4, Limitations (static pass over CooperBench) | `cooperbench_pairs.csv`, `cooperbench_summary.csv` |
| `python3 -B -m bench.cooperbench_gold --from-log` (new runs: see below; Docker) | — | Section 5.4, Limitations (CooperBench's tests on its clean merges) | `cooperbench_gold_{features,pairs,summary}.csv` |
| `python3 -B -m bench.asyncodebench_static` | — | Section 5.4, Limitations (AsynCodeBench's dependencies) | `asyncodebench_dependencies.csv`, `asyncodebench_summary.csv` |

* Benchmark A: one transaction on synthetic repositories of 1k to 64k files
  (latency of every tool; full vs. delta dependency check). Benchmark B: 10 to
  10,000 active transactions on 4k files, one 10-file publication. Medians of
  five (A) or three (B) repetitions; both strategies must find the same stale
  dependencies.
* Benchmark C: N scripted agents under six strategies (`serial`, `naive`,
  `occ`, `notify`, `ctr`, `reactive`; see the docstring of `workload.py`),
  sweeping the share of true and false dependencies, the number of agents, and
  update timing: 16 configurations x 3 seeds x 6 strategies = 288 runs. A
  checker verifies every run (the code on `main` equals the serial result,
  hidden acceptance tests pass, `naive` fails exactly the true dependencies,
  `ctr` and `reactive` never restart) and the command exits with 1 on any
  violation.
* Static pass over CooperBench (no test or model runs): for each of the 652
  pairs of gold feature patches in CooperBench's dataset (30 tasks, 199
  features), it takes the dataset's own `gold_conflict_report.json` verdict on
  whether the two patches conflict under `git merge`, and adds what rtxn's
  file-level dependency model would see: whether the patches edit a common file
  (if the two transactions overlap, rtxn then notifies the agent that publishes
  second; Git is silent when the hunks do not overlap) and whether code
  one patch adds refers to a symbol the other defines or changes in a file the
  first does not touch (a cross-file dependency as in the paper's Figure 1).
  Result on the pinned dataset (`eval/setup.sh`): 499 pairs conflict textually.
  For 6 more (react_hook_form task 85) the report says that they do not, but its
  checker could not apply one of the two patches, so it merged nothing; these pairs
  are `unverified`, and the container runs below find that they conflict. All 147
  clean merges still edit a common file (130 a code file, 17 only `__init__.py`); the
  symbol search finds no reference across files, but it misses one (dspy task 8587,
  below); a feature edits one file in the median, at most four. Whether a clean merge passes both
  features' tests needs the task's container (next item).
* CooperBench's tests on its clean merges (`cooperbench_gold.py`; Docker, no
  model): for each of the 153 pairs that the report calls conflict-free, it runs
  the benchmark's own evaluator, `cooperbench.eval.sandbox`: each feature's tests
  on the base commit and with its gold patch alone, then both features' tests on
  the `git merge` of the two gold patches. A pair whose merged tree fails a
  feature's tests that pass with its patch alone runs a second time, to rule out
  a flaky test. Run it with the CooperBench checkout's interpreter; it pulls each
  task's image when missing and removes it afterwards, and skips runs already in
  `logs/cooperbench_gold/runs.jsonl`:

  ```bash
  $EVAL_ROOT/CooperBench/.venv/bin/python -B -m bench.cooperbench_gold --jobs 4
  $EVAL_ROOT/CooperBench/.venv/bin/python -B -m bench.cooperbench_gold \
      --tasks react_hook_form_task/85 --no-git-hooks
  ```

  In react_hook_form task 85 the repository's pre-commit hook type-checks the
  tree, which already fails on the base commit, so the evaluator cannot commit a
  gold patch on its branch and reports `missing_input` for every pair;
  `--no-git-hooks` turns the repository's hooks off for that task, without
  changing a file. `--from-log` rebuilds the CSV files from the log without
  Docker; `make repro` does this.

  Result (Docker 29.5.3 on an Apple M4, `--jobs 4`: 260 container runs in about
  55 min, image pulls included): all 98 features have tests that fail on the base
  commit and pass with the feature's gold patch. The 6 pairs of react_hook_form
  task 85 conflict, so 505 of the 652 pairs conflict textually and 147 merge
  cleanly. In 138 of the 147 both features' tests pass. In 9, a feature's tests
  fail on the merge, and again on the rerun (no pair was flaky):

  - dspy 8563 f1+f2, f1+f6, f2+f6: each feature adds its own
    `ToolCalls.validate_input` to `dspy/adapters/types/tool.py`; Python keeps the
    later one, so the other feature's input parsing is lost.
  - dspy 8563 f1+f5: f1 makes `ToolCalls.format()` return a dict; f5's test
    expects a list.
  - dspy 8587 f1+f4: f1 adds a required field, `is_last_chunk`, to `StreamResponse`
    in `dspy/streaming/messages.py`, a file f4 does not edit; f4's new code in
    `streaming_listener.py` constructs a `StreamResponse` without it (`TypeError`).
    The symbol search misses this reference across files for two reasons: it reads
    only definition lines, and f1 adds a field, not a class; and it skips code in a
    file that both patches edit.
  - dspy 8635 f1+f5: f1's new `_cache_salt` calls `self.rng.getrandbits(64)`; f5's
    test passes a mock RNG that lacks it (`AttributeError`).
  - click 2800 f1+f2: f1 resolves the completion context in
    `with cli.make_context(...)`, which closes the context and so calls f2's new
    `on_exit` callback; f2's test expects no call.
  - go-chi 56 f2+f4: f4 writes "Method not allowed" into the 405 response; f2's
    test expects an empty body. The evaluator's log names no failing test (the
    task's script stops under `set -e`); the cause comes from running the merge by
    hand.
  - llama_index 18813 f2+f3: both features fail. In `resolve_image`,
    `resolve_audio`, and `resolve_document`, f2 assigns the result of
    `resolve_binary(...)` and appends a size check and the `return`; Git inserts
    f3's new `*_with_size` methods between the two, so the check and the `return`
    end up, unreachable, in f3's methods, and the three methods return `None`.

  Only the two features' own tests run, not the repository's whole suite, so 9 is
  a lower bound on the clean merges that break a test.
* AsynCodeBench's annotated dependencies (`asyncodebench_static.py`; no
  container or model): of the 44 producer-consumer dependency points in the 15
  task manifests of the pinned pilot release (v0.3), 40 name disjoint producer
  and consumer files, the case of the paper's Figure 1, and 4 share a file.
* `--quick` is a smoke test: `bench.overhead --quick` writes separate
  `*_quick.csv` files, and `bench.workload --quick` runs one small
  configuration and writes nothing.

Timings depend on the machine; tool-call counts and rounds do not.

## Files

* `overhead.py` – Benchmarks A and B.
* `workload.py` – Benchmark C, its six strategies, and the outcome checker.
* `cooperbench_static.py` – static pass over CooperBench's gold-patch pairs.
* `cooperbench_gold.py` – CooperBench's own tests on the clean gold-patch merges (Docker).
* `asyncodebench_static.py` – static pass over AsynCodeBench's dependency annotations.
* `synth.py` – synthetic repositories for Benchmarks A and B.
* `common.py` – timing, CSV output, and the machine description.
