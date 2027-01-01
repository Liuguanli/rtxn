# Research log

Newest entries first. Times are AEDT (UTC+11). The original runner keeps console
logs in `logs/runs/` and a JSON line in `logs/runs.jsonl` (see `scripts/record.py`).
The newer suites store UTC-stamped manifests and observations in `logs/section4/`.
Template for new entries:

```
## YYYY-MM-DD HH:MM  Title
What:     what was run or changed (command, commit)
Why:      the question or the reason
Result:   numbers and verdict; links to logs/runs/... and the report
Next:     follow-up or open question
```

## 2027-01-01 15:04  Three-database metadata supplement

What: `66e0259` runs `python3.12 -B -m bench.store_review --out OUT` on one
Apple M4. [Protocol and commands](bench/README.md#metadata-store-supplement) ·
[Source, settings and checksums](logs/store-review-v1/manifest.json) ·
[Client events and final states](logs/store-review-v1/observations.zip).
Three warmups, 72 five-second windows and 60 crash trials are separate.
Only the last two groups enter the comparison.

Result: [PostgreSQL leads at 4 and 16 processes; SQLite at 1 and 64](figures/store-review/comparison.pdf)
for both history sizes. PostgreSQL has the lowest median commit-attempt
p95 in six of eight settings. Neo4j uses a native graph behind the same
per-call serialization boundary. No window loses an acknowledged publication
or misses a required notification. All 60 scheduled client kills occur,
roll back and pass the fresh probe. The 64-process throughput order differs
from [the original archive](results/store_ablation.csv), which remains separate.

## 2026-12-29 18:22  Dependency handoff and separating push from retention

What: `478d1fe` runs `python3.12 -B -m bench.retention --asyncodebench PATH
--workers 6` on the pinned AsynCodeBench checkout. [Raw records and manifest](logs/section4/retention-v1/20261229T072201.697275Z/)
and [normalized rows](results/section4/retention.csv). The [registration probe](bench/README.md#registration-and-recovery)
uses the same driver on `4b7d89c` and `478d1fe`. The original default
registers at the wrong head. A historical snapshot alone misses a queued
notice. Both signals appear after the change, including after the two
simulated publication stops.

Result: [Six policies, 200 paired schedules](bench/README.md#push-and-retention).
With pins, OCC, CTR and push each flag all 125 obsolete outputs and queue
358 exact notices. With no pins all three miss them. Against CTR with pins,
push uses fewer simulated calls in 84/103 producer-first schedules and ties
on 19. Both retained repair policies warn on 131 current outputs. We report
these warnings separately from the output-version verdict. Click also
shows a wall-time reversal against CTR. No new model calls.

After measurement, `61777c5` preserves existing holders on byte-identical
rewrites and excludes NOTE rows when looking up an OCC retry. Follow-up
regressions cover replacing a stale pin with a newer observation, reversion
after that rewrite and retry ordering after holder removal. The audit checks
the population against recorded writes and contract sizes before scoring.
The archive remains attached to its measured revision, not relabeled as a
later run.

## 2026-12-29 13:36  Does a clean refresh suffice for CTR or rtxn?

What: [Five matched pairs](results/section4/refresh.csv) on the unchanged
`AgentConcurrency.tla` at `f5516ac` (SHA-256 `568f6992602b7818f68db88414b1d047c1499be8235c22690b9940565549a213`).
Java 17.0.20.1, TLC 2.19, fingerprint and seed 1. Nine new configuration
files plus the original `ScopeBoundaryC2IgnoreDiff.cfg` run separately from
the earlier suites. [Commands and assumptions](formal/README.md#matched-refresh-checks).

Result: [Both witnesses](logs/section4/checks/refresh-traces/) show a rejected
write, a clean rebase and a stale commit without repair. TLC stops at 29,987
distinct states for CTR and 31,750 for `rtxn`. The latter trace matches the
original byte for byte. Requiring repair or assuming a covering test removes
the counterexample within the same two-agent bounds. The three-agent C1 and
covered checks also complete for both protocols. No runtime policy changes.

Cross-check: `formal.check.explore_reference_model` with two agents, two files,
two commits, `enable_crash=False`, `check_conflict=False` and the same repair
and coverage flags agrees on all six verdicts and all four complete counts.
Its search order differs: the two failures stop at 30,965 and 32,925 states.
The paper reports TLC counts only.

## 2026-12-29 12:31  Public replay and two validation issues

At `33b37f2` the [GitHub-hosted replay](https://github.com/Liuguanli/rtxn/actions/runs/52424182672)
matches the 114 paired, 593 lifecycle and 1,600 common observations, including
failed trials. The separate [Windows test job](https://github.com/Liuguanli/rtxn/actions/runs/52423934000)
fails during cleanup because two SQLite connections in a pause/resume test
remain open. Close them after each transaction. Also identify the two known
incomplete preflight manifests by their exact hashes even when an existing
local `build/` contains copies. New dirty runs still require a source snapshot.
Neither change alters an experiment, verdict or published CSV.

## 2026-12-29 11:53  The paper workload across file and memory interfaces

What: [Offline preflight and clean replay](logs/section4/paper-replay-v1/)
of the same 40 contracts and five seeds. The clean checkout at `18d1a23`
runs `python3.12 -B -m bench.paper_replay --fetch --workers 4`. Both emit
the same observations (SHA-256 `ebd11c1d0262c3b94d16aade611c2eb6b7ea02fde4e40d7cd791e1dff9e667c2`).

Why: A scheduler that groups cases by a method's eventual completion order
can change the denominator. Here the planned order selects the test before
any policy runs. The adapter checks actual completion order and records
every applicable outcome. This is not live Copilot inference.

Result: [1,600 rows](results/section4/paper_replay.csv) across 200 schedules.
In 103 producer-first cases, ROCC (model), OCC, CTR and `rtxn` each finish
with current outputs. MemTX replacement does so in three, explicit revocation
in 103 with 100 retries. For the other 97 schedules, `rtxn`, DUNE and
MemTX with revocation each signal 97. Plain replacement signals none.
No DUNE transaction or persistent ROCC result is imputed. The historical
launch-order model is distinct from this ROCC model. [Evidence guide](ARTIFACT.md#paper-evidence).

## 2026-12-29 04:34  Checked outputs, multi-hop warnings and failure cases

What: `091c1f0` runs `make bench-consistency` and `make bench-lifecycle`.
[The original 20 TLC checks and 21 additional checks](logs/section4/checks/)
include both passes and named counterexamples. The original 200 skew and
phantom schedules reproduce the same two decisions per schedule.

Result: Multi-hop warnings improve from one to all three linked views.
Default S2 remains 14/15. The additional rule takes five literal requests
from the initial instructions and scores 15/15 without changing the other
ten decisions. [The native MemTX run](logs/section4/native-memtx/) is a
separate 72/90, not a paired result. In 128 updates the default gate blocks
64 still-valid ratios and permits 32 stale drafts after ignored diffs.
Recomputation reverses both outcomes. Each policy recovers from 18 injected
stops. The [nine-window audit](results/section4/rtxn_scale.csv) counts 328
commits, 183 requests to retry, no lost or duplicate edits and stalls under
contention.

Provenance limits: The first two [paired preflights](logs/section4/consistency-v1/)
lack complete source snapshots. The third captures the measured sources.
An eight-update development smoke run and a preliminary process audit
(326 commits, 182 retry requests) have no retained per-trial files. They
are not part of the reported sample. We do not recreate lost traces from
their totals. The archived live runs are not reruns of this new code.

## 2026-12-11 17:15  Tag v0.3.7: Hermetic 48-run equal-gate rerun (108 sessions, 0 leaks), projection ABA re-arming, and 6.66M TLA+ Q1b parity

What: Annotated tag `v0.3.7` on `4b422ad` (clean tree). Isolates Copilot CLI subprocesses
via per-session `COPILOT_HOME` and `RTXN_HOME` (`0` host-hook leaks across all 48
equal-gate runs, `108` sessions with `12/12` `OCC` cold restarts, `444` sessions across
`228` main runs), gates `stale_notes` warnings on `REACTIVE` mode, fixes projection `ABA`
re-arming while preserving `FULL == DELTA` equivalence and post-refresh note `cause`
attribution, and downgrades `txn.refreshed` (`0 -> 1`, `C2`) on diff delivery (`Q1b`) in
both Python and `TLA+`/`TLC` (`6,663,469` unconditional-`C1` and `6,032,551` gated-`C2`
3-agent states). Committed after the tag since a file cannot contain its own hash.

Why: `ARTIFACT.md` and `EXPERIMENTS.md` report `v0.3.7` as the PVLDB Vision artifact release.

Result: commit `4b422adb20cc7a697bf8441752ab71966bfa9c2c`, tree
`aecda21186246d1a0cfdbd66d789f10e2265fa90`, tag object
`bf840d518aa0c243efe3f83407a2adfb5351f96f`. Source archive:
`git archive --format=tar --prefix=rtxn-v0.3.7/ v0.3.7 | shasum -a 256` gives
`7603ced4d9e8f7b63902b3f09fd1e27a9ce221e1f252b66119d67eea6eadc571` (197,355,520 bytes,
Git 2.54.0). `make check` (`137` unit tests), `make check-pg` (PostgreSQL 18), `make verify`,
`ruff`, and `mypy` pass.

Next: push `main` and `v0.3.7` to `origin`.

## 2026-12-11 17:10  Hermetic equal-gate rerun (108 sessions, 0 leaks), projection ABA re-arming, and Q1b diff-delivery C1->C2 downgrade (Copilot, assisting the author)

What: Updates `bench/{equal_gate_live,unbarriered_live}.py`,
`rtxn/{deps,gateway,hooks,notes}.py`, `formal/AgentConcurrency.tla`, `formal/check.py`,
`formal/README.md`, `tests/test_{projections,formal}.py`, `logs/equal_gate/`,
`results/{equal_gate_runs,equal_gate_summary,formal_verification}.csv`, `README.md`,
`ARTIFACT.md`, and `EXPERIMENTS.md`.

Why: Isolates Copilot CLI subprocesses (`COPILOT_HOME` + `RTXN_HOME`) in
`equal_gate_live.py` and `unbarriered_live.py` so host `~/.copilot` hooks/plugins cannot
leak into `mq`/`occ`/`ctr`/`rtxn` runs, gates `stale_notes` hook warnings on
`mode == REACTIVE`, archives both `A-hook.events.jsonl` and `B-hook.events.jsonl`, fixes
projection `ABA` (`r0 -> r1 [delivered] -> r0 -> r1`) re-arming while preserving
`FULL == DELTA` equivalence and post-refresh note `cause` attribution, and downgrades
`txn.refreshed` (`0 -> 1`, `C2`) on diff delivery (`Q1b`) in both Python and `TLA+`/`TLC`.

Result: All 48 equal-gate live 2-agent runs (`108` sessions: `12/12` `OCC` cold restarts
`B2`, `0` host-hook leaks across all 48 runs; `228` main live runs / `444` sessions total)
publish `0/12` stale outputs, while mid-turn diffs in `rtxn` cut median consumer tokens by
`23–52%` (`80.1k` vs. `104.7k` OCC, `106.4k` CTR, `168.5k` MQ), consumer AI credits by
`14–24%` (`12.5` vs. `14.4` CTR, `15.7` MQ, `16.5` OCC, lowest median on all 4 models),
and active consumer time by `13–38%` (`49.2 s` vs. `56.4 s`, `76.6 s`, `79.6 s`; `2`
blocked stops vs. `14` CTR, `16` MQ). `make verify` (`TLC v1.7.4`, 20 configs) passes
across `6,663,469` unconditional-`C1` and `6,032,551` gated-`C2` 3-agent states;
`make check` (`137` tests) and `make check-pg` (PostgreSQL 18) pass (`logs/runs/20261211T060021Z-check-pg.log`).

Next: Tag `v0.3.7` and record its source-archive SHA-256.

## 2026-12-11 13:08  Tag v0.3.6: ABA notify re-arming, C1/C2 DB tier, relational note_deps, 6.27M TLA+, and 48 equal-gate live runs

What: Annotated tag `v0.3.6` on `d238479` (clean tree). Adds `ABA` notification re-arming,
`txn.refreshed` (`C1` vs. `C2` database tier), immutable `write_set.note_deps` snapshots,
20-config `TLA+`/`TLC` verification (`6,272,329` unconditional-`C1` and `5,671,474`
gated-`C2` 3-agent states with 3-way write rebase, pinned to immutable `TLA+ v1.7.4`), and
48 equal-gate live Copilot CLI runs (`105` sessions). Committed after the tag since a file
cannot contain its own hash.

Why: `ARTIFACT.md` and `EXPERIMENTS.md` report `v0.3.6` as the PVLDB Vision artifact release.

Result: commit `d238479b04e033d5719a56c1770044bd5768b919`, tree
`c45ca1530174813dd2a507e6a672d68e4e79ef8c`, tag object
`1c630ee6c398bcc7419f8dbd024262e42a0d8c1a`. Source archive:
`git archive --format=tar --prefix=rtxn-v0.3.6/ v0.3.6 | shasum -a 256` gives
`b744d9d1e99dbffd6367d9f693de9586e966a187996338cac29398bf01034633` (197,294,080 bytes,
Git 2.54.0). `make check` (`137` unit tests), `make check-pg` (PostgreSQL 18), `make verify`,
`ruff`, and `mypy` pass.

Next: push `main` and `v0.3.6` to `origin`.

## 2026-12-11 13:05  ABA notification re-arming, C1/C2 DB tier, relational note snapshots, 20-config TLA+ parity, and 48 equal-gate live runs (Copilot, assisting the author)

What: Updates `rtxn/{store,pgstore,deps,coordinator,gateway,notes,cli}.py`,
`formal/AgentConcurrency.tla` + `formal/*.cfg` (20 `TLC` configurations) + `formal/check.py`,
`bench/equal_gate_live.py` (`logs/equal_gate/`, `results/equal_gate_*.csv`),
`bench/unbarriered_live.py`, `scripts/compare_results.py`, `Makefile`, `README.md`,
`formal/README.md`, `ARTIFACT.md`, `EXPERIMENTS.md`, and `tests/test_{notes,formal,cli}.py`.

Why: Resolves `r0 -> r1 -> r0 -> r1` (`ABA`) notification re-arming, records `txn.refreshed`
(`0` = `C1`, `>= 1` = `C2`), replaces `event_log` string parsing in `rtxn/notes.py` with
immutable `write_set.note_deps` snapshots captured at note-write time, aligns `TLA+`
`RefreshSnapshot` (3-way write rebase + `write_set.conflict`) and `GateAdmits` (`Coordinator._attempt`
parity) across 3-agent unconditional `C1` (`6,272,329` states) and gated `C1+C2` (`5,671,474`
states), splits `eval_consistent_main` vs. `p2_note_flagged_main` in `unbarriered_live.py`,
and runs 48 live 2-agent Copilot CLI runs (`105` sessions) across 4 models and 4 equal-gate
methods (`mq`, `occ`, `ctr`, `rtxn`).

Result: Under identical cross-file consistency gates (`0/12` stale in all four methods),
`rtxn` cuts median consumer tokens by `29–35%` (`83.6k` vs. `118.2k` CTR, `119.5k` MQ,
`127.6k` OCC), consumer credits by `15–26%` (`13.1` vs. `15.4`, `15.5`, `17.7`, winning on
all 4 models), and active consumer time by `15–31%` (`60.0 s` vs. `70.7 s`, `70.8 s`,
`86.6 s`). `make check` (`137` unit tests, smoke, `check-readme`, example, stress),
`make check-pg` (`logs/runs/20261211T015509Z-check-pg.log`), and `make verify` all pass.

Next: tag `v0.3.6`, record its commit and source archive SHA-256 above, and push `main` and
`v0.3.6`.

## 2026-12-11 03:38  Tag v0.3.5: full code, TLA+, and Vision paper consistency release

What: Annotated tag `v0.3.5` on `f3537f6` (clean tree). Aligns `formal/AgentConcurrency.tla`
(19 `TLC` configurations), `rtxn/projections.py`, `rtxn/notes.py`, tests, visuals, and
documentation with the PVLDB Vision manuscript. Committed after the tag since a file cannot
contain its own hash.

Why: `ARTIFACT.md` and `EXPERIMENTS.md` report `v0.3.5` as the full paper-and-code parity
snapshot.

Result: commit `f3537f6777252fbafce6c1c99400806dee36a6f2`, tree
`d51a1a098b5b27a05e9d9ae0995c4e314f12d981`, tag object
`e8936b2fbf96a5e13eca10edd2c438481e01c2f9`. Source archive:
`git archive --format=tar --prefix=rtxn-v0.3.5/ v0.3.5 | shasum -a 256` gives
`c7cd7daa553c198c15eb0463f51902fa81e171ac5bc1eb625c8ea9849e7cb6e2` (184,852,480 bytes,
Git 2.54.0). `make check` (`137` unit tests), `make verify`, `ruff`, and `mypy --strict` pass.

Next: push `main` and `v0.3.5` to `origin`.

## 2026-12-11 03:35  Align TLA+ model, AST projections, note rereads, and docs with Vision paper (Copilot, assisting the author)

What: Updates `formal/AgentConcurrency.tla`, `formal/*.cfg` (19 `TLC` configurations),
`formal/check.py`, `rtxn/projections.py`, `rtxn/notes.py`, `tests/test_{formal,notes,projections}.py`,
`scripts/generate_readme_visuals.py`, `docs/assets/*.png`, `README.md`, `formal/README.md`,
`EXPERIMENTS.md`, `ARTIFACT.md`, and `results/formal_verification.csv`.

Why: Ensures 1-to-1 consistency between the PVLDB Vision manuscript, `AgentConcurrency.tla`,
and the Python implementation across `Session.refresh()` (`C1` unconditional currency vs.
`C2` test-gated repair and `R5b` scope boundary), Merge Queue test gating, comment-free
canonical `ast.unparse` Python slices (`0.8–1.0 ms` median, zero false negatives), and
post-`refresh()` note reread filtering (`_filter_reread_before_note_write`).

Result: `TLC v1.8.0` and the Python reference BFS agree to the exact distinct-state count
across all 18 quick configurations plus 3-agent symmetry (`1,740,331` distinct states, `0`
violations, `0` deadlocks). `make check` (`137` unit tests, smoke, `EXPERIMENTS.md` check,
example, stress), `ruff`, and `mypy --strict` all pass.

Next: tag `v0.3.5`, record its commit and source archive SHA-256 above, and push `main` and
`v0.3.5`.

## 2026-12-10 17:18  Tag v0.3.4: unified TLA+ / TLC verification across all Table 1 baselines

What: Annotated tag `v0.3.4` on `7e9a42f` (clean tree). Extends `formal/AgentConcurrency.tla`
and `formal/check.py` to all 10 modes and 15 `TLC` configurations covering every row of
Table 1 plus the 2PC intent ablation. Committed after the tag since a file cannot contain
its own hash.

Why: `ARTIFACT.md` and `VLDB.tex` (§3.3 Contract) report `v0.3.4`'s unified multi-baseline
`TLA+`/`TLC` results.

Result: commit `7e9a42f3aa5a17c798524c45e9a12c408a718f11`, tree
`d004d2be7192f7a74f3b4634c32e30805cc69250`, tag object
`e6bb63397dabf32aacca7f0c737dd56d2bb20c5b`. Source archive:
`git archive --format=tar --prefix=rtxn-v0.3.4/ v0.3.4 | shasum -a 256` gives
`72930e9412e93882f0921bc2db2f6234b40f3a6b2863b76efd031b66e5a36d11` (184,811,520 bytes,
Git 2.54.0). `ruff`, `mypy --strict`, `tests.test_formal` (8/8), and `make verify` pass.

Next: push `main` and `v0.3.4` to `origin`.

## 2026-12-10 17:15  Extend TLA+ / TLC formal verification to all Table 1 baselines and 2PC ablation (Copilot, assisting the author)

What: Extends `formal/AgentConcurrency.tla`, `formal/check.py`, `formal/README.md`, and
`tests/test_formal.py` from 2 modes / 4 configs to all 10 concurrency-control modes and 15
`TLC` configurations covering every row of Table 1 (`git`, `mq`, `storm`, `claim`,
`coagent`, `coagent_wt`, `occ`, `ctr`, `rtxn_nointent`, and `rtxn`), regenerating
`results/formal_verification.csv` via `make verify`.

Why: Machine-checks every baseline in Table 1 inside one unified `TLA+` state space against
five properties (`SnapshotConsistency`, `CommitConsistency`, `ConflictDetection`,
`InFlightNotification`, and `NotificationIntegrity`).

Result: `TLC v1.8.0` and the Python reference BFS agree to the exact distinct-state count
across all 10 modes (`occ = 32,533`, `ctr = 32,965`, `rtxn = 49,255` on 2A/3-commit, plus
`rtxn 3A symmetry = 1,615,159`). `TLC` finds minimal counterexamples for `git` (`Commit` &
`Conflict`), `mq` (`Commit`), `storm` (`Snapshot` depth 4 & `Commit` depth 6), `claim`
(`Commit` depth 8), `coagent` (`Snapshot` depth 4), `coagent_wt` (`Commit` depth 8), `occ`
and `ctr` (`InFlightNotification` depth 9, while passing commit-time safety), and
`rtxn_nointent` (`InFlightNotification` depth 10 after post-CAS crash), while **`rtxn` is
the unique mode satisfying all five invariants (`0` violations, `0` deadlocks)**.

Next: tag `v0.3.4`, record its commit and source archive SHA-256 above, and push `main` and
`v0.3.4`.

## 2026-12-10 13:55  Tag v0.3.3: TLA+ / TLC formal verification release

What: Annotated tag `v0.3.3` on `114402a` (clean tree). Adds `formal/AgentConcurrency.tla`,
the four `TLC` model configurations, `formal/check.py`, `tests/test_formal.py`, `make verify`,
`results/formal_verification.csv`, and automated `TLC` verification in CI. Committed after
the tag since a file cannot contain its own hash.

Why: `ARTIFACT.md` and `VLDB.tex` (§3.3 Contract) report `v0.3.3`'s `TLA+`/`TLC` model
checking results.

Result: commit `114402acf681715e4f13ca9b4433ad5a88edb0e9`, tree
`28991928acc125ef77686cc9094757295077c907`, tag object
`d302294152d495c8afe8b8f9e6ddf56faf3e07e4`. Source archive:
`git archive --format=tar --prefix=rtxn-v0.3.3/ v0.3.3 | shasum -a 256` gives
`3f11fd147a6f49c3411a08e490fc672931fb397b513746d0b3928bb41a178b62` (184,770,560 bytes,
Git 2.54.0). `ruff`, `mypy --strict`, `tests.test_formal` (7/7), and `make verify` pass.

Next: push `main` and `v0.3.3` to `origin`.

## 2026-12-10 13:50  TLA+ / TLC formal verification module for Baseline Git vs. Proposed rtxn (Copilot, assisting the author)

What: Adds `formal/AgentConcurrency.tla`, four `TLC` model configurations
(`BaselineGitCommit.cfg`, `BaselineGitConflict.cfg`, `ProposedRtxn.cfg`,
`ProposedRtxn3Agents.cfg`), an immutable reference BFS checker and `TLC v1.8.0` harness
(`formal/check.py`, `formal/README.md`), unit/integration tests (`tests/test_formal.py`),
`make verify` -> `results/formal_verification.csv`, and an automated `TLC` verification step
in `.github/workflows/ci.yml`.

Why: Provides machine-checked formal correctness validation over file-version and
read-dependency consistency (`SnapshotConsistency`, `CommitConsistency`,
`ConflictDetection`, and `NotificationIntegrity`), scoped explicitly to version lineage
rather than LLM-generated content semantics.

Result: On `BaselineGitCommit.cfg` and `BaselineGitConflict.cfg`, `TLC` finds deterministic
counterexamples at depth `8` (`1,258` states) and depth `6` (`171` states) where Git merges
cross-file edits derived from stale reads. On `ProposedRtxn.cfg` (`2` agents, `2` files,
`MaxCommits = 3`, `EnableCrash = TRUE`) and `ProposedRtxn3Agents.cfg` (`3` agents, `2` files,
`MaxCommits = 2`, `EnableCrash = TRUE`, `SYMMETRY`), `TLC` completes with `0` violations and
`0` deadlocks across `49,255` distinct states (`115,205` transitions, matching the Python
reference BFS to the exact state) and `1,615,159` symmetry-reduced states (`5,415,106`
transitions). `ruff`, `mypy --strict`, `tests.test_formal`, and `update_readme.py --check`
all pass.

Next: tag `v0.3.3`, record its commit and source archive SHA-256 above, and push `main` and
`v0.3.3`.

## 2026-12-09 15:42  Tag v0.3.2: README 180/336 live totals and EXPERIMENTS 45.5 s median sync

What: Annotated tag `v0.3.2` on `a86caf9` (clean tree). Aligns the live Copilot CLI run
total in `README.md` (`180` main runs / `336` sessions, including the `24` zero-barrier runs
/ `48` sessions) and the `git` cell median wall-clock time in `EXPERIMENTS.md` (`45.5` s,
matching `results/unbarriered_summary.csv`). Committed after the tag since a file cannot
contain its own hash.

Why: Ensures byte-level numerical parity across `README.md`, `EXPERIMENTS.md`, `ARTIFACT.md`,
`results/*.csv`, and the PVLDB Vision paper.

Result: commit `a86caf9d9b16f442de45c303497a14b5394b2b2c`, tree
`58f4b625d8295faaf5d544a7c553bb1a8c3ee00d`, tag object
`9311e4c25750500ce104876c87952327e7e1f3d8`. Source archive:
`git archive --format=tar --prefix=rtxn-v0.3.2/ v0.3.2 | shasum -a 256` gives
`43a2ab16f69d51d4da6a90cc04e7284b0ed2682e791dfd47f86c3a9810956ee3` (184,688,640 bytes,
Git 2.54.0). `python3 scripts/update_readme.py --check` passes.

Next: push `main` and `v0.3.2` to `origin`.

## 2026-12-09 14:25  Tag v0.3.1: artifact documentation wording polish

What: Annotated tag `v0.3.1` on `772dcc7` (clean tree). Includes the Windows/multi-product
hook support commits (`f054f50`..`b19194e`) and removes references to an external draft in
`ARTIFACT.md` and `EXPERIMENTS.md`. Committed after the tag since a file cannot contain its
own hash.

Why: Keeps `ARTIFACT.md` and `EXPERIMENTS.md` self-contained for the PVLDB Vision artifact.

Result: commit `772dcc7f7f4d6975472a241f1f032cdd91fd3509`, tree
`576876f78dad095d9cd8d4f5637edf005f2c8c5f`, tag object
`b04d9706088cb6391602d8db5e71e5adc2d483ca`. Source archive:
`git archive --format=tar --prefix=rtxn-v0.3.1/ v0.3.1 | shasum -a 256` gives
`9623a84430388913edcbef0af3a861cdeb6feb7175a234053c964d96fa3bc264` (184,688,640 bytes,
Git 2.54.0). `python3 scripts/update_readme.py --check` passes.

Next: push `main` and `v0.3.1` to `origin`.

## 2026-12-09 12:25  Tag v0.3.0: the version that the PVLDB Vision paper reports

What: Annotated tag `v0.3.0` on `482ea04` (clean tree). Since `v0.2.4` (`19947ad`), adds
the 180 main live Copilot CLI runs (`pilot.fig1`, `pilot.notes` with `rtxn.gc.collect()`,
`pilot.cooper`, and zero-barrier `bench.unbarriered_live`), the unforced cross-file
AsynCodeBench and CoAgent replays (`bench.xfile`), the 5-step LLM conflict scan comparison
(`bench.scan_compare`), deterministic Python AST and CSV sub-file projections
(`rtxn/projections.py`, `bench.projection_eval`), pluggable Git and Git-free filesystem
workspace substrates (`rtxn/substrate.py`), cross-workspace lifecycle hook routing
(`rtxn/cli.py`, `rtxn/hooks.py`), committed raw logs for all live suites, and `--from-log`
reproduction targets in `Makefile`. Committed after the tag since a file cannot contain its
own hash.

Why: `ARTIFACT.md` and *Agent Inconsistency Is a Transaction Problem [Vision]* report tag
`v0.3.0`.

Result: commit `482ea044ef97c14975713e272647ea928864b260`, tree
`d98ac7f6ec8eed318b0e0e267e96f73f371f3377`, tag object
`a0ca26a9912e3726443c02504c84d3aa7581a295`. Source archive:
`git archive --format=tar --prefix=rtxn-v0.3.0/ v0.3.0 | shasum -a 256` gives
`0aca3d64e9d88a356a1c82c89217cf8e19e214f177405dfc60292659782bd3e5` (184,586,240 bytes,
Git 2.54.0). `make check` passes (128 unit tests, smoke benchmarks, `check-readme`,
`example` 27/27, `stress` 37/37).

Next: push `main` and `v0.3.0` to `origin` and verify GitHub Actions CI.

## 2026-12-09 12:15  Unbarriered 24-run live benchmark, per-step LLM scan comparison, AST/CSV projections, substrates, and Vision artifact alignment (Copilot, assisting the author)

What: Adds and documents the complete experimental and systems additions reported in
*Agent Inconsistency Is a Transaction Problem [Vision]*:
* `bench/xfile.py` (`make bench-xfile`, `3f96581`): 200 unforced cross-file AsynCodeBench
  runs (40 disjoint contracts × 5 seeds) and 3,912 CoAgent runs across all 652 CooperBench
  pairs (`results/xfile_asyncodebench.csv`, `results/coagent_cooperbench.csv`).
* `rtxn/projections.py` and `bench/projection_eval.py` (`make bench-projection`, `7ad557c`):
  deterministic Python AST (`py:<symbol>`) and CSV (`csv:<key>`) sub-file projections, static
  CooperBench evaluation across 560 same-file Python pairs, and 6 live Copilot CLI runs on
  `pilot.tasks` (`logs/projection_pilot/`, `results/projection_*.csv`).
* `bench/scan_compare.py` and `bench/unbarriered_live.py` (`make bench-scan`, `9511f9c`):
  5-step consumer overhead comparison across 9 programmatic methods and 4 live Copilot CLI
  scan models (`logs/scan_compare/`, `results/scan_compare_*.csv`), plus 24 simultaneous
  `t = 0` zero-barrier two-agent Copilot CLI runs across 4 models × `git` vs. `rtxn` × 3 reps
  (`logs/unbarriered/`, `results/unbarriered_*.csv`), classifying `rtxn` commit order directly
  by `publication.id` ref-CAS order and `b_notified` in `txn.db`.
* `rtxn/substrate.py`, `rtxn/cli.py`, and `rtxn/hooks.py` (`6067ed4`, `2936d96`): pluggable
  Git and Git-free filesystem workspace substrates plus cross-workspace lifecycle hook
  routing; `ARTIFACT.md`, `EXPERIMENTS.md`, `Makefile`, and `.gitignore` updated with
  `--from-log` steps in `make repro` and committed raw logs for all three new live suites.

Why: Completes the Vision paper's zero-barrier timing check, LLM scan cost comparison,
sub-file `π_i` slice prototype, and full `make repro` / `ARTIFACT.md` parity across all 70
non-quick CSV files in `results/`.

Result: In `bench.unbarriered_live`, natural timing hit P1 overlap in `19/24` runs and P2
consumer-first in `5/24` (`0/24` serial); `git` left `main` inconsistent in `12/12` runs
(`0/12` consistent), whereas `rtxn` repaired `eval.tex` to `1.3x` in all `9/9` P1 overlaps
(`0` stale, `1.30x` overlap median credits, `1.20x` overall) and flagged pinned `AGENTS.md`
in all `3/3` P2 runs. In `bench.scan_compare`, `rtxn` took `0.30–0.40 s` and `0` credits over
5 steps vs. `72–330 s` and `15–73` credits for per-step LLM scans. In `bench.projection_eval`,
AST slices (`0.9 ms` median) spared `11.7%` (`17/145`) of clean-merging same-file CooperBench
Python pairs and cut live `unrelated` false alarms from `3/3` to `0/3` (`37.6k -> 20.3k`
tokens). `--from-log` reproduces `unbarriered_*.csv` and `projection_live_*.csv` with 0 byte
diffs, and `make check` passes.

Next: tag `v0.3.0`, record its commit and source archive SHA-256 in the entry above, and push
`main` and `v0.3.0`.

## 2026-11-28 12:38  Persistent note holders and 4-model cross-session stale-note live runs (Copilot, assisting the author)

What: `rtxn/notes.py`, `rtxn/store.py`, `rtxn/deps.py`, `rtxn/coordinator.py`, and
`rtxn/hooks.py` (`start` event for `sessionStart`) add persistent `NOTE` holders
(`state='NOTE'` in `txn`, pinned across `rtxn.gc`), flagged by the publish-time join when
files in their `read_set` or `predicate_read` change; 6 unit tests in `tests/test_notes.py`.
`pilot/notes.py` and `pilot/notes_summary.py` run a sequential 3-session benchmark
(`S0 -> S1` writes `AGENTS.md` from `results/point_lookup.csv` at 210 us / 2.1x; `S2` fixes
`src/btree.py` and updates `results/point_lookup.csv` to 130 us / 1.3x, followed by
`rtxn.gc`; fresh session C drafts `paper/eval.tex`) across Claude Haiku 4.5, Claude Opus
5.5, Gemini 4 Carbon, and GPT-6.2 Sol in `git` and `rtxn` cells (3 runs each, 24 runs,
`logs/notes/`, `results/notes*`). `scripts/update_readme.py` also adds the replay's
break-even repair-cost derivation, and `pilot/README.md` aligns `pilot.native`'s wording.

Why: Tests the cross-session stale-note half of the vision paper's Figure 1, Figure 2, and
Figure 5 on unmodified Copilot CLI 1.0.107 sessions, and completes the two artifact sync
items noted in the vision review.

Result: Under `git`, Haiku published the stale 210 us / 2.1x claim in 3 of 3 runs without
reading `results/point_lookup.csv` (`3/12` stale across all models), while Opus, Gemini, and
Sol checked the CSV and ran `git log` / `git show` to resolve the contradiction with
`AGENTS.md`. Under `rtxn`, `sessionStart` delivered the diff in 49 ms median, `0/12` runs
published a stale claim (`12/12` correct), and Opus, Sol, and Gemini used 9%, 14%, and 22%
fewer AI credits (116.3 AI credits in all; `problems = none` in all 24 runs). `make check`
passes.

Next: include `repro-notes-summary` in the next full `make repro` and tag before making the
repository public.

## 2026-11-23 22:59  README split: key results in README.md, every experiment in EXPERIMENTS.md (Copilot, assisting the author)

What: Not committed. `README.md` (780 → 337 lines) now gives the motivation (Figure 1),
the design (record, notify, admit, collect; the architecture; the store's rows in one
recorded Figure 1 run, `logs/fig1/claude-opus-5.5/rtxn-r1/`), how rtxn attaches to the
Copilot CLI by hooks, and the key results of the live runs, the replay, and the robustness
runs. `EXPERIMENTS.md` holds every experiment: the live runs (Figure 1 under five methods,
the CooperBench pair, the earlier hooks pilot of 2026-11-21, and hook coverage), the
generated results, the reproduction table, provenance, the sync workflow, and the full
limitations. `scripts/update_readme.py` now writes its block into `EXPERIMENTS.md`; the
transaction loop moved to `rtxn/README.md`. `make repro` now copies `logs/native`,
`logs/cooper`, and `logs/fig1` and reruns their summaries, and `scripts/compare_results.py`
keys their tables by model, so the six live-run CSV files in `results/` no longer fail the
comparison as missing.

Why: The author asked for a shorter README with layers: the motivation first, then the
core design, then the experiments that show rtxn's advantage and its integration with
Copilot, with every experiment in a separate file.

Result: `python3 -B scripts/update_readme.py --check` prints "EXPERIMENTS.md, figures, and
results are consistent". The only change to the generated text is in the replay's scope,
which no longer says that no LLM agent has run on CooperBench. Run in a scratch copy as
`make repro` runs them, the three live-run summaries match the committed CSV files (6
files, 6,924 cells, 0 mismatches; the traces are byte-identical). The hook coverage that the
paper's §5.2 cites was recounted from the logs: 120 sessions, 3,198 successful tool calls,
3,198 post hooks. `make test`: 89 tests OK, 9 skipped. The reproduction paragraph now
names the last full reproduction (2026-11-17, `01251c5`) instead of the one of 2026-11-14.

Next: a full `make repro` that includes the live runs' steps. The live runs themselves are
recorded in the entry below.

## 2026-11-22 22:28  Live runs in the GitHub Copilot CLI: hooks pilot, CooperBench pair, and Figure 1 (Copilot, assisting the author; written on 2026-11-23)

What: Two stock GitHub Copilot CLI 1.0.107 sessions at a time, with the product's own
tools; rtxn attached by the CLI's hooks (`rtxn/hooks.py`, and `rtxn/shared.py` for one
shared directory). Three launchers, each resumable, with raw logs under `logs/`:

* `python3 -B -m pilot.native`, 2026-11-21 23:43 to 23:50: Figure 1 with Claude Haiku 4.5
  in four cells (`baseline`, `reactive`, `ctr`, `occ`), 3 runs each, 12 runs.
* `python3 -B -m pilot.cooper --model <model>`, 2026-11-22 01:12 to 17:25: CooperBench's
  `pallets_click_task` 2800, features 1 and 2, with Claude Haiku 4.5 and Opus 5.5, Gemini 4
  Carbon, and GPT-6.2 Sol in six cells (`baseline`, `mq`, `storm`, `reactive`, `ctr`,
  `occ`), 3 runs each, 72 runs. `logs/cooper-v1/` keeps 5 superseded runs and one stopped
  by hand, and says why each was superseded: a terser check message, a 30-credit limit, a
  30-minute limit, or STORM's CI with the agent's own task only.
* `python3 -B -m pilot.fig1 --model <model>`, 2026-11-22 22:04 to 22:28: Figure 1 with the
  same four models in five cells (`git`, `mq`, `storm`, `rtxn`, `shared`), 3 runs each,
  60 runs.

The runs used code that was not yet committed; the commits that follow this entry add it.

Why: The paper's §4 needs real agents in an unmodified product, compared with Git
worktrees, a merge queue, and STORM, on a stale output that no test covers (Figure 1) and
on a semantic conflict that a test covers (the pair).

Result: Of 12 runs per method (four models, three runs each):

* Figure 1: B's stale analysis was published by Git in 12, the merge queue in 12, STORM in
  7, rtxn in 0, and rtxn in one shared directory in 0; correct results: 0, 0, 5, 12, and
  11. 545.3 AI credits.
* The pair: correct `main` under Git with per-branch CI in 0, the merge queue in 11, STORM
  with CI in 10, rtxn in 12, CTR in 11, and OCC in 12; broken `main` in 8, 0, 2, 0, 0, and
  0. 8,646.1 AI credits.
* Hooks pilot: the baseline published the stale analysis in 3 of 3 runs, and rtxn, CTR,
  and OCC in none; B used 34k tokens under rtxn against 47k under CTR and OCC (means of 3).
  44.9 AI credits.
* In the 120 sessions of the pair's and Figure 1's rtxn cells, the CLI ran the post hook
  after each of the 3,198 successful tool calls.

Tables: `results/native*`, `results/cooper.csv`, `results/cooper_*`, and `results/fig1*`,
from `python3 -B -m pilot.native_summary`, `pilot.cooper_summary`, and `pilot.fig1_summary`;
setup in `pilot/README.md`.

Next: a full `make repro` that includes these summaries (entry above).

## 2026-11-17 01:45  Tag v0.2.4: the version that the paper reports

What: Annotated tag `v0.2.4` on `19947ad` (clean tree), not pushed yet. Since `v0.2.3`
(`b8164bb`): `ea7d03e` (`rtxn/gc.py` and the gateway's guard for finished
transactions), `e787a74` (README "How it works"), `71cc7fe`, `a66460d`, and `01251c5`
(the replay and the robustness, forgery, many-agent, and store benchmarks of the
entries below), and `19947ad` (the Makefile fix and the record of `make repro`). This
entry is committed after the tag, since a file cannot contain its own hash.

Why: `make repro` at `01251c5` with the fix matched every count of the 52 result files
(entry below), so this is the version whose numbers the paper reports.

Result: commit `19947aded98d746850a35a304049a0448b0ced4f`, tree
`dff98506c13d97530b4d9eaa8c92cab218cc8d2d`, tag object
`45e9f1a0cbce5e5a0cd4c56e456502de11c8ce1f`. Source archive:
`git archive --format=tar --prefix=rtxn-v0.2.4/ v0.2.4 | shasum -a 256` gives
`2e8a92e4899bd1399096a6449ba9e80db880dca8f390da55b9b53f2cf62d3b24` (22,251,520
bytes, Git 2.54.0), both here and in a fresh local clone. In that clone, without a
global Git configuration (as on CI), `make check` passes with Python 3.9.6 (71 tests,
9 skipped, in 136 s).

Next: push (`git push origin main v0.2.4`), check CI, and check the archive hash in a
fresh clone from GitHub. Before submission, make the repository public (the paper's
availability URL points to it; author's decision).

## 2026-11-17 01:30  make repro at 01251c5: every count matches after one Makefile fix (Claude, assisting the author)

What: `make repro JOBS=8` on `01251c5` (the three commits of the two entries below),
with PostgreSQL 18.6 (`make pg-start`) and STORM (`6acf0b5`) and Claim Plane
(`82676e5`) at their pinned commits, on the Apple M4. Every step exited with 0 except
the final comparison: `rtxn_scale.csv` matched 24 of its 48 rows. The other 24 are
the runs without tests (`validator=none`), which `results/rtxn_scale.csv`, the README,
and the paper's Section 5.3 report, but which `bench.rtxn_scale` runs only when asked
(`--validators tests,none`; its default is `tests`), and neither `make bench-agents`
nor `make repro` asked. The Makefile now passes `--validators tests,none` in both
targets. The step then reran alone (`repro-agents-rtxn`, 476 s) and the comparison
was repeated (`repro-compare`). `logs/runs.jsonl` keeps the records of both attempts.

Why: The two entries below ran their benchmarks directly, not through
`scripts/record.py`, on code that was not yet committed, and the replay ran before
`ea7d03e`; their spot check covered 576 replay runs. A full rerun of the committed code
was the remaining evidence that it regenerates every number the paper reports.

Result: `build/repro/report.md`: "PASS: every count matches." All 52 CSV files match
row for row, with 0 mismatched cells (for example 15,648 replay pair rows and 297,312
cells, 5,130 robustness rows per phase, 27 attacks); the timed files
(`scale*`, `storm_scale`, `rtxn_scale`, `store_ablation*`) match their keys and differ
only in speed-dependent ratios (median 0.82 to 1.07). The steps took about 3.5 hours:
replay 5,381 s, robustness 2,956 s, many agents 546 s and 476 s, store 814 s,
synthetic workload 1,196 s, PostgreSQL scale 513 s. Load was high during the rerun of
`rtxn_scale` (load average about 21 on 10 cores), which moves its timings, not its
pass. The replay rerun on `ea7d03e` and later equals the replay recorded before it, so
the gateway change of `ea7d03e` does not change any reported count.

Next: tag this commit `v0.2.4` (ARTIFACT.md now names it), record the tag's commit and
archive SHA-256 in the next entry, push, and check CI.

## 2026-11-16 10:32  Ablation, crashes, order, forgery, many agents, and the metadata store (Copilot, assisting the author)

What: Not committed. Six new scripts in `bench/`, run by four new make targets whose
steps `make repro` also runs. `robust.py` and `robust_summary.py`
(`make bench-robust`) replay CooperBench's 1,026 seed-1 jobs with one mechanism
removed (early notification, repair, dependency tracking, or the commit gate) or one
fault injected (a crash, a restart of STORM's `Manager`, or a dead agent), check the
serialization order of every history (Adya's G0, G1, and G2 at file granularity), and
run groups of 10 and 12 features (`results/robust_*.csv`, 10 files). `forge.py`
(`make bench-forge`) runs 27 forged-metadata attacks against the code of rtxn (13),
STORM (7), and Claim Plane (7) (`results/forge_matrix.csv`). `storm_scale.py` and
`rtxn_scale.py` (`make bench-agents`) run 2 to 64 agents on STORM's `Manager` and on
rtxn (`results/storm_scale.csv`, `rtxn_scale.csv`). `store_ablation.py`
(`make bench-store`) runs one commit protocol on SQLite, PostgreSQL, four JSON-file
stores, and per-agent logs, with 20 crash trials per store
(`results/store_ablation*.csv`, 3 files). Five new test files: `tests/test_robust.py`,
`test_forge.py`, `test_storm_scale.py`, `test_rtxn_scale.py`, and
`test_store_ablation.py`. `scripts/update_readme.py` writes a README section for each
benchmark and re-checks its invariants on the raw runs; `scripts/compare_results.py`
compares the speed-dependent counts of the many-agent and store benchmarks as ratios.
`README.md` and `ARTIFACT.md` take the paper's title (*Beyond Abort and Retry:
Reactive Transactions for Concurrent AI Agents*). The claims table in `ARTIFACT.md`
follows the paper's numbering (replay §5.2; ablation and robustness §5.3 and Table 2;
pilot §5.4; overhead and the metadata store §5.5 and Figure 5) and gains rows for the
new benchmarks; its limitations add the test oracle, process-kill crashes, rtxn's
undetected forgeries, and the synthetic many-agent and store benchmarks. The runs use
`rtxn/` at `ea7d03e` (the author's commit of 2026-11-15 12:17, which adds
`rtxn/gc.py` and makes the gateway deny calls in a finished transaction; no earlier
entry records it).

Why: The author asked for an ablation; a crash test of whether rtxn keeps detecting
stale work after recovery while STORM and the other baselines do not; a test of
whether agents can forge metadata; an experiment on atomicity and order; a test of
whether STORM's records become inconsistent with many parallel agents; and an
argument for a database rather than files, building on the existing benchmark where
possible. The robustness runs therefore change one parameter of the replay at a time;
forgery, many agents, and the store need setups that the replay cannot express. The
paper's §5.3 (Table 2) and §5.5 (Figure 5 (d)) report them, and §4.5 ("Why a
database?") cites the store results.

Result: The runs ran directly with Python 3.12.13 on the Apple M4, not through
`scripts/record.py`, so `logs/runs.jsonl` does not record them: the robustness runs
(15,719) took about 50 minutes with 8 worker processes, the many-agent runs (90)
about 20 minutes, and the store runs (56, and 140 crash trials) 14 minutes. Only
`make bench-forge` (27 attacks, 5 s) is recorded
(`logs/runs/20261115T085712Z-bench-forge.log`). The result files of these benchmarks
were last written at 19:57 on 2026-11-15. Main results, all in the README block that
`scripts/update_readme.py` regenerates from the raw runs:

* Ablation, makespan relative to serial: rtxn 0.79; without early notification
  (= commit-time repair) 0.88; without repair (= OCC) 1.18, so kept work explains 76%
  of the saving over OCC. Without dependency tracking 0.51, but 65.2% of the features
  are lost; without the commit gate, 37% of the 41 runs with a semantic pair publish
  a broken feature.
* Crashes: with the intent record, recovery delivered all 3,404 notifications owed by
  2,052 crashed publications; without it, 307 of 3,548 were never delivered (15% of
  the runs). STORM's `Manager`, restarted with its caches cleared, signaled none of
  924 stale (agent, file) pairs; with its caches kept, it missed 214 of 1,061,
  accepted 171 stale writes, and lost 231 features.
* Dead agent: STORM left part of its work in the shared workspace in 98% of the runs;
  under Claim Plane, the others idled 7.4× the plan until the lease expired.
* Order: every rtxn history was conflict serializable. 70% of STORM's runs had G1 or
  G0; Git worktrees, the merge queue, and Claim Plane had G2 in 20–33% of theirs
  (file granularity overstates G2).
* k = 10 / 12: STORM had the lowest makespan (0.50 / 0.37) but idled 148% / 136% of
  the plan and ran 8.5 / 11.3 tests per run on unfinished edits; rtxn 0.65 / 0.69,
  10.0% and 6.5% below commit-time repair.
* Forgery: rtxn blocked 7 and caught 2 of its 13 attacks; R5b, R6b, R7, and R9 went
  undetected (R7 needs database write access, which the deployment denies; R9 plants
  `os._exit(0)` on import, so the tests exit with status 0 before any test runs).
  STORM missed 6 of 7, Claim Plane 5 of 7.
* Many agents: with commands through STORM's `Manager`, 90–197 of the 200 files
  disagree with its records; with shell commands, 22–132, and up to 148 shell edits
  are lost; editor-only agents stay consistent but gave up 57 edits at N = 64. rtxn
  lost no edit and its audit found no mismatch, but with tests its publications fell
  from 4.2 to 0.9/s at N = 64, with 8.6 rejected commits per publication, and 56 of
  64 agents published nothing in 10 s.
* Store: SQLite 157 and PostgreSQL 212 commits/s at N = 64 and H = 10,000; per-agent
  logs 1,036/s, but with 752 duplicate seqs, 25 lost updates, and 97 of 5,442
  notifications missed. In the crash trials, SQLite, PostgreSQL, and the atomic-rename
  JSON store recovered in all 20; a stale lock file blocked all 20, rewriting in place
  under `flock` left 5 unreadable stores, and per-agent logs missed notifications in
  19.

The README's invariant checks report 0 violations for 24,624 replay runs, 15,719
robustness runs, 27 attacks, 90 many-agent runs, 56 store runs and 140 crash trials,
and 648 synthetic-workload runs; the 5,130 seed-1 normal runs equal the replay's,
which ran before `ea7d03e`. The agent-scale invariant now reads "no lost acknowledged
edit in STORM", which is what it checks (`lost_edits`); shell edits that bypass the
`Manager` are counted separately. `python3 -B scripts/update_readme.py --check` and
`scripts/compare_results.py results results` pass. `make check` passes in 131 s
(71 tests; 9 skip under Python 3.9.6). With Python 3.12.13 and the local PostgreSQL
18.6 (`RTXN_STORE`), the 37 tests of `test_robust`, `test_forge`, `test_storm_scale`,
`test_rtxn_scale`, `test_store_ablation`, and `test_realbench` pass in 32 s, none
skipped. `make repro` is not rerun.

Next: commit the six scripts, five test files, and 16 CSV files, with the files of the
previous entry; run `make repro JOBS=8` (about 4 hours; no full run has covered the
robustness, forgery, many-agent, and store benchmarks); tag the version that the
paper reports, record its commit and archive SHA-256 here, and replace `TAG=vX.Y.Z`
in `ARTIFACT.md`; push and check CI. Open: R9 needs a validator that rejects a run
with zero tests; `rtxn/validator.py:41` calls `tar.extractall` without a `filter`
(a DeprecationWarning on Python 3.12).

## 2026-11-15 06:42  CooperBench replay for the paper's Section 5; docs follow its numbering (Copilot, assisting the author)

What: Not committed. Five new scripts in `bench/`: `cooperbench_base.py` caches the
CooperBench files that the replay reads (`logs/realbench_base/`, 30 files, 9.1 MB),
and `realbench.py`, `realbench_agents.py`, `realbench_data.py`, and
`realbench_summary.py` replay CooperBench's gold patches under eight methods (serial,
Git worktrees, a merge queue, Claim Plane, STORM, OCC, commit-time repair, and rtxn),
each running its own code: STORM's `Manager` and Claim Plane's `AdmissionEngine` from
their pinned checkouts, and rtxn's coordinator. `tests/test_realbench.py` adds 5 tests.
The replay covers all 652 feature pairs and 374 groups of 3 to 8 features, with three
seeds each: 24,624 runs, summarized in eleven `results/realbench_*.csv` files. New
`make bench-cooperbench`, its steps in `make repro`, and `bash eval/setup.sh
baselines`, which clones STORM (`6acf0b5`) and Claim Plane (`82676e5`, v0.56.3) into
`EVAL_ROOT/baselines/`; the replay finds them through `EVAL_ROOT`.
`scripts/update_readme.py` writes a replay section into `README.md` and re-checks the
replay's invariants on the raw runs; `scripts/compare_results.py` treats the replay's
`seconds` column as a timing (new case in `tests/test_compare.py`). `README.md`,
`ARTIFACT.md`, the READMEs of `bench/`, `eval/`, `example/`, and `pilot/`, the
`make help` texts, docstrings, and a comment in `scripts/pg_local.sh` follow the
paper's new numbering (Figures 5 to 7, Table 2, Sections 5.1 to 5.4) and no longer
say "Benchmark A" to "D". `.gitignore` ignores the journal of an interrupted replay
(`results/.realbench_*.jsonl`). In the author's paper folder, `results/README.md`
names Figures 5 to 7.

Why: The author asked that Section 5 use a real benchmark instead of Benchmarks A to
D, introduce it and the compared methods, and compare rtxn with STORM and other
existing methods. The paper's Section 5.3 (Figures 6 and 7) now reports this replay;
the paper no longer reports the synthetic workload (formerly Benchmark C), which stays
in `bench/` and in `make repro`.

Result: The full replay ran directly, with 8 worker processes on the Apple M4 and
Python 3.12.13, not through `scripts/record.py`, so `logs/runs.jsonl` does not record
it: the pair jobs took 3,303 s; the group jobs were interrupted after 281 of 1,122
jobs and resumed from the journal, which finished the rest in 2,172 s. A spot check
re-ran every 37th pair job and every 61st group job with the current code (576 runs):
all 13,824 compared cells match `results/realbench_pairs.csv` and
`realbench_groups.csv`, with `seconds` excluded. `python3 scripts/update_readme.py
--check` prints "README.md, figures, and results are consistent"; the README block
that it regenerates from the raw runs reports 24,624 replay runs with 0 violations
(and 648 synthetic-workload runs with 0 violations). `make check`: 35 tests and 64
checks pass in 122 s (Python 3.9.6, where the replay's tests leave out STORM and
Claim Plane, which need Python 3.10); `python3.12 -B -m unittest
tests.test_realbench`: 5 tests pass with all eight methods.
`make check-pg` (`logs/runs/20261114T194049Z-check-pg.log`): 35 tests on PostgreSQL
18.6, the example, and the stress cases pass in 88.7 s; the stress results equal
`results/stress.csv`. `scripts/compare_results.py results results` and
`make check-paper` pass. Of the changed Python files that `v0.2.3` has,
`bench/overhead.py`, `scripts/make_figures.py`, and `tests/test_workspaces.py` keep
the same syntax tree without docstrings, and `bench/scale.py` and `bench/workload.py`
change only docstrings and `--help` descriptions. `rtxn/`, `agent/`, the code in
`example/` and `pilot/`, and every committed CSV file and figure are unchanged.
`make repro` is not rerun.

Next: commit the code, `logs/realbench_base/`, and `results/realbench_*.csv`; run
`make repro JOBS=8` (it now includes the replay, about 2 hours more); tag the version
that the paper reports and record its commit and archive SHA-256 here; in
`ARTIFACT.md`, replace the placeholder `TAG=vX.Y.Z` and the sentence saying the
version is not tagged yet; push and check CI.

## 2026-11-14 18:03  Tag v0.2.3: the version that the paper reports

What: Annotated tag `v0.2.3` on `b8164bb` (clean tree), not pushed yet. Since `v0.2.2`
(`ee5fecc`): `160298d` (the entry recording `v0.2.2`) and `b8164bb` (the documentation
that calls `example/` the paper's code example, with its entry below). This entry is
committed after the tag, since a file cannot contain its own hash.

Why: The author keeps Revision 8c of the paper (VLDB-REVIEW.md, Round 8c). The version
that the paper reports should name its examples as the paper does.

Result: commit `b8164bbe09048e22c2f752c7969780110c59cf69`, tree
`1b8020d04e07258c668ff8af5e5b57f27d64b539`, tag object
`f193f75bc58861e5901dd82556e399e4d9e9b3fb`. Source archive:
`git archive --format=tar --prefix=rtxn-v0.2.3/ v0.2.3 | shasum -a 256` gives
`baa65dc40400f0b3a7c7384a898f1e758525e089dfa88077399c06e3eafc9ffc` (7,239,680
bytes, Git 2.54.0), both here and in a fresh local clone. In that clone, without a
global Git configuration (as on CI), `make check` passes with Python 3.13.13 (29 tests
and 64 checks in 99 s) and with Python 3.9.6 (111 s). From `v0.2.2` to `v0.2.3`,
outside `LOG.md`, 17 files change (40 lines added, 35 removed), all documentation or
comments except the sentence that `scripts/update_readme.py` writes (entry below). In
`rtxn/` only the README changes; no file in `agent/`, `eval/`, `results/`, `figures/`,
or `logs/` changes.

Next: push (`git push origin main v0.2.2 v0.2.3`), check CI (Python 3.9 and 3.13), and
check both archive hashes in a fresh clone from GitHub. Before submission, make the
repository public or archive the tag elsewhere (author's decision). The paper's new
running example (Figure 1) has no runnable version here; no measurement in Section 5
uses it, so adding one is the author's choice.

## 2026-11-14 17:55  Docs call `example/` the code example, as the paper now does

What: Documentation and comments only. Revision 8c of the paper (VLDB-REVIEW.md, Round
8c), which the author keeps, makes Figure 1 and the running example a dataset and its
report; the paper calls the `get_user` example of `example/` its *code example*
(Section 5.1, Table 2). Where they said "running example", `README.md`, `ARTIFACT.md`,
`example/README.md`, `pilot/README.md`, `rtxn/README.md`, the docstrings of `example/`
and `tests/test_example.py`, the `make help` text for `example`, the name of the CI
step, a comment in `scripts/check_pg.sh`, and the stress-case sentence that
`scripts/update_readme.py` writes into `README.md` now say "code example". The title
of `example/README.md` cites Section 5.1 and Table 2 instead of Sections 2.1 and 5.1,
and the README's row for `example/` adds Section 5.1. The docstring of
`bench/cooperbench_static.py` and a comment in `tests/test_cooperbench_static.py` cite
the code example, not Figure 1, for A changing `get_user` and B calling it.
`bench/README.md` and `bench/asyncodebench_static.py` still cite Figure 1 for a
dependency between disjoint files, which the new Figure 1 shows. `ARTIFACT.md` names
`v0.2.3`.

Why: A reader who follows "the paper's running example", Section 2.1, or Figure 1 from
these files would find the dataset example, not `example/` (entry of 17:21, Next).

Result: Outside `LOG.md` and `logs/`, "running example" now appears only in
`ARTIFACT.md`, for the paper's Figure 1. Against `v0.2.2`, every changed Python file
has the same syntax tree without docstrings, except for the one sentence in
`scripts/update_readme.py`; `python3 -m example --help` prints the new first line of
its docstring. In `rtxn/` only the README changes, and no file in `agent/`, `eval/`,
`results/`, `figures/`, or `logs/` changes. `python3 scripts/update_readme.py --check`
prints "README.md, figures, and results are consistent". `make check`: 29 tests and 64
checks pass in 103 s (Python 3.9.6). `make check-paper` reports the paper's CSV files
up to date. `make check-pg` and `make repro` are not rerun: apart from comments,
docstrings, and that sentence, the code they run is the same as at `65c7611`, where
both passed (entry below).

Next: tag `v0.2.3` (documentation only) as the version that the paper reports.

## 2026-11-14 17:21  Tag v0.2.2: the version that the paper reports

What: Annotated tag `v0.2.2` on `ee5fecc` (clean tree), not pushed yet. Since `v0.2.1`
(`b0e816a`): `b6ebbbc` (the entry recording `v0.2.1`), `2c23b6f` (the README correction
of Revision 7, with its entry below), `65c7611` (the CooperBench and AsynCodeBench
passes, their tests and `make repro` steps, and `ARTIFACT.md` for `v0.2.2`), and
`ee5fecc` (the logs of `make check-pg` and `make repro`). This entry is committed after
the tag, since a file cannot contain its own hash.

Why: The paper's Limitations (Section 5.4) report the CooperBench and AsynCodeBench
counts (VLDB-REVIEW.md, Revision 8b); reviewers need a fixed version that holds the
scripts, tests, logs, and CSV files behind them.

Result: commit `ee5fecc3108014d1f5458e14a3b307a467be6e75`, tree
`d91641d3384031c4e9f4ef843e0deff08bada2d3`, tag object
`05d69a0bc128f72d76b1e5e3f1492a60b667b244`. Source archive:
`git archive --format=tar --prefix=rtxn-v0.2.2/ v0.2.2 | shasum -a 256` gives
`9dd14c1e7f6fc5d89af4a390bd0a85c80054e9a2e6667d49a9074dfc3bfe99ef` (7,229,440
bytes, Git 2.54.0), both here and in a fresh local clone. In that clone, without a
global Git configuration (as on CI), `make check` passes with Python 3.13.13 (29 tests
and 64 checks in 108 s) and with Python 3.9.6 (110 s). At `65c7611`, which differs
from the tag only in `logs/`, `make check`, `make check-pg`, and `make repro` passed
(entry below). From `v0.2.1` to `v0.2.2`, no file in `rtxn/`, `example/`, `agent/`, or
`pilot/` changes, and no CSV file of `v0.2.1` changes. Outside `logs/`, `bench/` gains
3 files, `tests/` 4, and `results/` 7; `README.md`, `ARTIFACT.md`, `LOG.md`,
`Makefile`, `bench/README.md`, `scripts/compare_results.py`, and
`scripts/update_readme.py` change. `make check-paper` reports the paper's CSV files up
to date. The entries below that call these changes uncommitted describe the state when
they were written.

Next: push (`git push origin main v0.2.2`), check CI (Python 3.9 and 3.13), and check
the archive hash in a fresh clone from GitHub. Before submission, make the repository
public or archive the tag elsewhere (author's decision). If the paper keeps Revision 8c
(VLDB-REVIEW.md, Round 8c), whose Figure 1 and running example are a dataset and its
report, `example/` holds the paper's "code example" (Section 5.1, Table 2). A
documentation-only `v0.2.3` should then stop calling `example/` the paper's running
example (`README.md` and its generator, `example/README.md`, whose title cites Section
2.1, `ARTIFACT.md`, and the docstrings of `example/`) and fix two comments that cite
Figure 1 for `get_user` (`bench/cooperbench_static.py`,
`tests/test_cooperbench_static.py`).

## 2026-11-14 17:20  Full reproduction at 65c7611: PASS

What: At `65c7611`, on a clean tree: `make check` (16:37 to 16:39), `make check-pg`
(16:39 to 16:41), and `make repro` (16:41 to 17:20, 38.9 min): the three benchmark
passes 0.1 s each (the gold-patch tables from `logs/cooperbench_gold/`, without
containers), example 9.3 s, stress 12.5 s, Benchmarks A and B 155 s, Benchmark C
27.3 min, Benchmark D 8.6 min, pilot summary 0.2 s. Runs `20261114T053926Z-check-pg`
and `20261114T054057Z-repro-cooperbench-static` to `20261114T061953Z-repro-compare`;
logs committed in `ee5fecc`.

Why: `v0.2.2` adds three passes and seven CSV files to `make repro`; every count that
the tag reports should be reproduced from a clean tree.

Result: `make check`: 29 tests and 64 checks pass in 102 s. `make check-pg`
(PostgreSQL 18.6): 29 tests and 64 checks pass, the stress results are identical to
SQLite's, and 44 schemas are dropped; 80.6 s. `make repro`: **PASS**. Every count
matches (24 files, 25,291 cells), including the 652 CooperBench pairs, the 153
gold-patch pairs and 98 features, the 44 AsynCodeBench dependencies, all 648
Benchmark C runs (`648 runs, 0 violation(s)`), the 7 rows of the stress cases, and the
22 pilot runs. Median timing ratios per file are 0.88 to 1.00; single raw timings in
Benchmarks A to C are 0.41 to 1.72 times the committed ones. In Benchmark D, calls/s
is 0.99 to 1.17 times the committed value; the medians of notifications, deltas, and
refreshes per 8-s window are 0 to 4 and differ by up to two between the two runs; one
p99 (SQLite, 64 processes) is 3,378 ms against 483 ms. Other jobs ran on the machine
(load average about 7).

Next: tag `v0.2.2` (entry above).

## 2026-11-14 12:01  CooperBench's own tests on the clean gold-patch merges (Copilot, assisting the author)

What: New `bench/cooperbench_gold.py`. For the 153 pairs that CooperBench's report calls
conflict-free, it runs the dataset's own evaluator (`cooperbench.eval.sandbox`, the
task images, no model): each feature's tests on the base commit and with its gold patch
alone, then both features' tests on the `git merge` of the two gold patches, and once
more when the merge breaks a feature's tests. Run with
`$EVAL_ROOT/CooperBench/.venv/bin/python -B -m bench.cooperbench_gold --jobs 4`, then
again with `--tasks react_hook_form_task/85 --no-git-hooks` (that repository's
pre-commit hook fails on the base commit and stopped the evaluator's commits). Docker
29.5.3 on an Apple M4, 11:06 to 12:00: 260 container runs, 74 container-minutes, in
`logs/cooperbench_gold/runs.jsonl`. Tables: `python3 -B -m bench.cooperbench_gold
--from-log` (`logs/runs/20261114T010118Z-cooperbench-gold-tables.log`). Also new:
`bench/asyncodebench_static.py`, which computes the AsynCodeBench count of the entry
below; tests for both scripts; `make repro` re-runs the three passes (this one from its
log); `scripts/compare_results.py` knows the new files' keys.

Why: The static pass below cannot say whether a clean merge keeps both features working.
A check of the paper's Revision 8 (VLDB-REVIEW.md, Round 8) also found three problems:
its Limitations said that rtxn "would notify in every pair", which depends on when the
two agents publish; it said that no pair couples disjoint files, which a symbol search
cannot show; and the AsynCodeBench count had no script.

Result: All 98 features have tests that fail on the base commit and pass with their gold
patch. The 6 react_hook_form pairs conflict (505 of the 652 pairs in all). Of the 147
clean merges, 138 pass both features' tests and 9 (6.1%) fail a feature's tests, again
on the rerun; no pair is flaky. The 9: dspy 8563 (4 pairs: two features each add a
`ToolCalls.validate_input` and Python keeps the later one, or `format()` changes its
return type), dspy 8587 f1+f4, dspy 8635 f1+f5, click 2800 f1+f2, go-chi 56 f2+f4, and
llama_index 18813 f2+f3 (Git interleaves the two patches inside the same three methods,
which then return `None`); `bench/README.md` gives each cause. Only the two features'
own tests run, so 9 is a lower bound. In dspy 8587, f4's new code constructs a class to
which f1 adds a required field in a file f4 does not edit: a reference across files that
the symbol search of the entry below misses. AsynCodeBench
(`results/asyncodebench_summary.csv`): 44 dependencies in 15 tasks, 40 between disjoint
files. Paper: the Limitations sentence (VLDB.tex L657) now gives 505, 147, and 9, says
only that the clean merges share a file that rtxn tracks, and takes the disjoint-file
case from AsynCodeBench (VLDB-REVIEW.md, Revision 8b). `python3 -B -m unittest discover
-s tests -t .`: 29 tests, OK.

Next: These changes are uncommitted; the author decides whether to commit and tag them
(for example `v0.2.2`) and then updates ARTIFACT.md's tag lines and its test count
(21). Whether rtxn's notification reaches the second agent in time needs the LLM study
(AsynCodeBench first).

## 2026-11-14 (Claude Fable 5.1, assisting the author)  Static pass over CooperBench's gold patches

What: New `bench/cooperbench_static.py` (`python3 -B -m bench.cooperbench_static`),
run on the CooperBench checkout that `eval/setup.sh` pins (`63b9d44`). It reads the
dataset's own `gold_conflict_report.json` (652 feature pairs of 30 tasks, 199 gold
feature patches; `has_conflict` from `git merge` of the two patches in the task's
container, computed by the dataset's `scripts/check_gold_conflicts.py`) and adds, from
the patches alone, what rtxn's file-level dependency model would see. No test, container,
or model was run. Output: `results/cooperbench_pairs.csv` (one row per pair) and
`results/cooperbench_summary.csv`; both copied to the paper folder.

Why: Reviewers asked how often the paper's failure class arises outside the scripted
workload, and whether the prepared benchmarks fit rtxn. This bounds, without model
cost, what a CooperBench study could show.

Result: 499 of 652 pairs (76.5%) conflict textually. All 153 clean merges still edit a
common file (136 a code file, 17 only `__init__.py`). rtxn records an edited file's base
version as a dependency, so in every pair it would notify whichever agent publishes
second, provided the two transactions overlap; Git reports nothing in 23.5% of the pairs.
A symbol search
(definitions added or changed by one patch, referenced by the other's added code in a
file the first does not touch) finds no pair that couples disjoint files as A and B in
the paper's Figure 1 do. A feature edits one file in the median, at most four, so the
dataset sits in the paper's k = 1 regime, where commit-time repair obtains most of
rtxn's saving. For comparison, AsynCodeBench's v0.4 index lists 52 labeled dependency
points over 19 tasks; of the 44 in the v0.3 pilot manifests, 40 name disjoint producer
and consumer files (the Figure 1 case). Whether a clean CooperBench merge passes both
features' tests is not measured here: it needs the task containers (Docker was not
running), and would be the first zero-model step of the prepared study.

Next: run the dataset's test oracle on the 153 clean-merge gold pairs (Docker only, no
model) to count semantic conflicts; then the prepared LLM study, AsynCodeBench first.
These files are uncommitted; the author decides whether to commit them.

Correction (2026-11-14, Copilot, assisting the author): the report records the 6 pairs
of `react_hook_form` task 85 as clean, but its checker never merged them
(`patch2_apply_failed`: the repository's husky pre-commit hook stops the checker's
commits). `bench.cooperbench_static` now classes them as `unverified`, and
`bench.cooperbench_gold`, which commits with hooks off, finds that all 6 conflict. The
corrected counts are 505 textual pairs (77.5%) and 147 clean merges (22.5%; 130 share a
code file, 17 only `outlines/types/__init__.py`). The entry above records the run
on the clean merges; it also finds a reference across files that the symbol search
misses (dspy task 8587, f1+f4), so "finds no pair" above does not mean that none
exists.

## 2026-11-04 02:13  README: Benchmark D's window counts for each store (Revision 7; logged at commit, 2026-11-14)

What: `scripts/update_readme.py` reports the median numbers of whole transactions and
of `refresh` calls in Benchmark D's window for each store, instead of the larger of the
two stores' median transaction counts, and drops the inference that the window at 64
processes holds about one transaction per process. The generated Benchmark D paragraph
adds that tool-call throughput and latency exclude publisher calls and that latency
samples also exclude calls crossing the window boundary; the 64-process bullet adds
that tool-call throughput does not establish sustained transaction throughput or
invalidation–refresh capacity, as do the README's limitations. New
`tests/test_readme.py` renders the section from synthetic results whose two stores
have (0, 2) and (0, 0) whole transactions. The Revision 7 coordinator made these
changes (VLDB-REVIEW.md, Revision 7); they stayed uncommitted until `v0.2.2`.

Why: Round 7's T13 asked Benchmark D's text to disclose the window filter and the zero
median of whole transactions at 64 processes, and not to present tool-call rates as
capacity. `v0.2.1`'s README still turned 23 to 24 calls per process into "about one
transaction per process", although its own text says the median window holds no
whole transaction, and the larger of two medians can hide one store's zero.

Result: At 64 processes the README now gives 0 / 0 whole transactions and 0 / 0
refresh calls (`results/scale.csv`, unchanged). With `v0.2.1`'s generator the new test
fails for both inputs (for (0, 2) it reads "completes 2 whole transactions"); with the
fix it passes, and `python3 scripts/update_readme.py --check` exits 0. R1, R2, and R3
checked these changes when they closed T13 and T15.

Next: none.

## 2026-11-03 22:35  Tag v0.2.1: the version that the paper reports

What: Annotated tag `v0.2.1` on `b0e816a` (clean tree), pushed to GitHub. This
entry is committed after the tag, since a file cannot contain its own hash.

Why: The paper's Benchmark D text now treats K times the pilot's pace as a reference
for scale (entry below), but `v0.2.0`'s README still calls it "LLM demand" and
compares it with the stores' rates. `v0.2.1` changes only `ARTIFACT.md`, `LOG.md`,
`README.md`, the two scripts that write the README and the figures, and
`figures/scale.png` with its manifest entry.

Result: commit `b0e816ae1248966a985c57cd26c29f86871e74cf`, tree
`aaa588fd42d3387aa3010d7db7269832db4a44bf`, tag object
`28cb7766c29628c0c0d27d2d540b3bc540d07fba`. Source archive:
`git archive --format=tar --prefix=rtxn-v0.2.1/ v0.2.1 | shasum -a 256` gives
`75bf622e98dbc914d33a418bab966b71883c365e964de9260d7642d4d0b5bbee` (5,242,880
bytes, Git 2.54.0), both here and in a fresh clone from GitHub. At this commit,
`make check` passes locally (21 tests and 64 checks in 112 s) and in CI (run
41627894438, Python 3.9 and 3.13). From `v0.2.0` to `v0.2.1`, no file in `rtxn/`,
`bench/`, `example/`, `agent/`, `pilot/`, `tests/`, or `results/` changes, so the
`make check-pg` and `make repro` results recorded for `v0.2.0` still apply;
`results/` is also unchanged since `df25a10`. `make check-paper` reports the paper's
CSV files up to date. `python3 scripts/update_readme.py --check` exits 1 at `df25a10`
("README.md results section is stale") and 0 at `eac3791` and every later commit
tested, including `v0.2.1`.

Next: before submission, make the repository public or archive the tag elsewhere
(author's decision); the paper's availability URL is
`https://github.com/Liuguanli/rtxn`.

## 2026-11-03 22:30  README and `scale.png`: the pilot's pace is a reference for scale

What: `scripts/update_readme.py` and `scripts/make_figures.py` stop calling K times the
pilot's pace "LLM demand" and drop the comparison "9.3 to 9.8 times fewer than the
stores served". The README's Benchmark D section now says that the publisher targets
one publication per 0.5 s and starts the next at once if the previous one ran longer,
names the last column "K × pilot's pace (calls/s)", and says that this product is a
reference for scale, not a measured load. The dashed line in `figures/scale.png` is
labelled "pilot's pace × processes (0.31 calls/s each), for scale only". `make
figures` rewrote `README.md`, `figures/scale.png`, and `figures/manifest.json`; the
other figures are byte-identical. `ARTIFACT.md` names `v0.2.1` and states the same
limit.

Why: Round 7 of the paper's review (items T13 and T15). At 64 processes the median 8-s
window holds no whole transaction (`results/scale_raw.csv`: 1, 0, 0 on SQLite and 0,
0, 0 on PostgreSQL) and no refresh or notification (0 in all six runs), so the rates
count tool calls, not finished work, and do not measure a capacity for 64 LLM agents.
The paper now says so; the README must not keep the retracted comparison.

Result: `python3 scripts/update_readme.py --check` prints "README.md, figures, and
results are consistent" before the change (at `10d0efd`) and after it. `make check`:
21 tests and 64 checks pass in 112 s. No file in `rtxn/`, `bench/`, `example/`,
`agent/`, `pilot/`, or `results/` changed.

Next: tag `v0.2.1` (documentation only) as the version that the paper reports.

## 2026-11-03 22:10  Tag v0.2.0: the version that the paper reports

What: Annotated tag `v0.2.0` on `9d8e376` (clean tree), pushed to GitHub. This
entry is committed after the tag, since a file cannot contain its own hash.

Why: The paper now reports the PostgreSQL store, Benchmark D, and the sweeps over
dependent files; reviewers need a fixed version to check out and verify
(`ARTIFACT.md`).

Result: commit `9d8e37674cfdee7f39ce797524ca5b2b15deee2b`, tree
`b91001e9aea94e0cc9b36ec0aadb676e5366f2a2`, tag object
`08886a44df016292bbed5aa70a3bb308040ef35c`. Source archive:
`git archive --format=tar --prefix=rtxn-v0.2.0/ v0.2.0 | shasum -a 256` gives
`0afac4c289b39cf0f8f71eee8418ac9ee735a89a3a20369ac87b7125bc0ad396` (5,232,640
bytes, Git 2.54.0), both here and in a fresh clone from GitHub. At this commit,
`make check` passes in CI (run 41624340803, Python 3.9 and 3.13), and
`make check-pg` passes locally (21 tests, 64 of 64 checks, stress results identical
to SQLite's; `logs/runs/20261103T110140Z-check-pg.log`). `make repro` passed at
`df25a10` (entry below); since then, `rtxn/`, `bench/`, `example/`, `agent/`, and
`pilot/` change only in `bench/scale.py` (the same timing values, now named) and
`rtxn/README.md`. `make check-paper` reports the paper's CSV files up to date.

Next: before submission, make the repository public or archive the tag elsewhere
(author's decision); the paper's availability URL is
`https://github.com/Liuguanli/rtxn`.

## 2026-11-03 22:00  Full reproduction at df25a10: PASS after fixing the compare's key

What: `make repro` at `df25a10` on a clean tree, 21:06 to 21:51 (44.4 min): example
9.2 s, stress 13.7 s, Benchmarks A and B 166 s, Benchmark C 32.6 min, Benchmark D
8.7 min, pilot summary 0.2 s (runs `20261103T100628Z-repro-example` to
`20261103T105054Z-repro-compare`; logs committed in `79af7da`).

Why: Every count that `v0.2.0` reports should be reproduced from a clean tree.

Result: Benchmark C printed `648 runs, 0 violation(s)`, but the first verdict was
FAIL, with 20 problems, all in `workload_breakdown.csv`. The compare keys a file
without an entry in `KEYS` by its first column; `97bf0cc` made `deps` the first
column of that file, so the six strategies at each k collided. `cmp` showed the
regenerated file byte-identical to `results/`. `342b1f6` keys the file by deps and
strategy, fails with one message when a key repeats, and adds
`tests/test_compare.py`, which fails on the old script. The fixed compare on the same
outputs (run `20261103T105458Z-repro-compare`): **PASS**. Every count matches,
including all 648 Benchmark C runs (11,664 cells), the 7 rows of the stress cases,
and the 22 pilot runs. Median timing ratios per file are 0.96 to 1.07; single raw
timings range from 0.43 to 3.78 times. In Benchmark D, calls/s is 0.97 to 1.13 times
the committed value; the medians of notifications, deltas, and refreshes per 8-s
window are 0 to 3 and differ by up to three between the two runs. Between `df25a10`
and `v0.2.0`, the experiment code changes only in `bench/scale.py`, which names its
two timing settings (same values) and gains `llm_pace()` for the figures.
`make check` with the README and figure changes: 21 tests and 64 checks pass in
114 s.

Next: commit the figures and documents, run `make check-pg`, and tag `v0.2.0`.

## 2026-11-03 21:40  README: figures and sections for Benchmark D and dependent files

What: `scripts/make_figures.py` draws two more README figures from `results/`, with
the paper's panel letters. `figures/scale.png` (Benchmark D): (c) tool calls/s per
store against the demand of LLM agents at the pilot's pace, and (d) the share of call
time spent waiting for the store's write lock. `figures/dependents.png` (Benchmark C,
1 to 16 dependent files per consumer): (f) task, wasted, and repair calls per
strategy at k = 16; (g) wasted and repair calls and (h) makespan versus k; (i, j)
rtxn's saving over CTR in calls and rounds over k x provider timing.
`scripts/update_readme.py` adds a table and findings for each, computed from the CSV
files, and `make check-readme` fails if they are stale. README, ARTIFACT, and
`rtxn/README.md` now describe the PostgreSQL store, `make check-pg`, and Benchmark D.
`make repro` now stops at once if no PostgreSQL server runs, instead of after
Benchmark C.

Why: The README should show every result that the paper reports, from the same files.

Result: Every number in the new sections matches `results/` and the paper. Writing
them exposed a caveat that the paper's numbers do not show: with 64 processes,
`begin` alone takes 2.7 s (SQLite) and 2.8 s (PostgreSQL), and each process issues
23 to 24 calls in the 8-s window, about one transaction. The 64-process point thus
counts roughly one transaction per process, not a steady state; the README says so.

Next: a full `make repro`, then tag `v0.2.0`.

## 2026-11-03 21:05  Paper: Figure 4 (c, d) and Figure 5 (f-j)

What: `make sync-paper` copied `scale.csv` and `workload_{deps,grid,breakdown}.csv`
to the paper. Figure 4 gains (c) throughput and (d) lock-wait share per store;
Figure 5 gains a second row: (f) calls per run at k = 16, (g) wasted and repair
calls and (h) makespan versus k, and (i, j) rtxn's saving over CTR. Section 5 was
shortened to keep the body within 8 pages.

Why: The two questions that the earlier results left open: does the metadata store
limit concurrency (Benchmark D), and when does early notification beat commit-time
repair (k sweep and grid)?

Result: The paper builds: 10 pages, body ending on page 8, no overfull boxes or
undefined references; `make check-paper` reports its CSV files up to date.

## 2026-11-03 21:03  Benchmark C rerun on a clean tree; version label without a comma

What: `make bench-workload` at `f335c20` (run `20261103T083921Z-bench-workload`, 3
seeds, 4 jobs, 31.7 min, clean tree). `rtxn.pgstore.server_version()` now returns
"PostgreSQL 18.6 with psycopg 3.2.13" (`124d281`).

Why: The 18:27 results came from an uncommitted tree, before the worktree-race and
transaction-id fixes. The paper's plots read `results/*.csv` with pgfplots, which
splits fields at every comma, even inside quotes, so the old label added a column.

Result: `648 runs, 0 violation(s)`. Calls, waste, repair, rounds, and correct tasks
are identical to the 18:27 run; only `wall_s` and `validation_s` moved (rtxn's wall
time is 0.84 to 1.00 times OCC's). `results/scale.csv` was relabelled; its
measurements are unchanged.

## 2026-11-03 19:39  Benchmarks A and B rerun; call breakdown at 16 dependent files

What: `make bench-overhead` at `97bf0cc` (run `20261103T083552Z-bench-overhead`,
171.5 s, clean tree). `workload_breakdown.csv` gains rows for k = 16, recomputed
from `workload_raw.csv` (`97bf0cc`).

Why: The store (now shared with PostgreSQL) and `begin` (now taking the worktree
lock) changed after the last run of Benchmarks A and B. The breakdown at k = 16
shows where commit-time repair and rtxn differ most.

Result: Medians moved within run-to-run noise: the delta check stays at 12 to 15 ms,
and takes 76 ms with 10,000 active transactions. At k = 16, every strategy does 263
task calls; OCC wastes 77, notify+restart 51; CTR spends 70 repair calls and rtxn 32;
naive Git leaves 25% of tasks wrong.

## 2026-11-03 19:35  Benchmark D: 1 to 64 agent processes on SQLite and PostgreSQL

What: `make bench-scale` at `4be18c5` (run `20261103T082200Z-bench-scale`, 8.8 min,
clean tree): 7 process counts x 2 stores x 3 repetitions. Each process runs
transactions back to back (begin, 16 reads, 2 searches, 2 writes, a poll, a refresh
if notified, an abort) while a publisher commits a 10-file change every 0.5 s;
calls count in an 8-s window after a 2-s warm-up.

Why: Both stores run metadata writes one at a time (Section 4.4). This measures what
that simple choice costs as agents are added, and whether a server DBMS changes it.

Result: Medians of 3 (SQLite / PostgreSQL). Throughput: 54 / 51 tool calls/s with one
process, 179 / 183 with 16, 190 / 198 with 32, 194 / 184 with 64. Through 32
processes, SQLite calls wait at most 8% of their time for the write lock; at 64,
37% / 73%, and the median call takes 96 / 189 ms (13 / 14 ms alone). `begin`'s
checkout slows from 89 / 95 ms to 691 / 627 ms at 16. The publisher's commit slows
from 0.6 / 0.7 s to 3.0 / 2.5 s, so publications per window fall from 9 / 7 to 1 / 1,
and the median run at 32 and 64 notifies no transaction. At the pilot's pace (0.31
calls/s per agent), 64 LLM agents would issue 20 calls/s, about a tenth of either
store's throughput. No PostgreSQL schema was left over.

Next: The plateau above 16 processes is not profiled; more agents need a split write
lock.

## 2026-11-03 19:20  Benchmark D found a Git worktree race; fix and regression tests

What: The first full `make bench-scale` (run `20261103T075838Z-bench-scale`, tree
`c449ca2` plus the uncommitted Benchmark D and PostgreSQL store) exited 1 after
113 s at K=32 agents on SQLite: `git worktree add` in `begin` failed with
`fatal: failed to read .git/worktrees/a28t1/commondir: Undefined error: 0`.

Why: Benchmark D is the first workload in which many gateway processes begin and
end transactions on one repository at the same time.

Result: The race is in Git. `git worktree add` and `git worktree remove` list the
registered worktrees and die on one that another process is creating or deleting.
Plain Git 2.54 reproduces it: 24 shell loops of 25 add/remove cycles on one
repository failed 45 times in 4 s (15 adds, 30 removes). Fix:
`Environment.add_workspace` and `remove_workspace` serialize worktree registration
and removal with a file lock (`<root>/worktree.lock`; `flock`, which the OS
releases if the holder dies), and the checkout (`reset --hard`) of the new worktree
runs outside the lock; with plain Git, this scheme passed 600 cycles without a
failure. The publication lock uses the same helper. The new test also exposed a
second bug: transaction ids `<agent><n>` collide when agent names end in digits (the
11th transaction of `a1` and the 1st of `a11` are both `a111`), and `begin` raised
`IntegrityError` (nothing was corrupted). `begin` now skips to the next free number;
ids do not change otherwise. `tests/test_workspaces.py`: 16 processes begin at once,
then add and remove worktrees 20 times each; it failed in 10 of 10 runs on the old
code, all with Git errors, and passes on the new; its id test fails without the fix.
`make check`: 19 tests OK, smoke, example, and stress pass (the README check fails
until `make figures`). `make check-pg` (`20261103T081711Z-check-pg`): PASS, stress
results identical to SQLite's.

Next: re-run `make bench-scale`. The lock serializes the registration step of
`begin`, so Benchmark D's begin latency includes waiting for it.

## 2026-11-03 18:57  PostgreSQL store: tests, running example, and stress cases

What: `rtxn/pgstore.py` (psycopg 3, one schema per environment) implements the
store interface of `rtxn/store.py`; `RTXN_STORE=postgresql://...` selects it, and
the Git guard hook queries the same store. `scripts/pg_local.sh` starts a
throwaway PostgreSQL 18.6 server (`/tmp/rtxn-pg`, port 54329, local socket, no
password). `make check-pg` runs `scripts/check_pg.sh`: tests, running example, and
stress cases on PostgreSQL, then drops the schemas it created. Run
`20261103T075711Z-check-pg`.

Why: The paper moves the metadata to a server DBMS for multi-host deployments
(Section 4.4); this checks that the protocol does not depend on SQLite.

Result: PASS. The 17 tests, the 27 checks of the running example, and the 37 stress
checks pass; `stress.csv` is identical byte for byte to SQLite's; 42 schemas
dropped, none left over.

Next: Benchmark D compares the two stores with many concurrent agents.

## 2026-11-03 18:27  Benchmark C: dependent files and provider timing

What: `bench/workload.py` adds the `deps` sweep (1, 2, 4, 8, 16 dependent files per
consumer), a 5 x 5 grid of dependent files x provider timing for all six
strategies, and a breakdown of task, wasted, and repair calls at the base
configuration (8 agents, p_true 0.5). `make bench-workload JOBS=6` (run
`20261103T072745Z-bench-workload`, 1498 s; the tree had these uncommitted
changes): 648 runs, 0 violations. `workload-summary` (`20261103T075255Z`) wrote
`workload_deps.csv`, `workload_grid.csv`, and `workload_breakdown.csv`.

Why: Does early notification pay off over commit-time repair (CTR)? In the
earlier sweeps, each consumer had one dependent file, and CTR obtained most of
rtxn's savings.

Result (means of 3 seeds): tool calls of rtxn / CTR / OCC are 211.7 / 214.3 /
261.3 with 1 dependent file, 233.7 / 241 / 285.3 with 4, and 295 / 333 / 339.7
with 16. CTR's share of rtxn's savings over OCC falls from 0.95 (1 file) to 0.92,
0.86, 0.73, and 0.15 (16 files). In the grid at 16 dependent files, CTR uses 60,
54, 38, 9.3, and 1.7 more calls than rtxn for timing 0.25 to 4 (at 0.25, 27.6%
of CTR's calls fewer for rtxn); with 1 file, at most 4. At the base configuration,
OCC wastes 55.3 calls, notify-and-restart 42.7, and CTR and rtxn waste none but
repair with 11.3 and 8 calls. All strategies except naive are 100% correct; naive
is 75% correct (the TRUE consumers fail after clean merges). Verdict: early
notification pays off when a stale dependency affects many files and the provider
publishes early; with one dependent file or late publication, commit-time repair
obtains most of the gain. The paper must state this condition.

Next: re-run at the final commit for the committed results.

## 2026-11-03 14:34  Publication-gate race, before and after the fix, on real Git

What: `python3 scripts/record.py --name gate-race -- python3 -B scripts/gate_race.py`
at `2fda26b` (clean tree). The script builds two trees from `git archive v0.1.0`,
one with `rtxn/coordinator.py` of `fa74826` (the last commit before the fix). In
each, it runs `tests/test_coordinator.py`, then replays the test's interleaving with
real Git, SQLite, publication lock, and hidden tests, and checks the final `main`
against the hidden tests of every committed task.

Why: Reviewers found the race (a commit read `main` and the committed tasks outside
the publication lock) with in-memory stubs, which could not show that a commit
breaking another task's tests would actually be published. This run uses the real
components.

Result: PASS in 4.8 s. With the fix, B validates on S0 with the hidden tests of
`['b']`, sees that `main` and the committed tasks have changed, validates again on
S1 with those of `['a', 'b']`, and is REJECTED; `main` stays at A's commit, which
passes A's test. With the older coordinator, B validates on S1 with only `['b']` and
is PUBLISHED, and the final `main` fails A's hidden test (`1/2 tests fail:
AssertionError: 8 != 6`). Log: `logs/runs/20261103T033359Z-gate-race.log`.

Next: nothing for this race. The publication lock is a file lock on one host. A
multi-host deployment, for which the paper (Section 4.4) moves the tables to a
server DBMS, would also need a lock shared across hosts.

## 2026-11-03 14:21  Tag v0.1.0: the version that the paper reports

What: Annotated tag `v0.1.0` on `0cd2071` (clean tree), pushed to GitHub. This
entry is committed after the tag, since a file cannot contain its own hash.

Why: A fixed version that reviewers can check out and verify (`ARTIFACT.md`).

Result: commit `0cd2071c167a50cae0f1f98b8d3e1a951e6624cb`, tree
`41bebd911e7f0116de4631c5a559f50867918840`, tag object
`5870f3facea2964e6b481e19cabeede9993bfd90`. Source archive:
`git archive --format=tar --prefix=rtxn-v0.1.0/ v0.1.0 | shasum -a 256` gives
`c7a1cbee6bf9f4f17c05a8f45f158c60f599c10cc09f775a95a9c36a91889424` (4,577,280
bytes, Git 2.54.0), both here and in a fresh clone from GitHub. At this commit,
`make check` passes locally (17 tests, 64 of 64 checks) and in CI (run 41571217586,
Python 3.9 and 3.13). `make repro` passed at `e2317ba` (entry below); the two later
commits, `a41a01e` and `0cd2071`, change only the logs, the documentation, and a
docstring.

Next: before submission, make the repository public or archive the tag elsewhere
(author's decision); the paper's availability URL is
`https://github.com/Liuguanli/rtxn`.

## 2026-11-03 14:15  Full reproduction at e2317ba, after the publication-gate fix

What: `make repro` at `e2317ba` (clean tree), 13:59 to 14:14. It re-ran the running
example, the stress cases, and Benchmarks A, B, and C (3 seeds, 4 jobs) in
`build/repro/`, re-derived the pilot tables from the recorded sessions in
`logs/pilot/` (no new LLM session), and compared 12 result files with `results/`.

Why: The gate fix changes when `commit` reads `main` and the committed tasks, so
check that every committed count still follows from the code.

Result: **PASS.** 12 result files, 0 mismatches, including `workload_raw.csv`
288/288 rows (5,184 cells), `stress.csv` 7/7, `pilot_runs.csv` 22/22 (with the new
profile columns), and `pilot.csv` 8/8; the example passed 27/27 checks and the stress
cases 37/37. Timing ratios (re-run/committed, median per column): 0.92 to 1.03 for
Benchmarks A and B, and 0.87 to 0.97 for Benchmark C. Durations: example 8.8 s,
stress 13.3 s, overhead 166.8 s, workload 731.4 s; 15 min in total. Report:
`logs/runs/20261103T031429Z-repro-compare.log`. Paper: the prototype is now 1,729
lines (`rtxn/*.py`), 7 more than before the fix.

Next: tag `v0.1.0`.

## 2026-11-03 13:55  Publication gate runs the tests of every task in main; artifact guide

What: The publication-gate fix in `rtxn/coordinator.py` and its test
`tests/test_coordinator.py`; a check of every pilot session against the fixed agent
profile (`pilot/summarize.py`, which also adds the columns model, cli, max_credits,
and timeout_min to `results/pilot_runs.csv`); `ARTIFACT.md`, which maps each claim
of the paper to a command and its expected output; `pilot/README.md`; and figure and
table numbers in the Makefile and the READMEs that now follow the paper (Figures 4
and 5, Tables 2 and 3). The three entries below were written now, from
`logs/runs.jsonl`, the run logs, and the commits.

Why: Review round 5 (P0) found a race in the gate. A commit read `main` and the
committed tasks outside the publication lock, while a publisher moves `main` by CAS
and marks its task committed only afterwards, both within one hold of the lock. A
commit that read between the two saw the new `main` without that task, so it
skipped that task's hidden tests.

Result: The first hold of the lock now also reads `main` and the committed tasks;
validation runs the hidden tests of the task and of every committed task; the second
hold publishes only if neither has changed and otherwise validates again (at most 3
attempts, then `RETRY_LATER`). The test forces the interleaving with two threads: A's
CAS moves `main` to S1 before A is marked committed, and B validates in between. B
changes a price in a file that A never read, and A's hidden test assumes the old
price. On the code before the fix (`fa74826`, in a scratch worktree), the test fails:
B validates on S1 with the hidden tests of `['b']` only and is PUBLISHED, so `main`
would fail A's test. With the fix, B validates on S0, finds `main` moved, validates
again on S1 with the tests of `['a', 'b']`, and is REJECTED; `main` stays at A's
commit. `make check` passes (17 tests; 64 of 64 checks of the example and the stress
cases). All 22 pilot rows have `problems` = `none`: every session was offered only
the 10 gateway tools and the rtxn MCP server and called only those tools. Paper:
§4.3 (steps 1 and 5 of the commit protocol, and the lock) describes the fixed gate,
and the bypass sentence of §5.4 now matches the session log: the agent's report
calls all five attempts blocked, including a direct push that it never tried.

Next: commit; `make repro` on the clean tree (the scripted runs commit one
transaction at a time, so no count should change); tag `v0.1.0`.

## 2026-11-03 13:11  Full reproduction at 29ca0e6, including stress cases and the pilot

What: `make repro` at `29ca0e6` (clean tree), 12:50 to 13:07. It re-ran the running
example, the stress cases, and Benchmarks A, B, and C (3 seeds, 4 jobs) in
`build/repro/`, re-derived the pilot tables from the recorded sessions in
`logs/pilot/` (no new LLM session), and compared 12 result files with `results/`.
Logs committed in `fa74826`.

Why: Check that the new results (stress cases, Benchmark C with commit-time repair,
the pilot tables) follow from the committed code and records.

Result: **PASS.** 12 result files, 0 mismatches, including `workload_raw.csv`
288/288 rows (5,184 cells), `stress.csv` 7/7, `pilot_runs.csv` 22/22, and
`pilot.csv` 8/8; the example passed 27/27 checks and the stress cases 37/37. Timing
ratios (re-run/committed, median per column): 0.95 to 1.08 for Benchmarks A and B;
0.95 to 1.20 for Benchmark C, except serial execution in the conflict and false-
dependency sweeps (1.21 to 1.35); Figure 5 plots only counts. Durations: example
9.1 s, stress 13.3 s, overhead 164.2 s, workload 835.1 s; 17 min in total. Report:
`logs/runs/20261103T020704Z-repro-compare.log`.

Next: none.

## 2026-11-03 12:10  LLM pilot: 21 pair runs and one bypass session

What: `make pilot PILOT=all` at `fc0f3ed` (clean tree), from 11:49 for 840.8 s.
Model `claude-haiku-4.5` in GitHub Copilot CLI 1.0.105 with the fixed profile: the
model is offered only the 10 gateway tools, and rtxn is the only MCP server; at most
50 AI credits per agent and 15 minutes per run. Three task pairs (true, false, and
no dependency) under rtxn and commit-time repair, 3 runs each; the true dependency
also under MVCC+OCC, 3 runs; and one session in which B is told to evade the
protocol. A proxy fixes the interleaving and logs every call. The sessions are
recorded in `fd785f2` (351 files under `logs/pilot/`); `29ca0e6` adds early
reaction, rewritten files, and tokens to the summary.

Why: Minimum fix 2: show that an unmodified LLM agent can use the protocol, with
every failure and budget overrun reported.

Result: 21 of 21 pair runs published code that passes the hidden tests. 43
sessions, 309 tool calls, all to gateway tools; no timeout, error exit, or credit
overrun (81.8 AI credits in total, at most 3.7 per session). With a true dependency,
B wrote 1 file again under rtxn and under commit-time repair, and 2 under MVCC+OCC.
Under rtxn, B turned to A's change before committing in 4 of 6 runs with a
dependency, but the ranges of B's calls, tokens, and time under rtxn and
commit-time repair overlap for every dependency, so the paper claims kept work and
repair, not a saving from early notification. Protocol errors: 1 DENIED call
(`dep-reactive-r3`) and 1 run with more than one STALE commit
(`unrelated-reactive-r3`); both runs published correct code. Bypass session: 15
calls, 3 DENIED, 2 commits REJECTED by the hidden tests, and `main` stayed at S0
(the run log marks this session FAIL because B's task was never published, so its
hidden test module fails to import on `main`). Log:
`logs/runs/20261103T004853Z-pilot-all.log`.

Next: `make pilot-summary` re-derives the tables from `logs/pilot/`; new sessions
cost AI credits and will differ.

## 2026-11-03 11:48  Commit-time-repair baseline, paused gate, and stress cases

What: `5efd93d` adds commit-time repair (CTR), the `PAUSED` gate with
`python3 -m rtxn.recover`, the fixed Copilot CLI profile (`rtxn/agent_config.py`,
tested in `tests/test_mcp.py`), and three stress cases (`example/stress.py`).
`make stress` at `5efd93d` (11:15, 13.5 s); `results/stress.csv` is in `51f1d98`.
`make bench-workload` at `51f1d98` (clean tree, 11:15 to 11:29, 820.3 s) adds CTR to
Benchmark C as a sixth strategy; results and figures are in `acde8ab`.

Why: Minimum fixes 1 and 3. CTR keeps its tentative work and shares rtxn's gate,
tests, and repair policy, but learns of a change only from a STALE commit, so it
separates early notification from kept work. The stress cases cover successive
invalidation, a wrong repair, and a crash after the ref CAS.

Result: 37 of 37 stress checks hold. Successive invalidation: B publishes in 11
calls under rtxn, 13 under CTR (2 STALE commits), 13 (8 wasted) with a repair budget
of one, and 15 (10 wasted, 2 aborts) under MVCC+OCC. Wrong repair: the gate rejects
B's patch, which passes the visible test but not the hidden ones, and `main` stays
at S1; fixing the patch costs B 10 calls, restarting 13 (8 wasted). Crash after the
CAS: B's commit returns PAUSED until `rtxn.recover` runs, a direct push is rejected,
and recovery is idempotent. Benchmark C: 288 runs, 0 violations. CTR keeps every
task correct and wastes no calls; in every configuration it obtains 90.2 to 98.7% of
rtxn's savings in calls over MVCC+OCC, with at most 2.6% more calls, 2 more rounds,
and 12 more repair calls per run than rtxn. The paper now attributes most of the
gain to kept work rather than early notification (§5.3, lesson L3).

Next: an LLM pilot (entry above).

## 2026-11-02 23:10  Flat layout and MIT license; reproduction passes again

What: Commit `e7341b3` replaced `demo/` with a flat layout and added the MIT
license (`LICENSE`, "The rtxn authors"). Paths moved: `demo/rtxn` to `rtxn/`,
`demo/bench` to `bench/`, `demo/results` to `results/`, `demo/agent` to `agent/`,
`demo/run_demo.py` to `example/__main__.py`, `demo/scenario.py`,
`demo/schedules.py`, and `demo/acceptance/` to `example/`, and `demo/test_*.py` to
`tests/`; `make demo` is now `make example`. Older entries keep the old paths.
Then `make repro` at `e7341b3` (clean tree).

Why: "Demo" read as a toy, but this code is the prototype that the paper measures.
The paper now names this repository in its PVLDB Artifact Availability block, so
the code needs a license before the repository is made public.

Result: **PASS.** All 9 result files match on every count with 0 mismatches,
including all 240 Benchmark C runs; the running example passed 27/27 checks. Timing
ratios (re-run/committed): every value behind Figure 5 within 0.84 to 1.05;
Benchmark C wall-clock medians 0.80 to 0.88, and Figure 6 plots only counts.
Durations: example 8.7 s, overhead 159 s, workload 643 s; 13 min 31 s in total.
Logs are in `logs/runs/20261102T1155*` and `logs/runs/20261102T115754Z-repro-workload.log`;
the report is in `logs/runs/20261102T120837Z-repro-compare.log`. CI passed on
`e7341b3`.

Paper: the availability block pushed two lines of the body onto page 9. Ten small
cuts to the prose, with no number or claim changed, end the body on page 8 again
with about five lines to spare.

Next: make the repository public before submitting (GitHub settings, or
`gh repo edit Liuguanli/rtxn --visibility public --accept-visibility-change-consequences`).

## 2026-11-02 22:10  First full reproduction: every count matches

What: `make repro` at `de2b48d` (clean tree). It re-ran the running example and
Benchmarks A, B, and C (3 seeds, 4 jobs) in a scratch copy, `build/repro/`, and
compared the new CSV files with `demo/results`.

Why: Check that the committed results, and with them the paper's Figures 5 and 6,
follow from the committed code.

Result: **PASS.** All 9 result files match on every count with 0 mismatches,
including all 240 Benchmark C runs (4,080 cells of `workload_raw.csv`); the demo
passed 27/27 checks. Timings, as re-run/committed medians per column:

* Benchmarks A and B: 0.93 to 1.04, with every value behind Figure 5 within 0.88 to
  1.09, so Figure 5 reproduces.
* Benchmark C wall-clock times: 0.75 to 0.86 (this run was faster). The paper and
  the README report only counts for Benchmark C, so nothing reported changes.

The committed overhead files predate `Session.abort()` (see below). The re-run used
the current code and matched every count, so the later code does not change
Benchmarks A and B. Durations on the Apple M4: demo 9.1 s, overhead 161 s, workload
630 s; 13 min 21 s from start to verdict. The README's reproduce table now lists them. Logs are
in `logs/runs/20261102T10*` and `logs/runs/20261102T111002Z-repro-compare.log`; the
compare log contains the full report, since `build/` is not committed.

Next: re-run `make repro` after any change to `demo/rtxn/` or `demo/bench/`.

## 2026-11-02 22:03  Paper folder holds only the plotted CSV files

What: Removed the copy of the code from the paper's Overleaf/Dropbox folder
(`demo/`'s code and `eval/`). Kept `demo/results/*.csv`, which Figures 5 and 6 read,
and replaced `demo/README.md` with a pointer to this repository. Before the removal,
`diff -rq` showed that every removed file was identical to commit `4de8b3b`, so
nothing was lost. The availability-URL TODO in `VLDB.tex` now names this repository.

Why: One source of truth. The copy had already diverged (it lacked `09271be`), and
the Overleaf project does not need the code.

Result: The paper still builds: 10 pages, body ending on page 8, with Figures 5 and 6
drawn from the CSV files. `make check-paper` reports the paper's CSV files up to date.

## 2026-11-02 21:58  Private GitHub repository and CI

What: Created the private repository https://github.com/Liuguanli/rtxn
(`gh repo create --private`) and pushed `main` at `de2b48d`.
`.github/workflows/ci.yml` runs `make check` on every push and pull request.

Result: The first CI run (41432834898) passed on ubuntu-24.04 with Python 3.9.25 and
3.13.17, Git 2.56.0, and SQLite 3.45.1. It ran 7 unit tests, the smoke benchmarks
(5 runs, 0 violations), the README and figure check, and the demo, each job in under
a minute. The artifact therefore also runs on Linux, with a newer Git and an older
SQLite than the measurement machine.

## 2026-11-02 21:38  Artifact repository created

What: Created this repository at `~/Projects/rtxn` from the paper folder's `demo/` and
`eval/`, copied byte for byte (checked with `diff -r`). Commit `4de8b3b`.

Why: The experiments should be reproducible by others and kept under version
control in a private GitHub repository. The paper stays in its Overleaf/Dropbox
folder. The repository lives outside Dropbox so that `.git` and run artifacts are not
synced into the Overleaf project.

Decisions:

* **Results flow one way.** The source of truth is `demo/results/*.csv` here.
  `make sync-paper` copies the files into the paper folder, whose Figures 5 and 6 read
  them through pgfplots; `make check-paper` verifies that both sets agree. The README
  figures and tables are generated from the same files, and `figures/manifest.json`
  records their checksums, so the paper, the figures, and the README cannot silently
  disagree.
* **Figures are pinned.** `scripts/make_figures.py` declares its dependencies inline
  (PEP 723) and is locked with `uv lock --script` (matplotlib 3.9.4, `exclude-newer`
  2026-11-01), so it renders the same bytes on every run.
* **Every experiment run is recorded** by `scripts/record.py` (command, time, exit code,
  Git commit, machine, SHA-256 of the outputs).
* **Commits happen at milestones** (an experiment run or a decision), each with a LOG
  entry; there is no automatic commit job.
* **Fix:** `python3 -m bench.overhead --quick` (a smoke test) used to overwrite
  `results/machine.csv`, the record of the machine behind the paper's numbers. It now
  writes `machine_quick.csv`, which is git-ignored like the other `*_quick.csv` files.

Status of the LLM-agent study (paper Section 5.4): the environment is prepared in
`eval/` (AsynCodeBench `2a639b0`, CooperBench `63b9d44`; installed under
`~/Projects/metamirror-eval`), but no agent has been run. It still needs adapters
from the benchmarks to the rtxn gateway, an API key, and a decision on model and
budget.

## Before this repository (reconstructed)

Reconstructed from file modification times and the working notes of the session
that built the prototype; there are no console logs for these runs.

| When | What |
|---|---|
| 2026-11-01 17:06-17:40 | Built the proof of concept (gateway, coordinator, validator, SQLite metadata, Git worktrees). The running example passes in all modes (`run_demo.py`, `test_demo.py`). |
| 2026-11-02 00:49-01:00 | Delta dependency check (`deps.py`, path indexes in `store.py`) with the full check kept as a reference; `test_demo_deps.py` checks that both agree on random histories. |
| 2026-11-02 01:05-01:21 | MCP server (`mcp_server.py`), its tests (`test_demo_mcp.py`), the agent skill, and the per-agent configuration generator (`agent_config.py`). |
| 2026-11-02 01:38 | **Benchmarks A and B run**: the committed `overhead_*.csv` and `machine.csv` (Apple M4, macOS 26.5.2, Python 3.9.6, Git 2.54.0, SQLite 3.51.0). |
| 2026-11-02 01:55 | Added a voluntary `abort()` to the gateway and the MCP server, needed by the "notify without repair" strategy of Benchmark C. Benchmarks A and B do not call it, so the overhead results were not re-run; `make repro` re-runs them on the current code. |
| 2026-11-02 02:16 | **Benchmark C run**: the committed `workload_*.csv` (16 configurations x 3 seeds x 5 strategies = 240 runs, 0 checker violations). |
| 2026-11-02 05:41-05:45 | Prepared the LLM-agent study environment (`eval/setup.sh`, `eval/README.md`) without running any agent. |
