"""Entry Radar 07:00 ET card (leftovers 2026-12-09 item 57): an OVERSOLD row is a bounce watch, not a buy. It must not be
listed as 'buyable' or carry the 21-day entry zone, which sits far above its price (11-10: NVDA 178.67 vs zone 203-210)."""
import sys
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import lib  # noqa: E402  (~/scripts/lib: load it first so every test in the run shares the same `lib` package)

# entry_radar_refresh does `from lib import afterhours`, a helper that lives in MissionCtrl's pipeline `lib` (same
# package name as ~/scripts/lib). The card text under test never calls it, so a stub stands in during the import and
# is removed again; `lib` stays ~/scripts/lib for the other tests. Cron runs each script in its own process.
_stub = types.ModuleType("lib.afterhours")
sys.modules["lib.afterhours"] = _stub
try:
    import entry_radar_refresh as er  # noqa: E402
finally:
    sys.modules.pop("lib.afterhours", None)
    if getattr(lib, "afterhours", None) is _stub:
        delattr(lib, "afterhours")
    if "/AIWorkWSL/web/missionctrl/pipeline" in sys.path:
        sys.path.remove("/AIWorkWSL/web/missionctrl/pipeline")

AT = {"sym": "AAPL", "price": 200.0, "rsi": 48.0, "status": "AT ENTRY", "entryLo": 198.0, "entryHi": 202.0,
      "ema21": 200.0, "note": "uptrend pullback to the 21-day line — decent entry zone $198.0–$202.0"}
OS = {"sym": "NVDA", "price": 178.67, "rsi": 28.0, "status": "OVERSOLD", "entryLo": 203.0, "entryHi": 210.0,
      "ema21": 206.5, "note": "RSI 28.0 washed out — bounce watch only, needs a green day to confirm"}


def test_oversold_row_has_no_entry_zone_and_is_not_called_buyable():
    text = "\n".join(er.morning_lines([OS]))
    assert "buyable" not in text.lower()
    assert "203.0" not in text and "210.0" not in text
    assert "watch only" in text
    assert "206.5" in text  # the 21-day line it has to reclaim is still shown


def test_at_entry_row_keeps_its_zone():
    text = "\n".join(er.morning_lines([AT, OS]))
    assert "zone $198.0–$202.0" in text
    assert text.index("AAPL") < text.index("NVDA")


def test_nothing_qualifies_gives_no_lines():
    assert er.morning_lines([dict(OS, status="NO EDGE")]) == []


# 2026-12-11: every sent number names its source and data time (market-data rule 2). The 07:40 card printed
# "NVDA $125.57" with neither; the price is the last daily bar's close, so the card says which session and whose bars.
def test_each_row_names_the_close_date_and_the_bar_source():
    rows = [dict(AT, lastBar="2026-12-10T05:00:00Z", source="robinhood(daily bars)"),
            dict(OS, lastBar="2026-12-10T05:00:00Z", source="yahoo (not Robinhood)")]
    lines = er.morning_lines(rows)
    aapl = lines[[i for i, l in enumerate(lines) if "AAPL" in l][0] + 1]
    nvda = lines[[i for i, l in enumerate(lines) if "NVDA" in l][0] + 1]
    assert aapl.strip() == "price = close of 12-10 · Robinhood daily bars"
    assert nvda.strip() == "price = close of 12-10 · Yahoo daily bars (not Robinhood)"


def test_a_row_without_bar_time_or_source_says_so_instead_of_guessing():
    lines = er.morning_lines([dict(OS)])
    assert any(l.strip() == "price = last daily close · source not recorded" for l in lines)
