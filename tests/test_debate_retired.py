"""debate_daily is retired (MissionCtrl DECISIONS R52, Mike 2026-12-03: "Remove the agent llm calls for agent debate
and eod desk review"): running it calls no model, posts nothing and exits 1 with a notice."""
import subprocess, sys, unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = (ROOT / "debate_daily.py").read_text()


class Retired(unittest.TestCase):
    def test_every_topic_exits_with_the_notice_and_no_output(self):
        for args in (["--topic", "portfolio"], ["--topic", "hot"], ["--topic", "hot", "--dry-run"], []):
            p = subprocess.run([sys.executable, str(ROOT / "debate_daily.py"), *args], capture_output=True, text=True,
                               timeout=30)
            self.assertEqual(p.returncode, 1, args)
            self.assertIn("retired 2026-12-03", p.stderr)
            self.assertEqual(p.stdout, "")

    def test_no_model_call_or_discord_post_is_left_in_the_file(self):
        code = SRC.split('"""', 2)[2]                       # everything after the module docstring
        for gone in ("llm-route", "LLM_ROUTE", "def ask(", "def debate(", "discord.com/api", "RULES"):
            self.assertNotIn(gone, code, gone)


if __name__ == "__main__":
    unittest.main()
