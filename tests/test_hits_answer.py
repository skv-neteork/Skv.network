import unittest

from app import memory_merge as MM

SEAL = "🔐 SKV | #2108·3ee4 | [READ ✓] [VERIFY ✓] [CORRECT ✓] [OUTPUT ✓]"


def _hit(fact, **kw):
    mem, _, alias = MM.build_memory(
        facts=[{"event_id": "u1::remember_1", "time": "2026-12-12", "score": 1.0, "fact": fact}], **kw)
    return mem["hits"][0], alias[0]["fact"]


class TestHitsAnswer(unittest.TestCase):
    def test_qa_leads_with_answer(self):
        hit, alias = _hit("Q: включай A: Готово, ctx_merge на проде %s [ev:remember_1]" % SEAL)
        self.assertIn("Готово, ctx_merge на проде", hit)
        self.assertLess(hit.index("Готово"), hit.index("включай"))
        self.assertIn("(на: включай)", hit)
        self.assertTrue(alias.startswith("Готово"))

    def test_seal_and_ev_tag_stripped(self):
        hit, alias = _hit("Q: деплой A: сделано %s [ev:remember_1]" % SEAL)
        self.assertNotIn("🔐", hit)
        self.assertNotIn("SKV", hit)
        self.assertNotIn("[ev:remember_1]", hit)
        self.assertNotIn("🔐", alias)

    def test_non_qa_unchanged(self):
        hit, alias = _hit("Хирург, клиника и приём [ev:e1]")
        self.assertTrue(hit.endswith("Хирург, клиника и приём"))
        self.assertEqual(alias, "Хирург, клиника и приём")

    def test_long_answer_truncated(self):
        hit, alias = _hit("Q: вопрос A: " + "слово " * 200 + SEAL, line_chars=130)
        self.assertLessEqual(len(hit), 130)
        self.assertTrue(hit.endswith("…"))
        self.assertIn("слово", hit)

    def test_long_question_shortened(self):
        _, alias = _hit("Q: " + "в" * 300 + " A: ответ " + SEAL)
        self.assertTrue(alias.startswith("ответ (на: "))
        self.assertLess(len(alias), 80)

    def test_lock_emoji_in_answer_preserved_while_skv_seal_stripped(self):
        hit, alias = _hit("Q: что с ключом A: ключ 🔐 в Vault настроен %s [ev:remember_1]" % SEAL)
        self.assertIn("ключ 🔐 в Vault настроен", alias)
        self.assertNotIn("SKV | #2108", alias)

    def test_empty_answer_with_seal_strips_seal(self):
        hit, alias = _hit("Q: пустой ответ A: %s [ev:remember_1]" % SEAL)
        self.assertNotIn("🔐", hit)
        self.assertNotIn("SKV", alias)
        self.assertTrue(alias.startswith("Q: пустой ответ"))


if __name__ == "__main__":
    unittest.main()
