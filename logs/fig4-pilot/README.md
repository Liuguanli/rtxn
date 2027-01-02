# Controlled Paper pilot: Opus 5.6 and GPT-6.3 Astra

All 24 trials produce correct outputs. This is a separate pilot on one
paper-revision task, not an extension of the [192-trial cohort](https://github.com/Liuguanli/rtxn/tree/v0.3.8/logs/paired/live).
Each cell below is the median of three runs. [Ranges and counts](cells.csv)
and [all trial records](trials.jsonl) include every scheduled run.

| Gate | Opus 5.6 editor tokens | Opus 5.6 seconds | Astra editor tokens | Astra seconds |
|---|---:|---:|---:|---:|
| MQ | 108,272 | 78.018 | 94,106 | 67.965 |
| OCC | 122,583 | 90.138 | 94,339 | 80.206 |
| CTR | 116,623 | 76.126 | 94,049 | 64.298 |
| rtxn | 105,310 | 76.091 | 91,551 | 70.207 |

Compared with CTR, rtxn uses 9.7% fewer median editor tokens on Opus and
2.7% fewer on Astra. The median time differs by just 0.035 seconds on Opus.
On Astra, rtxn takes 5.909 seconds longer. Three runs on one task do not
establish a general speedup.

The barrier pauses B after the first draft until A finishes. The inner
post-tool hook runs **before** the pause. A queues a notice for B in all
six rtxn trials. B first refreshes at stop in all three Opus trials and
after a subsequent tool call in all three Astra trials. CTR first refreshes
at stop in all six. This timing does not isolate the effect of notification
on tokens or elapsed time.

Editor tokens sum `inputTokens + outputTokens` for B and any B2 restart.
Wall time covers the first launch through the last exit, including holds,
hooks and restarts, but not independent final scoring. All four gates share
the CSV assertions, not identical test counts. The 54 sessions include A,
B and six OCC restarts. They cost 742.00588 AI credits in total
(`sum(totalNanoAiu) / 1e9` across all sessions).

## Audit offline

From the root of this branch with Python 3.12, no Copilot calls:

```bash
python3.12 -B - <<'PY'
import hashlib
import json
from pathlib import Path
from bench import paired_live as live, paired_summary as audit

root = Path("logs/fig4-pilot")
manifest = json.loads((root / "manifest.json").read_bytes())
for name, digest in manifest["sha256"].items():
    assert hashlib.sha256((root / name).read_bytes()).hexdigest() == digest
live.MODELS = tuple(manifest["models"])
live.MATRIX = {"checks": tuple(manifest["methods"])}
rows = live.records(root / "trials.jsonl")
audit.check_live(rows)
sessions = [s for row in rows for s in row["sessions"].values()]
assert len(sessions) == manifest["sessions"]
assert sum(s["totalNanoAiu"] for s in sessions) == manifest["totalNanoAiu"]
for cell in audit.tabulate(rows):
    if cell["model"] != "pooled":
        print(cell["model"], cell["method"], cell["writer_tokens"], cell["session_wall_s"])
PY
```

## Measurement configuration

The [manifest](manifest.json) records both revisions, file hashes, model
profiles and the eight execution batches. Measurement uses the original
[Figure 4 runner](https://github.com/Liuguanli/rtxn/blob/115aaffddf85ced2bd8f12fc7db31170e813ba30/bench/paired_live.py),
not the later audit revision. It uses Copilot CLI 1.0.124, private checkouts,
SQLite, a 60-credit guard per session and a 900-second timeout for primary
sessions, with a separate timeout for the OCC restart.

A live repeat **spends credits**. At the measurement revision, import
`bench.paired_live as live`. Set `live.MODELS` to the manifest model keys.
For each new ID, copy the `live.cooper.MODELS` profile named by `tools_from`
with `dataclasses.replace(profile, name=new_id)`. Keep the full original
matrix when generating `live.plan()` to preserve rotation. Select only the
trial paths in `batches`, run `live.run(trial, output_dir)` concurrently
within each batch using a fresh output root, and wait for each batch to
finish before starting the next. The profiles select tools and context,
not fallback models. Each session records its actual model and usage.
