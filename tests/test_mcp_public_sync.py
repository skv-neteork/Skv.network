"""The public tool list in mcp/mcp_skv.py matches src/app/mcp_public_tools.py."""
import importlib.util
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location(
    "check_mcp_public_sync", ROOT / "ops" / "check_mcp_public_sync.py"
)
_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_mod)


class PublicToolSyncTests(unittest.TestCase):
    def test_visible_and_short_match(self):
        self.assertEqual(_mod.check(ROOT), [])

    def test_runcore_gate_rejects_a_new_failure(self):
        gate = importlib.util.spec_from_file_location(
            "check_runcore_log", ROOT / "ops" / "check_runcore_log.py"
        )
        logmod = importlib.util.module_from_spec(gate)
        gate.loader.exec_module(logmod)
        text = "test_fresh :: FAILED (failures=1)\nALLDONE\n"
        errs = logmod.evaluate(text, ["test_fresh"])
        self.assertTrue(errs)
        known = "test_memory_v2 :: set SKV_KEY\nALLDONE\n"
        self.assertEqual(logmod.evaluate(known, ["test_memory_v2"]), [])


if __name__ == "__main__":
    unittest.main()
