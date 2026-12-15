"""rh_quote.py — shared READ-ONLY Robinhood option bid/ask helper.

rh_quotes(["SPY261016C00700000", ...]) -> {occ: {bid, ask, mid, last, as_of, as_of_et, source}}

Same fixed endpoint allowlist as the OME provider
(web/missionctrl/pipeline/decision/option_momentum/providers.py): instruments/,
options/instruments/, marketdata/options/ — plus marketdata/quotes/ for equity bid/ask (rh_equity_quotes,
2026-10-23); nothing else; no account, position or order API.
Token = the rh-session-keeper file (never printed, never logged). A contract that cannot be
priced (no exact instrument, no bid/ask, no quote timestamp, any HTTP error) is simply absent
from the result — this helper never guesses. `as_of` is the quote's own observation time
(epoch seconds), never the fetch time.
"""
from __future__ import annotations

import os
import re
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
RH_TOKEN_FILE = Path.home() / ".openclaw/secrets/robinhood-brokerage-token.txt"
BASE = "https://api.robinhood.com/"
_ALLOWED = {"instruments/", "options/chains/", "options/instruments/", "marketdata/options/", "marketdata/quotes/"}
# Index options have no equity instrument; Robinhood lists their chains under the index (weekly SPXW under SPX).
_INDEX_ROOTS = {"SPX", "NDX", "RUT", "VIX", "XSP", "DJX"}
_OCC = re.compile(r"^([A-Z]{1,6})(\d{6})([CP])(\d{8})$")
_UUID = re.compile(r"^[0-9a-fA-F-]{36}$")
# one contract's bars, by instrument UUID only (Mike 2026-10-21: "options do have daily bars")
_HIST = re.compile(r"^marketdata/options/historicals/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}/$")
_SPANS = {"day": ("year", "month"), "5minute": ("day", "week")}
_ID_CACHE: dict[str, dict] = {}
_LAST_HTTP: dict[str, str] = {}   # path -> last failure ("HTTP 401", "Timeout"), for rh_quotes(diag=...)


def _num(v):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f == f else None


def _token() -> str | None:
    p = Path(os.environ.get("MC_OPTION_MOMENTUM_RH_TOKEN_FILE") or RH_TOKEN_FILE)
    try:
        if not p.is_file() or p.stat().st_size > 16384:
            return None
        t = p.read_text().strip()
    except OSError:
        return None
    return t if t and "\n" not in t else None


def parse_occ(occ: str) -> dict | None:
    m = _OCC.match(occ or "")
    if not m:
        return None
    root, ymd, cp, k = m.groups()
    try:
        expiry = datetime.strptime(ymd, "%y%m%d").date().isoformat()
    except ValueError:
        return None
    return {"occ": occ, "symbol": root, "expiry": expiry,
            "kind": "call" if cp == "C" else "put", "strike": int(k) / 1000.0}


def _get(session, token: str, path: str, params: dict) -> dict | None:
    if path not in _ALLOWED and not _HIST.match(path):
        raise ValueError("ENDPOINT_FORBIDDEN")
    try:
        r = session.get(BASE + path, params=params, timeout=10, allow_redirects=False,
                        headers={"Authorization": "Bearer " + token, "Accept": "application/json"})
        if r.status_code != 200:
            _LAST_HTTP[path] = f"HTTP {r.status_code}"
            return None
        d = r.json()
    except Exception as e:  # noqa: BLE001 — any transport/parse failure = no quote
        _LAST_HTTP[path] = type(e).__name__
        return None
    _LAST_HTTP.pop(path, None)
    return d if isinstance(d, dict) else None


def _results(d: dict | None) -> list:
    return [r for r in (d or {}).get("results", []) if isinstance(r, dict)]


def _index_chain_id(session, token, root: str) -> str | None:
    """Chain id for an index option root (SPX, SPXW, VIXW...): options/chains/ under the index, the chain named root."""
    index = root[:-1] if root.endswith("W") and root[:-1] in _INDEX_ROOTS else root
    if index not in _INDEX_ROOTS:
        return None
    ch = [r for r in _results(_get(session, token, "options/chains/", {"underlying_symbol": index}))
          if r.get("symbol") == root and _UUID.match(str(r.get("id") or ""))]
    return ch[0]["id"] if len(ch) == 1 else None


def _resolve(session, token, c: dict) -> dict | None:
    if c["occ"] in _ID_CACHE:
        return _ID_CACHE[c["occ"]]
    und = [r for r in _results(_get(session, token, "instruments/", {"symbol": c["symbol"]}))
           if r.get("symbol") == c["symbol"]]
    if len(und) == 1 and _UUID.match(str(und[0].get("tradable_chain_id") or "")):
        chain_id = und[0]["tradable_chain_id"]
    else:
        chain_id = _index_chain_id(session, token, c["symbol"])
        if chain_id is None:
            return None
    rows = _results(_get(session, token, "options/instruments/", dict(
        chain_id=chain_id, chain_symbol=c["symbol"], state="active",
        expiration_dates=c["expiry"], strike_price=f"{c['strike']:g}", type=c["kind"])))
    ok = [r for r in rows if r.get("chain_symbol") == c["symbol"]
          and r.get("expiration_date") == c["expiry"] and _num(r.get("strike_price")) == c["strike"]
          and r.get("type") == c["kind"] and _UUID.match(str(r.get("id") or ""))
          and _num(r.get("trade_value_multiplier")) == 100]
    if len(ok) != 1:
        return None
    _ID_CACHE[c["occ"]] = ok[0]
    return ok[0]


def _epoch(ts) -> float | None:
    try:
        return datetime.fromisoformat(str(ts).replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return None


def _marketdata(occ_list, session, diag: dict) -> dict[str, dict]:
    """occ -> raw RH marketdata/options row (read-only). Misses are named in diag (no token, instrument lookup +
    HTTP status, no marketdata row)."""
    token = _token() if session is None else (_token() or "test-token")
    if not token:
        diag.update({o: "no read-only Robinhood token in the secrets store" for o in occ_list or []})
        return {}
    if session is None:
        try:
            import requests
        except ImportError:
            return {}
        session = requests.Session()
    rows: dict[str, dict] = {}
    targets: dict[str, str] = {}  # instrument id -> occ
    for occ in dict.fromkeys(occ_list or []):
        c = parse_occ(occ)
        if not c:
            diag[occ] = "not an OCC symbol"
            continue
        row = _resolve(session, token, c)
        if row:
            targets[row["id"]] = occ
        else:
            why = _LAST_HTTP.get("options/instruments/") or _LAST_HTTP.get("instruments/")
            diag[occ] = "instrument lookup failed" + (f" ({why})" if why else " (no exact active contract)")
    ids = list(targets)
    for k in range(0, len(ids), 25):
        d = _get(session, token, "marketdata/options/", {"instruments": ",".join(
            BASE + "options/instruments/" + i + "/" for i in ids[k:k + 25])})
        for r in _results(d):
            i = next((x for x in ids if r.get("instrument") == BASE + "options/instruments/" + x + "/"
                      or r.get("instrument_id") == x), None)
            if i:
                rows[targets[i]] = {**r, "_instrument_id": i}
    for occ in targets.values():
        if occ not in rows:
            diag[occ] = "no marketdata row" + (f" ({_LAST_HTTP['marketdata/options/']})"
                                               if "marketdata/options/" in _LAST_HTTP else "")
    return rows


def rh_quotes(occ_list, session=None, diag: dict | None = None) -> dict[str, dict]:
    """Read-only RH bid/ask per OCC symbol. Missing = could not price (never guessed).
    diag (optional dict) gets {occ: why it is missing} — no token, instrument lookup, HTTP status, no bid/ask."""
    diag = {} if diag is None else diag
    out: dict[str, dict] = {}
    for occ, r in _marketdata(occ_list, session, diag).items():
        bid, ask = _num(r.get("bid_price")), _num(r.get("ask_price"))
        at = _epoch(r.get("quote_updated_at") or r.get("updated_at"))
        if bid is None or ask is None or bid < 0 or ask <= 0 or ask < bid or at is None:
            diag[occ] = f"no usable bid/ask (bid {bid}, ask {ask})"
            continue
        out[occ] = {
            "bid": bid, "ask": ask, "mid": round((bid + ask) / 2, 2),
            "last": _num(r.get("last_trade_price")), "as_of": at,
            "iv": _num(r.get("implied_volatility")), "delta": _num(r.get("delta")),
            "high": _num(r.get("high_price")), "low": _num(r.get("low_price")),
            "mark": _num(r.get("mark_price")), "volume": _num(r.get("volume")),
            "open_interest": _num(r.get("open_interest")),
            "prev_close": _num(r.get("previous_close_price")), "prev_close_date": r.get("previous_close_date"),
            "instrument_id": r["_instrument_id"],
            "as_of_et": datetime.fromtimestamp(at, ET).strftime("%Y-%m-%d %H:%M:%S ET"),
            "source": "robinhood"}
    return out


def rh_equity_quotes(symbols, session=None, diag: dict | None = None) -> dict[str, dict]:
    """Read-only RH equity bid/ask per symbol (marketdata/quotes/, 2026-10-23 for the Floor 4 pre-gate spread check):
    {SYM: {bid, ask, mid, spread_pct, last, last_at, ext_last, ext_at, as_of, as_of_et, source}}. A symbol without a usable bid/ask or quote time is
    absent (diag says why); nothing is guessed. as_of = the quote's own updated_at, never the fetch time."""
    diag = {} if diag is None else diag
    syms = [x.strip().upper() for x in dict.fromkeys(symbols or []) if x and x.strip()]
    token = _token() if session is None else (_token() or "test-token")
    if not token:
        diag.update({x: "no read-only Robinhood token in the secrets store" for x in syms})
        return {}
    if session is None:
        try:
            import requests
        except ImportError:
            return {}
        session = requests.Session()
    out: dict[str, dict] = {}
    for k in range(0, len(syms), 50):
        d = _get(session, token, "marketdata/quotes/", {"symbols": ",".join(syms[k:k + 50])})
        if d is None:
            why = _LAST_HTTP.get("marketdata/quotes/", "no response")
            diag.update({x: f"marketdata/quotes failed ({why})" for x in syms[k:k + 50]})
            continue
        for r in _results(d):
            sym = str(r.get("symbol") or "").upper()
            bid, ask = _num(r.get("bid_price")), _num(r.get("ask_price"))
            at = _epoch(r.get("updated_at"))
            if not sym:
                continue
            if bid is None or ask is None or bid <= 0 or ask <= 0 or ask < bid or at is None:
                diag[sym] = f"no usable bid/ask (bid {bid}, ask {ask})"
                continue
            mid = (bid + ask) / 2
            out[sym] = {"bid": bid, "ask": ask, "mid": round(mid, 4), "spread_pct": round((ask - bid) / mid, 6),
                        "last": _num(r.get("last_trade_price")), "as_of": at,
                        # last = the regular-session last trade; ext_last = the last extended-hours trade. Each has its
                        # own trade time: as_of (the quote's updated_at) is NOT the time of either trade.
                        "last_at": _epoch(r.get("venue_last_trade_time")),
                        "ext_last": _num(r.get("last_extended_hours_trade_price")),
                        "ext_at": _epoch(r.get("venue_last_non_reg_trade_time")),
                        "as_of_et": datetime.fromtimestamp(at, ET).strftime("%Y-%m-%d %H:%M:%S ET"),
                        "source": "Robinhood marketdata/quotes"}
    for x in syms:
        if x not in out and x not in diag:
            diag[x] = "no marketdata/quotes row"
    return out


def rh_open_interest(occ_list, session=None, diag: dict | None = None) -> dict[str, dict]:
    """Read-only RH open interest per OCC symbol: {occ: {oi, as_of_date, source}}. RH reports the OCC count as of
    the prior session (previous_close_date). A contract without a bid/ask still has OI. Missing = not reported."""
    diag = {} if diag is None else diag
    out: dict[str, dict] = {}
    for occ, r in _marketdata(occ_list, session, diag).items():
        oi = _num(r.get("open_interest"))
        if oi is None or oi < 0:
            diag[occ] = "no open_interest in the marketdata row"
            continue
        out[occ] = {"oi": int(oi), "as_of_date": r.get("previous_close_date"), "source": "robinhood"}
    return out


def _session_close_epoch(day: str) -> float:
    """Close of that NYSE session (early closes honoured) via the MissionCtrl market clock; 16:00 ET otherwise."""
    from datetime import date as _date, time as _time
    d = _date.fromisoformat(day)
    try:
        sys.path.insert(0, "/AIWorkWSL/web/missionctrl/pipeline")
        from market_clock import clock as _clock
        return _clock.session_close(d).timestamp()
    except Exception:  # noqa: BLE001 — outside the calendar table / not importable
        return datetime.combine(d, _time(16, 0), ET).timestamp()


def rh_option_bars(occ: str, interval: str = "day", span: str = "year", session=None, now: float | None = None) -> dict:
    """One contract's OWN bars from Robinhood marketdata/options/historicals (read-only).

    interval "day" (span year|month) or "5minute" (span day|week). Bars are {t (epoch s, bar open), o, h, l, c};
    RH's flat "interpolated" filler (days without a trade, time before listing) is dropped and counted.
    `as_of` = the newest real bar's data time (daily: that session's close; 5-min: bar end), capped at now.
    Fails closed: any problem → no bars and the reason in `error` (never a filled or guessed series)."""
    import time as _time_mod
    now = _time_mod.time() if now is None else now
    out = {"occ": occ, "interval": interval, "span": span, "bars": [], "interpolated_dropped": 0, "prev_close": None,
           "as_of": None, "as_of_et": None, "source": "Robinhood marketdata/options/historicals", "error": None}
    if span not in _SPANS.get(interval, ()):
        return {**out, "error": f"unsupported interval/span {interval}/{span}"}
    c = parse_occ(occ)
    if not c:
        return {**out, "error": f"bad OCC symbol {occ}"}
    token = _token() if session is None else (_token() or "test-token")
    if not token:
        return {**out, "error": "robinhood: no read-only token in the secrets store"}
    if session is None:
        import requests
        session = requests.Session()
    row = _resolve(session, token, c)
    if not row:
        return {**out, "error": f"robinhood: no single active contract for {occ}"}
    d = _get(session, token, f"marketdata/options/historicals/{row['id']}/", {"interval": interval, "span": span})
    if d is None:
        return {**out, "error": "robinhood: historicals request failed"}
    for p in d.get("data_points") or []:
        if not isinstance(p, dict):
            continue
        if p.get("interpolated") is True:
            out["interpolated_dropped"] += 1
            continue
        t = _epoch(p.get("begins_at"))
        o, h, lo, cl = (_num(p.get(k)) for k in ("open_price", "high_price", "low_price", "close_price"))
        if t is None or None in (o, h, lo, cl) or h < lo or lo < 0:
            continue
        out["bars"].append({"t": t, "o": o, "h": h, "l": lo, "c": cl})
    out["bars"].sort(key=lambda b: b["t"])
    out["prev_close"] = _num(d.get("previous_close_price"))
    if not out["bars"]:
        return {**out, "error": "robinhood: no traded bars for this contract in the span"}
    last = out["bars"][-1]["t"]
    end = (_session_close_epoch(datetime.fromtimestamp(last, ZoneInfo("UTC")).date().isoformat())
           if interval == "day" else last + 300)
    out["as_of"] = min(end, now)
    out["as_of_et"] = datetime.fromtimestamp(out["as_of"], ET).strftime("%Y-%m-%d %H:%M ET")
    return out


if __name__ == "__main__":
    for o, q in rh_quotes(sys.argv[1:]).items():
        print(o, f"bid {q['bid']} ask {q['ask']} as_of {q['as_of_et']}")
