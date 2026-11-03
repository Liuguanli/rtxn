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
* `--quick` is a smoke test: `bench.overhead --quick` writes separate
  `*_quick.csv` files, and `bench.workload --quick` runs one small
  configuration and writes nothing.

Timings depend on the machine; tool-call counts and rounds do not.

## Files

* `overhead.py` – Benchmarks A and B.
* `workload.py` – Benchmark C, its six strategies, and the outcome checker.
* `synth.py` – synthetic repositories for Benchmarks A and B.
* `common.py` – timing, CSV output, and the machine description.
