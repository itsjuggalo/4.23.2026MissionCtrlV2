#!/usr/bin/env python3
"""Browser-free AI-Themes generator for MissionCtrl (?page=ai-themes).

WHY THIS EXISTS: the original themes source (ainvest_refresh.py harvest_baskets)
scrapes ainvest.com through the logged-in opencli/Chrome bridge. When Mike's
Chrome isn't open+logged-in (e.g. after a WSL restart), the harvest returns 0
baskets and the page goes BLANK. This generator is the ALWAYS-ON primary source:
a curated set of thematic baskets whose 3-mo returns are computed from Robinhood daily bars
(shared loader lib/daily_bars; Mike 2026-12-07 Robinhood-first). Yahoo's public chart endpoint is the labelled fallback
("Yahoo, not Robinhood") for any ticker Robinhood cannot serve (no key, no browser). The ainvest bridge harvest stays as
optional enrichment but can never blank the page (empty-guard, see ainvest_refresh).

Schema written == exactly what /api/ai-themes + AIThemesPage.tsx expect:
  {"categories":[...], "baskets":[{category,name,slug,count,ret_3mo,tickers}]}

Empty-guard: if we cannot compute returns for ANY basket (network down), we KEEP
the existing file rather than clobber it with empties.
"""
import json, os, sys, time, urllib.request, urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path

# Cron runs this under /usr/bin/python3 (no pandas); the Robinhood loader needs pandas -> re-exec under the venv.
_VENV = "/home/itsju/.venv/bin/python"
try:
    import pandas  # noqa: F401
except ImportError:
    if os.path.exists(_VENV) and os.environ.get("_AITL_REEXEC") != "1":
        os.environ["_AITL_REEXEC"] = "1"
        os.execv(_VENV, [_VENV] + sys.argv)

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

OUT = Path("/AIWorkWSL/web/missionctrl/data/ainvest-themes.json")
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"

# Curated thematic baskets — current (2026) market themes, equal-weight.
# (category-slug, display name, tickers)
THEMES = [
    ("ai-infrastructure", "AI Infrastructure",   ["NVDA","AMD","AVGO","MRVL","TSM","SMCI","DELL","ANET","VRT","MU"]),
    ("semiconductors",     "Semiconductors",      ["NVDA","AMD","AVGO","TSM","MU","AMAT","LRCX","KLAC","ASML","INTC","QCOM","TXN"]),
    ("quantum-computing",  "Quantum Computing",   ["IONQ","RGTI","QBTS","QUBT","IBM","GOOGL"]),
    ("nuclear-uranium",    "Nuclear & Uranium",   ["CCJ","LEU","OKLO","SMR","NNE","UEC","VST","CEG","TLN"]),
    ("robotics-automation","Robotics & Automation",["ISRG","ABB","ROK","TER","NVDA","TSLA","SERV"]),
    ("cybersecurity",      "Cybersecurity",       ["CRWD","PANW","ZS","FTNT","NET","S","OKTA","CYBR"]),
    ("crypto-equities",    "Crypto Equities",     ["COIN","MSTR","MARA","RIOT","CLSK","HOOD","BITF","HUT"]),
    ("defense-aerospace",  "Defense & Aerospace", ["LMT","RTX","NOC","GD","LHX","BA","PLTR","KTOS","AVAV"]),
    ("datacenter-power",   "Datacenter Power",    ["VST","CEG","NRG","TLN","GEV","ETN","PWR","VRT"]),
    ("obesity-glp1",       "Obesity / GLP-1",     ["LLY","NVO","VKTX","AMGN","ZBH"]),
    ("ev-battery",         "EV & Battery",        ["TSLA","RIVN","LCID","ALB","QS","ENPH","FSLR"]),
    ("space-economy",      "Space Economy",       ["RKLB","LUNR","ASTS","PLTR","RDW","BKSY"]),
    ("megacap-tech",       "Megacap Tech",        ["AAPL","MSFT","GOOGL","AMZN","META","NVDA","TSLA","AVGO"]),
    ("software-saas",      "Software / SaaS",     ["CRM","NOW","SNOW","DDOG","MDB","NET","PLTR","ADBE"]),
]


def _ret_from_closes(closes):
    if len(closes) < 2:
        return {"r3": None, "r1": None}
    r3 = round(100 * (closes[-1] / closes[0] - 1), 1)
    base1 = closes[-22] if len(closes) >= 22 else closes[0]
    r1 = round(100 * (closes[-1] / base1 - 1), 1)
    return {"r3": r3, "r1": r1}


def rh_returns(syms, _fetch=None):
    """{sym: {'r3','r1'}} from Robinhood daily bars (completed sessions, last 3 calendar months) + {sym: source}.
    A ticker Robinhood cannot serve is simply absent (the caller falls back to Yahoo, labelled)."""
    try:
        if _fetch is None:
            from lib.daily_bars import fetch_daily as _fetch
        rows, src = _fetch(list(syms), days=70, workers=1)
    except Exception as e:  # noqa: BLE001
        print(f"robinhood daily bars unavailable: {type(e).__name__} - Yahoo fallback (not Robinhood)")
        return {}, {}
    cutoff = (datetime.now(timezone.utc) - timedelta(days=92)).strftime("%Y-%m-%d")
    out, srcs = {}, {}
    for s, bs in rows.items():
        if not str(src.get(s, "")).lower().startswith("robinhood"):
            continue   # the loader answered from a non-Robinhood source: let Yahoo do it, labelled as such
        closes = [b["c"] for b in bs if b["t"][:10] >= cutoff]
        out[s], srcs[s] = _ret_from_closes(closes), "robinhood"
    return out, srcs


def returns(sym):
    """YAHOO FALLBACK (not Robinhood): {'r3','r1'} % returns from one Yahoo 3-mo fetch (1-mo = last ~21 sessions).
    Returns {'r3':None,'r1':None} on failure."""
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}?range=3mo&interval=1d"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=12) as r:
            d = json.load(r)
        res = d["chart"]["result"][0]
        closes = [c for c in res["indicators"]["quote"][0]["close"] if c is not None]
        if len(closes) < 2:
            return {"r3": None, "r1": None}
        r3 = round(100 * (closes[-1] / closes[0] - 1), 1)
        base1 = closes[-22] if len(closes) >= 22 else closes[0]
        r1 = round(100 * (closes[-1] / base1 - 1), 1)
        return {"r3": r3, "r1": r1}
    except Exception:
        return {"r3": None, "r1": None}


def main():
    # one fetch per unique ticker (cached), then equal-weight basket return
    uniq = sorted({t for _, _, ts in THEMES for t in ts})
    rets, rsrc = rh_returns(uniq)
    for t in uniq:
        if t not in rets:   # Robinhood did not serve it: Yahoo, labelled
            rets[t] = returns(t)
            rsrc[t] = "yahoo (not Robinhood: Robinhood had no bars)"
            time.sleep(0.25)  # be polite to Yahoo
    ok = sum(1 for v in rets.values() if v.get("r3") is not None)
    n_rh = sum(1 for v in rsrc.values() if v == "robinhood")
    print(f"fetched {ok}/{len(uniq)} ticker returns ({n_rh} Robinhood, {len(uniq) - n_rh} Yahoo fallback)")

    baskets = []
    for slug, name, tickers in THEMES:
        v3 = [rets[t]["r3"] for t in tickers if rets.get(t, {}).get("r3") is not None]
        v1 = [rets[t]["r1"] for t in tickers if rets.get(t, {}).get("r1") is not None]
        ret = round(sum(v3) / len(v3), 1) if v3 else None
        ret1 = round(sum(v1) / len(v1), 1) if v1 else None
        # leader = best 3-mo constituent (what's driving the basket)
        scored = [(t, rets[t]["r3"]) for t in tickers if rets.get(t, {}).get("r3") is not None]
        leader = max(scored, key=lambda x: x[1])[0] if scored else None
        baskets.append({
            "category": slug, "name": name, "slug": slug,
            "count": len(tickers), "ret_3mo": ret, "ret_1mo": ret1,
            "leader": leader, "tickers": tickers,
        })

    have_returns = sum(1 for b in baskets if b["ret_3mo"] is not None)
    if have_returns == 0:
        print("EMPTY-GUARD: 0 baskets got returns (network down?) — KEEPING existing file, not clobbering.")
        return

    out = {"categories": [b["category"] for b in baskets], "baskets": baskets,
           "source": "curated+robinhood" if n_rh == len(uniq) else f"curated+robinhood ({n_rh}/{len(uniq)}) + yahoo (not Robinhood) fallback",
           "generated": int(time.time())}
    OUT.write_text(json.dumps(out))
    print(f"WROTE {OUT} — {len(baskets)} baskets, {have_returns} with returns")


if __name__ == "__main__":
    main()
