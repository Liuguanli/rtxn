"""Publish a correct conclusion, change its source, then inspect pins and notices."""

from __future__ import annotations

import argparse
import csv
import sys

from bench.consistency import publish, workspace
from rtxn import gc, notes
from rtxn.coordinator import REACTIVE, Coordinator, SimulatedCrash
from rtxn.gateway import Session
from rtxn.gitstore import MAIN_REF

SOURCE = "results.csv"
OUTPUT = "conclusion.tex"


def probe(registration: str, stop: str | None = None) -> tuple[object, ...]:
    with workspace({SOURCE: "273,210"}) as env:
        c = Session(env, Coordinator(env, REACTIVE, crash_at=stop), "C")
        if registration == "declared":
            c.begin("C", views=(OUTPUT,))
        else:
            c.begin("C")
        txn = c.txn
        a, b = map(int, c.read(SOURCE).split(","))
        c.write(OUTPUT, f"{a / b:.1f}x")
        coord = Coordinator(env, REACTIVE)
        recovered = 0
        try:
            publish(c)
        except SimulatedCrash:
            if not stop:
                raise
            recovered = len(coord.recover())
            if coord.recover():
                raise RuntimeError("Recovery repeated the handoff")
        if recovered != int(stop is not None):
            raise RuntimeError("Missing fault injection or recovery")
        origin = env.repo.resolve(MAIN_REF)
        published = env.store.conn.execute(
            "SELECT 1 FROM txn WHERE id=? AND state='COMMITTED' AND commit_oid=?", (txn, origin)
        ).fetchone()
        if not published or env.repo.get_blob(env.repo.blob_at(origin, OUTPUT)) != "1.3x":
            raise RuntimeError("Expected publication of the original conclusion")
        if registration == "early":
            notes.record_note(env, OUTPUT, [SOURCE])
        p = Session(env, coord, "P")
        p.begin("P")
        p.write(SOURCE, "273,130")
        publish(p)
        gc.collect(env)
        if registration in ("late", "explicit"):
            snapshot = origin if registration == "explicit" else None
            notes.record_note(env, OUTPUT, [SOURCE], snapshot=snapshot)
        holder = notes.note_id(OUTPUT)
        conn = env.store.conn
        pins = list(conn.execute("SELECT path, blob FROM read_set WHERE txn=?", (holder,)))
        old = env.repo.blob_at(origin, SOURCE)
        new = env.repo.blob_at(env.repo.resolve(MAIN_REF), SOURCE)
        pinned = [tuple(row) for row in pins] == [(SOURCE, old)]
        flagged = [n.path for n in notes.stale_notes(env)] == [OUTPUT]
        queued = conn.execute(
            "SELECT target, old_value, new_value FROM notification WHERE txn=? AND delivered=0",
            (holder,),
        )
        exact = [tuple(row) for row in queued] == [(SOURCE, old, new)]
        return registration, stop or "none", recovered, int(pinned), int(flagged), int(exact)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--declared", action="store_true", help="also exercise the new begin API")
    args = parser.parse_args()
    writer = csv.writer(sys.stdout, lineterminator="\n")
    writer.writerow(("registration", "stop", "recovered", "original_pin", "pull", "notice"))
    for option in ("early", "late", "explicit"):
        writer.writerow(probe(option))
    if args.declared:
        for stop in (None, "after_intent", "after_ref"):
            writer.writerow(probe("declared", stop))


if __name__ == "__main__":
    main()
