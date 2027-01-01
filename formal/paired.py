"""Matched Table 4 rerun using the unchanged AgentConcurrency and TwoFiles specs."""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import shutil
import subprocess
import tempfile
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from formal import check
from scripts.record import git_state

HERE = Path(check.FORMAL_DIR)
METHODS = ("files", "git", "mq", "claim", "storm", "occ", "ctr", "rtxn")
SPECS = ("TwoFiles.tla", "AgentConcurrency.tla")
TLC_SAFETY_VIOLATION = 12


@dataclass(frozen=True)
class Case:
    group: str
    method: str
    invariant: str
    config: str

    @property
    def name(self) -> str:
        return f"{self.group}-{self.method}-{self.invariant}"

    @property
    def agents(self) -> int:
        return 3 if "A3" in self.config else 2

    @property
    def workers(self) -> str:
        return "2" if self.agents == 3 else "1"


def cases() -> Iterator[Case]:
    for suffix in ("Snapshot", "Commit", "Notify"):
        cfg = (HERE / f"PairRtxn{suffix}.cfg").read_text()
        for method in METHODS:
            yield Case(
                "disjoint",
                method,
                cfg.split()[-1],
                cfg.replace('"rtxn"', f'"{method}"'),
            )
    for group, template, modes in (
        ("repair", "RefreshRtxnRepair", METHODS),
        ("covered", "RefreshRtxnCovered", ("mq", "occ", "ctr", "rtxn")),
        ("ignored", "ScopeBoundaryC2IgnoreDiff", ("ctr", "rtxn")),
        ("c1", "RefreshRtxnC1", ("ctr", "rtxn")),
        ("covered3", "RefreshRtxnCovered3", ("ctr", "rtxn")),
    ):
        cfg = (HERE / f"{template}.cfg").read_text()
        if group not in ("c1", "covered3"):
            # Test freshness separately: a different property must not end this search.
            cfg = cfg.replace("    SnapshotConsistency\n", "")
        for method in modes:
            yield Case(
                group, method, cfg.split()[-1], cfg.replace('"rtxn"', f'"{method}"')
            )


def verdict(text: str, code: int, invariant: str) -> str:
    errors = check._INV_ERR_RE.findall(text)
    passed = text.count("Model checking completed. No error has been found.")
    if not code and not errors and passed == 1:
        return "PASS"
    if code == TLC_SAFETY_VIOLATION and errors == [invariant] and not passed:
        return "COUNTEREXAMPLE"
    raise ValueError(f"Unscored TLC termination ({code}): {text[-600:]}")


def measure(java: str, jar: str, case: Case, out: Path) -> dict[str, str | int]:
    spec = SPECS[0] if case.group == "disjoint" else SPECS[1]
    workers = case.workers
    with tempfile.TemporaryDirectory(prefix="rx-tlc-") as tmp:
        for source in SPECS:
            shutil.copyfile(HERE / source, Path(tmp, source))
        Path(tmp, "trial.cfg").write_text(case.config)
        result = subprocess.run(
            [
                java,
                "-Xmx2g",
                "-XX:+UseParallelGC",
                "-cp",
                jar,
                "tlc2.TLC",
                "-fp",
                "1",
                "-seed",
                "1",
                "-checkpoint",
                "0",
                "-workers",
                workers,
                "-config",
                "trial.cfg",
                spec,
            ],
            cwd=tmp,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=1800,
            check=False,
        )
    text = result.stdout
    status = verdict(text, result.returncode, case.invariant)
    states = int(check._STATES_RE.findall(text)[-1][1])
    if states < 1:
        raise ValueError("empty state space")
    trace = check.sanitize_tlc_output(text, workers)
    log = out / (case.name + ".log")
    log.write_text(case.config + "\n" + trace, encoding="utf-8")
    return {
        "group": case.group,
        "method": case.method,
        "invariant": case.invariant,
        "agents": case.agents,
        "workers": workers,
        "exit": result.returncode,
        "verdict": status,
        "states": states,
        "log": log.name,
        "sha256": hashlib.sha256(log.read_bytes()).hexdigest(),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    out = parser.parse_args().out
    java = check.find_java()
    if not java:
        raise SystemExit("Java 17 required")
    jar = check.ensure_tla2tools_jar(download=True)
    out.mkdir(parents=True, exist_ok=False)
    meta = {
        "git": git_state(),
        "jar": check.TLA2TOOLS_SHA256,
        "source": {
            n: hashlib.sha256((HERE / n).read_bytes()).hexdigest()
            for n in (*SPECS, "check.py", "paired.py")
        },
    }
    (out / "manifest.json").write_text(json.dumps(meta, indent=2) + "\n")
    with (out / "checks.csv").open("x", newline="", encoding="utf-8") as stream:
        writer = None
        for case in cases():
            row = measure(java, jar, case, out)
            if writer is None:
                writer = csv.DictWriter(
                    stream, fieldnames=list(row), lineterminator="\n"
                )
                writer.writeheader()
            writer.writerow(row)
            stream.flush()
            print(case.name, row["verdict"], row["states"], flush=True)


if __name__ == "__main__":
    main()
