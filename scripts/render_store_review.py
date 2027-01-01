# /// script
# requires-python = ">=3.12"
# dependencies = ["PyMuPDF==1.26.5", "Pillow==11.3.0", "imageio-ffmpeg==0.8.2"]
# ///
"""Render the supplemental charts and captioned video from rescored observations."""

from __future__ import annotations

import csv
import json
import math
import statistics
import sys
from pathlib import Path

import imageio_ffmpeg as ffmpeg
import pymupdf as pdf
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from bench import store_ablation as sa
from bench import store_review as review

RUN = ROOT / "logs/store-review-v1"
ARCHIVE = ROOT / "results/store_ablation.csv"
OUTPUT = ROOT / "figures/store-review"
WIDTH, HEIGHT, FPS = 1600, 900, 24
INK, GRAY, PALE, GRID = "112B43", "465E73", "F3F7FA", "CFDCE4"
BLUE, TEAL, PURPLE, ORANGE = "075C9F", "007763", "88459A", "B14D0A"
STORES = {"sqlite": ("SQLite", TEAL), "pg": ("PostgreSQL", BLUE), "neo4j": ("Neo4j", PURPLE)}
FILES = {"per-agent": "Per-agent logs", "json-nolock": "JSON, no lock",
         "json-lockfile": "JSON, lock file", "json-flock": "JSON, flock", "json-atomic": "Atomic JSON"}
CHECKS = (*sa.CRASH_COUNTS, "errors", "hung", "bad_clients", "ack_mismatches", "torn_reads")


def summary(windows):
    groups = {}
    for h in sa.HISTORY:
        for n in sa.AGENTS:
            for db in STORES:
                rows = [r for r in windows if (r["history"], r["agents"], r["backend"]) == (h, n, db)]
                cell = {"history": h, "agents": n, "backend": db, "runs": len(rows)}
                for metric in ("commits_s", "commit_p95_ms", "abort_rate"):
                    values = [r[metric] for r in rows]
                    for label, fn in (("min", min), ("median", statistics.median), ("max", max)):
                        cell[f"{metric}_{label}"] = fn(values) if all(map(math.isfinite, values)) else None
                cell["clean_windows"] = sum(
                    r["history_ok"] and not r["killed"] and all(r[k] == 0 for k in CHECKS) for r in rows
                )
                groups[h, n, db] = cell
    return groups


def leader(groups, history, agents, metric):
    values = {db: groups[history, agents, db][metric + "_median"] for db in STORES}
    if None in values.values():
        return "n/a"
    best = (max if metric == "commits_s" else min)(values.values())
    names = [STORES[db][0] for db, value in values.items() if value == best]
    return names[0] if len(names) == 1 else "Tie"


def rgb(hex_code):
    return tuple(v / 255 for v in bytes.fromhex(hex_code))


class Story:
    """Each animation step adds to the same vector page that goes into the PDF."""

    def __init__(self):
        self.doc = pdf.open()
        self.shots = []
        self.toc = []

    def text(self, x, y, message, size=30, color=INK, bold=False, align="left"):
        font = "hebo" if bold else "helv"
        length = pdf.get_text_length(message, fontname=font, fontsize=size)
        start = x - length * {"left": 0, "center": 0.5, "right": 1}[align]
        if start < 0 or start + length > WIDTH:
            raise ValueError(f"text outside canvas: {message}")
        self.page.insert_text((start, y), message, fontsize=size, fontname=font, color=rgb(color))

    def box(self, x, y, w, h, color):
        self.page.draw_rect((x, y, x + w, y + h), color=None, fill=rgb(color))

    def line(self, x, y, x2, y2, color=GRID, width=2):
        self.page.draw_line((x, y), (x2, y2), color=rgb(color), width=width)

    def marker(self, db, x, y):
        color = rgb(STORES[db][1])
        if db == "pg":
            self.page.draw_circle((x, y), 9, color=color, fill=color)
        elif db == "sqlite":
            self.page.draw_polyline([(x, y - 12), (x + 12, y), (x, y + 12), (x - 12, y)],
                                    closePath=True, color=color, fill=color)
        else:
            self.box(x - 8, y - 8, 16, 16, STORES[db][1])

    def slide(self, title, subtitle, source, archived=False):
        self.page = self.doc.new_page(width=WIDTH, height=HEIGHT)
        number = len(self.doc)
        self.toc.append([1, title, number])
        self.box(0, 0, WIDTH, HEIGHT, "FFFFFF")
        color = ORANGE if archived else BLUE
        self.box(64, 42, 12, 32, color)
        self.text(92, 69, "rtxn", 36, INK, True)
        self.text(191, 68, "PAPER ARCHIVE  /  FIGURE 3 DATA" if archived else "METADATA STORE SUPPLEMENT",
                  23, color, True)
        self.text(1536, 68, f"{number:02d}  /  06", 24, GRAY, True, "right")
        self.text(64, 151, title, 57, INK, True)
        self.text(66, 206, subtitle, 29, GRAY)
        self.line(64, 821, 1536, 821)
        self.text(64, 864, "github.com/Liuguanli/rtxn", 23, GRAY, True)
        self.text(1536, 864, source, 23, GRAY, align="right")

    def note(self, message):
        self.box(64, 737, 1472, 64, PALE)
        self.box(64, 737, 7, 64, TEAL)
        self.text(94, 779, message, 28, INK, True)

    def hold(self, seconds, sweep=None):
        pix = self.page.get_pixmap()
        image = Image.frombytes("RGB", (WIDTH, HEIGHT), pix.samples)
        self.shots.append((round(seconds * FPS), image, sweep))


def setup(s, manifest):
    s.slide("One commit protocol, three databases",
            f"One {manifest['machine']['cpu']}, 1,000 paths and 0 to 2 ms think time. No model calls or Git merges.",
            "bench/store_ablation.py   /   bench/neo4j_store.py")
    stages = (("01", "Observe", "Read 8 file versions, one per call."),
              ("02", "Validate", "Reject stale reads or write bases."),
              ("03", "Publish", "Update 2 paths and notify readers."))
    for i, (number, title, detail) in enumerate(stages):
        x = 64 + i * 498
        s.box(x, 266, 476, 145, PALE)
        s.box(x, 266, 476, 6, BLUE)
        s.text(x + 24, 327, number, 30, BLUE, True)
        s.text(x + 86, 327, title, 37, INK, True)
        s.text(x + 24, 380, detail, 26, GRAY)
        s.hold(1.1)
    locks = {"sqlite": "WAL file, immediate writer transaction",
             "pg": "SQL tables, transaction-scoped advisory lock",
             "neo4j": "Graph edges, write lock on the run head"}
    for i, (db, (name, color)) in enumerate(STORES.items()):
        y = 495 + i * 82
        s.marker(db, 86, y - 10)
        s.text(118, y, name, 33, color, True)
        s.text(392, y, locks[db], 30)
        s.line(64, y + 29, 1536, y + 29)
    s.text(1536, 495, "Embedded", 27, GRAY, align="right")
    s.text(1536, 577, "Unix socket", 27, GRAY, align="right")
    s.text(1536, 659, "Bolt over loopback", 27, GRAY, align="right")
    s.note("Each call is serialized. Neo4j is a benchmark adapter, not a production rtxn backend.")
    s.hold(5.7)


def file_archive(s):
    with ARCHIVE.open(newline="", encoding="utf-8") as stream:
        rows = {r["backend"]: r for r in csv.DictReader(stream)
                if r["history"] == "10000" and r["agents"] == "64"}
    s.slide("A fast acknowledgment can hide lost updates",
            "64 processes, 10,000 prior commits. One 5 s window per store, separate from the new runs.",
            "results/store_ablation.csv   /   Raw rates, not filtered for errors", archived=True)
    s.text(68, 278, "Store", 26, GRAY, True)
    s.text(397, 278, "Commits/s   (linear from 0)", 25, GRAY, True)
    fields = [(891, "Lost ACKs", "lost_acked"), (1029, "Dup. seq.", "dup_seq"),
              (1182, "Lost updates", "lost_updates"), (1337, "Missed", "missed_notifications"),
              (1476, "Errors", "errors")]
    for x, name, _ in fields:
        s.text(x, 278, name, 23, GRAY, True, "center")
    s.line(64, 295, 1536, 295)
    top = max(float(r["commits_s"]) for r in rows.values())
    for i, db in enumerate(("pg", "sqlite", "json-atomic", "json-flock", "json-lockfile",
                            "json-nolock", "per-agent")):
        row = rows[db]
        y = 339 + i * 58
        rate = float(row["commits_s"])
        name, color = STORES[db] if db in STORES else (FILES[db], GRAY)
        if any(int(row[k] or 0) for _, _, k in fields):
            color = ORANGE
        s.text(68, y, name, 29, color, True)
        if rate:
            s.box(397, y - 22, 285 * rate / top, 21, color)
        s.text(804, y, f"{rate:,.1f}", 29, color, True, "right")
        if not rate:
            s.text(904, y, "No commits in the window", 27, GRAY)
        else:
            for x, _, field in fields:
                val = "" if field == "missed_notifications" and row["notes_expected"] == "0" else row[field]
                s.text(x, y, val or "n/a", 29, ORANGE if int(val or 0) else INK, True, "center")
        if i in (1, 4):
            s.hold(1.7)
    log = rows["per-agent"]
    s.note(f"Per-agent logs lose {log['lost_updates']} updates and miss {log['missed_notifications']} "
           f"of {int(log['notes_expected']):,} required notifications.")
    s.hold(6.6)


def throughput(s, groups):
    s.slide("How does throughput change with concurrency?",
            "Commits/s, higher is better. Points are medians of three 5 s windows. Whiskers span min to max.",
            "logs/store-review-v1/windows.csv   /   Linear y-axis, processes increase 4x per tick")
    for i, (db, (name, color)) in enumerate(STORES.items()):
        x = 860 + i * 245
        s.marker(db, x, 259)
        s.text(x + 23, 269, name, 28, color, True)
    s.text(66, 269, "Acknowledged commits per second", 29, INK, True)
    top = math.ceil(max(r["commits_s_max"] for r in groups.values()) / 100) * 100
    def y(v):
        return 630 - 267 * v / top

    for panel, x in enumerate((142, 912)):
        title = "No prior transactions" if panel == 0 else "10,000 prior transactions"
        s.text(x + 290, 328, title, 32, INK, True, "center")
        for tick in range(5):
            v = top * tick / 4
            s.line(x, y(v), x + 588, y(v), GRID if tick else GRAY)
            s.text(x - 18, y(v) + 8, f"{v:g}", 23, GRAY, align="right")
        for i, n in enumerate(sa.AGENTS):
            s.text(x + 196 * i, 671, str(n), 27, GRAY, True, "center")
        s.text(x + 293, 713, "Agent processes", 26, GRAY, align="center")
    for i, n in enumerate(sa.AGENTS):
        for col, history in enumerate(sa.HISTORY):
            for db, offset in zip(STORES, (-14, 14, 0)):
                x = 142 + col * 770 + i * 196 + offset
                cell, color = groups[history, n, db], STORES[db][1]
                value = cell["commits_s_median"]
                if i:
                    previous = groups[history, sa.AGENTS[i - 1], db]["commits_s_median"]
                    s.line(x - 196, y(previous), x, y(value), color, 5)
                lo, hi = y(cell["commits_s_min"]), y(cell["commits_s_max"])
                s.line(x, lo, x, hi, color, 3)
                for level in (lo, hi):
                    s.line(x - 12, level, x + 12, level, color, 3)
                s.marker(db, x, y(value))
        s.hold(1.5, i if i else None)
    winners = [leader(groups, h, n, "commits_s") for h in sa.HISTORY for n in sa.AGENTS]
    s.note("Highest median throughput in 8 settings:    " +
           "      |      ".join(f"{name}: {winners.count(name)}" for name, _ in STORES.values()))
    s.hold(5)


def interval(s, x, y, cell, metric):
    mid = cell[f"{metric}_median"]
    if mid is None:
        s.text(x, y, "n/a", 30, GRAY, align="center")
        return
    digits = 2 if metric == "commit_p95_ms" else 1
    lo, hi = cell[f"{metric}_min"], cell[f"{metric}_max"]
    s.text(x, y, f"{mid:.{digits}f}", 32, INK, True, "center")
    s.text(x, y + 31, f"{lo:.{digits}f} to {hi:.{digits}f}", 23, GRAY, align="center")


def latency(s, groups):
    winners = [leader(groups, h, n, "commit_p95_ms") for h in sa.HISTORY for n in sa.AGENTS]
    s.slide(f"PostgreSQL has the lowest p95 in {winners.count('PostgreSQL')} of 8 settings",
            "Commit attempts in ms, lower is better. Median and range of three five-second window p95s.",
            "logs/store-review-v1/windows.csv   /   Commit calls returning an ACK or an abort")
    for x, label in zip((66, 273), ("History", "Store")):
        s.text(x, 269, label, 27, GRAY, True)
    for i, n in enumerate(sa.AGENTS):
        s.text(626 + i * 254, 269, f"{n} process" + ("es" if n > 1 else ""), 26, GRAY, True, "center")
    for j, h in enumerate(sa.HISTORY):
        top = 286 + j * 221
        s.line(64, top, 1536, top)
        s.text(66, top + 115, f"{h:,}", 32, INK, True)
        for k, (db, (name, color)) in enumerate(STORES.items()):
            y = top + 33 + k * 73
            s.text(273, y + 14, name, 28, color, True)
            for i, n in enumerate(sa.AGENTS):
                interval(s, 626 + i * 254, y, groups[h, n, db], "commit_p95_ms")
        if j == 0:
            s.hold(3)
    pg = groups[10000, 64, "pg"]["abort_rate_median"]
    sqlite = groups[10000, 64, "sqlite"]["abort_rate_median"]
    s.note(f"64 processes, 10k history: median abort rates are {pg:.1%} for PostgreSQL and {sqlite:.1%} for SQLite.")
    s.hold(7)


def integrity(s, rows, groups):
    s.slide("Does a killed client leave a partial commit?",
            "20 trials per store, 8 clients, empty history. Each trial targets one client before COMMIT.",
            "logs/store-review-v1/crashes.csv   /   Client failure only, not database or power failure")
    s.line(145, 321, 1455, 321, GRID, 5)
    for i, label in enumerate(("After validation", "After version bump", "After publication insert",
                               "Before COMMIT")):
        x = 232 + i * 378
        s.text(x, 289, label, 26, INK, True, "center")
        s.page.draw_circle((x, 321), 10, fill=rgb(ORANGE), color=rgb(ORANGE))
        s.text(x, 365, "5 scheduled kills", 24, GRAY, align="center")
    s.hold(2.6)
    columns = (474, 694, 916, 1150, 1404)
    for x, label in zip(columns, ("Clean windows", "Kills", "Rollbacks", "Probe ACKs", "Clean recoveries")):
        s.text(x, 446, label, 26, GRAY, True, "center")
    s.line(64, 465, 1536, 465)
    for j, (db, (name, color)) in enumerate(STORES.items()):
        trials = [r for r in rows["crashes"] if r["backend"] == db]
        cells = [v for v in groups.values() if v["backend"] == db]
        hits = sum(r["hit"] for r in trials)
        data = [(sum(c["clean_windows"] for c in cells), sum(c["runs"] for c in cells)),
                (hits, len(trials)), (sum(r["rolled_back"] == 1 for r in trials), hits),
                (sum(r["outcome"] == "recovered" for r in trials), len(trials)),
                (sum(r["clean_hit"] for r in trials), hits)]
        y = 527 + j * 79
        s.text(68, y, name, 33, color, True)
        for x, (count, total) in zip(columns, data):
            s.text(x, y, f"{count}/{total}" if total else "n/a", 34,
                   INK if count == total else ORANGE, True, "center")
    s.note("A clean recovery requires a real kill, rollback, intact records and a fresh ACK within 5 seconds.")
    s.hold(8.4)


def takeaway(s, groups):
    first = leader(groups, 10000, 16, "commits_s")
    second = leader(groups, 10000, 64, "commits_s")
    s.slide(f"Throughput: {first} at 16, {second} at 64",
            "10,000 prior transactions. Median commits/s and range across three 5 s windows. Higher is better.",
            "One serialized metadata protocol, not graph traversal or general database speed")
    s.text(66, 283, "Processes", 29, GRAY, True)
    for i, (name, color) in enumerate(STORES.values()):
        s.text(440 + 419 * i, 283, name, 32, color, True, "center")
    for i, n in enumerate(sa.AGENTS):
        y = 354 + i * 102
        s.line(64, y - 49, 1536, y - 49)
        s.text(115, y + 13, str(n), 35, INK, True, "center")
        for j, db in enumerate(STORES):
            interval(s, 440 + 419 * j, y, groups[10000, n, db], "commits_s")
        if i in (0, 2):
            s.hold(2.0)
    pg, sqlite, graph = (groups[10000, 16, db]["commits_s_median"] for db in ("pg", "sqlite", "neo4j"))
    s.note(f"At 16 processes, PostgreSQL delivers {pg/sqlite:.2f}x the SQLite rate and {pg/graph:.2f}x the Neo4j rate.")
    s.hold(7)


def movie(story):
    encoder = ffmpeg.write_frames(
        str(OUTPUT / "comparison.mp4"), (WIDTH, HEIGHT), fps=FPS, codec="libx264", quality=None,
        macro_block_size=1, output_params=["-crf", "17", "-threads", "3", "-movflags", "+faststart"],
    )
    encoder.send(None)
    previous = story.shots[0][1]
    try:
        for count, image, sweep in story.shots:
            transition = 18 if sweep else 10
            for i in range(transition):
                fraction = (1 - math.cos(math.pi * (i + 1) / transition)) / 2
                if sweep:
                    frame = previous.copy()
                    for left in (142, 912):
                        start = left + (sweep - 1) * 196 - 32
                        region = (start, 340, start + round(260 * fraction), 651)
                        frame.paste(image.crop(region), region)
                else:
                    frame = Image.blend(previous, image, fraction)
                encoder.send(frame.tobytes())
            still = image.tobytes()
            for _ in range(count - transition):
                encoder.send(still)
            previous = image
    finally:
        encoder.close()


def main():
    rows = review.audit(RUN)
    manifest = json.loads((RUN / "manifest.json").read_bytes())
    groups = summary(rows["windows"])
    s = Story()
    setup(s, manifest)
    file_archive(s)
    throughput(s, groups)
    latency(s, groups)
    integrity(s, rows, groups)
    takeaway(s, groups)
    s.doc.set_toc(s.toc)
    s.doc.set_metadata({"title": "rtxn | Comparing metadata stores"})
    OUTPUT.mkdir(parents=True, exist_ok=True)
    with (OUTPUT / "summary.csv").open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(next(iter(groups.values()))), lineterminator="\n")
        writer.writeheader()
        writer.writerows(groups.values())
    s.doc.save(OUTPUT / "comparison.pdf", garbage=4, deflate=True, no_new_id=True)
    s.doc[2].get_pixmap().save(OUTPUT / "poster.png")
    movie(s)


if __name__ == "__main__":
    main()
