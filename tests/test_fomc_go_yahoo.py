#!/usr/bin/env python3
"""fomc_go: the tape comes from Yahoo 1-min bars (no Alpaca), labelled 'not Robinhood' with its as_of. Stubbed fetch, no network."""
import sys, unittest
from datetime import datetime, timezone, timedelta
from pathlib import Path
from unittest import mock
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _rh_load import load, pin  # noqa: E402
pin()
m = load("fomc_go")


def fake(move):
    now = datetime.now(timezone.utc).astimezone(m.ET).replace(hour=14, minute=0, second=0, microsecond=0)
    ts = [int((now + timedelta(minutes=i)).timestamp()) for i in range(0, 46)]
    closes = [100.0] + [100.0 * (1 + move)] * 45
    return {"chart": {"result": [{"timestamp": ts, "indicators": {"quote": [{"close": closes}]}}]}}


class Tape(unittest.TestCase):
    def test_moves_and_label(self):
        with mock.patch.object(m, "_get", lambda url: fake(-0.006)), mock.patch.object(m, "_rh_bars_5m", lambda syms: {}), \
                mock.patch.object(m, "datetime", wraps=datetime) as dt:
            dt.now.return_value = datetime.now(timezone.utc).astimezone(m.ET).replace(hour=14, minute=50).astimezone(timezone.utc)
            dt.fromisoformat = datetime.fromisoformat
            mv = m.moves_since_2pm()
        self.assertAlmostEqual(mv["SPY"], -0.6, places=1)
        self.assertEqual(m.classify(mv), "hawkish")

    def test_no_alpaca_and_label(self):
        src = Path(m.__file__).read_text()
        self.assertNotIn("data.alpaca.markets", src)
        self.assertNotIn("alpaca-boba", src)
        with mock.patch.object(m, "moves_since_2pm", lambda: {"SPY": 0.1}):
            m._AS_OF.clear()   # module-global: other tests in this file leave newer as_of values behind
            m._AS_OF["SPY"] = "2026-10-22T19:00:00Z"
            msg, _ = m.build(False)
        self.assertIn("src Yahoo 1-min bars, not Robinhood, as of 15:00 ET", msg)

    def test_fetch_failure_is_a_visible_gap(self):
        with mock.patch.object(m, "_get", lambda url: None), mock.patch.object(m, "_rh_bars_5m", lambda syms: {}):
            self.assertEqual(m.moves_since_2pm(), {})
            m._AS_OF.clear()
            msg, verdict = m.build(False)
        self.assertEqual(verdict, "unknown")
        self.assertIn("Data gap", msg)


class RobinhoodFirst(unittest.TestCase):
    """RH switch 2026-12-07: the tape comes from Robinhood 5-minute bars; Yahoo 1-min only for a symbol Robinhood lacks."""

    def _bars(self, move):
        t0 = datetime.now(timezone.utc).astimezone(m.ET).replace(hour=13, minute=55, second=0, microsecond=0)
        return [((t0 + timedelta(minutes=5 * i)).astimezone(timezone.utc), 100.0 if i == 0 else 100.0 * (1 + move)) for i in range(10)]

    def test_robinhood_used_and_labelled(self):
        m._AS_OF.clear(); m._SRC.clear()
        rh = {s: self._bars(0.004) for s in ("SPY", "QQQ", "SMH", "TLT")}
        with mock.patch.object(m, "_rh_bars_5m", lambda syms: rh), \
                mock.patch.object(m, "_get", lambda url: (_ for _ in ()).throw(AssertionError("Yahoo must not be called"))):
            mv = m.moves_since_2pm()
            msg, verdict = m.build(False)
        self.assertAlmostEqual(mv["SPY"], 0.4, places=2)
        self.assertEqual(verdict, "dovish")
        self.assertIn("src Robinhood 5-min bars, as of", msg)
        last_start = rh["SPY"][-1][0]
        self.assertEqual(m._AS_OF["SPY"], (last_start + timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ"))   # END of the bar
        self.assertNotIn("Yahoo", msg)

    def test_missing_symbol_falls_back_labelled(self):
        m._AS_OF.clear(); m._SRC.clear()
        rh = {s: self._bars(0.004) for s in ("SPY", "QQQ", "SMH")}
        with mock.patch.object(m, "_rh_bars_5m", lambda syms: rh), mock.patch.object(m, "_get", lambda url: fake(0.001)):
            m.moves_since_2pm()
            msg, _ = m.build(False)
        self.assertEqual(m._SRC["TLT"], "yahoo")
        self.assertIn("Yahoo 1-min bars, not Robinhood (TLT)", msg)


if __name__ == "__main__":
    unittest.main()
