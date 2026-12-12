import unittest

from app import memory_merge as MM


class TestCtxMergeRegression(unittest.TestCase):
    """Regression cases from Section 5: q01, q03, q10, and the 06.12 reranker/swap incident."""

    def test_q01_q03_q10_and_reranker_incident_survive_in_memory_hits(self):
        cases = [
            (
                "q01",
                "переобуть колёса",
                "шиномонтаж колёса резина",
                "remember_q01_tires",
                "2026-11-10",
                "Записался на шиномонтаж переобуть зимнюю резину",
            ),
            (
                "q03",
                "ремонт лобового стекла",
                "стекло автосервис трещина",
                "remember_q03_glass",
                "2026-11-14",
                "Автосервис: ремонт трещины лобового стекла за 2500",
            ),
            (
                "q10",
                "где я учился на врача",
                "медицинский университет учёба врач",
                "remember_1795817085861910588",
                "2026-11-28",
                "Учился в мединституте, интернатура по хирургии",
            ),
            (
                "inc_0612_lat",
                "reranker swap fastembed",
                "reranker OOM swap 06.12",
                "remember_inc_0612",
                "2026-12-06",
                "Инцидент 06.12: fastembed reranker ~670MB загнал прод в swap, перезагрузка",
            ),
            (
                "inc_0612_cyr",
                "реранкер загнал в swap 06.12",
                "reranker fastembed swap перезагрузка",
                "remember_inc_0612",
                "2026-12-06",
                "Инцидент 06.12: fastembed reranker ~670MB загнал прод в swap, перезагрузка",
            ),
        ]
        # 5 noisy recent meta-facts that previously pushed gold hits out of the 3-item compact cap
        noise_facts = [
            {"event_id": f"u1::meta_{i}", "time": "2026-12-12", "score": 0.50 - i * 0.01, "fact": f"Недавний мета-ход {i}"}
            for i in range(5)
        ]
        for label, msg, sa, gold_ev, gold_dt, gold_text in cases:
            with self.subTest(case=label):
                list_b = [{"event_id": f"u1::{gold_ev}", "date": gold_dt, "cos": 0.58, "text": gold_text}]
                mem, _, _ = MM.build_memory(
                    facts=noise_facts,
                    list_a=[],
                    list_b=list_b,
                    query=msg,
                    search_as=sa,
                    max_hits=10,
                )
                joined = "\n".join(mem["hits"])
                self.assertIn(gold_ev, joined)
                self.assertGreaterEqual(mem["shown"], 6)
                self.assertTrue(any(h.startswith("★ ") and gold_ev in h for h in mem["hits"]))


if __name__ == "__main__":
    unittest.main()
