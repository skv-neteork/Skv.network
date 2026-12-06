import os
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from app import digest_check
from app import gloss_note


class TestDigestCheck(unittest.TestCase):
    def test_rare_tokens_latin_and_digits(self):
        tokens = digest_check.rare_tokens("Fix bug 42 and deploy")
        self.assertIn("fix", tokens)
        self.assertIn("bug", tokens)
        self.assertIn("42", tokens)
        self.assertIn("deplo", tokens)

    def test_rare_tokens_path_identifier_dot(self):
        tokens = digest_check.rare_tokens("/root/x.py foo_bar foo.bar foo()")
        self.assertIn("/root/x.py", tokens)
        self.assertIn("foo_bar", tokens)
        self.assertIn("foo.bar", tokens)
        self.assertIn("foo", tokens)   # foo() is stripped to a Latin word

    def test_rare_tokens_cyrillic_stemming(self):
        tokens = digest_check.rare_tokens("деплой деплоя идёт")
        self.assertIn("депло", tokens)
        self.assertNotIn("идёт", tokens)

    def test_check_digest_empty(self):
        ok, reason = digest_check.check_digest("   ", "src")
        self.assertFalse(ok)
        self.assertEqual(reason, "empty")

    def test_check_digest_length(self):
        ok, reason = digest_check.check_digest("too short", "src text")
        self.assertFalse(ok)
        self.assertEqual(reason, "length")
        ok2, reason2 = digest_check.check_digest("a" * 161, "src text")
        self.assertFalse(ok2)
        self.assertEqual(reason2, "length")

    def test_check_digest_filler_no_overlap(self):
        source = "hello world"
        digest = "Обсудили вопрос и продолжили работу вчера вечером"
        ok, reason = digest_check.check_digest(digest, source)
        self.assertFalse(ok)
        self.assertEqual(reason, "filler")

    def test_check_digest_overlap_below_threshold(self):
        source = "deploy script docs"
        digest = "Развернули сервис и обновили конфигурацию полностью"
        ok, reason = digest_check.check_digest(digest, source)
        self.assertFalse(ok)
        self.assertEqual(reason, "overlap")

    def test_check_digest_ok(self):
        source = "deploy script docs"
        digest = "Deploy script and documentation project updated"
        ok, reason = digest_check.check_digest(digest, source)
        self.assertTrue(ok)
        self.assertEqual(reason, "ok")

    def test_check_l1_title_words(self):
        ok, reason = digest_check.check_l1_title("Too short")
        self.assertFalse(ok)
        self.assertEqual(reason, "words")

    def test_check_l1_title_date(self):
        ok, reason = digest_check.check_l1_title("28.11 release notes")
        self.assertFalse(ok)
        self.assertEqual(reason, "date")

    def test_check_l1_title_generic(self):
        ok, reason = digest_check.check_l1_title("Сессия по важным вопросам")
        self.assertFalse(ok)
        self.assertEqual(reason, "generic")

    def test_check_l1_title_ok(self):
        ok, reason = digest_check.check_l1_title("Хороший заголовок для отчёта")
        self.assertTrue(ok)
        self.assertEqual(reason, "ok")

    def test_title_from_l1_title_prefix(self):
        text = "Title: Хороший заголовок для отчёта\nBody ignored"
        title = digest_check.title_from_l1(text)
        self.assertEqual(title, "Хороший заголовок для отчёта")

    def test_title_from_l1_fallback(self):
        text = "2026-12-06 10:00 - сделано: исправление ошибки в модуле и добавление теста"
        title = digest_check.title_from_l1(text)
        self.assertTrue(len(title) <= 60)
        self.assertNotIn("2026-12-06", title)
        self.assertNotIn("сделано", title.lower())

    def test_missing_marks(self):
        marks = [">>> важно", ">>> пропущено"]
        l1 = "здесь есть важно и ещё что-то"
        missing = digest_check.missing_marks(l1, marks)
        self.assertEqual(missing, [">>> пропущено"])

    def test_extract_keys_backticks_paths_ports_hashes_versions_units(self):
        text = "Run `pip install` and $ python setup.py\nPath /root/x.py ~/a/b port 8000 and :9000\ngit 1a2b3c4d5e6f7a8b9c0d1e2f3a4b5c6d7e8f9a v1.2 0.9.0\n12 ms 3.5s 300 MB 75% 564,99 ₽ 30 мин 90 дней 100 RUB 2 GB"
        keys = digest_check.extract_keys(text, limit=6)
        self.assertTrue(len(keys) <= 6)
        self.assertTrue(any(k.startswith("/") for k in keys))

    def test_extract_keys_dedupe_and_limit(self):
        text = "/tmp/a /tmp/a port 8000 port 8000"
        keys = digest_check.extract_keys(text, limit=4)
        self.assertEqual(keys.count("/tmp/a"), 1)
        self.assertEqual(keys.count("port 8000"), 1)

    def test_with_keys_appends_missing(self):
        digest = "Fix deployment script"
        source = "Run /root/x.py and port 8000"
        out = digest_check.with_keys(digest, source)
        self.assertIn("[keys:", out)

    def test_with_keys_cap(self):
        digest = "x" * 210
        source = "/root/x.py port 8000"
        out = digest_check.with_keys(digest, source)
        self.assertLessEqual(len(out), 220)
        self.assertEqual(out, digest)

    def test_prepare_disabled(self):
        os.environ["SKV_DIGEST_CHECK"] = "0"
        digest = "anything"
        self.assertEqual(digest_check.prepare(digest, "src with some text"), digest)
        os.environ.pop("SKV_DIGEST_CHECK", None)

    def test_prepare_reject_and_append(self):
        os.environ["SKV_DIGEST_CHECK"] = "enforce"
        self.addCleanup(os.environ.pop, "SKV_DIGEST_CHECK", None)
        source = "deploy script documentation project"
        good = "Deploy script and documentation project updated"
        out = digest_check.prepare(good, source)
        self.assertTrue(out)
        self.assertNotIn("keys:", out)
        filler = "Обсудили вопрос и продолжили работу вчера вечером"
        self.assertEqual(digest_check.prepare(filler, "hello world"), "")

    def test_stamp_outcome_writes_good_and_refuses_filler(self):
        os.environ["SKV_DIGEST_CHECK"] = "enforce"
        self.addCleanup(os.environ.pop, "SKV_DIGEST_CHECK", None)
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "test.db")
            conn = sqlite3.connect(path)
            conn.execute("CREATE TABLE event_metadata (event_id TEXT PRIMARY KEY, essence TEXT, raw_dialogue TEXT)")
            raw_good = "deploy script documentation project"
            conn.execute("INSERT INTO event_metadata (event_id, essence, raw_dialogue) VALUES (?,?,?)", ("u::1", "", raw_good))
            conn.commit()
            good = "Deploy script and documentation project updated"
            updated = gloss_note.stamp_outcome(path, "u::1", good, reembed=False)
            self.assertNotEqual(updated, "")
            row = conn.execute("SELECT essence FROM event_metadata WHERE event_id='u::1'").fetchone()
            self.assertIn("→", row[0])

            conn.execute("DELETE FROM event_metadata")
            conn.execute("INSERT INTO event_metadata (event_id, essence, raw_dialogue) VALUES (?,?,?)", ("u::2", "", "hello world"))
            conn.commit()
            filler = "Обсудили вопрос и продолжили работу вчера вечером"
            rejected = gloss_note.stamp_outcome(path, "u::2", filler, reembed=False)
            self.assertEqual(rejected, "")
            row = conn.execute("SELECT essence FROM event_metadata WHERE event_id='u::2'").fetchone()
            self.assertEqual(row[0], "")
            conn.close()


class TitleRealCases(unittest.TestCase):
    def test_spec_examples(self):
        from app import digest_check as D
        self.assertEqual(D.title_from_l1("28.11 вечер. Сделано: step_zero один раз на сервере и тесты"), "step_zero один раз на сервере и")
        self.assertEqual(D.title_from_l1("Сделано: step_zero один раз"), "step_zero один раз")
        self.assertEqual(D.title_from_l1("Title: Сборка C16 на копии\nСделано: всё"), "Сборка C16 на копии")


class WarnMode(unittest.TestCase):
    def tearDown(self):
        os.environ.pop("SKV_DIGEST_CHECK", None)

    def test_default_is_warn_and_keeps_digest(self):
        os.environ.pop("SKV_DIGEST_CHECK", None)
        self.assertEqual(digest_check.mode(), "warn")
        filler = "Обсудили вопрос и продолжили работу вчера вечером"
        self.assertEqual(digest_check.prepare(filler, "hello world"), filler)
        self.assertEqual(digest_check.prepare("", "hello world"), "")

    def test_modes(self):
        for v, m in (("0", "off"), ("off", "off"), ("1", "enforce"), ("enforce", "enforce"), ("warn", "warn"), ("", "warn")):
            os.environ["SKV_DIGEST_CHECK"] = v
            self.assertEqual(digest_check.mode(), m, v)


if __name__ == "__main__":
    unittest.main()
