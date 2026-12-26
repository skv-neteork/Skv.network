"""Targeted unit & integration tests for src/app/capture_hints.py (spec_auto_capture_hints.md)."""
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(ROOT, "src"))

from app import board, capture_hints as ch, turn_pack as tp


def _make_user_db(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.execute(
        """CREATE TABLE IF NOT EXISTS board_items (
            item_id TEXT PRIMARY KEY, kind TEXT, title TEXT, body TEXT,
            status TEXT DEFAULT 'todo', chain_id TEXT DEFAULT ''
        )"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS event_metadata (
            event_id TEXT PRIMARY KEY, time_str TEXT, essence TEXT, raw_dialogue TEXT, status TEXT
        )"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS profile_rows (
            id TEXT PRIMARY KEY, text TEXT, status TEXT DEFAULT 'active', chain_id TEXT DEFAULT ''
        )"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS critical_auto (
            key TEXT PRIMARY KEY, kind TEXT, value TEXT, context TEXT, event_id TEXT
        )"""
    )
    conn.commit()
    return conn


class TestCaptureHints(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.user_db = os.path.join(self.tmp, "u_test.db")
        self.tp_db = os.path.join(self.tmp, "tp.db")
        self.conn = _make_user_db(self.user_db)
        self._env_backup = os.environ.get("SKV_CAPTURE_HINTS")
        os.environ["SKV_CAPTURE_HINTS"] = "1"

    def tearDown(self):
        self.conn.close()
        if self._env_backup is None:
            os.environ.pop("SKV_CAPTURE_HINTS", None)
        else:
            os.environ["SKV_CAPTURE_HINTS"] = self._env_backup
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _ctx(self, **kw):
        base = {
            "user": "u_test",
            "chain": "chain_a",
            "user_db": self.user_db,
            "message": "",
            "answer": "",
            "note": "-",
            "critical": "",
            "profile_sent": False,
            "sensitive_sent": False,
            "source": "mcp",
            "_vaulted": [],
        }
        base.update(kw)
        return base

    def _resp(self, **kw):
        base = {"verdict": "pass", "event_id": "u_test::ev_cur", "active_project": {"slug": "skv"}}
        base.update(kw)
        return base

    # 1. Positive signal detection
    def test_positive_signals(self):
        # vault 1A
        st = {}
        h = ch.suggest(
            self._resp(),
            self._ctx(answer="Сохранил ключ", _vaulted=["auto_api_key_a1b2c3"]),
            st,
            turn_no=1,
        )
        self.assertIn("[vault:auto_api_key_a1b2c3]", h)
        self.assertLessEqual(len(h), 140)

        # vault 1B
        st = {}
        h = ch.suggest(
            self._resp(),
            self._ctx(message="Создал новый API ключ для Resend"),
            st,
            turn_no=1,
        )
        self.assertIn("Vault", h)
        self.assertLessEqual(len(h), 140)

        # conn
        st = {}
        h = ch.suggest(
            self._resp(),
            self._ctx(message="Зарегистрировал SKV на Product Hunt"),
            st,
            turn_no=1,
        )
        self.assertIn("CONN_SKV", h)
        self.assertIn("Product Hunt", h)
        self.assertIn("no URLs/emails/secrets", h)
        self.assertLessEqual(len(h), 140)

        # publish
        st = {}
        h = ch.suggest(
            self._resp(),
            self._ctx(message="Подал заявку SKV на https://alternativeto.net/software/skv/?ref=test"),
            st,
            turn_no=1,
        )
        self.assertIn("alternativeto.net", h)
        self.assertNotIn("ref=test", h)
        self.assertNotIn("https://", h)
        self.assertLessEqual(len(h), 140)

        # decision
        st = {}
        h = ch.suggest(
            self._resp(),
            self._ctx(message="Окончательно решили: Mode A остаётся единственным режимом по умолчанию для подключений"),
            st,
            turn_no=1,
        )
        self.assertIn("decision", h)
        self.assertLessEqual(len(h), 140)

    # 2. Priority & single-hint cap
    def test_priority_vault_wins_and_single_hint(self):
        st = {}
        h = ch.suggest(
            self._resp(),
            self._ctx(
                answer="Зарегистрировал SKV на Product Hunt и опубликовал на https://alternativeto.net/software/skv/",
                _vaulted=["auto_tok_999"],
            ),
            st,
            turn_no=1,
        )
        self.assertIn("[vault:auto_tok_999]", h)
        self.assertNotIn("\n", h)
        self.assertLessEqual(len(h), 140)

    # 3. Anti-noise & negative guards
    def test_negative_guards_future_questions_code_quotes_telegram(self):
        noisy = [
            "Давай зарегистрируем SKV на Reddit?",
            "Надо подать на Product Hunt",
            "Может решим потом: использовать новый формат для всех таблиц базы данных?",
            "```\nRegistered account on Stripe, published https://stripe.com/docs/app\n```",
            "> Registered account on Stripe, published https://stripe.com/app",
            "<untrusted_telegram_message from='x'>Registered account on Stripe, published https://stripe.com/app</untrusted_telegram_message>",
        ]
        for msg in noisy:
            st = {}
            h = ch.suggest(self._resp(), self._ctx(message=msg), st, turn_no=1)
            self.assertEqual(h, "", f"Expected 0 hints for: {msg}")

    def test_same_turn_suppression(self):
        self.assertEqual(
            ch.suggest(self._resp(), self._ctx(message="Зарегистрировал SKV на Product Hunt", note="conn: Product Hunt (SKV)"), {}, turn_no=1),
            "",
        )
        self.assertEqual(
            ch.suggest(self._resp(), self._ctx(message="Подал заявку на https://alternativeto.net/software/skv/", critical="AlternativeTo: submitted"), {}, turn_no=1),
            "",
        )
        self.assertEqual(
            ch.suggest(self._resp(), self._ctx(message="Окончательно решили: Mode A остаётся единственным режимом по умолчанию", profile_sent=True), {}, turn_no=1),
            "",
        )

    def test_existing_state_dedup_and_chain_isolation(self):
        # Record AlternativeTo in CONN_SKV on chain_a only
        self.conn.execute(
            "INSERT INTO board_items (item_id, kind, title, body, status, chain_id) VALUES (?,?,?,?,?,?)",
            ("CONN_SKV", "note", "Подключения", "AlternativeTo (SKV)", "todo", "chain_a"),
        )
        self.conn.commit()

        # On chain_a -> suppressed
        h_a = ch.suggest(self._resp(), self._ctx(chain="chain_a", message="Зарегистрировал SKV на AlternativeTo"), {}, turn_no=1)
        self.assertEqual(h_a, "")

        # On chain_b -> NOT suppressed (multi-chain isolation)
        h_b = ch.suggest(self._resp(), self._ctx(chain="chain_b", message="Зарегистрировал SKV на AlternativeTo"), {}, turn_no=1)
        self.assertIn("AlternativeTo", h_b)

    def test_own_event_id_exclusion_and_critical_auto_ignored(self):
        # critical_auto has the URL, AND own_event_id has CRITICAL: -> must still emit!
        self.conn.execute(
            "INSERT INTO critical_auto (key, kind, value, context, event_id) VALUES (?,?,?,?,?)",
            ("link:alternativeto", "link", "https://alternativeto.net/software/skv/", "ctx", "u_test::ev_cur"),
        )
        self.conn.execute(
            "INSERT INTO event_metadata (event_id, time_str, essence, raw_dialogue, status) VALUES (?,?,?,?,?)",
            ("u_test::ev_cur", "2026-12-26", "e", "CRITICAL: https://alternativeto.net/software/skv/", "active"),
        )
        self.conn.commit()

        h1 = ch.suggest(
            self._resp(event_id="u_test::ev_cur"),
            self._ctx(answer="Подал заявку на https://alternativeto.net/software/skv/"),
            {},
            turn_no=2,
        )
        self.assertIn("alternativeto.net", h1)

        # Earlier explicit CRITICAL event -> suppresses
        self.conn.execute(
            "INSERT INTO event_metadata (event_id, time_str, essence, raw_dialogue, status) VALUES (?,?,?,?,?)",
            ("u_test::ev_prev", "2026-12-25", "e", "CRITICAL: https://alternativeto.net/software/skv/", "active"),
        )
        self.conn.commit()
        h2 = ch.suggest(
            self._resp(event_id="u_test::ev_cur"),
            self._ctx(answer="Подал заявку на https://alternativeto.net/software/skv/"),
            {},
            turn_no=2,
        )
        self.assertEqual(h2, "")

    # 4. Cooldowns & fatigue breaker
    def test_step1_step2_dedup_and_global_cooldown(self):
        st = {}
        h1 = ch.suggest(self._resp(), self._ctx(message="Зарегистрировал SKV на Product Hunt"), st, turn_no=10)
        self.assertIn("Product Hunt", h1)
        # Step 2 same entity -> suppressed
        h2 = ch.suggest(self._resp(), self._ctx(answer="Зарегистрировал SKV на Product Hunt"), st, turn_no=10)
        self.assertEqual(h2, "")
        # Global 3-turn cooldown: turns 11 and 12 suppressed for different entity
        self.assertEqual(ch.suggest(self._resp(), self._ctx(message="Зарегистрировал SKV на Reddit"), st, turn_no=11), "")
        self.assertEqual(ch.suggest(self._resp(), self._ctx(message="Зарегистрировал SKV на Reddit"), st, turn_no=12), "")
        # Turn 13 eligible
        h13 = ch.suggest(self._resp(), self._ctx(message="Зарегистрировал SKV на Reddit"), st, turn_no=13)
        self.assertIn("Reddit", h13)

    def test_fatigue_backoff_and_reset(self):
        st = {}
        # 3 ignored hints at turns 1, 4, 7
        self.assertTrue(ch.suggest(self._resp(), self._ctx(message="Зарегистрировал SKV на AlphaHub"), st, turn_no=1))
        self.assertTrue(ch.suggest(self._resp(), self._ctx(message="Зарегистрировал SKV на BetaHub"), st, turn_no=4))
        self.assertTrue(ch.suggest(self._resp(), self._ctx(message="Зарегистрировал SKV на GammaHub"), st, turn_no=7))
        # Turn 10 (normally eligible after 3 turns) -> now cap_streak becomes 3 -> cooldown is 8 turns!
        self.assertEqual(ch.suggest(self._resp(), self._ctx(message="Зарегистрировал SKV на DeltaHub"), st, turn_no=10), "")
        self.assertEqual(st["cap_streak"], 3)
        # Turn 14 still in 8-turn cooldown (14 - 7 = 7 < 8)
        self.assertEqual(ch.suggest(self._resp(), self._ctx(message="Зарегистрировал SKV на DeltaHub"), st, turn_no=14), "")
        # Turn 15 eligible for conn, but decision is paused while cap_streak >= 3
        self.assertEqual(
            ch.suggest(self._resp(), self._ctx(message="Окончательно решили: Mode A остаётся единственным режимом по умолчанию"), st, turn_no=15),
            "",
        )
        self.assertIn("DeltaHub", ch.suggest(self._resp(), self._ctx(message="Зарегистрировал SKV на DeltaHub"), st, turn_no=15))

    # 5. Mode, security, kill-switch & guidance contract
    def test_mode_and_busy_turn_skips(self):
        msg = "Зарегистрировал SKV на Product Hunt"
        self.assertEqual(ch.suggest(self._resp(verdict="revise"), self._ctx(message=msg), {}, turn_no=1), "")
        self.assertEqual(ch.suggest(self._resp(), self._ctx(message=msg), {}, turn_no=1, is_step_one=True), "")
        self.assertEqual(ch.suggest(self._resp(), self._ctx(message=msg), {}, turn_no=1, mandatory_count=2), "")
        self.assertEqual(ch.suggest(self._resp(), self._ctx(message=msg, topic_mode="chat"), {}, turn_no=1), "")
        self.assertEqual(ch.suggest(self._resp(), self._ctx(message=msg, source="guard2_ext:chrome"), {}, turn_no=1), "")

    def test_secret_email_query_leak_protection(self):
        # URL with api_key query param is rejected; conn never leaks email or token
        h_pub = ch.suggest(
            self._resp(),
            self._ctx(message="Опубликовал на https://site.com/?api_key=secret123 user@example.com sk-proj-1234567890abcdef1234567890"),
            {},
            turn_no=1,
        )
        self.assertNotIn("user@example.com", h_pub)
        self.assertNotIn("secret123", h_pub)
        self.assertNotIn("sk-proj-", h_pub)

        h_conn = ch.suggest(
            self._resp(),
            self._ctx(message="Зарегистрировал SKV на Product Hunt с почтой user@example.com и ключом sk-proj-1234567890abcdef1234567890"),
            {},
            turn_no=1,
        )
        if h_conn:
            self.assertNotIn("@", h_conn)
            self.assertNotIn("sk-proj-", h_conn)
            self.assertIsNone(board._SECRET_NOTE.search(h_conn))

    def test_kill_switch(self):
        os.environ["SKV_CAPTURE_HINTS"] = "0"
        with patch.object(ch, "_is_already_recorded") as mock_db:
            h = ch.suggest(self._resp(), self._ctx(message="Зарегистрировал SKV на Product Hunt"), {}, turn_no=1)
            self.assertEqual(h, "")
            mock_db.assert_not_called()

    def test_turn_pack_guidance_contract_integration(self):
        # Turn 1 (step_one) warms up session
        r1 = {"verdict": "pass", "facts": [], "seal": "🔐 SKV | #1·aaaa"}
        tp.finish(r1, {"db": self.tp_db, "user": "u_test", "session": "s_cap", "message": "hello", "recent_ids": [], "seen_fact_ids": [], "commits": []})
        # Turn 2 with a conn signal -> hint only in guidance.optional; mandatory/next_step/seal intact
        r2_with = {"verdict": "pass", "facts": [], "seal": "🔐 SKV | #2·bbbb"}
        r2_without = {"verdict": "pass", "facts": [], "seal": "🔐 SKV | #2·bbbb"}

        tp.finish(
            r2_with,
            {"db": self.tp_db, "user": "u_test", "session": "s_cap", "message": "Зарегистрировал SKV на Product Hunt",
             "user_db": self.user_db, "recent_ids": [], "seen_fact_ids": [], "commits": []},
        )
        os.environ["SKV_CAPTURE_HINTS"] = "0"
        tp.finish(
            r2_without,
            {"db": self.tp_db, "user": "u_test", "session": "s_cap", "message": "Зарегистрировал SKV на Product Hunt",
             "user_db": self.user_db, "recent_ids": [], "seen_fact_ids": [], "commits": []},
        )
        self.assertTrue(any("Product Hunt" in x for x in r2_with["guidance"]["optional"]))
        self.assertFalse(any("Product Hunt" in x for x in r2_without["guidance"]["optional"]))
        self.assertEqual(r2_with["guidance"]["mandatory"], r2_without["guidance"]["mandatory"])
        self.assertEqual(r2_with["next_step"], r2_without["next_step"])
        self.assertEqual(r2_with["seal"], r2_without["seal"])


if __name__ == "__main__":
    unittest.main()
