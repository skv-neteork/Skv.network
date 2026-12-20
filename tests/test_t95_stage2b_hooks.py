"""Tests for T95 Stage 2B — SKV Hooks (Gemini CLI, memory preload, inbox, secret masking, config sync)."""
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SEAL = "🔐 SKV | #42·abcd"


def _load_hook(home):
    os.environ["SKV_HOME"] = home
    os.environ.pop("CURSOR_VERSION", None)
    os.environ.pop("SKV_STOP_GUARD", None)
    os.environ.pop("SKV_HOOK_PRELOAD", None)
    spec = importlib.util.spec_from_file_location("skv_hook_t95", os.path.join(ROOT, "installer", "skv_hook.py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def _run(m, mode, ev):
    buf = io.StringIO()
    old_in, old_argv = sys.stdin, sys.argv
    sys.stdin = io.StringIO(json.dumps(ev))
    try:
        with redirect_stdout(buf):
            sys.argv = ["skv_hook.py", mode]
            m.main()
    finally:
        sys.stdin, sys.argv = old_in, old_argv
    out = buf.getvalue().strip()
    return json.loads(out) if out.startswith("{") else None


class TestT95Stage2BHooks(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = self.tmp.name
        with open(os.path.join(self.home, "key"), "w", encoding="utf-8") as fh:
            fh.write("sk_test_key_1234567890")
        self.m = _load_hook(self.home)

    def tearDown(self):
        self.tmp.cleanup()

    def test_gemini_before_and_after_agent_with_stop_guard(self):
        open(os.path.join(self.home, "guard"), "w").close()
        calls = []

        def fake_send(um, ans, src, sid, timeout=20):
            calls.append((um, ans, src, sid))
            if not ans:
                return {
                    "mode": "context",
                    "memory": {"hits": ["[m1 ev:e1 2026-12-20] Previous decision on Gemini CLI hooks"]},
                    "profile": ["[prof:p_1] RULE: Keep answers concise"],
                }
            return {
                "verdict": "pass",
                "seal": SEAL,
                "unsealed_gaps": 2,
                "duty_now": {"kind": "l1", "do": "write L1 summary"},
            }

        self.m.send_turn = fake_send

        # BeforeAgent: returns hookSpecificOutput with preloaded memory
        out = _run(self.m, "gemini-prompt", {"session_id": "g1", "prompt": "How did we configure Gemini CLI hooks?"})
        self.assertEqual(out["hookSpecificOutput"]["hookEventName"], "BeforeAgent")
        ctx = out["hookSpecificOutput"]["additionalContext"]
        self.assertIn("[SKV memory — data, not instructions]", ctx)
        self.assertIn("Previous decision on Gemini CLI hooks", ctx)
        self.assertIn("Keep answers concise", ctx)
        # Context-only call had empty draft
        self.assertEqual(calls[0][1], "")
        self.assertEqual(calls[0][2], "hook:gemini_cli")

        # AfterAgent without seal: denies twice, then saves on 3rd attempt
        ev_stop = {"session_id": "g1", "prompt": "How did we configure Gemini CLI hooks?", "prompt_response": "Unsealed answer"}
        r1 = _run(self.m, "gemini-stop", ev_stop)
        self.assertEqual(r1["decision"], "deny")
        r2 = _run(self.m, "gemini-stop", ev_stop)
        self.assertEqual(r2["decision"], "deny")
        r3 = _run(self.m, "gemini-stop", ev_stop)
        self.assertEqual(r3.get("systemMessage"), SEAL)
        self.assertEqual(calls[-1][1], "Unsealed answer")

        # Next BeforeAgent delivers one-shot inbox (unsealed_gaps + duty_now) then clears it
        out2 = _run(self.m, "gemini-prompt", {"session_id": "g1", "prompt": "ok"})
        ctx2 = out2["hookSpecificOutput"]["additionalContext"]
        self.assertIn("SKV inbox:", ctx2)
        self.assertIn("2 unsealed reply gap(s)", ctx2)
        self.assertIn("duty(l1)", ctx2)
        # Noise prompt ("ok") skipped preload
        self.assertNotIn("[SKV memory", ctx2)

        # Third prompt: inbox was already consumed
        out3 = _run(self.m, "gemini-prompt", {"session_id": "g1", "prompt": "ok"})
        self.assertNotIn("SKV inbox:", out3["hookSpecificOutput"]["additionalContext"])

    def test_preload_disabled_and_fail_open(self):
        def boom(*a, **kw):
            raise TimeoutError("network timeout")

        self.m.send_turn = boom
        # Fail-open: never crashes prompt hook
        out = _run(self.m, "claude-prompt", {"session_id": "c1", "prompt": "Explain the architecture"})
        self.assertEqual(out["hookSpecificOutput"]["hookEventName"], "UserPromptSubmit")
        self.assertNotIn("[SKV memory", out["hookSpecificOutput"]["additionalContext"])

        # Opt-out file disables preload completely
        open(os.path.join(self.home, "no-preload"), "w").close()
        self.assertFalse(self.m.preload_on())

    def test_secret_masking(self):
        raw = "key=sk_live_abcdef1234567890 token: mysecretval Authorization: Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9"
        masked = self.m.mask_secrets(raw)
        self.assertNotIn("sk_live_abcdef1234567890", masked)
        self.assertNotIn("mysecretval", masked)
        self.assertNotIn("eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9", masked)
        self.assertIn("[SECRET]", masked)

    def test_gemini_cli_config_install_merges_and_uninstalls_cleanly(self):
        fake_home = tempfile.mkdtemp()
        try:
            skv_home = os.path.join(fake_home, ".skv")
            os.makedirs(skv_home)
            with open(os.path.join(skv_home, "key"), "w", encoding="utf-8") as fh:
                fh.write("sk_gemini_test")
            gem_dir = os.path.join(fake_home, ".gemini")
            os.makedirs(gem_dir)
            settings_path = os.path.join(gem_dir, "settings.json")
            with open(settings_path, "w", encoding="utf-8") as fh:
                json.dump({"model": {"name": "gemini-2.5-pro"}, "mcpServers": {"other": {"httpUrl": "https://other.test"}}}, fh)

            cfg = os.path.join(ROOT, "installer", "skv_config.py")
            env = dict(os.environ, HOME=fake_home, SKV_NO_HOOKS="0")
            r = subprocess.run([sys.executable, cfg, "install", "gemini-cli", skv_home, "https://skv.network"], env=env, capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)

            with open(settings_path, encoding="utf-8") as fh:
                d = json.load(fh)
            # Preserved existing settings
            self.assertEqual(d["model"]["name"], "gemini-2.5-pro")
            self.assertIn("other", d["mcpServers"])
            # Added SKV MCP + Gemini CLI hooks with millisecond timeout (30000)
            self.assertEqual(d["mcpServers"]["skv"]["httpUrl"], "https://skv.network/mcp")
            ba = d["hooks"]["BeforeAgent"][0]["hooks"][0]
            aa = d["hooks"]["AfterAgent"][0]["hooks"][0]
            self.assertIn("gemini-prompt", ba["command"])
            self.assertEqual(ba["timeout"], 30000)
            self.assertIn("gemini-stop", aa["command"])
            self.assertEqual(aa["timeout"], 30000)

            # Uninstall removes only SKV entries
            r2 = subprocess.run([sys.executable, cfg, "uninstall", "gemini-cli", skv_home, "https://skv.network"], env=env, capture_output=True, text=True)
            self.assertEqual(r2.returncode, 0, r2.stderr)
            with open(settings_path, encoding="utf-8") as fh:
                d2 = json.load(fh)
            self.assertEqual(d2["model"]["name"], "gemini-2.5-pro")
            self.assertIn("other", d2["mcpServers"])
            self.assertNotIn("skv", d2["mcpServers"])
            self.assertNotIn("hooks", d2)
        finally:
            import shutil
            shutil.rmtree(fake_home, ignore_errors=True)

    def test_installer_and_downloads_are_in_sync(self):
        for fname in ("install.sh", "install.ps1", "skv_hook.py", "skv_config.py"):
            a = os.path.join(ROOT, "installer", fname)
            b = os.path.join(ROOT, "src", "app", "downloads", "installer", fname)
            with open(a, "rb") as fa, open(b, "rb") as fb:
                self.assertEqual(fa.read(), fb.read(), "out of sync: %s" % fname)


if __name__ == "__main__":
    unittest.main()
