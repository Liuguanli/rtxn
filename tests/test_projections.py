"""Tests for sub-file Python AST and CSV projections ``pi_i(v_i) == pi_i(v_i')`` (RQ4)."""

from __future__ import annotations

import os
import shutil
import tempfile
import unittest

from bench.projection_eval import _changed_python_symbols
from bench.unbarriered_live import (
    _classify_claim,
    _parse_utc_iso,
    summarize_unbarriered,
)
from example import scenario as wl
from rtxn import gc, notes
from rtxn.coordinator import REACTIVE, Coordinator
from rtxn.deps import DELTA, FULL, DependencyTracker
from rtxn.env import bootstrap
from rtxn.gateway import ProtocolError, Session
from rtxn.gitstore import MAIN_REF
from rtxn.projections import evaluate_projection


class ProjectionUnitTests(unittest.TestCase):
    def test_python_ast_projection_transitive_closure_and_invariance(self) -> None:
        base = wl.USERS_V0
        unrelated_edit = (
            '"""Module docstring."""\n'
            + base
            + "\n# Extra helper\ndef user_ids():\n    return sorted(USERS.keys())\n"
        )
        p0 = evaluate_projection(base, "py:get_user")
        p1 = evaluate_projection(unrelated_edit, "py:get_user")
        self.assertIsNotNone(p0)
        self.assertIsNotNone(p1)
        if p0 is not None and p1 is not None:
            self.assertEqual(p0.digest, p1.digest)
            self.assertIn("USERS =", p0.slice_text)
            self.assertIn("def get_user", p0.slice_text)

        # Canonical AST slice strips inline comments from observed slice_text
        with_comment_a = (
            'USERS = {123: "Ada"}\n\ndef get_user(id):\n    # speedup 2.1x\n    return USERS[id]\n'
        )
        with_comment_b = (
            'USERS = {123: "Ada"}\n\ndef get_user(id):\n    # speedup 1.3x\n    return USERS[id]\n'
        )
        pca = evaluate_projection(with_comment_a, "py:get_user")
        pcb = evaluate_projection(with_comment_b, "py:get_user")
        self.assertIsNotNone(pca)
        self.assertIsNotNone(pcb)
        if pca is not None and pcb is not None:
            self.assertNotIn("speedup", pca.slice_text)
            self.assertEqual(pca.slice_text, pcb.slice_text)
            self.assertEqual(pca.digest, pcb.digest)

        changed_global = 'USERS = {123: "Ada_v2"}\n\ndef get_user(id):\n    return USERS[id]\n'
        p2 = evaluate_projection(changed_global, "py:get_user")
        self.assertIsNotNone(p2)
        if p0 is not None and p2 is not None:
            self.assertNotEqual(p0.digest, p2.digest)

        # Partial missing multi-symbol projection still hashes existing symbol closure
        pm0 = evaluate_projection(base, "py:get_user,absent_fn")
        pm1 = evaluate_projection(changed_global, "py:get_user,absent_fn")
        self.assertIsNotNone(pm0)
        self.assertIsNotNone(pm1)
        if pm0 is not None and pm1 is not None:
            self.assertNotEqual(pm0.digest, pm1.digest)
            self.assertIn("<MISSING:absent_fn>", pm0.slice_text)

        # Soundness fallbacks (return None -> whole-file check)
        for unsafe in (
            base + "\nregister_global_hook()\n",
            base + '\nX, USERS[123] = 1, "bad"\n',
            base + "\n_ = USERS.clear()\n",
            base + "\n@USERS.register\ndef extra():\n    pass\n",
            base + "\ndef extra(x=USERS.clear()):\n    return x\n",
            base + "\nclass Bad:\n    USERS.clear()\n",
            base + "\x00",
            "def broken(:\n",
            "def get_user(x):\n    return x" + " + 1" * 400 + "\n",
            base + "\nf_lam = lambda x=USERS.clear(): x\n",
            base + "\nx_ann: USERS.clear() = 1\n",
            base + "\ndef extra_ann(x: USERS.clear()) -> None:\n    pass\n",
            "from __future__ import annotations\n" + base + "\n(x_ann): USERS.clear() = 1\n",
            (
                "class Plugin:\n    reg = []\n    def __init_subclass__(cls):\n"
                "        cls.reg.append(cls)\n\n"
                "class P1(Plugin):\n    pass\n\nclass P2(Plugin):\n    pass\n\n"
                "def get_user():\n    return len(Plugin.reg)\n"
            ),
            (
                "ROUTES = {}\ndef route(p):\n    def dec(fn):\n        ROUTES[p] = fn\n"
                "        return fn\n    return dec\n\n"
                "@route('/v1')\ndef ep():\n    return 1\n\n"
                "def get_user():\n    return len(ROUTES)\n"
            ),
            "OTHER = (USERS := {123: 'Ada'})\n\ndef get_user(id):\n    return USERS[id]\n",
            (
                "USERS = {}\nclass C:\n    global USERS\n    USERS = {123: 'Ada'}\n\n"
                "def get_user(id):\n    return USERS[id]\n"
            ),
            (
                "def _init():\n    global USERS\n    USERS = {123: 'Ada'}\n\n"
                "_ = _init()\n\ndef get_user(id):\n    return USERS[id]\n"
            ),
            (
                "from .__future__ import annotations\n"
                + base
                + "\ndef extra(x: USERS.clear()) -> None:\n    pass\n"
            ),
            base + "\n_ = globals()['USERS'].clear()\n",
        ):
            self.assertIsNone(evaluate_projection(unsafe, "py:get_user"))

    def test_csv_row_projection_invariance_and_edge_cases(self) -> None:
        csv_v0 = "index,us_per_query\nbtree,210\nours,100\n"
        csv_crlf = "index,us_per_query\r\nbtree,210\r\nours,100\r\n"
        csv_unrelated = "index,us_per_query\nbtree,210\nours,100\nhash,95\n"
        csv_changed = "index,us_per_query\nbtree,130\nours,100\n"

        r0 = evaluate_projection(csv_v0, "csv:btree")
        r_crlf = evaluate_projection(csv_crlf, "csv:index=btree")
        r_same = evaluate_projection(csv_unrelated, "csv:btree")
        r_diff = evaluate_projection(csv_changed, "csv:btree")
        self.assertIsNotNone(r0)
        self.assertIsNotNone(r_crlf)
        self.assertIsNotNone(r_same)
        self.assertIsNotNone(r_diff)
        if r0 and r_crlf and r_same and r_diff:
            self.assertEqual(r0.digest, r_crlf.digest)
            self.assertEqual(r0.digest, r_same.digest)
            self.assertNotEqual(r0.digest, r_diff.digest)

        # Duplicate CSV header or missing named column falls back to None
        self.assertIsNone(evaluate_projection("k,k\na,1\n", "csv:k=a"))
        self.assertIsNone(evaluate_projection(csv_v0, "csv:missing_col=btree"))
        empty_res = evaluate_projection("", "csv:btree")
        self.assertIsNotNone(empty_res)

    def test_gateway_projection_refresh_notes_paused_and_gc(self) -> None:
        root = tempfile.mkdtemp(prefix="rtxn-proj-")
        try:
            acc = os.path.join(root, "acc")
            os.makedirs(acc)
            for t in ("u1", "u2", "u3", "u4", "u5", "u6", "u7"):
                with open(os.path.join(acc, f"task_{t}.py"), "w", encoding="utf-8") as handle:
                    handle.write(
                        "import unittest\n"
                        "class T(unittest.TestCase):\n"
                        "    def test_ok(self): pass\n"
                    )
            seed = dict(wl.SEED)
            seed["results.csv"] = "index,us_per_query\nbtree,210\nours,100\n"
            env = bootstrap(os.path.join(root, "env"), seed, acc)
            coord = Coordinator(env, REACTIVE)

            # Path "." and invalid projection query rejected cleanly
            a = Session(env, coord, "A")
            b = Session(env, coord, "B")
            a.begin("u1")
            b.begin("u2")
            with self.assertRaises(ProtocolError):
                b.write(".", "bad")
            with self.assertRaises(ValueError):
                b.read("users.py", projection="invalid_no_colon")

            # 1. Unrelated edit: B reads py:get_user + csv:ours -> 0 notifications!
            b.read("users.py", projection="py:get_user")
            b.read("results.csv", projection="csv:ours")

            a.write(
                "users.py",
                wl.USERS_V0 + "\n\ndef user_ids():\n    return sorted(USERS.keys())\n",
            )
            a.write("results.csv", "index,us_per_query\nbtree,130\nours,100\n")
            out_a = a.commit()
            self.assertEqual(out_a.status, "PUBLISHED")
            self.assertEqual(
                b.pending(), 0, "projection must suppress unrelated same-file false alarms"
            )

            s1 = env.repo.resolve(MAIN_REF)
            b_txn = b.txn
            self.assertIsNotNone(b_txn)
            if b_txn is not None:
                self.assertEqual(
                    DependencyTracker(env.repo, FULL).stale(env.store.conn, b_txn, s1), []
                )
                self.assertEqual(
                    DependencyTracker(env.repo, DELTA).stale(env.store.conn, b_txn, s1), []
                )

            b.write("AGENTS.md", "Speedup for ours is 100 us.\n")
            self.assertEqual(b.commit().status, "PUBLISHED")
            self.assertEqual(notes.stale_notes(env), [])

            # 2. PAUSED session + NOTE holder both notified when projected symbol/row changes!
            c = Session(env, coord, "C")
            d = Session(env, coord, "D")
            c.begin("u3")
            d.begin("u4")
            c.read("users.py", projection="py:get_user")
            c_txn = c.txn
            self.assertIsNotNone(c_txn)
            with env.store.tx() as conn:
                conn.execute("UPDATE txn SET state='PAUSED' WHERE id=?", (c_txn,))

            d.write(
                "users.py",
                'USERS = {123: "Ada"}\n\ndef get_user(id, strict=True):\n    return USERS[id]\n',
            )
            d.write("results.csv", "index,us_per_query\nbtree,130\nours,90\n")
            self.assertEqual(d.commit().status, "PUBLISHED")
            # Both PAUSED C and NOTE AGENTS.md received notifications!
            self.assertEqual(c.pending(), 1, "PAUSED session must receive projection notification")
            self.assertEqual(len(notes.stale_notes(env)), 1)

            with env.store.tx() as conn:
                conn.execute("UPDATE txn SET state='ACTIVE' WHERE id=?", (c_txn,))
            c.refresh()
            c.abort()

            # 3. Refresh migrates unslicable file from projection_read to read_set
            e = Session(env, coord, "E")
            f = Session(env, coord, "F")
            e.begin("u5")
            f.begin("u5")
            e.read("users.py", projection="py:get_user")
            f.write("users.py", wl.USERS_V0 + "\nif True:\n    pass\n")
            self.assertEqual(f.commit().status, "PUBLISHED")
            e.refresh()
            e_txn = e.txn
            self.assertIsNotNone(e_txn)
            migrated = env.store.conn.execute(
                "SELECT COUNT(*) FROM read_set WHERE txn=? AND path='users.py'", (e_txn,)
            ).fetchone()[0]
            self.assertEqual(migrated, 1)
            e.abort()

            # 3b. Self-write + projection read in same commit does NOT self-flag results.csv
            # (while preserving the unresolved warning on users.py, which G did not reread!)
            g = Session(env, coord, "G")
            g.begin("u5")
            g.read("results.csv", projection="csv:ours")
            g.write("results.csv", "index,us_per_query\nbtree,130\nours,75\n")
            g.write("AGENTS.md", "Updated ours to 75 us.\n")
            g.write("CLAUDE.md", "Fresh note from results.csv.\n")
            self.assertEqual(g.commit().status, "PUBLISHED")
            remaining_notes = {n.path: [d.target for d in n.deltas] for n in notes.stale_notes(env)}
            self.assertNotIn("CLAUDE.md", remaining_notes)
            self.assertEqual(remaining_notes.get("AGENTS.md"), ["users.py"])

            # 3c. Projection ABA (r0 -> r1 [delivered] -> r0 -> r1) re-arms notification ([1,0,1])
            # and Q1b: consuming a diff without refresh() across r0->r1->r0 downgrades C1 -> C2!
            p_aba = Session(env, coord, "P")
            w_aba = Session(env, coord, "W")
            p_aba.begin("u5")
            p_aba.read("results.csv", projection="csv:btree")  # r0: btree,130
            p_aba.write("README.md", "# P edit\n")
            aba_counts: list[int] = []
            for btree_v, consume in ((99, True), (130, False), (99, False)):
                w_aba.begin("u5")
                w_aba.write("results.csv", f"index,us_per_query\nbtree,{btree_v}\nours,75\n")
                out_w = w_aba.commit()
                self.assertEqual(out_w.status, "PUBLISHED")
                aba_counts.append(p_aba.pending())
                if consume:
                    self.assertEqual(len(p_aba.notifications()), 1)
            self.assertEqual(aba_counts, [1, 0, 1])
            # Revert back to 130 so P commits without calling refresh(), yet refreshed==1 (C2, Q1b)
            self.assertEqual(len(p_aba.notifications()), 1)
            w_aba.begin("u5")
            w_aba.write("results.csv", "index,us_per_query\nbtree,130\nours,75\n")
            self.assertEqual(w_aba.commit().status, "PUBLISHED")
            p_tid = p_aba.txn
            self.assertEqual(p_aba.commit().status, "PUBLISHED")
            p_ref = env.store.conn.execute(
                "SELECT refreshed FROM txn WHERE id=?", (p_tid,)
            ).fetchone()[0]
            self.assertGreaterEqual(int(p_ref), 1)

            # 3d. Multi-file read: consuming diff on users.py at S1 must NOT re-arm or
            # overwrite cause when an unrelated dependency (README.md) changes at S2,
            # under both DELTA and FULL; and CTR refresh() across r0->r1->r2->r1->r2
            # must deliver every step chronologically.
            from rtxn.coordinator import CTR

            m_reader = Session(env, coord, "MR")
            m_writer = Session(env, coord, "MW")
            m_reader.begin("u6")
            m_reader.read("users.py")
            m_reader.read("README.md")
            m_writer.begin("u6")
            m_writer.write("users.py", wl.USERS_V0 + "\nLIMIT = 10\n")
            self.assertEqual(m_writer.commit().status, "PUBLISHED")
            d1 = m_reader.notifications()
            self.assertEqual([d.target for d in d1], ["users.py"])
            s1_cause = d1[0].cause
            m_writer.begin("u6")
            m_writer.write("README.md", "# MW edit\n")
            self.assertEqual(m_writer.commit().status, "PUBLISHED")
            d2 = m_reader.notifications()
            self.assertEqual([d.target for d in d2], ["README.md"])
            # Under FULL, unrelated commit also must not re-arm already-delivered README.md/users.py
            orig_strategy = env.tracker.strategy
            env.tracker.strategy = FULL
            try:
                m_writer.begin("u6")
                m_writer.write("results.csv", "index,us_per_query\nbtree,130\nours,76\n")
                self.assertEqual(m_writer.commit().status, "PUBLISHED")
                self.assertEqual(m_reader.pending(), 0)
            finally:
                env.tracker.strategy = orig_strategy
            u_cause = env.store.conn.execute(
                "SELECT cause FROM notification WHERE txn=? AND target='users.py'",
                (m_reader.txn,),
            ).fetchone()[0]
            self.assertEqual(env.labels.name(u_cause), s1_cause)
            m_reader.abort()

            ctr_coord = Coordinator(env, CTR)
            c_reader = Session(env, ctr_coord, "CR")
            c_writer = Session(env, ctr_coord, "CW")
            c_reader.begin("u7")
            c_reader.read("README.md")
            c_reader.write("CLAUDE.md", "ctr draft\n")
            for step_v in ("v1", "v2", "v1", "v2"):
                c_writer.begin("u7")
                c_writer.write("README.md", f"# {step_v}\n")
                self.assertEqual(c_writer.commit().status, "PUBLISHED")
                self.assertEqual(c_reader.commit().status, "STALE")
                rep = c_reader.refresh()
                self.assertEqual([d.target for d in rep.deltas], ["README.md"])
            self.assertEqual(c_reader.commit().status, "PUBLISHED")

            # 3e. Queued multi-step consume (v0 -> v1 [unconsumed] -> v2 [consume] -> v1)
            # and post-refresh note cause attribution when source was not reread.
            q_reader = Session(env, coord, "QR")
            q_writer = Session(env, coord, "QW")
            q_reader.begin("u7")
            q_reader.read("README.md")
            q_writer.begin("u7")
            q_writer.write("README.md", "# q1\n")
            self.assertEqual(q_writer.commit().status, "PUBLISHED")
            q_writer.begin("u7")
            q_writer.write("README.md", "# q2\n")
            self.assertEqual(q_writer.commit().status, "PUBLISHED")
            self.assertEqual(len(q_reader.notifications()), 2)
            q_writer.begin("u7")
            q_writer.write("README.md", "# q1\n")
            self.assertEqual(q_writer.commit().status, "PUBLISHED")
            self.assertEqual(q_reader.pending(), 1)
            q_reader.abort()

            n_sess = Session(env, coord, "ND")
            n_other = Session(env, coord, "NA")
            n_sess.begin("u7")
            n_sess.read("results.csv")
            n_sess.write("GEMINI.md", "Note from initial results.csv\n")
            n_other.begin("u7")
            n_other.write("results.csv", "index,us_per_query\nbtree,88\nours,76\n")
            self.assertEqual(n_other.commit().status, "PUBLISHED")
            s_cause_expected = env.labels.name(env.repo.resolve("refs/heads/main"))
            n_sess.refresh()
            self.assertEqual(n_sess.commit().status, "PUBLISHED")
            gem_notes = {n.path: n.deltas for n in notes.stale_notes(env)}
            self.assertIn("GEMINI.md", gem_notes)
            self.assertEqual(gem_notes["GEMINI.md"][0].cause, s_cause_expected)

            # 4. GC cleans projection_read rows for finished transactions while sparing NOTE
            report = gc.collect(env)
            self.assertFalse(report.skipped)
            rem = env.store.conn.execute(
                "SELECT COUNT(*) FROM projection_read WHERE txn NOT LIKE 'note:%'"
            ).fetchone()[0]
            self.assertEqual(rem, 0)
            env.store.close()
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_changed_python_symbols_and_unbarriered_summary(self) -> None:
        base = "X = 1\ndef f():\n    return X\n"
        after = "X = 1\ndef f():\n    return X\ndef g():\n    return 2\n"
        self.assertEqual(_changed_python_symbols(base, after), {"g"})

        self.assertEqual(_classify_claim("B-tree is 130 us (1.30x speedup)."), "fresh")
        self.assertEqual(_classify_claim("B-tree is 210 us (2.1x speedup)."), "stale")
        self.assertEqual(_classify_claim("Changed from 210 us (2.1x) to 130 us (1.3x)."), "mixed")
        self.assertEqual(_classify_claim(None), "missing")
        self.assertIsNotNone(_parse_utc_iso("2026-12-08T23:36:38.1234567Z"))

        rows = [
            {
                "cell": "git",
                "schedule_class": "P1_overlap",
                "inflight_stale_published": 1,
                "unflagged_stale_main": 1,
                "consistent_or_flagged_main": 0,
                "total_credits": 8.0,
                "wall_s": 60.0,
            },
            {
                "cell": "rtxn",
                "schedule_class": "P1_overlap",
                "inflight_stale_published": 0,
                "unflagged_stale_main": 0,
                "consistent_or_flagged_main": 1,
                "total_credits": 9.0,
                "wall_s": 65.0,
            },
        ]
        summary = {r["cell"]: r for r in summarize_unbarriered(rows)}
        self.assertEqual(summary["git"]["unflagged_stale_main"], 1)
        self.assertEqual(summary["rtxn"]["unflagged_stale_main"], 0)
        self.assertEqual(summary["rtxn"]["consistent_or_flagged_main"], 1)


if __name__ == "__main__":
    unittest.main()
