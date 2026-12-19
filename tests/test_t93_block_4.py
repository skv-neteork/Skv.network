"""T93 Block 4: compact recipes on L1/L2/cube/sync duties."""
import json
import unittest

from app import duty_now as D
from app import duty_recipes as R
from app import turn_layer as L


def _state():
    return {"miss": {}, "turn": 0, "urgent_turn": 0}


class RecipeShape(unittest.TestCase):
    def test_four_kinds_have_four_fields(self):
        ids = ["remember_1", "remember_2"]
        for kind, extra in (
            ("l1", {"source_event_ids": ids}),
            ("l2", {"source_event_ids": ids}),
            ("cube", {"author_cube": "cube_8ca30802c689"}),
            ("sync", {"while_away": "grok-bot 03:00: done T93 [ev:remember_9@grok-bot]"}),
        ):
            rec, do, k = R.recipe_for(kind, extra)
            self.assertEqual(k, "cube" if kind == "cubes" else kind)
            for field in ("start", "how", "cube_of_cubes", "nothing_exit"):
                self.assertTrue(str(rec.get(field) or "").strip(), "%s.%s empty" % (kind, field))
            self.assertIn("cube_get", rec["cube_of_cubes"])
            self.assertNotIn("# ", rec["cube_of_cubes"])
            self.assertLess(len(rec["cube_of_cubes"]), 120)
            self.assertIn("duty=", rec["nothing_exit"])
            self.assertTrue(str(do).strip())

    def test_cube_of_cubes_is_pointer_not_body(self):
        rec, _, _ = R.recipe_for("l1", {"source_event_ids": ["e1"]})
        self.assertIn("cube_get(cube_id=", rec["cube_of_cubes"])
        self.assertNotIn("SKILL.md", rec["cube_of_cubes"])
        self.assertLess(sum(len(v) for v in rec.values()), R.RECIPE_MAX_CHARS)


class DutyNowRecipes(unittest.TestCase):
    def _keys(self, shown):
        for k in ("id", "kind", "priority", "reminded", "gate_at", "queued", "do"):
            self.assertIn(k, shown)
        self.assertTrue(str(shown["do"]).strip())
        rec = shown.get("recipe") or {}
        for f in ("start", "how", "cube_of_cubes", "nothing_exit"):
            self.assertTrue(str(rec.get(f) or "").strip(), f)

    def test_l1_recipe(self):
        out = D.apply(
            {
                "saved": True,
                "summary_due": {"l1": True, "l1_source_event_ids": "remember_11 remember_12"},
            },
            {"state": _state(), "message": "tick"},
        )
        shown = out["duty_now"]
        self.assertEqual(shown["kind"], "l1")
        self.assertIn("remember_11", shown["recipe"]["start"])
        self.assertIn("l1_summary", shown["do"])
        self._keys(shown)

    def test_l2_recipe(self):
        out = D.apply(
            {"saved": True, "summary_due": {"l2": True, "l1_source_event_ids": "remember_21"}},
            {"state": _state(), "message": "tick"},
        )
        shown = out["duty_now"]
        self.assertEqual(shown["kind"], "l2")
        self.assertIn("l2_edit", shown["recipe"]["how"])
        self._keys(shown)

    def test_cube_recipe(self):
        out = D.apply(
            {"saved": True, "duties": [{"id": "cube_harvest", "do": "publish a cube"}]},
            {"state": _state(), "message": "tick"},
        )
        shown = out["duty_now"]
        self.assertEqual(shown["kind"], "cube")
        self.assertIn("cube_get", shown["recipe"]["how"] + shown["do"])
        self._keys(shown)

    def test_sync_recipe(self):
        out = D.apply(
            {"saved": True, "while_away": "ходы: grok-bot T93 [ev:remember_99@grok-bot]"},
            {"state": _state(), "message": "tick"},
        )
        shown = out["duty_now"]
        self.assertEqual(shown["kind"], "sync")
        self.assertIn("sync_nothing", shown["recipe"]["nothing_exit"])
        self._keys(shown)

    def test_block1_empty_do_still_omitted(self):
        out = D.apply(
            {"saved": True, "duties": [{"id": "duty_rules", "rules": ["RULE L1"], "do": ""}]},
            {"state": _state(), "message": "tick"},
        )
        self.assertNotIn("duty_now", out)


class NothingExitCloses(unittest.TestCase):
    def test_l1_nothing_clears_duty(self):
        state = _state()
        first = D.apply(
            {"saved": True, "summary_due": {"l1": True, "l1_source_event_ids": "remember_1"}},
            {"state": state, "message": "open"},
        )
        self.assertEqual(first["duty_now"]["kind"], "l1")
        tok = D.set_request(duty="l1_nothing", duty_reason="nothing worth an L1 yet", message="close")
        try:
            second = D.apply(
                {"saved": True, "summary_due": {"l1": True, "l1_source_event_ids": "remember_1"}},
                {"state": state, "message": "close", "duty": "l1_nothing"},
            )
        finally:
            D.reset_request(tok)
        self.assertEqual(second.get("duty_result", {}).get("status"), "ACCEPTED")
        self.assertEqual(int(state["miss"].get("l1") or 0), 0)
        self.assertNotEqual(second.get("context_gate"), "GATED")
        # L1 window still due in this mock payload, but miss reset and no 4xx
        self.assertTrue(second.get("duty_now", {}).get("do") or second.get("duty_result"))

    def test_sync_nothing_closes_without_error(self):
        state = _state()
        D.apply(
            {"saved": True, "while_away": "peer turn"},
            {"state": state, "message": "open"},
        )
        tok = D.set_request(duty="sync_nothing", duty_reason="already caught up", message="skip")
        try:
            out = D.apply(
                {"saved": True},
                {"state": state, "message": "skip", "duty": "sync_nothing"},
            )
        finally:
            D.reset_request(tok)
        self.assertEqual(out["duty_result"]["status"], "ACCEPTED")
        self.assertEqual(out["duty_result"].get("id"), "sync")
        self.assertNotIn("duty_now", out)
        self.assertNotEqual(out.get("context_gate"), "GATED")

    def test_short_reason_rejected(self):
        tok = D.set_request(duty="cube_nothing", duty_reason="no", message="x")
        try:
            out = D.apply({"saved": True, "duties": [{"id": "cube_harvest", "do": "cube"}]}, {"state": _state(), "message": "x"})
        finally:
            D.reset_request(tok)
        self.assertEqual(out["duty_result"]["status"], "REJECTED")
        self.assertIn("duty_now", out)

    def test_recipe_fits_normal_token_budget(self):
        out = D.apply(
            {
                "saved": True,
                "summary_due": {"l1": True, "l1_source_event_ids": " ".join("remember_%s" % i for i in range(20))},
                "seal": "SEAL-OK",
            },
            {"state": _state(), "message": "tick"},
        )
        shown = out["duty_now"]
        blob = json.dumps(shown, ensure_ascii=False)
        self.assertLess(len(blob) / 4, L.TOKEN_NORMAL)
        L.apply_token_cap(out, step_one=False)
        self.assertIn("duty_now", out)
        self.assertIn("recipe", out["duty_now"])
        self.assertTrue(out["duty_now"]["do"])


if __name__ == "__main__":
    unittest.main()
