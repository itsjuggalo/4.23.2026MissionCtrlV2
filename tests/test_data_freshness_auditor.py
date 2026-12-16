"""2026-12-16: the audit's source list no longer names producers that have no cron and no PM2 process, and grades the
quarterly 13F table against a limit that fits a quarterly filing (the fetch log says already_current, so fetched_at
only moves when a filer publishes a new quarter)."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import data_freshness_auditor as A  # noqa: E402


def test_retired_producers_are_not_graded():
    labels = {f[0] for f in A.FILES}
    assert not labels & {"market_regime", "market_regime_BTC", "daily_report"}


def test_quarterly_13f_limit_covers_a_filing_quarter():
    lim = {t[0]: t[3] for t in A.TABLES}["institutional_holdings"]
    assert lim >= 100 * 24            # new 13F content lands ~every 90 days (45 days after each quarter end) + margin
