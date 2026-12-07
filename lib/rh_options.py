"""rh_options.py — Robinhood option chains in yfinance's shape (Mike 2026-12-07: "Switch all sources using yahoo to robinhood").

`Ticker(sym)` mimics the three things the chart/GEX/max-pain/straddle/earnings scripts use from `yfinance.Ticker`:
  .options                      tuple of future expiry strings (YYYY-MM-DD)
  .option_chain(expiry)         namespace(calls, puts) DataFrames, yfinance columns:
                                contractSymbol, lastTradeDate, strike, lastPrice, bid, ask, volume, openInterest,
                                impliedVolatility (decimal, 0.45 = 45%)
  .spot / .spot_time            Robinhood last trade of the underlying (cash index value for SPX/NDX/VIX/XSP/DJX)
and carries `.source` = "Robinhood option chain".

Transport is missionctrl's read-only `pipeline.intel.rh_eod.RHClient` (allowlisted GETs: options/chains, options/instruments,
marketdata/options, marketdata/quotes, marketdata/indexes; throttled; re-reads the rotating keeper token). No order,
account or position endpoint can be reached through it. Instruments are paged and marketdata read in batches of 80
(HTTP 414 above that), strictly in sequence.

Data time: `lastTradeDate` carries Robinhood's per-contract `updated_at` (the quote's own data time; Yahoo's column was the
last trade, often days old), so callers that print "chain as of" print a true quote time. `openInterest` is the prior-day
count (Robinhood and OCC publish it once a day), exactly like Yahoo's.
Raises RHChainError when Robinhood cannot answer: the CALLER decides on a labelled Yahoo fallback.
"""
from __future__ import annotations

import sys
from datetime import date, datetime, timezone
from types import SimpleNamespace

import pandas as pd

from lib.rh_daily import rh_sym

MC = "/AIWorkWSL/web/missionctrl"
SOURCE = "Robinhood option chain"
COLS = ["contractSymbol", "lastTradeDate", "strike", "lastPrice", "bid", "ask", "volume", "openInterest",
        "impliedVolatility"]


class RHChainError(RuntimeError):
    pass


def _eod():
    if MC not in sys.path:
        sys.path.append(MC)   # append: must not shadow ~/scripts/lib
    from pipeline.intel import rh_eod
    return rh_eod


def _f(x):
    try:
        return None if x in (None, "") else float(x)
    except (TypeError, ValueError):
        return None


def _ts(s):
    try:
        return pd.Timestamp(datetime.fromisoformat(str(s).replace("Z", "+00:00")).astimezone(timezone.utc)) \
            .tz_convert("America/New_York")
    except Exception:  # noqa: BLE001
        return None


class Ticker:
    def __init__(self, sym: str, client=None, today: date | None = None):
        self.symbol = rh_sym(sym.upper().lstrip("^_"))   # Yahoo BRK-B -> Robinhood BRK.B (the chain itself is filed as BRKB)
        self.source = SOURCE
        self._eod = _eod()
        try:
            self._c = client or self._eod.RHClient()
        except Exception as e:  # noqa: BLE001 — no token etc.
            raise RHChainError(f"Robinhood client unavailable ({type(e).__name__}: {e})") from None
        self._today = today or datetime.now(self._eod.ET).date()
        self._chains = None
        self._frames: dict[str, SimpleNamespace] = {}
        self._spot = None

    # ── chains / expiries ────────────────────────────────────────────────────
    def _chain_rows(self):
        if self._chains is None:
            E = self._eod
            und = E.chain_underlying(self.symbol)
            try:
                res = self._c.get(E.BASE + "options/chains/", {"underlying_symbol": und}).get("results") or []
            except Exception as e:  # noqa: BLE001
                raise RHChainError(f"options/chains: {type(e).__name__}: {str(e)[:60]}") from None
            index = self.symbol in E.INDEX_ROOTS or und in E.INDEX_ROOTS
            self._chains = [x for x in res if E.bare(x.get("symbol")) == E.bare(self.symbol)
                            or (index and str(x.get("symbol") or "").startswith(self.symbol))]
            if not self._chains:
                raise RHChainError(f"no {self.symbol} option chain on Robinhood")
        return self._chains

    @property
    def options(self) -> tuple:
        exps = sorted({e for ch in self._chain_rows() for e in ch.get("expiration_dates") or []
                       if date.fromisoformat(e) >= self._today})
        return tuple(exps)

    # ── spot ─────────────────────────────────────────────────────────────────
    def _load_spot(self):
        if self._spot is None:
            E = self._eod
            und = E.chain_underlying(self.symbol)
            try:
                if und in E.INDEX_ROOTS:
                    px, t = E.index_value(und, self._c)
                else:
                    q = (self._c.get(E.BASE + "marketdata/quotes/", {"symbols": self.symbol}).get("results") or [None])[0] or {}
                    px, t = _f(q.get("last_trade_price")), q.get("venue_last_trade_time") or q.get("updated_at")
            except Exception as e:  # noqa: BLE001
                raise RHChainError(f"spot: {type(e).__name__}: {str(e)[:60]}") from None
            self._spot = (px, t)
        return self._spot

    @property
    def spot(self):
        return self._load_spot()[0]

    @property
    def spot_time(self):
        return self._load_spot()[1]

    # ── one expiry ───────────────────────────────────────────────────────────
    def option_chain(self, expiry: str) -> SimpleNamespace:
        if expiry in self._frames:
            return self._frames[expiry]
        E = self._eod
        ins = []
        for ch in self._chain_rows():
            if expiry not in (ch.get("expiration_dates") or []):
                continue
            url, params = E.BASE + "options/instruments/", {"chain_id": ch["id"], "state": "active", "expiration_dates": expiry}
            try:
                while url:
                    page = self._c.get(url, params)
                    ins += page.get("results") or []
                    url, params = page.get("next"), None
            except Exception as e:  # noqa: BLE001
                raise RHChainError(f"options/instruments {expiry}: {type(e).__name__}: {str(e)[:60]}") from None
        if not ins:
            raise RHChainError(f"{self.symbol}: no Robinhood contracts listed for {expiry}")
        by_url = {i["url"]: i for i in ins if i.get("url")}
        urls = list(by_url)
        md = []
        try:
            for k in range(0, len(urls), E.MD_BATCH):
                md += [m for m in self._c.get(E.BASE + "marketdata/options/",
                                              {"instruments": ",".join(urls[k:k + E.MD_BATCH])}).get("results") or [] if m]
        except Exception as e:  # noqa: BLE001
            raise RHChainError(f"marketdata/options {expiry}: {type(e).__name__}: {str(e)[:60]}") from None
        rows = {"call": [], "put": []}
        for m in md:
            i = by_url.get(m.get("instrument"))
            if not i or i.get("type") not in rows:
                continue
            bid, ask, last = _f(m.get("bid_price")), _f(m.get("ask_price")), _f(m.get("last_trade_price"))
            rows[i["type"]].append({
                "contractSymbol": E.occ(i.get("chain_symbol") or self.symbol, expiry, i["type"], float(i["strike_price"])),
                "lastTradeDate": _ts(m.get("updated_at")), "strike": float(i["strike_price"]),
                "lastPrice": last if last is not None else 0.0, "bid": bid or 0.0, "ask": ask or 0.0,
                "volume": int(m.get("volume") or 0), "openInterest": int(m.get("open_interest") or 0),
                "impliedVolatility": _f(m.get("implied_volatility")) or 0.0})
        mk = lambda r: (pd.DataFrame(r, columns=COLS).sort_values("strike").reset_index(drop=True)  # noqa: E731
                        if r else pd.DataFrame(columns=COLS))
        out = SimpleNamespace(calls=mk(rows["call"]), puts=mk(rows["put"]), source=SOURCE)
        if out.calls.empty and out.puts.empty:
            raise RHChainError(f"{self.symbol}: Robinhood returned no option market data for {expiry}")
        self._frames[expiry] = out
        return out


def chain_asof(*frames) -> pd.Timestamp | None:
    """Newest contract data time (ET) across frames, or None."""
    vals = [x for f in frames for x in list(f["lastTradeDate"]) if x is not None and x == x]
    return max(vals) if vals else None


def open_chain(sym: str, _rh=None, _yahoo=None):
    """(ticker-like with .options/.option_chain, spot, source label). Robinhood first; on any Robinhood failure the labelled
    Yahoo chain ("Yahoo option chain (not Robinhood: <why>)"). Yahoo's spot is its latest 1-day/5-minute close. Raises
    only when BOTH fail. Callers that need a send-grade spot read price_guard / spotsrc.live_spot, not this."""
    why = ""
    try:
        t = (_rh or Ticker)(sym)
        spot = t.spot
        if spot and t.options:
            return t, float(spot), SOURCE
        why = "Robinhood returned no spot or expiries"
    except Exception as e:  # noqa: BLE001
        why = f"Robinhood failed ({type(e).__name__})"
    try:
        if _yahoo is not None:
            t, spot = _yahoo(sym)
        else:
            import yfinance as yf   # Yahoo, not Robinhood: labelled fallback only
            t = yf.Ticker(sym)
            h = t.history(period="1d", interval="5m")
            if not len(h):
                h = t.history(period="5d")
            spot = float(h["Close"].dropna().iloc[-1]) if len(h) else None
    except Exception as e:  # noqa: BLE001
        raise RHChainError(f"{sym}: {why}; Yahoo failed ({type(e).__name__})") from None
    return t, spot, f"Yahoo option chain (not Robinhood: {why})"


def next_earnings(sym: str, today: date | None = None, _get=None):
    """Next report date (>= today) from Robinhood marketdata/earnings (read-only), or None when none is listed.
    Raises on a transport failure so the caller can label its Yahoo fallback."""
    from lib import rh_daily
    get = _get or rh_daily._get_json
    today = today or datetime.now(timezone.utc).astimezone(__import__("zoneinfo").ZoneInfo("America/New_York")).date()
    res = (get(f"marketdata/earnings/?symbol={sym.upper().replace('-', '.')}") or {}).get("results") or []
    now = datetime.now(timezone.utc)
    ds = []
    for r in res:
        rep = r.get("report") or {}
        if not rep.get("date"):
            continue
        if (r.get("eps") or {}).get("actual") is not None:
            continue   # rule 18: already reported (an AM report printed today)
        try:
            if rep.get("time") and datetime.fromisoformat(rep["time"].replace("Z", "+00:00")) < now:
                continue   # its report time has passed
        except ValueError:
            pass
        ds.append(date.fromisoformat(rep["date"]))
    nxt = [d for d in sorted(ds) if d >= today]
    return nxt[0] if nxt else None
