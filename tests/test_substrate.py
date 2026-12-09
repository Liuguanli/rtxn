"""Tests for pluggable workspace substrates (Git auto-detect, pure Filesystem, custom drivers)."""

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from collections.abc import Set as AbstractSet
from contextlib import redirect_stdout
from dataclasses import dataclass
from unittest.mock import patch

from rtxn import shared
from rtxn.cli import handle_hook
from rtxn.cli import main as cli_main
from rtxn.gitstore import git
from rtxn.substrate import (
    BlobGcStats,
    FilesystemSubstrate,
    GitSubstrate,
    SubstrateDriver,
    WorkspaceSubstrate,
    detect_substrate,
    register_substrate_driver,
    unregister_substrate_driver,
)


def _write(path: str, content: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(content)


def _try_symlink(src: str, dst: str) -> bool:
    try:
        os.symlink(src, dst)
        return True
    except OSError as exc:
        if getattr(exc, "winerror", None) == 1314:
            return False
        raise


def _run_cli(argv: list[str]) -> tuple[int, str]:
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = cli_main(argv)
    return rc, buf.getvalue()


class SubstrateAutoRoutingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = os.path.realpath(self.tmp.name)
        self.rtxn_home = os.path.join(self.base, "rtxn_home")
        self.env_patch = patch.dict(os.environ, {"RTXN_HOME": self.rtxn_home}, clear=False)
        self.env_patch.start()

    def tearDown(self) -> None:
        self.env_patch.stop()
        self.tmp.cleanup()

    def test_auto_selects_git_when_git_exists_and_filesystem_otherwise(self) -> None:
        git_ws = os.path.join(self.base, "git_proj")
        git(["init", "-q", "-b", "main", git_ws])
        _write(os.path.join(git_ws, "a.py"), "X = 1\n")
        git(["config", "user.email", "t@rtxn.local"], cwd=git_ws)
        git(["config", "user.name", "t"], cwd=git_ws)
        git(["add", "."], cwd=git_ws)
        git(["commit", "-q", "-m", "init"], cwd=git_ws)

        sub_git = detect_substrate(git_ws)
        self.assertIsInstance(sub_git, GitSubstrate)
        assert sub_git is not None
        self.assertEqual(sub_git.kind, "git")
        self.assertEqual(sub_git.workspace, git_ws)

        fs_ws = os.path.join(self.base, "overleaf_dropbox_paper")
        os.makedirs(fs_ws)
        _write(os.path.join(fs_ws, "VLDB.tex"), "\\section{Intro}\nSpeedup is 2.1x.\n")

        sub_fs = detect_substrate(fs_ws)
        self.assertIsInstance(sub_fs, FilesystemSubstrate)
        assert sub_fs is not None
        self.assertEqual(sub_fs.kind, "filesystem")
        self.assertEqual(sub_fs.workspace, fs_ws)
        self.assertTrue(sub_fs.state_root.startswith(self.rtxn_home + os.sep))
        # Zero pollution inside the user's non-Git directory
        self.assertEqual(os.listdir(fs_ws), ["VLDB.tex"])

        # Explicit RTXN_SUBSTRATE=filesystem override works even inside a Git repo
        with patch.dict(os.environ, {"RTXN_SUBSTRATE": "filesystem"}):
            forced_fs = detect_substrate(git_ws)
            self.assertIsInstance(forced_fs, FilesystemSubstrate)

        # Never recursively track RTXN_HOME itself
        os.makedirs(self.rtxn_home, exist_ok=True)
        self.assertIsNone(detect_substrate(self.rtxn_home))

    def test_non_git_end_to_end_diffs_stop_block_pause_resume_and_subdirectory(self) -> None:
        paper_dir = os.path.join(self.base, "paper_folder")
        sub_dir = os.path.join(paper_dir, "sections")
        os.makedirs(sub_dir)
        _write(os.path.join(paper_dir, "results.csv"), "index,us\nbtree,210\nours,100\n")
        _write(os.path.join(sub_dir, "eval.tex"), "Ours is 2.1x faster.\n")

        # Session alpha starts in paper_dir, reads results.csv, writes AGENTS.md
        handle_hook("start", {"sessionId": "alpha", "cwd": paper_dir, "source": "startup"})
        handle_hook(
            "post",
            {
                "sessionId": "alpha",
                "cwd": paper_dir,
                "toolName": "view",
                "toolArgs": {"path": "results.csv"},
            },
        )
        handle_hook("pre", {"sessionId": "alpha", "cwd": paper_dir, "toolName": "edit"})
        _write(os.path.join(paper_dir, "AGENTS.md"), "# Notes\nCached speedup: 2.1x.\n")
        handle_hook(
            "post",
            {
                "sessionId": "alpha",
                "cwd": paper_dir,
                "toolName": "edit",
                "toolArgs": {"path": "AGENTS.md"},
            },
        )

        # Verify zero .db / .lock pollution inside paper_dir
        self.assertEqual(sorted(os.listdir(paper_dir)), ["AGENTS.md", "results.csv", "sections"])

        # Subdirectory resolution: session beta running inside paper_dir/sections attaches
        # to the exact same workspace and updates results.csv with SAME byte length (210 -> 130)!
        handle_hook("start", {"sessionId": "beta", "cwd": sub_dir})
        handle_hook("pre", {"sessionId": "beta", "cwd": sub_dir, "toolName": "edit"})
        _write(os.path.join(paper_dir, "results.csv"), "index,us\nbtree,130\nours,100\n")
        handle_hook(
            "post",
            {
                "sessionId": "beta",
                "cwd": sub_dir,
                "toolName": "edit",
                "toolArgs": {"path": os.path.join(paper_dir, "results.csv")},
            },
        )

        # Alpha tries to stop before seeing beta's change -> blocked with exact unified diff!
        stop_reply = handle_hook("stop", {"sessionId": "alpha", "cwd": paper_dir}, max_blocks=2)
        self.assertEqual(stop_reply.get("decision"), "block")
        self.assertIn("results.csv changed (S-beta)", stop_reply.get("reason", ""))
        self.assertIn("-btree,210", stop_reply.get("reason", ""))
        self.assertIn("+btree,130", stop_reply.get("reason", ""))

        # Alpha pauses; external edit happens while paused; resume delivers diff + stale note
        handle_hook("end", {"sessionId": "alpha", "cwd": paper_dir, "reason": "user_exit"})
        _write(os.path.join(paper_dir, "results.csv"), "index,us\nbtree,125\nours,100\n")
        resume_reply = handle_hook(
            "start", {"sessionId": "alpha", "cwd": sub_dir, "source": "resume"}
        )
        ctx = resume_reply.get("additionalContext", "")
        self.assertIn("Resumed session S-alpha", ctx)
        self.assertIn("-btree,130", ctx)
        self.assertIn("+btree,125", ctx)
        self.assertIn("Stale note warning: AGENTS.md", ctx)

        # Status reports substrate == 'filesystem'
        rc, status_raw = _run_cli(["status", "--cwd", sub_dir, "--json"])
        self.assertEqual(rc, 0)
        info = json.loads(status_raw)
        self.assertEqual(info["substrate"], "filesystem")
        self.assertEqual(info["workspace"], paper_dir)

    def test_filesystem_blob_gc_preserves_paused_and_note_blobs_and_sweeps_dead(self) -> None:
        ws = os.path.join(self.base, "gc_folder")
        os.makedirs(ws)
        _write(os.path.join(ws, "data.txt"), "v1\n")

        # Session old observes v1 and finishes
        handle_hook("start", {"sessionId": "old", "cwd": ws})
        handle_hook(
            "post",
            {"sessionId": "old", "cwd": ws, "toolName": "view", "toolArgs": {"path": "data.txt"}},
        )
        _run_cli(["finish", "--cwd", ws, "--session", "old"])

        # Advance to v2; paused session alpha observes v2, then pauses
        _write(os.path.join(ws, "data.txt"), "v2\n")
        handle_hook("start", {"sessionId": "alpha", "cwd": ws})
        handle_hook(
            "post",
            {"sessionId": "alpha", "cwd": ws, "toolName": "view", "toolArgs": {"path": "data.txt"}},
        )
        handle_hook("end", {"sessionId": "alpha", "cwd": ws})

        # Advance disk to v3 and trigger external sync via status/pre
        _write(os.path.join(ws, "data.txt"), "v3\n")
        handle_hook("pre", {"sessionId": "observer", "cwd": ws})
        _run_cli(["finish", "--cwd", ws, "--session", "observer"])

        # Now v1 is dead (only finished 'old' saw it), v2 is pinned by PAUSED 'alpha', v3 is current
        rc_dry, out_dry = _run_cli(["gc", "--cwd", ws, "--dry-run"])
        self.assertEqual(rc_dry, 0)
        self.assertIn("blobs 1", out_dry)

        rc_gc, out_gc = _run_cli(["gc", "--cwd", ws])
        self.assertEqual(rc_gc, 0)
        self.assertIn("blobs 1", out_gc)

        # Resuming alpha MUST still reconstruct the exact v2 -> v3 diff!
        resume_reply = handle_hook("start", {"sessionId": "alpha", "cwd": ws, "source": "resume"})
        ctx = resume_reply.get("additionalContext", "")
        self.assertIn("-v2", ctx)
        self.assertIn("+v3", ctx)

    def test_security_symlinks_binary_junk_and_forged_oid_traversal(self) -> None:
        outer = os.path.join(self.base, "outer")
        ws = os.path.join(self.base, "sec_ws")
        os.makedirs(outer)
        os.makedirs(ws)
        secret = os.path.join(outer, "secret.txt")
        _write(secret, "SECRET_TOKEN\n")
        _try_symlink(secret, os.path.join(ws, "escape.txt"))
        _write(os.path.join(ws, ".DS_Store"), "junk")
        _write(os.path.join(ws, "__pycache__", "mod.pyc"), "junk")
        with open(os.path.join(ws, "plot.png"), "wb") as handle:
            handle.write(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR")
        _write(os.path.join(ws, "clean.md"), "hello\n")

        sub = detect_substrate(ws)
        assert isinstance(sub, FilesystemSubstrate)
        scanned = sub.scan()
        self.assertNotIn("escape.txt", scanned)
        self.assertNotIn(".DS_Store", scanned)
        self.assertNotIn("__pycache__/mod.pyc", scanned)
        self.assertIn("plot.png", scanned)
        self.assertIn("clean.md", scanned)
        # Binary file get_text returns empty string cleanly without UnicodeDecodeError
        self.assertEqual(sub.get_text(scanned["plot.png"]), "")
        # Forged OID traversal returns empty string without reading outside blobs/
        self.assertEqual(sub.get_text("../../etc/passwd"), "")
        self.assertEqual(sub.get_text("../" * 20 + "secret"), "")

    def test_custom_substrate_driver_extension_without_modifying_core(self) -> None:
        state_dir = os.path.join(self.base, "mem_table_state")
        fake_ws = os.path.join(self.base, "virtual_catalog")
        os.makedirs(fake_ws)
        snapshots: dict[str, dict[str, str]] = {"v1": {"metrics.sql": "SELECT 210;\n"}}
        active_ver = ["v1"]
        blob_bank: dict[str, str] = {}

        @dataclass(frozen=True)
        class MemoryTableSubstrate:
            workspace: str
            state_root: str
            kind: str = "memory-table"

            def head_id(self) -> str:
                return active_ver[0]

            def scan(self) -> dict[str, str]:
                out: dict[str, str] = {}
                for name, body in snapshots[active_ver[0]].items():
                    oid = f"mem_{abs(hash(body))}"
                    blob_bank[oid] = body
                    out[name] = oid
                return out

            def get_text(self, oid: str) -> str:
                return blob_bank.get(oid, "")

            def gc_blobs(self, live_oids: AbstractSet[str], dry_run: bool = False) -> BlobGcStats:
                dead = [k for k in list(blob_bank) if k not in live_oids]
                if not dry_run:
                    for k in dead:
                        blob_bank.pop(k, None)
                return BlobGcStats(len(dead), 0)

        class MemoryDriver:
            name = "memory-table"
            priority = 500

            def probe(self, cwd: str) -> WorkspaceSubstrate | None:
                if os.path.realpath(cwd) == fake_ws:
                    return MemoryTableSubstrate(workspace=fake_ws, state_root=state_dir)
                return None

        driver: SubstrateDriver = MemoryDriver()
        register_substrate_driver(driver)
        try:
            handle_hook("start", {"sessionId": "analyst", "cwd": fake_ws})
            handle_hook(
                "post",
                {
                    "sessionId": "analyst",
                    "cwd": fake_ws,
                    "toolName": "view",
                    "toolArgs": {"path": os.path.join(fake_ws, "metrics.sql")},
                },
            )
            # Mutate virtual catalog without touching filesystem files!
            snapshots["v2"] = {"metrics.sql": "SELECT 130;\n"}
            active_ver[0] = "v2"
            stop_reply = handle_hook("stop", {"sessionId": "analyst", "cwd": fake_ws}, max_blocks=1)
            self.assertEqual(stop_reply.get("decision"), "block")
            self.assertIn("-SELECT 210;", stop_reply.get("reason", ""))
            self.assertIn("+SELECT 130;", stop_reply.get("reason", ""))

            rc, raw = _run_cli(["status", "--cwd", fake_ws, "--json"])
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(raw)["substrate"], "memory-table")
        finally:
            unregister_substrate_driver("memory-table")

    def test_shared_mode_runs_on_plain_non_git_directory_with_acceptance_gate(self) -> None:
        ws = os.path.join(self.base, "plain_sales")
        state = os.path.join(self.base, "plain_state")
        acc = os.path.join(self.base, "plain_acc")
        _write(os.path.join(ws, "data.csv"), "order,amount\n1,100\n2,200\n")
        _write(os.path.join(ws, "source.csv"), "order,amount\n1,100\n2,200\n3,300\n")
        _write(
            os.path.join(acc, "task_reload.py"),
            "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): pass\n",
        )
        _write(
            os.path.join(acc, "task_analysis.py"),
            "import csv, unittest\nclass T(unittest.TestCase):\n"
            "    def test_sum(self):\n"
            "        tot = sum(int(r['amount']) for r in csv.DictReader(open('data.csv')))\n"
            "        self.assertIn(f'Total: ${tot}', open('analysis.md').read())\n",
        )
        shared.init(state, ws, [("A", "reload"), ("B", "analysis")])

        def call_shared(ev: str, agent: str, tool: str = "", **targs: str) -> dict[str, object]:
            task = {"A": "reload", "B": "analysis"}[agent]
            payload = {"toolName": tool, "toolArgs": targs, "toolResult": {"textResultForLlm": ""}}
            buf = io.StringIO()
            with (
                patch("sys.stdin", io.StringIO(json.dumps(payload) if tool else "")),
                patch("sys.stdout", buf),
            ):
                shared.main(
                    [
                        ev,
                        "--root",
                        state,
                        "--workspace",
                        ws,
                        "--acceptance",
                        acc,
                        "--agent",
                        agent,
                        "--task",
                        task,
                    ]
                )
            res_obj = json.loads(buf.getvalue())
            assert isinstance(res_obj, dict)
            return res_obj

        self.assertEqual(call_shared("post", "B", "view", path=os.path.join(ws, "data.csv")), {})
        _write(os.path.join(ws, "analysis.md"), "Total: $300\n")
        call_shared("post", "B", "create", path=os.path.join(ws, "analysis.md"))
        _write(os.path.join(ws, "data.csv"), "order,amount\n1,100\n2,200\n3,300\n")
        self.assertEqual(call_shared("post", "A", "bash", command="cp source.csv data.csv"), {})
        self.assertEqual(call_shared("stop", "A"), {})

        blocked = call_shared("stop", "B")
        self.assertEqual(blocked["decision"], "block")
        self.assertIn("+3,300", str(blocked["reason"]))

        _write(os.path.join(ws, "analysis.md"), "Total: $600\n")
        self.assertEqual(call_shared("stop", "B"), {})

    def test_git_subdirectory_and_binary_blob_in_git(self) -> None:
        git_ws = os.path.join(self.base, "git_sub_proj")
        nested = os.path.join(git_ws, "src", "pkg")
        os.makedirs(nested)
        git(["init", "-q", "-b", "main", git_ws])
        git(["config", "user.email", "t@rtxn.local"], cwd=git_ws)
        git(["config", "user.name", "t"], cwd=git_ws)
        _write(os.path.join(nested, "mod.py"), "K = 1\n")
        with open(os.path.join(git_ws, "chart.png"), "wb") as handle:
            handle.write(b"\x89PNG\r\n\x1a\n\x00v1")
        git(["add", "."], cwd=git_ws)
        git(["commit", "-q", "-m", "init"], cwd=git_ws)

        sub = detect_substrate(nested)
        assert isinstance(sub, GitSubstrate)
        self.assertEqual(sub.workspace, git_ws)
        self.assertEqual(sub.git_dir, os.path.join(git_ws, ".git"))

        # Session alpha from root reads binary chart.png and src/pkg/mod.py
        handle_hook("start", {"sessionId": "alpha", "cwd": git_ws})
        handle_hook(
            "post",
            {
                "sessionId": "alpha",
                "cwd": git_ws,
                "toolName": "view",
                "toolArgs": {"path": "chart.png"},
            },
        )
        handle_hook(
            "post",
            {
                "sessionId": "alpha",
                "cwd": nested,
                "toolName": "view",
                "toolArgs": {"path": os.path.join(nested, "mod.py")},
            },
        )

        # Session beta from nested subdir updates chart.png (binary) and mod.py
        handle_hook("start", {"sessionId": "beta", "cwd": nested})
        handle_hook("pre", {"sessionId": "beta", "cwd": nested})
        with open(os.path.join(git_ws, "chart.png"), "wb") as handle:
            handle.write(b"\x89PNG\r\n\x1a\n\x00v2_changed")
        _write(os.path.join(nested, "mod.py"), "K = 2\n")
        handle_hook(
            "post",
            {
                "sessionId": "beta",
                "cwd": nested,
                "toolName": "edit",
                "toolArgs": {"path": os.path.join(nested, "mod.py")},
            },
        )

        # Alpha stopping from nested subdir is blocked cleanly (no UnicodeDecodeError!)
        stop_reply = handle_hook("stop", {"sessionId": "alpha", "cwd": nested}, max_blocks=1)
        self.assertEqual(stop_reply.get("decision"), "block")
        self.assertIn("binary or uncached file updated", stop_reply.get("reason", ""))
        self.assertIn("-K = 1", stop_reply.get("reason", ""))
        self.assertIn("+K = 2", stop_reply.get("reason", ""))

    def test_rejects_broad_system_and_home_roots_and_tracks_package_lockfiles(self) -> None:
        self.assertIsNone(detect_substrate("/"))
        self.assertIsNone(detect_substrate("/etc"))
        self.assertIsNone(detect_substrate("/tmp"))
        self.assertIsNone(detect_substrate(os.path.expanduser("~")))

        ws = os.path.join(self.base, "pkg_proj")
        os.makedirs(ws)
        _write(os.path.join(ws, "uv.lock"), "version = 1\n")
        _write(os.path.join(ws, ".ssh", "id_rsa"), "PRIVATE_KEY\n")
        sub = detect_substrate(ws)
        assert isinstance(sub, FilesystemSubstrate)
        scanned = sub.scan()
        self.assertIn("uv.lock", scanned)
        self.assertNotIn(".ssh/id_rsa", scanned)

    def test_end_hook_does_not_swallow_idle_external_edits_or_create_uninitialized_db(self) -> None:
        uninit_ws = os.path.join(self.base, "never_started")
        os.makedirs(uninit_ws)
        _write(os.path.join(uninit_ws, "a.txt"), "hello\n")
        handle_hook("end", {"sessionId": "ghost", "cwd": uninit_ws})
        rc_uninit, out_uninit = _run_cli(["status", "--cwd", uninit_ws])
        self.assertEqual(rc_uninit, 0)
        self.assertIn("no database initialized", out_uninit)

        ws = os.path.join(self.base, "idle_exit_ws")
        os.makedirs(ws)
        _write(os.path.join(ws, "spec.md"), "rate = 10\n")
        handle_hook("start", {"sessionId": "alpha", "cwd": ws})
        handle_hook(
            "post",
            {"sessionId": "alpha", "cwd": ws, "toolName": "view", "toolArgs": {"path": "spec.md"}},
        )
        # External edit happens BEFORE sessionEnd while alpha is idle!
        _write(os.path.join(ws, "spec.md"), "rate = 99\n")
        handle_hook("end", {"sessionId": "alpha", "cwd": ws, "reason": "user_exit"})

        # Resuming alpha MUST surface the external edit rather than swallowing it!
        res = handle_hook("start", {"sessionId": "alpha", "cwd": ws, "source": "resume"})
        ctx = res.get("additionalContext", "")
        self.assertIn("-rate = 10", ctx)
        self.assertIn("+rate = 99", ctx)

    def test_stat_cache_catches_mtime_preserving_overwrite_and_corrupted_blob(self) -> None:
        ws = os.path.join(self.base, "stat_ws")
        os.makedirs(ws)
        big_file = os.path.join(ws, "table.csv")
        payload_v1 = "id,val\n" + ("1000,abcdef\n" * 6500)  # > 64 KB
        _write(big_file, payload_v1)
        old_ts = 1_700_000_000
        os.utime(big_file, (old_ts, old_ts))

        sub = detect_substrate(ws)
        assert isinstance(sub, FilesystemSubstrate)
        os.makedirs(sub.state_root, exist_ok=True)
        s1 = sub.scan()
        oid1 = s1["table.csv"]

        # Overwrite with exact same byte length AND restore identical old mtime (`cp -p` style)
        payload_v2 = "id,val\n" + ("2000,abcdef\n" * 6500)
        self.assertEqual(len(payload_v1), len(payload_v2))
        _write(big_file, payload_v2)
        os.utime(big_file, (old_ts, old_ts))

        s2 = sub.scan()
        self.assertNotEqual(s2["table.csv"], oid1)

        # Truncating/corrupting a .zlib blob returns empty string rather than partial garbage
        bpath = os.path.join(sub.blobs_dir, oid1[:2], f"{oid1[2:]}.zlib")
        with open(bpath, "rb") as handle:
            raw_z = handle.read()
        with open(bpath, "wb") as handle:
            handle.write(raw_z[:-4])
        self.assertEqual(sub.get_text(oid1), "")

    def test_uri_custom_substrate_and_root_flag_preserve_substrate_gc(self) -> None:
        uri_ws = "s3://agent-warehouse/prod"
        state_dir = os.path.join(self.base, "uri_state")
        tables = {"metrics/kpi.sql": "SELECT 10;\n"}
        blobs: dict[str, str] = {}

        @dataclass(frozen=True)
        class S3UriSubstrate:
            workspace: str
            state_root: str
            kind: str = "s3-uri"

            def head_id(self) -> str:
                return "etag-1"

            def scan(self) -> dict[str, str]:
                out: dict[str, str] = {}
                for k, v in tables.items():
                    oid = f"s3_{len(v)}_{v.strip()[-3:]}"
                    blobs[oid] = v
                    out[k] = oid
                return out

            def get_text(self, oid: str) -> str:
                return blobs.get(oid, "")

            def gc_blobs(self, live_oids: AbstractSet[str], dry_run: bool = False) -> BlobGcStats:
                dead = [k for k in list(blobs) if k not in live_oids]
                if not dry_run:
                    for k in dead:
                        blobs.pop(k, None)
                return BlobGcStats(len(dead), len(dead) * 16)

        @dataclass(frozen=True)
        class S3UriDriver:
            name: str = "s3-uri"
            priority: int = 300

            def probe(self, cwd: str) -> WorkspaceSubstrate | None:
                if cwd.startswith("s3://"):
                    return S3UriSubstrate(workspace=cwd, state_root=state_dir)
                return None

        register_substrate_driver(S3UriDriver())
        try:
            handle_hook("start", {"sessionId": "s1", "cwd": uri_ws})
            handle_hook(
                "post",
                {
                    "sessionId": "s1",
                    "cwd": uri_ws,
                    "toolName": "view",
                    "toolArgs": {"path": f"{uri_ws}/metrics/kpi.sql"},
                },
            )
            tables["metrics/kpi.sql"] = "SELECT 20;\n"
            blocked = handle_hook("stop", {"sessionId": "s1", "cwd": uri_ws}, max_blocks=1)
            self.assertEqual(blocked.get("decision"), "block")
            self.assertIn("-SELECT 10;", blocked.get("reason", ""))
            self.assertIn("+SELECT 20;", blocked.get("reason", ""))
        finally:
            unregister_substrate_driver("s3-uri")

        # Also verify `--root <state_root>` reconstructs filesystem substrate for status and GC
        fs_ws = os.path.join(self.base, "root_flag_ws")
        os.makedirs(fs_ws)
        _write(os.path.join(fs_ws, "note.txt"), "a\n")
        handle_hook("start", {"sessionId": "r1", "cwd": fs_ws})
        handle_hook(
            "post",
            {"sessionId": "r1", "cwd": fs_ws, "toolName": "view", "toolArgs": {"path": "note.txt"}},
        )
        _run_cli(["finish", "--cwd", fs_ws, "--session", "r1"])
        _write(os.path.join(fs_ws, "note.txt"), "b\n")
        handle_hook("pre", {"sessionId": "r2", "cwd": fs_ws})
        _run_cli(["finish", "--cwd", fs_ws, "--session", "r2"])

        sub_fs = detect_substrate(fs_ws)
        assert isinstance(sub_fs, FilesystemSubstrate)
        rc_st, st_json = _run_cli(["status", "--root", sub_fs.state_root, "--json"])
        self.assertEqual(rc_st, 0)
        parsed_st = json.loads(st_json)
        self.assertEqual(parsed_st["substrate"], "filesystem")
        self.assertEqual(parsed_st["reclaimable_blobs"], 1)

        rc_gc, gc_out = _run_cli(["gc", "--root", sub_fs.state_root, "--no-vacuum"])
        self.assertEqual(rc_gc, 0)
        self.assertIn("blobs 1", gc_out)
        self.assertIn("reclaimed blobs", gc_out)

    def test_validate_directory_blocks_symlinks_invalid_task_and_missing_test(self) -> None:
        from rtxn.validator import Validator

        outer = os.path.join(self.base, "val_outer")
        ws = os.path.join(self.base, "val_ws")
        acc = os.path.join(self.base, "val_acc")
        work = os.path.join(self.base, "val_work")
        os.makedirs(outer)
        os.makedirs(ws)
        os.makedirs(acc)
        _write(os.path.join(outer, "secret.py"), "SECRET = 42\n")
        _try_symlink(os.path.join(outer, "secret.py"), os.path.join(ws, "secret.py"))
        _try_symlink("/nonexistent/broken/target", os.path.join(ws, "broken.txt"))
        _write(
            os.path.join(acc, "task_check.py"),
            "import os, unittest\nclass T(unittest.TestCase):\n"
            "    def test_no_symlink_copied(self):\n"
            "        self.assertFalse(os.path.exists('secret.py'))\n",
        )

        val = Validator(acc, work)
        rep_ok = val.validate_directory(ws, ["check"])
        self.assertTrue(rep_ok.passed, rep_ok.render())

        rep_bad_task = val.validate_directory(ws, ["../escape"])
        self.assertFalse(rep_bad_task.passed)
        self.assertIn("invalid task identifier", rep_bad_task.summary)

        rep_missing = val.validate_directory(ws, ["nonexistent_task"])
        self.assertFalse(rep_missing.passed)
        self.assertIn("missing acceptance test", rep_missing.summary)

    def test_shared_nested_in_git_unborn_git_and_in_tree_state_root(self) -> None:
        outer_git = os.path.join(self.base, "outer_git")
        git(["init", "-q", "-b", "main", outer_git])
        git(["config", "user.email", "t@rtxn.local"], cwd=outer_git)
        git(["config", "user.name", "t"], cwd=outer_git)
        _write(os.path.join(outer_git, "outer.py"), "OUTER = 1\n")
        git(["add", "."], cwd=outer_git)
        git(["commit", "-q", "-m", "outer"], cwd=outer_git)

        # 1) Plain non-Git workspace nested inside an outer Git repo + state_root inside ws
        nested_ws = os.path.join(outer_git, "sub_exp", "plain_ws")
        in_ws_state = os.path.join(nested_ws, "custom_state")
        acc = os.path.join(self.base, "nested_acc")
        _write(os.path.join(nested_ws, "val.txt"), "10\n")
        _write(
            os.path.join(acc, "task_t1.py"),
            "import os, unittest\nclass T(unittest.TestCase):\n"
            "    def test_val_and_no_state_copy(self):\n"
            "        self.assertEqual(open('val.txt').read().strip(), '20')\n"
            "        self.assertFalse(os.path.exists('custom_state'))\n",
        )
        shared.init(in_ws_state, nested_ws, [("A", "t1")])
        layer = shared.Shared(in_ws_state, nested_ws)
        try:
            self.assertEqual(layer.ws, nested_ws)
            self.assertEqual(layer.substrate.kind, "filesystem")
            # custom_state inside nested_ws must never be self-ingested
            self.assertEqual(list(layer.substrate.scan().keys()), ["val.txt"])
            outcome_bad, _ = layer.admit("A", "T1-A", "t1", acc)
            self.assertEqual(outcome_bad, "REJECTED")
            _write(os.path.join(nested_ws, "val.txt"), "20\n")
            outcome_ok, _ = layer.admit("A", "T1-A", "t1", acc)
            self.assertEqual(outcome_ok, "ADMITTED")
        finally:
            layer.close()

        # 2) Unborn Git repo (`git init` with zero commits) must NOT fail-open past failing tests
        unborn_ws = os.path.join(self.base, "unborn_git")
        unborn_state = os.path.join(self.base, "unborn_state")
        git(["init", "-q", "-b", "main", unborn_ws])
        git(["config", "user.email", "t@rtxn.local"], cwd=unborn_ws)
        git(["config", "user.name", "t"], cwd=unborn_ws)
        _write(os.path.join(unborn_ws, "val.txt"), "10\n")
        shared.init(unborn_state, unborn_ws, [("A", "t1")])
        buf = io.StringIO()
        with patch("sys.stdin", io.StringIO("")), patch("sys.stdout", buf):
            shared.main(
                [
                    "stop",
                    "--root",
                    unborn_state,
                    "--workspace",
                    unborn_ws,
                    "--acceptance",
                    acc,
                    "--agent",
                    "A",
                    "--task",
                    "t1",
                ]
            )
        stop_unborn = json.loads(buf.getvalue())
        self.assertEqual(stop_unborn.get("decision"), "block")

        # 3) Parent `state_root` (`--root exp --workspace exp/ws`) & in-place `state_root == ws`
        exp_parent = os.path.join(self.base, "exp_parent")
        child_ws = os.path.join(exp_parent, "ws")
        _write(os.path.join(child_ws, "val.txt"), "10\n")
        _write(os.path.join(child_ws, "tests", "__init__.py"), "")
        _write(
            os.path.join(child_ws, "tests", "test_vis.py"),
            "import unittest\nclass V(unittest.TestCase):\n"
            "    def test_vis(self): self.assertEqual(open('val.txt').read().strip(), '20')\n",
        )
        shared.init(exp_parent, child_ws, [("A", "t1")])
        parent_layer = shared.Shared(exp_parent, child_ws)
        try:
            self.assertIn("val.txt", parent_layer.substrate.scan())
            self.assertEqual(parent_layer.admit("A", "T1-A", "t1", acc)[0], "REJECTED")
            _write(os.path.join(child_ws, "val.txt"), "20\n")
            self.assertEqual(parent_layer.admit("A", "T1-A", "t1", acc)[0], "ADMITTED")
        finally:
            parent_layer.close()

        same_ws = os.path.join(self.base, "same_root_ws")
        _write(os.path.join(same_ws, "val.txt"), "20\n")
        _write(os.path.join(same_ws, "tests", "__init__.py"), "")
        _write(
            os.path.join(same_ws, "tests", "test_vis.py"),
            "import unittest\nclass V(unittest.TestCase):\n"
            "    def test_vis(self): self.assertEqual(open('val.txt').read().strip(), '99')\n",
        )
        shared.init(same_ws, same_ws, [("A", "t1")])
        same_layer = shared.Shared(same_ws, same_ws)
        try:
            self.assertEqual(
                sorted(same_layer.substrate.scan().keys()),
                ["tests/__init__.py", "tests/test_vis.py", "val.txt"],
            )
            # task_t1 passes (val.txt == 20), so REJECTED proves visible tests/test_vis.py ran!
            self.assertEqual(same_layer.admit("A", "T1-A", "t1", acc)[0], "REJECTED")
        finally:
            same_layer.close()

        # 4) `cwd` inside `.git/` or `~/.ssh` must never attach a FilesystemSubstrate
        self.assertIsNone(detect_substrate(os.path.join(outer_git, ".git")))
        fake_ssh = os.path.join(self.base, ".ssh")
        os.makedirs(fake_ssh)
        _write(os.path.join(fake_ssh, "id_ed25519"), "PRIVATE\n")
        self.assertIsNone(detect_substrate(fake_ssh))

    def test_asymmetric_uncached_or_binary_deltas_and_empty_file_transitions(self) -> None:
        ws = os.path.join(self.base, "delta_ws")
        os.makedirs(ws)
        _write(os.path.join(ws, "doc.txt"), "line1\nline2\n")
        with open(os.path.join(ws, "img.bin"), "wb") as handle:
            handle.write(b"\x00\x01\x02")
        _write(os.path.join(ws, "empty.txt"), "")

        handle_hook("start", {"sessionId": "alpha", "cwd": ws})
        for name in ("doc.txt", "img.bin", "empty.txt"):
            handle_hook(
                "post",
                {"sessionId": "alpha", "cwd": ws, "toolName": "view", "toolArgs": {"path": name}},
            )

        # Replace doc.txt with binary content, delete img.bin, and populate empty.txt
        with open(os.path.join(ws, "doc.txt"), "wb") as handle:
            handle.write(b"\x89PNG\x00binary_now")
        os.unlink(os.path.join(ws, "img.bin"))
        _write(os.path.join(ws, "empty.txt"), "now populated\n")

        stop_reply = handle_hook("stop", {"sessionId": "alpha", "cwd": ws}, max_blocks=1)
        reason = stop_reply.get("reason", "")
        self.assertEqual(stop_reply.get("decision"), "block")
        # Must NOT fabricate `-line1` deletion diff when new version is binary/uncached!
        self.assertNotIn("-line1", reason)
        self.assertIn("binary or uncached file updated", reason)
        # Binary deletion must say deleted, NOT `0 changed line(s)`!
        self.assertIn("binary or uncached file deleted", reason)
        # Genuine 0-byte -> text transition MUST render real `+now populated` diff!
        self.assertIn("+now populated", reason)

    def test_subdirectory_relative_paths_and_container_isolation(self) -> None:
        # Container dir with a nested git repo should not slurp the git repo or hijack siblings
        container = os.path.join(self.base, "projects_hub")
        nested_git = os.path.join(container, "repo_a")
        git(["init", "-q", "-b", "main", nested_git])
        _write(os.path.join(nested_git, "code.py"), "A = 1\n")
        _write(os.path.join(container, "scratch.txt"), "hi\n")
        handle_hook("start", {"sessionId": "hub_sess", "cwd": container})
        sub_hub = detect_substrate(container)
        assert isinstance(sub_hub, FilesystemSubstrate)
        self.assertNotIn("repo_a/code.py", sub_hub.scan())

        sibling_paper = os.path.join(container, "vldb_paper")
        sections = os.path.join(sibling_paper, "sections")
        os.makedirs(sections)
        _write(os.path.join(sibling_paper, "eval.tex"), "ROOT EVAL\n")
        _write(os.path.join(sibling_paper, "results.csv"), "v=1\n")
        _write(os.path.join(sections, "eval.tex"), "SECTION EVAL v1\n")

        # Sibling project under multi-repo container resolves to sibling_paper, NOT container!
        sub_paper = detect_substrate(sibling_paper)
        assert isinstance(sub_paper, FilesystemSubstrate)
        self.assertEqual(sub_paper.workspace, sibling_paper)
        handle_hook("start", {"sessionId": "writer", "cwd": sibling_paper})

        # Relative reads from `sections/` resolve against `sections/` (`sections/eval.tex`)
        handle_hook("start", {"sessionId": "sec_reader", "cwd": sections})
        handle_hook(
            "post",
            {
                "sessionId": "sec_reader",
                "cwd": sections,
                "toolName": "view",
                "toolArgs": {"path": "eval.tex"},
            },
        )
        handle_hook(
            "post",
            {
                "sessionId": "sec_reader",
                "cwd": sections,
                "toolName": "view",
                "toolArgs": {"path": "../results.csv"},
            },
        )

        # Editing ROOT `eval.tex` must NOT trigger a false alarm on `sec_reader`!
        _write(os.path.join(sibling_paper, "eval.tex"), "ROOT EVAL CHANGED\n")
        self.assertEqual(
            handle_hook("stop", {"sessionId": "sec_reader", "cwd": sections}, max_blocks=1), {}
        )

        # Editing `results.csv` (read via `../results.csv`) MUST block `sec_reader`!
        _write(os.path.join(sibling_paper, "results.csv"), "v=2\n")
        blocked = handle_hook("stop", {"sessionId": "sec_reader", "cwd": sections}, max_blocks=1)
        self.assertEqual(blocked.get("decision"), "block")
        self.assertIn("results.csv changed", blocked.get("reason", ""))

        # `rtxn install --repo sections` installs into `sibling_paper/.github/hooks/rtxn.json`
        rc_inst, out_inst = _run_cli(["install", "--repo", sections])
        self.assertEqual(rc_inst, 0)
        self.assertIn(os.path.join(sibling_paper, ".github", "hooks", "rtxn.json"), out_inst)

    def test_fail_open_on_bad_substrate_env_private_modes_and_executable_scripts(self) -> None:
        import stat
        import subprocess
        import sys

        from rtxn.projections import evaluate_projection
        from rtxn.store import open_store
        from rtxn.validator import Validator

        ws = os.path.join(self.base, "perm_ws")
        acc = os.path.join(self.base, "perm_acc")
        work = os.path.join(self.base, "perm_work")
        os.makedirs(ws)
        os.makedirs(acc)
        if os.name == "nt":
            script = os.path.join(ws, "calc.py")
            _write(script, "print(42)\n")
            _write(
                os.path.join(acc, "task_exec.py"),
                "import subprocess, sys, unittest\nclass T(unittest.TestCase):\n"
                "    def test_exec(self):\n"
                "        cmd = [sys.executable, 'calc.py']\n"
                "        out = subprocess.check_output(cmd, text=True).strip()\n"
                "        self.assertEqual(out, '42')\n",
            )
        else:
            script = os.path.join(ws, "calc.sh")
            _write(script, "#!/bin/sh\necho 42\n")
            os.chmod(script, 0o755)
            _write(
                os.path.join(acc, "task_exec.py"),
                "import subprocess, unittest\nclass T(unittest.TestCase):\n"
                "    def test_exec(self):\n"
                "        out = subprocess.check_output(['./calc.sh'], text=True).strip()\n"
                "        self.assertEqual(out, '42')\n",
            )
        rep = Validator(acc, work).validate_directory(ws, ["exec"])
        self.assertTrue(rep.passed, rep.render())

        _write(os.path.join(ws, "rates.csv"), "index,us\nbtree,210\nours,100\n")
        handle_hook("start", {"sessionId": "p1", "cwd": ws})
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(os.stat(self.rtxn_home).st_mode), 0o700)
            self.assertEqual(
                stat.S_IMODE(os.stat(os.path.join(self.rtxn_home, "workspaces")).st_mode), 0o700
            )

        # Projection read on FilesystemSubstrate suppresses unrelated row edits and fires on target
        sub_perm = detect_substrate(ws)
        assert isinstance(sub_perm, FilesystemSubstrate)
        cur_map = sub_perm.scan()
        proj = evaluate_projection(sub_perm.get_text(cur_map["rates.csv"]), "csv:btree")
        assert proj is not None
        with open_store(os.path.join(sub_perm.state_root, "txn.db")) as st_db, st_db.tx() as c:
            c.execute(
                "INSERT INTO projection_read(txn, path, query, blob, digest) VALUES (?,?,?,?,?)",
                ("S-p1", "rates.csv", "csv:btree", cur_map["rates.csv"], proj.digest),
            )
        # Edit `ours` row only -> btree projection unchanged -> stop NOT blocked!
        _write(os.path.join(ws, "rates.csv"), "index,us\nbtree,210\nours,95\n")
        self.assertEqual(handle_hook("stop", {"sessionId": "p1", "cwd": ws}, max_blocks=1), {})
        # Edit `btree` row -> btree projection changed -> stop IS blocked!
        _write(os.path.join(ws, "rates.csv"), "index,us\nbtree,130\nours,95\n")
        blocked_proj = handle_hook("stop", {"sessionId": "p1", "cwd": ws}, max_blocks=1)
        self.assertEqual(blocked_proj.get("decision"), "block")
        self.assertIn("rates.csv changed", blocked_proj.get("reason", ""))

        # Invalid RTXN_SUBSTRATE in hook subprocess must fail open (exit 0, empty stderr)
        repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        cp = subprocess.run(
            [sys.executable, "-B", "-m", "rtxn", "hook", "start"],
            input=json.dumps({"sessionId": "x", "cwd": ws}),
            capture_output=True,
            text=True,
            env={**os.environ, "RTXN_SUBSTRATE": "no_such_substrate", "PYTHONPATH": repo_root},
            timeout=15,
        )
        self.assertEqual(cp.returncode, 0)
        self.assertEqual(cp.stderr, "")

    def test_cross_workspace_absolute_path_and_cd_routing(self) -> None:
        paper_dir = os.path.join(self.base, "overleaf_paper")
        os.makedirs(paper_dir)
        _write(os.path.join(paper_dir, "VLDB.tex"), "\\section{Intro}\n")
        _write(os.path.join(paper_dir, "AGENTS.md"), "Paper rules\n")

        untracked_misc = os.path.join(self.base, "misc_downloads")
        os.makedirs(untracked_misc)
        _write(os.path.join(untracked_misc, "notes.txt"), "scratch\n")

        code_repo = os.path.join(self.base, "rtxn_repo")
        code_sub = os.path.join(code_repo, "sub")
        os.makedirs(code_sub)
        git(["init", "-q", "-b", "main", code_repo])
        git(["config", "user.email", "t@rtxn.local"], cwd=code_repo)
        git(["config", "user.name", "t"], cwd=code_repo)
        _write(os.path.join(code_repo, "engine.py"), "LIMIT = 10\n")
        _write(os.path.join(code_repo, "AGENTS.md"), "Repo rules v1\n")
        _write(os.path.join(code_sub, "helper.py"), "H = 1\n")
        git(["add", "."], cwd=code_repo)
        git(["commit", "-q", "-m", "init"], cwd=code_repo)

        target_py = os.path.join(code_repo, "engine.py")

        # Viewing an unmarked non-Git outside folder does NOT auto-create a spurious DB
        handle_hook("start", {"sessionId": "alpha-xws", "cwd": paper_dir})
        handle_hook(
            "post",
            {
                "sessionId": "alpha-xws",
                "cwd": paper_dir,
                "toolName": "view",
                "toolArgs": {"path": os.path.join(untracked_misc, "notes.txt")},
            },
        )
        _, misc_status = _run_cli(["status", "--cwd", untracked_misc])
        self.assertIn("no database initialized", misc_status)

        # Alpha reads absolute path in code_repo AND relative AGENTS.md in paper_dir
        handle_hook(
            "pre",
            {
                "sessionId": "alpha-xws",
                "cwd": paper_dir,
                "toolName": "view",
                "toolArgs": {"path": target_py},
            },
        )
        handle_hook(
            "post",
            {
                "sessionId": "alpha-xws",
                "cwd": paper_dir,
                "toolName": "view",
                "toolArgs": {"path": target_py},
            },
        )
        handle_hook(
            "post",
            {
                "sessionId": "alpha-xws",
                "cwd": paper_dir,
                "toolName": "view",
                "toolArgs": {"path": "AGENTS.md"},
            },
        )
        # Relative read of AGENTS.md in paper_dir must NOT pollute code_repo's read_set!
        _write(os.path.join(code_repo, "AGENTS.md"), "Repo rules v2\n")
        self.assertEqual(handle_hook("stop", {"sessionId": "alpha-xws", "cwd": paper_dir}), {})

        # Alpha also reads sub/helper.py via quoted `cd "..." && cat helper.py`
        cmd_cd = f'set -e\ncd "{code_sub}" && cat helper.py'
        handle_hook(
            "pre",
            {
                "sessionId": "alpha-xws",
                "cwd": paper_dir,
                "toolName": "bash",
                "toolArgs": {"command": cmd_cd},
            },
        )
        handle_hook(
            "post",
            {
                "sessionId": "alpha-xws",
                "cwd": paper_dir,
                "toolName": "bash",
                "toolArgs": {"command": cmd_cd},
            },
        )

        # Beta sitting in paper_dir edits engine.py and helper.py in code_repo
        handle_hook("start", {"sessionId": "beta-xws", "cwd": paper_dir})
        handle_hook(
            "pre",
            {
                "sessionId": "beta-xws",
                "cwd": paper_dir,
                "toolName": "edit",
                "toolArgs": {"path": target_py},
            },
        )
        _write(target_py, "LIMIT = 50\n")
        _write(os.path.join(code_sub, "helper.py"), "H = 2\n")
        handle_hook(
            "post",
            {
                "sessionId": "beta-xws",
                "cwd": paper_dir,
                "toolName": "edit",
                "toolArgs": {"path": target_py},
            },
        )

        # Alpha stops in paper_dir -> blocked with [workspace: ...] tag and both diffs!
        stop_reply = handle_hook("stop", {"sessionId": "alpha-xws", "cwd": paper_dir}, max_blocks=2)
        self.assertEqual(stop_reply.get("decision"), "block")
        reason = stop_reply.get("reason", "")
        self.assertIn(f"[workspace: {code_repo}]", reason)
        self.assertIn("engine.py changed (S-beta-xws)", reason)
        self.assertIn("sub/helper.py changed (S-beta-xws)", reason)
        self.assertIn("-LIMIT = 10", reason)
        self.assertIn("+LIMIT = 50", reason)


if __name__ == "__main__":
    unittest.main()
