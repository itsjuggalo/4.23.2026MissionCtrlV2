import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import eod_scorecard as E


def test_finite_rejects_nan_inf_none():
    assert E._finite(float("nan")) is None and E._finite(float("inf")) is None and E._finite(None) is None
    assert E._finite("12.5") == 12.5
