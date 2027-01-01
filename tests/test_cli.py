"""End-to-end tests for ``rtxn.cli``: status, GC + VACUUM, pause/resume, migration, and hooks."""

from __future__ import annotations

import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from collections.abc import Iterator
from contextlib import contextmanager, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from rtxn.cli import _scan_workspace, build_copilot_hooks_config, handle_hook, main, resolve_target
from rtxn.gitstore import git
from rtxn.store import Store


def _init_git_repo(root: str) -> None:
    git(["init", "-q", "-b", "main", root])
    git(["config", "user.email", "test@rtxn.local"], cwd=root)
    git(["config", "user.name", "test"], cwd=root)
    with open(os.path.join(root, "app.py"), "w", encoding="utf-8") as handle:
        handle.write("VALUE = 1\n")
    with open(os.path.join(root, "config.json"), "w", encoding="utf-8") as handle:
        handle.write('{"timeout": 10}\n')
    with open(os.path.join(root, "README.md"), "w", encoding="utf-8") as handle:
        handle.write("# Demo\n")
    git(["add", "."], cwd=root)
    git(["commit", "-q", "-m", "initial"], cwd=root)


def _run_cli(argv: list[str]) -> tuple[int, str]:
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = main(argv)
    return rc, buf.getvalue()


@contextmanager
def _turn_workspace() -> Iterator[str]:
    with (
        tempfile.TemporaryDirectory() as ws,
        tempfile.TemporaryDirectory() as home,
        patch.dict(os.environ, {"RTXN_HOME": home}),
    ):
        yield ws


class RtxnCliLifecycleTests(unittest.TestCase):
    def test_legacy_sqlite_schema_migrates_to_paused_preserving_rows_and_fks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, "legacy.db")
            conn = sqlite3.connect(db_path)
            conn.executescript(
                """
                CREATE TABLE txn(
                  id TEXT PRIMARY KEY, agent TEXT NOT NULL, task TEXT NOT NULL,
                  snapshot TEXT NOT NULL,
                  state TEXT NOT NULL
                    CHECK (state IN ('ACTIVE','REPAIR','COMMITTED','ABORTED','NOTE')),
                  workspace TEXT NOT NULL, commit_oid TEXT);
                CREATE TABLE read_set(
                  txn TEXT NOT NULL REFERENCES txn(id), path TEXT NOT NULL, blob TEXT NOT NULL,
                  PRIMARY KEY (txn, path));
                INSERT INTO txn VALUES ('T1', 'A', 'task', 's0', 'ACTIVE', '/ws', NULL);
                INSERT INTO read_set VALUES ('T1', 'app.py', 'b0');
                """
            )
            conn.close()

            with Store(db_path) as store:
                with store.tx() as c:
                    c.execute("UPDATE txn SET state='PAUSED' WHERE id='T1'")
                row = store.conn.execute("SELECT state FROM txn WHERE id='T1'").fetchone()
                self.assertEqual(row["state"], "PAUSED")
                r_cnt = store.conn.execute(
                    "SELECT COUNT(*) FROM read_set WHERE txn='T1'"
                ).fetchone()[0]
                self.assertEqual(r_cnt, 1)
                with self.assertRaises(sqlite3.IntegrityError):
                    with store.tx() as c:
                        c.execute(
                            "INSERT INTO read_set(txn, path, blob) VALUES ('NO_SUCH_TXN', 'x', 'b')"
                        )

    def test_passive_out_of_band_rollback_detection(self) -> None:
        with tempfile.TemporaryDirectory() as repo:
            _init_git_repo(repo)
            handle_hook("start", {"sessionId": "alpha", "cwd": repo, "source": "startup"})
            handle_hook("pre", {"sessionId": "alpha", "cwd": repo, "toolName": "edit"})
            with open(os.path.join(repo, "app.py"), "w", encoding="utf-8") as handle:
                handle.write("VALUE = 2\n")
            reply1 = handle_hook(
                "post",
                {
                    "sessionId": "alpha",
                    "cwd": repo,
                    "toolName": "edit",
                    "toolArgs": {"path": "app.py"},
                },
            )
            self.assertEqual(reply1, {})

            git(["checkout", "--", "app.py"], cwd=repo)

            handle_hook("pre", {"sessionId": "alpha", "cwd": repo, "toolName": "view"})
            reply2 = handle_hook(
                "post",
                {
                    "sessionId": "alpha",
                    "cwd": repo,
                    "toolName": "view",
                    "toolArgs": {"path": "README.md"},
                },
            )
            ctx = reply2.get("additionalContext", "")
            self.assertIn("app.py changed (external)", ctx)
            self.assertIn("-VALUE = 2", ctx)
            self.assertIn("+VALUE = 1", ctx)

    def test_passive_copilot_prompt_delivers_external_diff_once_after_stop(self) -> None:
        with _turn_workspace() as repo:
            _init_git_repo(repo)
            session = {"sessionId": "alpha", "cwd": repo}
            handle_hook("start", session)
            handle_hook("post", {**session, "toolName": "view", "path": "config.json"})
            self.assertEqual(handle_hook("stop", session), {})

            # Same session, no sessionEnd or new sessionStart between turns.
            Path(repo, "config.json").write_text('{"timeout": 60}\n', encoding="utf-8")
            reply = handle_hook("prompt", {**session, "prompt": "What is the timeout?"})
            ctx = reply["additionalContext"]
            self.assertIn("config.json changed (external)", ctx)
            self.assertEqual(ctx.count('-{"timeout": 10}'), 1)
            self.assertEqual(ctx.count('+{"timeout": 60}'), 1)
            self.assertEqual(handle_hook("post", {**session, "toolName": "bash"}), {})
            self.assertEqual(handle_hook("stop", session), {})
            self.assertEqual(handle_hook("prompt", session), {})
            _, out = _run_cli(["status", "--cwd", repo, "--json"])
            self.assertEqual(json.loads(out)["sessions"][0]["writes"], 0)

    def test_passive_prompt_delivers_stale_note_via_user_prompt_submit(self) -> None:
        for product in ("claude", "codex"):
            with self.subTest(product=product), _turn_workspace() as repo:
                _init_git_repo(repo)
                writer = {"session_id": "writer", "cwd": repo}
                reader = {"session_id": "reader", "cwd": repo}
                handle_hook("start", writer, product=product)
                read = {**writer, "tool_name": "Read", "file_path": "config.json"}
                handle_hook("post", read, product=product)
                Path(repo, "AGENTS.md").write_text("Timeout is 10s.\n", encoding="utf-8")
                edit = {**writer, "tool_name": "Edit", "file_path": "AGENTS.md"}
                handle_hook("post", edit, product=product)
                self.assertEqual(handle_hook("start", reader, product=product), {})

                source = Path(repo, "config.json")
                source.write_text('{"timeout": 60}\n', encoding="utf-8")
                reply = handle_hook("prompt", reader, product=product)["hookSpecificOutput"]
                self.assertEqual(reply["hookEventName"], "UserPromptSubmit")
                self.assertIn("AGENTS.md depends on config.json", reply["additionalContext"])
                self.assertIn('+{"timeout": 60}', reply["additionalContext"])
                self.assertEqual(handle_hook("prompt", reader, product=product), {})
                other = {**reader, "session_id": "other"}
                self.assertIn("hookSpecificOutput", handle_hook("start", other, product=product))
                self.assertEqual(handle_hook("prompt", other, product=product), {})
                source.write_text('{"timeout": 30}\n', encoding="utf-8")
                changed = handle_hook("prompt", reader, product=product)["hookSpecificOutput"]
                self.assertIn('+{"timeout": 30}', changed["additionalContext"])

    def test_activation_rechecks_reads_without_a_queued_notice(self) -> None:
        with _turn_workspace() as ws:
            source = Path(ws, "results.csv")
            source.write_text("1.3x\n", encoding="utf-8")
            reader = {"sessionId": "reader", "cwd": ws}
            handle_hook("start", reader)
            handle_hook("post", {**reader, "toolName": "view", "path": source.name})
            source.write_text("3.5x\n", encoding="utf-8")
            handle_hook("pre", {"sessionId": "observer", "cwd": ws})
            target = resolve_target(cwd=ws)
            assert target is not None
            with Store(target.db_url) as store, store.tx() as conn:
                conn.execute("DELETE FROM notification WHERE txn='S-reader'")
            self.assertIn("+3.5x", handle_hook("prompt", reader)["additionalContext"])
            self.assertEqual(handle_hook("prompt", reader), {})
            source.unlink()
            self.assertIn("results.csv changed", handle_hook("start", reader)["additionalContext"])

    def test_prompt_propagates_registered_notes_and_clears_after_reversion(self) -> None:
        with _turn_workspace() as ws:
            source = Path(ws, "results.csv")
            source.write_text("old", encoding="utf-8")
            previous = source.name
            for i, name in enumerate(("AGENTS.md", "CLAUDE.md", "GEMINI.md")):
                writer = {"sessionId": f"author{i}", "cwd": ws}
                handle_hook("start", writer)
                handle_hook("post", {**writer, "toolName": "view", "path": previous})
                Path(ws, name).write_text("derived", encoding="utf-8")
                handle_hook("post", {**writer, "toolName": "create", "path": name})
                previous = name
            reader = {"sessionId": "reader", "cwd": ws}
            source.write_text("new", encoding="utf-8")
            ctx = handle_hook("prompt", reader)["additionalContext"]
            self.assertIn("GEMINI.md depends on stale CLAUDE.md", ctx)
            self.assertEqual(ctx.count("Stale note warning:"), 3)
            _, status = _run_cli(["status", "--cwd", ws, "--json"])
            self.assertCountEqual(
                [n["path"] for n in json.loads(status)["notes"] if n["stale"]],
                ["AGENTS.md", "CLAUDE.md", "GEMINI.md"],
            )
            self.assertEqual(handle_hook("prompt", reader), {})
            source.write_text("old", encoding="utf-8")
            self.assertEqual(handle_hook("prompt", reader), {})
            _, status = _run_cli(["status", "--cwd", ws, "--json"])
            self.assertFalse(any(n["stale"] for n in json.loads(status)["notes"]))
            source.write_text("new", encoding="utf-8")
            self.assertIn("GEMINI.md", handle_hook("prompt", reader)["additionalContext"])

    def test_manual_resume_queues_changes_until_the_agent_runs(self) -> None:
        with _turn_workspace() as ws:
            source = Path(ws, "results.csv")
            source.write_text("1.3x\n", encoding="utf-8")
            reader = {"sessionId": "reader", "cwd": ws}
            handle_hook("start", reader)
            handle_hook("post", {**reader, "toolName": "view", "path": source.name})
            handle_hook("end", reader)
            source.write_text("3.5x\n", encoding="utf-8")
            _run_cli(["resume", "--cwd", ws, "--session", "missing"])
            _, unchanged = _run_cli(["status", "--cwd", ws, "--json"])
            self.assertEqual(json.loads(unchanged)["pending_notifications"], 0)
            _run_cli(["resume", "--cwd", ws, "--session", "reader"])
            _, status = _run_cli(["status", "--cwd", ws, "--json"])
            self.assertEqual(json.loads(status)["sessions"][0]["pending_notifications"], 1)
            self.assertIn("+3.5x", handle_hook("prompt", reader)["additionalContext"])

    def test_reopen_recurring_change_and_show_all_targets_before_large_diff(self) -> None:
        with _turn_workspace() as ws:
            source = Path(ws, "a.csv")
            small = Path(ws, "b.csv")
            source.write_text("old\n", encoding="utf-8")
            small.write_text("old\n", encoding="utf-8")
            reader = {"sessionId": "reader", "cwd": ws}
            handle_hook("start", reader)
            for path in (source, small):
                handle_hook("post", {**reader, "toolName": "view", "path": path.name})
            large = "B" * 9000 + "\n"
            source.write_text(large, encoding="utf-8")
            small.write_text("new\n", encoding="utf-8")
            ctx = handle_hook("prompt", reader)["additionalContext"]
            self.assertIn("a.csv", ctx)
            self.assertIn("b.csv", ctx)
            source.write_text("old\n", encoding="utf-8")
            handle_hook("prompt", reader)
            _run_cli(["finish", "--cwd", ws, "--session", "reader"])
            source.write_text(large, encoding="utf-8")
            self.assertIn("a.csv changed", handle_hook("prompt", reader)["additionalContext"])

    def test_long_primary_diff_preserves_secondary_workspace_warnings(self) -> None:
        with _turn_workspace() as ws, tempfile.TemporaryDirectory() as other:
            _init_git_repo(other)
            source = Path(ws, "results.csv")
            source.write_text("old\n", encoding="utf-8")
            reader = {"sessionId": "reader", "cwd": ws}
            handle_hook("start", reader)
            for path in (source, Path(other, "config.json")):
                handle_hook("post", {**reader, "toolName": "view", "path": str(path)})
            source.write_text("B" * 9000, encoding="utf-8")
            Path(other, "config.json").write_text("new\n", encoding="utf-8")
            ctx = handle_hook("prompt", reader)["additionalContext"]
            self.assertIn("results.csv changed", ctx)
            self.assertIn(f"[workspace: {os.path.realpath(other)}]", ctx)
            self.assertIn("config.json changed", ctx)

    def test_note_preflight_does_not_compare_another_git_worktree(self) -> None:
        with _turn_workspace() as ws, tempfile.TemporaryDirectory() as other:
            _init_git_repo(ws)
            git(["worktree", "add", "-q", "--detach", other, "HEAD"], cwd=ws)
            writer = {"sessionId": "writer", "cwd": ws}
            handle_hook("start", writer)
            handle_hook("post", {**writer, "toolName": "view", "path": "config.json"})
            Path(ws, "AGENTS.md").write_text("Timeout is 10s.\n", encoding="utf-8")
            handle_hook("post", {**writer, "toolName": "edit", "path": "AGENTS.md"})
            Path(other, "config.json").write_text('{"timeout": 15}\n', encoding="utf-8")
            self.assertEqual(handle_hook("prompt", {"sessionId": "other", "cwd": other}), {})
            self.assertEqual(handle_hook("prompt", writer), {})

    def test_same_session_in_linked_worktrees_keeps_warnings_separate(self) -> None:
        with _turn_workspace() as ws, tempfile.TemporaryDirectory() as other:
            _init_git_repo(ws)
            git(["worktree", "add", "-q", "--detach", other, "HEAD"], cwd=ws)
            reader = {"sessionId": "reader", "cwd": ws}
            sibling = {**reader, "cwd": other}
            handle_hook("start", reader)
            handle_hook("post", {**reader, "toolName": "view", "path": "app.py"})
            Path(ws, "app.py").write_text("VALUE = 2\n", encoding="utf-8")
            handle_hook("pre", {"sessionId": "observer", "cwd": ws})
            self.assertEqual(handle_hook("prompt", sibling), {})
            handle_hook("post", {**sibling, "toolName": "view", "path": "app.py"})
            self.assertEqual(handle_hook("stop", sibling), {})
            self.assertEqual(handle_hook("stop", reader).get("decision"), "block")

    def test_cursor_prompt_scans_without_acknowledging_undeliverable_context(self) -> None:
        with _turn_workspace() as ws:
            source = Path(ws, "results.csv")
            source.write_text("1.3x\n", encoding="utf-8")
            reader = {"conversation_id": "cur", "workspace_roots": [ws]}
            handle_hook("start", reader, product="cursor")
            read = {**reader, "tool_name": "read_file", "file_path": source.name}
            handle_hook("post", read, product="cursor")
            source.write_text("3.5x\n", encoding="utf-8")
            reply = handle_hook("prompt", reader, product="cursor")
            self.assertEqual(reply, {"continue": True})
            _, status = _run_cli(["status", "--cwd", ws, "--json"])
            self.assertEqual(json.loads(status)["sessions"][0]["pending_notifications"], 1)
            edit = {**reader, "hook_event_name": "afterFileEdit", "file_path": "draft.md"}
            self.assertEqual(handle_hook("post", edit, product="cursor"), {})
            result = handle_hook("post", reader, product="cursor")
            self.assertIn("+3.5x", result["additional_context"])
            self.assertEqual(handle_hook("post", reader, product="cursor"), {})

    def test_cross_session_rollback_blocks_stop_and_codex_format(self) -> None:
        with tempfile.TemporaryDirectory() as repo:
            _init_git_repo(repo)
            handle_hook("start", {"sessionId": "alpha", "cwd": repo})
            handle_hook("pre", {"sessionId": "alpha", "cwd": repo})
            with open(os.path.join(repo, "app.py"), "w", encoding="utf-8") as handle:
                handle.write("VALUE = 99\n")
            handle_hook(
                "post",
                {
                    "sessionId": "alpha",
                    "cwd": repo,
                    "toolName": "edit",
                    "toolArgs": {"path": "app.py"},
                },
            )

            handle_hook("start", {"sessionId": "beta", "cwd": repo})
            handle_hook("pre", {"sessionId": "beta", "cwd": repo})
            with open(os.path.join(repo, "app.py"), "w", encoding="utf-8") as handle:
                handle.write("VALUE = 1\n")
            handle_hook(
                "post",
                {
                    "sessionId": "beta",
                    "cwd": repo,
                    "toolName": "edit",
                    "toolArgs": {"path": "app.py"},
                },
            )

            stop_reply = handle_hook("stop", {"sessionId": "alpha", "cwd": repo}, max_blocks=1)
            self.assertEqual(stop_reply.get("decision"), "block")
            self.assertIn("app.py changed (S-beta)", stop_reply.get("reason", ""))

    def test_session_pause_gc_resume_and_note_deletion(self) -> None:
        with tempfile.TemporaryDirectory() as repo:
            _init_git_repo(repo)
            handle_hook("start", {"sessionId": "old", "cwd": repo})
            handle_hook(
                "post",
                {
                    "sessionId": "old",
                    "cwd": repo,
                    "toolName": "view",
                    "toolArgs": {"path": "README.md"},
                },
            )
            _run_cli(["finish", "--cwd", repo, "--session", "old"])

            handle_hook("start", {"sessionId": "alpha", "cwd": repo})
            handle_hook("pre", {"sessionId": "alpha", "cwd": repo})
            handle_hook(
                "post",
                {
                    "sessionId": "alpha",
                    "cwd": repo,
                    "toolName": "view",
                    "toolArgs": {"path": "config.json"},
                },
            )
            handle_hook("pre", {"sessionId": "alpha", "cwd": repo})
            with open(os.path.join(repo, "AGENTS.md"), "w", encoding="utf-8") as handle:
                handle.write("# Notes\nTimeout is 10s.\n")
            handle_hook(
                "post",
                {
                    "sessionId": "alpha",
                    "cwd": repo,
                    "toolName": "edit",
                    "toolArgs": {"path": "AGENTS.md"},
                },
            )
            handle_hook("end", {"sessionId": "alpha", "cwd": repo, "reason": "user_exit"})

            # Human-readable status + dry-run GC
            rc_txt, out_txt = _run_cli(["status", "--cwd", repo])
            self.assertEqual(rc_txt, 0)
            self.assertIn("PAUSED (1 resumable)", out_txt)
            self.assertIn("Pinned notes:", out_txt)
            _, dry_txt = _run_cli(["gc", "--cwd", repo, "--dry-run"])
            self.assertIn("dry run:", dry_txt)

            # Default GC preserves PAUSED + NOTE while cleaning COMMITTED "old"
            rc_gc, out_gc = _run_cli(["gc", "--cwd", repo])
            self.assertEqual(rc_gc, 0)
            self.assertIn("deleted rows:", out_gc)

            # Manual resume / pause round-trip
            _, res_txt = _run_cli(["resume", "--cwd", repo, "--session", "alpha"])
            self.assertIn("updated 1 session(s) -> ACTIVE", res_txt)
            _, pau_txt = _run_cli(["pause", "--cwd", repo, "--all"])
            self.assertIn("updated 1 session(s) -> PAUSED", pau_txt)

            # Modify config.json while PAUSED -> resume injects diff + stale note warning
            with open(os.path.join(repo, "config.json"), "w", encoding="utf-8") as handle:
                handle.write('{"timeout": 60}\n')
            resume_reply = handle_hook(
                "start", {"sessionId": "alpha", "cwd": repo, "source": "resume"}
            )
            ctx = resume_reply.get("additionalContext", "")
            self.assertIn("Resumed session S-alpha", ctx)
            self.assertIn("config.json changed (external)", ctx)
            self.assertIn("Stale note warning: AGENTS.md", ctx)

            # Deleting AGENTS.md removes its NOTE holder and clears stale note warnings
            os.remove(os.path.join(repo, "AGENTS.md"))
            handle_hook("pre", {"sessionId": "alpha", "cwd": repo})
            _, status_json = _run_cli(["status", "--cwd", repo, "--json"])
            self.assertEqual(json.loads(status_json)["notes"], [])

            # --include-paused retires PAUSED sessions too
            handle_hook("end", {"sessionId": "alpha", "cwd": repo})
            _run_cli(["gc", "--cwd", repo, "--include-paused"])
            _, status_final = _run_cli(["status", "--cwd", repo, "--json"])
            self.assertEqual(json.loads(status_final)["sessions"], [])

    def test_symlink_outside_workspace_is_not_scanned(self) -> None:
        with tempfile.TemporaryDirectory() as outer, tempfile.TemporaryDirectory() as repo:
            secret = os.path.join(outer, "secret.txt")
            with open(secret, "w", encoding="utf-8") as handle:
                handle.write("TOP_SECRET\n")
            _init_git_repo(repo)
            try:
                os.symlink(secret, os.path.join(repo, "leak.txt"))
            except OSError as exc:
                if getattr(exc, "winerror", None) == 1314:
                    self.skipTest("Windows symlink privilege unavailable")
                raise
            scanned = _scan_workspace(repo)
            self.assertNotIn("leak.txt", scanned)

    def test_multi_product_install_and_windows_hook_protocols(self) -> None:
        with tempfile.TemporaryDirectory() as ws, tempfile.TemporaryDirectory() as home:
            with open(os.path.join(ws, "data.csv"), "w", encoding="utf-8") as handle:
                handle.write("k,v\nbtree,210\n")
            # Pre-populate Claude settings to verify non-destructive hook merge
            claude_dir = os.path.join(ws, ".claude")
            os.makedirs(claude_dir, exist_ok=True)
            with open(os.path.join(claude_dir, "settings.local.json"), "w", encoding="utf-8") as h:
                json.dump({"permissions": {"allow": ["Bash(git:*)"]}}, h)

            with patch.dict(os.environ, {"RTXN_HOME": home}):
                rc, out = _run_cli(["install", "--repo", ws, "--target", "all"])
                self.assertEqual(rc, 0)
                self.assertIn(".github", out)
                self.assertIn(".claude", out)
                self.assertIn(".codex", out)
                self.assertIn(".cursor", out)

                copilot = json.loads(Path(ws, ".github", "hooks", "rtxn.json").read_text())
                prompt = copilot["hooks"]["userPromptSubmitted"][0]
                self.assertIn("rtxn hook prompt", prompt["bash"])
                self.assertIn("rtxn hook prompt", prompt["powershell"])
                claude_cfg = json.loads(
                    Path(ws, ".claude", "settings.local.json").read_text(encoding="utf-8")
                )
                self.assertEqual(claude_cfg["permissions"], {"allow": ["Bash(git:*)"]})
                self.assertIn("PostToolUse", claude_cfg["hooks"])
                claude_cmd = claude_cfg["hooks"]["PostToolUse"][0]["hooks"][0]["command"]
                self.assertIn("--product claude", claude_cmd)

                codex_cfg = json.loads(
                    Path(ws, ".codex", "hooks.json").read_text(encoding="utf-8")
                )
                codex_hook = codex_cfg["hooks"]["PostToolUse"][0]["hooks"][0]
                self.assertIn("--product codex", codex_hook["command"])
                self.assertIn("--product codex", codex_hook["commandWindows"])
                for cfg, product in [(claude_cfg, "claude"), (codex_cfg, "codex")]:
                    command = cfg["hooks"]["UserPromptSubmit"][0]["hooks"][0]["command"]
                    self.assertIn(f"hook prompt --product {product}", command)

                cursor_cfg = json.loads(
                    Path(ws, ".cursor", "hooks.json").read_text(encoding="utf-8")
                )
                self.assertIn("afterFileEdit", cursor_cfg["hooks"])
                self.assertEqual(cursor_cfg["hooks"]["stop"][0]["loop_limit"], 6)
                self.assertIn("sessionStart", cursor_cfg["hooks"])
                self.assertIn(
                    "hook prompt", cursor_cfg["hooks"]["beforeSubmitPrompt"][0]["command"]
                )

                # Verify Claude Code hookSpecificOutput & Cursor conversation_id / followup_message
                handle_hook(
                    "start",
                    {"conversation_id": "cur-1", "workspace_roots": [ws]},
                    product="cursor",
                )
                handle_hook(
                    "post",
                    {
                        "conversation_id": "cur-1",
                        "workspace_roots": [ws],
                        "tool_name": "read_file",
                        "file_path": "data.csv",
                    },
                    product="cursor",
                )
                with open(os.path.join(ws, "data.csv"), "w", encoding="utf-8") as handle:
                    handle.write("k,v\nbtree,130\n")
                cur_stop = handle_hook(
                    "stop",
                    {"conversation_id": "cur-1", "workspace_roots": [ws]},
                    product="cursor",
                    max_blocks=1,
                )
                self.assertIn("followup_message", cur_stop)
                self.assertIn("+btree,130", cur_stop["followup_message"])

                # Verify direct `python -B rtxn/__main__.py` invocation without PYTHONPATH
                entry_py = os.path.join(
                    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                    "rtxn",
                    "__main__.py",
                )
                env_no_py = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
                env_no_py["RTXN_HOME"] = home
                cp_claude = subprocess.run(
                    [sys.executable, "-B", entry_py, "hook", "start", "--product", "claude"],
                    input=json.dumps({"session_id": "cl-1", "cwd": ws}),
                    capture_output=True,
                    text=True,
                    env=env_no_py,
                    timeout=15,
                )
                self.assertEqual(cp_claude.returncode, 0)

    def test_install_quoting_user_scope_and_module_entrypoint(self) -> None:
        cfg = build_copilot_hooks_config("/opt/my dir/it's $(evil)", "/usr/bin/py 3")
        bash_cmd = cfg["hooks"]["sessionStart"][0]["bash"]
        ps_cmd = cfg["hooks"]["sessionStart"][0]["powershell"]
        self.assertIn("'/opt/my dir/it'\"'\"'s $(evil)'", bash_cmd)
        self.assertIn("'/usr/bin/py 3'", bash_cmd)
        self.assertIn("'/opt/my dir/it''s $(evil)'", ps_cmd)
        self.assertIn("& '/usr/bin/py 3'", ps_cmd)

        with tempfile.TemporaryDirectory() as home:
            with patch.dict(os.environ, {"COPILOT_HOME": home}):
                rc, out = _run_cli(["install", "--user"])
                self.assertEqual(rc, 0)
                self.assertIn("Installed rtxn Copilot hooks", out)
                with self.assertRaises(FileExistsError):
                    _run_cli(["install", "--user"])
                rc2, _ = _run_cli(["install", "--user", "--force"])
                self.assertEqual(rc2, 0)

        # Subprocess `python3 -m rtxn` entrypoint + malformed stdin hook fail-open
        repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with tempfile.TemporaryDirectory() as rtxn_home:
            sub_env = {
                **os.environ,
                "RTXN_HOME": rtxn_home,
                "PYTHONPATH": repo_root,
            }
            cp = subprocess.run(
                [sys.executable, "-B", "-m", "rtxn", "hook", "start"],
                input="null",
                capture_output=True,
                text=True,
                env=sub_env,
                timeout=15,
            )
            self.assertEqual(cp.returncode, 0)


if __name__ == "__main__":
    unittest.main()
