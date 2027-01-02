# When a correct client loses its upstream API

`absolute_uri` calls `iri_to_uri` in a different file. A renames the export
to `iri_to_uri_v2` while B holds a correct draft for the old API. Git can
merge both edits without a text conflict, but the import fails. In the four
Opus sessions for this task, every method publishes the **same** corrected
client (SHA-256 prefix `5d1d45052778`). The difference is when B learns about
the rename.

This is a controlled adaptation of the [STALE-bench real-derived tier](https://github.com/illinoisdata/STALE-bench/blob/f7bc831e4eff08b9652acd893553824636ae3985/results/realstale_batch.jsonl),
not an official run, a sample of naturally broken PRs or a replacement for
[AsynCodeBench](../asyn-live/). The [upstream corrected natural-pair study](https://github.com/illinoisdata/STALE-bench/blob/f7bc831e4eff08b9652acd893553824636ae3985/README.md)
reports no both-solved-and-break case. This pilot asks what happens **given**
an invalidated dependency, not how often it occurs.

## Live repair: one paid consumer per trial

The harness records B's read of `provider.py` and stages the same old
`client.py` for each gate. Scripted A publishes a breaking change to
`provider.py`. Only then does a fresh Copilot session resume B's private
draft. A consumes no model tokens. This is not a race between two live models.
All gates get the same smoke test on the integrated candidate. A separate
upstream assertion uses different arguments and checks that the client calls
the current public helper. A correct delivery requires publication, a change
only to `client.py` and a passing held-out check.

| Model | Gate | Correct on first stop | Correct at exit | Tokens, thousands | Session time, s |
|---|---|---:|---:|---:|---:|
| Opus 5.6 | MQ | 0/12 | 12/12 | 86.7 [83.7, 102.8] | 31.65 [30.92, 32.17] |
| Opus 5.6 | OCC | 0/12 | 12/12 | 86.6 [84.3, 102.4] | 31.82 [30.99, 33.30] |
| Opus 5.6 | CTR | 0/12 | 12/12 | 71.0 [68.3, 102.6] | 29.35 [27.45, 30.86] |
| Opus 5.6 | rtxn | 12/12 | 12/12 | 52.6 [52.1, 53.7] | 22.75 [21.36, 24.18] |
| GPT-6.3 Astra | MQ | 0/12 | 12/12 | 76.7 [73.7, 79.5] | 31.43 [30.69, 34.15] |
| GPT-6.3 Astra | OCC | 0/12 | 12/12 | 76.8 [74.4, 77.4] | 34.45 [32.74, 35.37] |
| GPT-6.3 Astra | CTR | 0/12 | 12/12 | 72.5 [68.0, 77.4] | 32.35 [31.85, 34.81] |
| GPT-6.3 Astra | rtxn | 12/12 | 12/12 | 41.8 [41.6, 42.0] | 21.28 [20.52, 22.46] |

Values are medians [inclusive Q1, Q3] over all 12 tasks per cell. Lower
token and time costs are better. Tokens count CLI input plus output, without
adding cache counters again. Time covers the B process from launch to exit,
including hooks and repairs, not setup, A or independent grading. The four
gates run concurrently per model and task. Summed session times are not
elapsed campaign time. The 96 sessions cost **1,062.97516 AI credits**.

* MQ merges upstream into the branch. The smoke test rejects the first
  candidate in 24/24 sessions. After repair, the second stop merges it.
* OCC aborts the old transaction. B recreates the draft in the same session.
  CTR instead refreshes the draft after the first `STALE` decision.
* `rtxn` has a pending notice at resumption and refreshes after a tool call
  before the first stop in 24/24. The measurement includes the session-start
  warning and the post-tool refresh, not an isolated effect of either hook.

Relative to CTR, `rtxn` uses 25.9% and 42.3% fewer median tokens and takes
22.5% and 34.2% less median time on Opus and Astra, respectively. These are
ratios of medians. On each of the 24 matched task/model pairs, `rtxn` uses
fewer tokens and takes less time than each baseline. There is **no difference
in final test success**. One session per task/model/gate cannot establish
run-to-run variability or a speedup on arbitrary coding work.

[96 receipts and hook decisions](trials.jsonl) · [8 cells](cells.csv) ·
[54 distinct generated clients keyed by SHA-256](clients.json) ·
[Checksums](sha256.json). The records contain tool names, not arguments,
transcripts, private worktrees or upstream module bodies.

## Controlled replay: detection is not repair

The [36 screens](screen.jsonl) use 12 actual Django helper modules at
the [pinned base commits](https://github.com/illinoisdata/STALE-bench/blob/f7bc831e4eff08b9652acd893553824636ae3985/instances/django.jsonl).
The public tier supplies task descriptions and assertions. We reconstruct
the API changes in a facade over the unmodified helper: rename the export,
require a `strict` keyword, or wrap the return value in an object with
`.value`. The control changes the same file without breaking the old caller.
For every case, the original client passes on the old and compatible APIs,
fails on the breaking one, and a reference adaptation passes on the new API.
Both the smoke test and independent scoring input satisfy this screen.

The [1,440 observations](offline.jsonl) cross 36 cases, five gates, two
publication orders, breaking versus compatible edits and syntax-only
versus covering tests. These are **not 1,440 tasks**. The replay never
repairs the draft. A rejected update is not delivery. A warning is not a fix.

| Condition | MQ | OCC | CTR | CTR + pins | rtxn |
|---|---:|---:|---:|---:|---:|
| A first, breaking, syntax only: broken clients admitted | 36 | 0 | 0 | 0 | 0 |
| A first, breaking, covering test: broken clients admitted | 0 | 0 | 0 | 0 | 0 |
| A first, breaking, either test: notices before B tries to publish | 0 | 0 | 0 | 0 | 36 |
| B exits first, breaking, syntax only: stale clients flagged | 0 | 0 | 0 | 36 | 36 |
| B exits first, compatible, syntax only: valid clients flagged | 0 | 0 | 0 | 36 | 36 |

Each cell counts 36 cases per indicated condition. With B already gone and
a covering test, all gates reject all 36 breaking A updates. Without that
test, both updates publish and all 36 clients break. Only the two policies
that retain dependencies flag them. File-level tracking also flags all 36
compatible updates. For an active B, even a compatible change triggers OCC
abort or stale validation under CTR and `rtxn`, while MQ merges all 36.
See [all 40 cells](decisions.csv). Blank fields are inapplicable, not zeros.

The [preliminary diagnostic](diagnostic/) uses the same assertion for
admission and scoring. Its decisions agree with the separate-input replay.
It is excluded from every count above. Its older schema uses `false` for
inapplicable notices and flags.

## Reproduction

From the repository root on `vldb2027`, audit the archived population,
receipts, timing, decisions, client hashes and tables. This command does
not execute candidate code, download inputs or make model calls:

```sh
python3.12 -B -m bench.stale_summary
```

For the pinned inputs, use a fresh directory outside the checkout. The
[driver](../../../bench/stale.py) checks the STALE revision, both data
files against Git and the aggregate digest of the Django sources.

```sh
umask 077
work=$(mktemp -d /tmp/rtxn-stale.XXXXXXXX)
mkdir "$work/tmp" "$work/django-sources"
export TMPDIR="$work/tmp" PYTHONDONTWRITEBYTECODE=1
unset RTXN_STORE
UV_PYTHON_INSTALL_DIR="$work/python" uv venv --python 3.12.11 "$work/worker"
py="$work/worker/bin/python"
uv pip install --python "$py" Django==6.0.1 asgiref==3.14.0 sqlparse==0.6.1
git clone -q https://github.com/illinoisdata/STALE-bench.git "$work/stale"
git -C "$work/stale" checkout -q --detach f7bc831e4eff08b9652acd893553824636ae3985
"$py" -B - "$work" <<'PY'
import sys
from pathlib import Path
from urllib.request import urlopen
from bench.paired_live import records

root = Path(sys.argv[1])
refs = {r["id"]: r["base_commit"] for r in records(root / "stale/instances/django.jsonl")}
for r in records(root / "stale/results/realstale_batch.jsonl"):
    module, name = r["symbol"].rsplit(".", 1)
    target = root / "django-sources" / (name + ".py")
    if not target.exists():
        sha = refs[r["anchored_to_pair"]]
        url = f"https://raw.githubusercontent.com/django/django/{sha}/{module.replace('.', '/')}.py"
        with urlopen(url, timeout=60) as response:
            target.write_bytes(response.read())
PY
```

Run the model-free replay. The second command explicitly opts in to
regrading the archived clients in the macOS grading sandbox:

```sh
"$py" -B -m bench.stale --data "$work" --out "$work/replay"
"$py" -B -m bench.stale_summary --data "$work"
```

**Live calls cost credits.** The [measured revision](https://github.com/Liuguanli/rtxn/tree/d35cf48ad35e64e8fa5e5945c026673ecd29dde3)
predates the result archive. Use it for the dry plan and any fresh
measurements, with macOS, GitHub Copilot CLI 1.0.124 and SQLite. Select one
case per fully qualified helper in alphabetical order, rotating rename,
signature and return type (four each). Model order alternates across tasks
and gate launch order rotates. The timeout is 900 seconds per session.

```sh
mkdir "$work/driver"
git archive d35cf48ad35e64e8fa5e5945c026673ecd29dde3 | tar -x -C "$work/driver"
(cd "$work/driver" && "$py" -B -m bench.stale_live --data "$work" --out "$work/live")
```

The last command only lists the 96 identities. For the paid protocol,
append `--budget 3000 --live --first-group` inside the subshell, then
`--budget 3000 --live` to the original dry command with the **same** output
directory. The first four sessions count toward the 96. The batch guard
reserves at least 200 credits or three times the largest previous charge per
new worker, whichever is greater. It is not an account-side hard limit.
There is no per-worker credit cap. An unresolved attempt blocks relaunch.
After measurement, the current driver adds a check that offline recovery
clears only the matching interrupted attempt. No pilot session needs recovery.

To pack a new comparison locally, run the following from the current
checkout. Inspect generated client code and records before sharing.

```sh
"$py" -B -m bench.stale_summary --pack "$work/live" --replay "$work/replay" --out "$work/report"
```
