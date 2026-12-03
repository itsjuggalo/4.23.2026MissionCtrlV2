#!/usr/bin/env python3
"""RETIRED 2026-12-03: the daily Claude-vs-Codex debates (Mike: "Remove the agent llm calls for agent debate and eod
desk review"; MissionCtrl DECISIONS R52). Running this file posts nothing and calls no model; it exits 1 with a notice.

History: from 2026-10-20 it ran `--topic portfolio` 16:45 ET -> #agent-debate and `--topic hot` 16:50 ET ->
#hot-contract-picks, two rounds per side (up to 8 LLM calls a day: Claude on the Claude plan, Codex through llm-route).
Both cron lines are commented out. The prompt, the model calls and the posting loop are deleted from this file.

What is left is the deterministic fact builders (levels.v1 menus, contract moves since the first flow print, the
pick_score.v1 factor menu, the hot-names facts) with their tests, in case a no-LLM card is ever wanted. They read only;
nothing here sends. The live-holdings read (`portfolio_facts`) has no caller: no portfolio view exists (global rule).
"""
from __future__ import annotations

import argparse, json, os, subprocess, sys, urllib.request
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent / "lib"))
ET = ZoneInfo("America/New_York")
MC = "/AIWorkWSL/web/missionctrl"
PY = str(Path.home() / ".venv/bin/python")
MAX_FACTS = 9000
RETIRED = ("debate_daily is retired 2026-12-03 (MissionCtrl DECISIONS R52: no LLM calls for the agent debate). "
           "Nothing was posted and no model was called.")
INDEX_ETFS = {"SPY", "QQQ", "IWM", "DIA", "SPX", "XSP", "VIX", "TLT", "GLD", "SLV", "SMH", "SOXL", "TQQQ", "SQQQ"}

def now_et() -> datetime:
    return datetime.now(ET)


def run(cmd: list[str], timeout=120, env=None, inp: str | None = None) -> tuple[int, str]:
    try:
        p = subprocess.run(cmd, cwd=MC, capture_output=True, text=True, timeout=timeout, env=env, input=inp)
        return p.returncode, (p.stdout or "") + ("" if p.returncode == 0 else (p.stderr or "")[-400:])
    except subprocess.TimeoutExpired:
        return 124, f"timed out after {timeout}s"


def levels(symbols: list[str]) -> dict:
    """levels.v1 menus + Long/Short lines per symbol (missionctrl pipeline/decision/levels/prompt.py). On failure the
    block says so and tells the models to give no levels; the debate still runs."""
    if not symbols:
        return {"symbols": {}, "block": ""}
    rc, out = run([PY, "-m", "pipeline.decision.levels.prompt", "menus", ",".join(symbols)], timeout=300)
    if rc == 0:
        try:
            return json.loads(out.strip().splitlines()[-1])
        except (ValueError, IndexError):
            pass
    return {"symbols": {}, "block": f"LEVELS UNAVAILABLE (levels.v1 engine rc {rc}) — give no entry/TP/SL levels."}


def check_levels(text: str, lv: dict, facts: str) -> str:
    """Redact numbers on neither the level menu nor the facts (R32 validator); append what was rejected."""
    rc, out = run([PY, "-m", "pipeline.decision.levels.prompt", "validate"], timeout=60,
                  inp=json.dumps({"text": text, "symbols": lv.get("symbols", {}), "facts": facts}))
    try:
        v = json.loads(out.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return text + f"\n_⚠️ levels validator unavailable (rc {rc}) — numbers above are unchecked._"
    if v["ok"]:
        return text
    why = ", ".join([f"{n:g}" for n in v["unknown_numbers"]] + v["unknown_ids"])
    return v["redacted"] + f"\n_⚠️ levels validator rejected (not on the level menu or in the facts): {why}_"


def levels_chunk(lv: dict) -> str | None:
    rows = []
    for sym, v in (lv.get("symbols") or {}).items():
        if v.get("status") == "OK":
            rows += [f"**{sym}** {v['long']}", f"**{sym}** {v['short']}"]
        else:
            rows.append(f"**{sym}** levels UNAVAILABLE ({'; '.join(m['reason'] for m in v.get('missing', [])[:2])})")
    if not rows:
        return None
    return "📐 **Computed levels** (levels.v1 · method + source + as_of on the dashboard · R32, no size)\n" + "\n".join(rows)


def intel(*args: str, limit=1400) -> str:
    rc, out = run([PY, "-m", "pipeline.intel.query", *args], timeout=150)
    out = out.strip()
    return (out[:limit] + " …") if len(out) > limit else (out or f"intel {' '.join(args)}: no output (rc {rc})")


# ---------- facts ----------
def _crypto_trend(asset: str) -> str:
    """Momentum from Coinbase Exchange daily candles (public): 1d / 7d / 30d % change + where price sits in the 30d range."""
    try:
        req = urllib.request.Request(f"https://api.exchange.coinbase.com/products/{asset}-USD/candles?granularity=86400",
                                     headers={"User-Agent": "mc-debate/1.0"})
        with urllib.request.urlopen(req, timeout=10) as r:
            c = json.load(r)  # [time, low, high, open, close, volume], newest first
        if len(c) < 31:
            return " · trend UNAVAILABLE (short Coinbase history)"
        close = [x[4] for x in c]
        pct = lambda n: (close[0] / close[n] - 1) * 100
        lo, hi = min(x[1] for x in c[:30]), max(x[2] for x in c[:30])
        pos = (close[0] - lo) / (hi - lo) * 100 if hi > lo else 50
        day = datetime.fromtimestamp(c[0][0], ET).strftime("%m-%d")
        return f" · 1d {pct(1):+.1f}% · 7d {pct(7):+.1f}% · 30d {pct(30):+.1f}% · at {pos:.0f}% of 30d range (Coinbase daily candles, latest {day})"
    except Exception as e:
        return f" · trend UNAVAILABLE (Coinbase candles: {type(e).__name__})"


def portfolio_facts() -> tuple[str, dict]:
    from live_holdings import gather
    h = gather()
    L = [f"PORTFOLIO FACTS · read live {h['as_of_et']} ET · Robinhood + Coinbase, read-only"]
    tot = 0.0
    if h["stocks"]:
        L.append("Stocks (Robinhood):")
        for s in h["stocks"]:
            val = s["qty"] * s["price"] if s["price"] is not None else None
            tot += val or 0
            pl = f"{(s['price'] / s['avg_cost'] - 1) * 100:+.1f}% vs avg cost" if s["price"] and s["avg_cost"] else "P/L n/a"
            L.append(f"- {s['symbol']} {s['qty']:g} sh · avg {s['avg_cost']:.2f} · price {s['price'] if s['price'] is not None else 'UNAVAILABLE'}"
                     f" ({s['source']}, as of {s['as_of']}) · {pl}")
    if h["options"]:
        L.append("Options (Robinhood):")
        for o in h["options"]:
            dte = (date.fromisoformat(o["expiry"]) - now_et().date()).days
            val = o["mark"] * 100 * o["contracts"] if o["mark"] is not None else None
            tot += val or 0
            pl = f"{(o['mark'] / o['avg_price'] - 1) * 100:+.1f}% vs avg" if o["mark"] and o["avg_price"] else "P/L n/a"
            L.append(f"- {o['side']} {o['contracts']:g}x {o['underlying']} {o['strike']:g}{o['type'][0].upper()} {o['expiry']} ({dte} DTE)"
                     f" · avg {o['avg_price']:.2f} · mark {o['mark'] if o['mark'] is not None else 'UNAVAILABLE'} ({o['mark_source']}, {o['mark_as_of']}) · {pl}")
    if h["crypto"]:
        agg: dict = {}
        for c in h["crypto"]:
            a = agg.setdefault(c["asset"], {"qty": 0.0, "venues": set(), "price": c["price"], "source": c["source"], "as_of": c["as_of"],
                                            "chg": c.get("change_pct"), "basis": c.get("change_basis")})
            a["qty"] += c["qty"]; a["venues"].add(c["venue"])
        rows = sorted(agg.items(), key=lambda kv: -(kv[1]["qty"] * (kv[1]["price"] or 0)))
        L.append("Crypto (Robinhood + Coinbase), by value:")
        small = 0.0
        for asset, a in rows:
            val = a["qty"] * a["price"] if a["price"] is not None else None
            tot += val or 0
            if val is not None and val < 5:
                small += val
                continue
            chg = _crypto_trend(asset)
            L.append(f"- {asset} {a['qty']:.6g} · ${val:,.2f} @ {a['price']} ({a['source']}, {a['as_of']}){chg} · {'/'.join(sorted(a['venues']))}"
                     if val is not None else f"- {asset} {a['qty']:.6g} · price UNAVAILABLE")
        if small:
            L.append(f"- dust under $5 each: ${small:,.2f} total")
    L.append(f"Total marked value of positions above: ${tot:,.2f} (cash not included)")
    if h["missing"]:
        L.append("MISSING: " + "; ".join(h["missing"]))
    unders = list(dict.fromkeys([s["symbol"] for s in h["stocks"]] + [o["underlying"] for o in h["options"]]))[:4]
    lv = levels(unders)
    if lv.get("block"):
        L += ["", lv["block"]]
    for u in unders:
        L.append("")
        L.append(intel("intel", u, limit=1500))
    return "\n".join(L)[:MAX_FACTS], lv


_CONTRACT_LINE = r"\*\*([A-Z][A-Z.]{0,5}) (\d\d)/(\d\d)/(\d\d) (\d+(?:\.\d+)?)([CP])\*\*"   # "**NVDA 10/30/26 220C**"
FLOW_DB = Path.home() / "02_DATA/flow-data/flow.db"


def _first_print(occ: dict) -> tuple[float, float | None] | None:
    """(epoch s, fill price) of the contract's FIRST print in flow.db (deduped view, read-only); None if absent."""
    import sqlite3
    try:
        con = sqlite3.connect(f"file:{FLOW_DB}?mode=ro", uri=True, timeout=5)
        row = con.execute("SELECT event_time, price FROM flow_events_dedup WHERE symbol=? AND expiry=? AND strike=? "
                          "AND upper(substr(option_type,1,1))=? ORDER BY event_time LIMIT 1",
                          (occ["symbol"], occ["expiry"], occ["strike"], occ["kind"][0].upper())).fetchone()
        con.close()
    except Exception:  # noqa: BLE001 — store unreadable = no anchor (said so in the line)
        return None
    return (row[0] / 1000, row[1]) if row else None


def _occs(text: str) -> list[str]:
    """OCC symbols of the contracts named in the contracts lists, ≤2 per underlying, in order."""
    import re
    seen = []
    for m in re.finditer(_CONTRACT_LINE, text):
        sym, mm, dd, yy, k, cp = m.groups()
        occ = f"{sym}{yy}{mm}{dd}{cp}{round(float(k) * 1000):08d}"
        if occ not in seen and sum(o.startswith(sym) and o[len(sym)].isdigit() for o in seen) < 2:   # ≤2 per name
            seen.append(occ)
    return seen


def pick_menu(text: str, top: int = 6) -> str:
    """pick_score.v1 factor menu (missionctrl DECISIONS R35) for the contracts in the facts: every factor −1..+1,
    signed for the contract's direction, missing ones shown as —. The models weigh ALL factors from this menu."""
    occs = _occs(text)[:top]
    if not occs:
        return ""
    rc, out = run([PY, "-m", "pipeline.decision.pick_score.score", "--lines", ",".join(occs), "--write"], timeout=300)
    try:
        lines = json.loads(out.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return f"FACTOR MENU UNAVAILABLE (pick_score.v1 rc {rc}) — say so; do not invent factor readings."
    return ("**Factor menu** (pick_score.v1 · each factor −1..+1 for the contract's direction · — = missing, never "
            "fill it in · weigh every factor, not one):\n" + "\n".join(f"- {o}: {v}" for o, v in lines.items()))


def contract_moves(text: str, top: int = 6) -> list[str]:
    """Mike 2026-10-21: for each contract named in the contracts lists (top ~6), how far the CONTRACT moved since
    its first flow print, from Robinhood's own option bars. Anchor = the 5-minute bar holding the first print
    (within the last week) or that day's daily close; latest = the newest RH bar. Missing → said, never guessed."""
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from lib.rh_quote import rh_option_bars, parse_occ
    seen, out = _occs(text), []
    fmt = lambda t: datetime.fromtimestamp(t, ET).strftime("%m/%d %H:%M ET")  # noqa: E731
    for occ in seen[:top]:
        c = parse_occ(occ)
        label = f"{c['symbol']} {c['expiry'][5:7]}/{c['expiry'][8:10]}/{c['expiry'][2:4]} {c['strike']:g}{occ[len(c['symbol']) + 6]}" if c else occ
        fp = _first_print(c) if c else None
        if not fp:
            out.append(f"- {label}: no first flow print in flow.db — move since first print UNAVAILABLE")
            continue
        t0, fill = fp
        five = rh_option_bars(occ, "5minute", "week")
        anchor = next((b for b in five["bars"] if b["t"] <= t0 < b["t"] + 300), None)
        if anchor:
            ref, how = anchor["o"], f"open of the 5-min bar at {fmt(anchor['t'])}"
        else:
            day = rh_option_bars(occ, "day", "year")
            d0 = datetime.fromtimestamp(t0, ET).date().isoformat()
            bar = next((b for b in day["bars"] if datetime.fromtimestamp(b["t"], ZoneInfo("UTC")).date().isoformat() == d0), None)
            if not bar:
                out.append(f"- {label}: first print {fmt(t0)}; no Robinhood bar for that time "
                           f"({five['error'] or day['error'] or 'no traded bar'}) — move UNAVAILABLE")
                continue
            ref, how = bar["c"], f"close of {d0[5:]} (first-print day)"
        latest_src = five if five["bars"] else rh_option_bars(occ, "day", "year")
        if not latest_src["bars"] or not ref:
            out.append(f"- {label}: no latest Robinhood bar ({latest_src['error']}) — move UNAVAILABLE")
            continue
        last = latest_src["bars"][-1]["c"]
        pct = (last - ref) / ref * 100
        fill_txt = f"; first print fill ${fill:g} (flow.db)" if fill else ""
        out.append(f"- {label}: {pct:+.1f}% since first flow print {fmt(t0)} (RH bars: {ref:g} {how} → {last:g}, "
                   f"as of {latest_src['as_of_et']}{fill_txt})")
    return out


def hot_facts() -> tuple[str, list[str], dict]:
    hot = intel("hot", limit=1500)
    names = []
    for line in hot.splitlines():
        if line.startswith("• "):
            t = line[2:].split()[0]
            if t not in INDEX_ETFS:
                names.append(t)
    names = names[:3]
    L = [f"HOT CONTRACTS FACTS · built {now_et():%a %m-%d %H:%M} ET", hot]
    # next-day OI check of the previous session's picks / debate contracts (missionctrl pipeline/intel/oi_confirm)
    conf = intel("confirm", limit=900)
    if conf.startswith("Next-day OI check"):
        L += ["", conf]
    contract_text = []
    for t in names:
        c = intel("contracts", t, "--days", os.environ.get("DEBATE_DAYS", "1"), limit=1200)
        contract_text.append(c)
        L += ["", c, intel("intel", t, limit=1500)]
    try:
        moves = contract_moves("\n".join(contract_text))
    except Exception as e:  # noqa: BLE001 — the debate still runs; the gap is stated, never filled
        moves = [f"- contract moves UNAVAILABLE ({type(e).__name__}: {str(e)[:80]})"]
    if moves:
        # first in the facts so the 9K trim never cuts it
        L[1:1] = ["", "**Contract moves since first flow print** (Robinhood option bars; anchor = 5-min bar of the first print, "
                       "else that day's close):", *moves]
    try:
        pm = pick_menu("\n".join(contract_text))
    except Exception as e:  # noqa: BLE001 — the debate still runs; the gap is stated
        pm = f"FACTOR MENU UNAVAILABLE ({type(e).__name__})"
    if pm:
        L[1:1] = ["", pm]                # ahead of the trim, like the moves and the level menu
    lv = levels(names)
    if lv.get("block"):
        L[1:1] = ["", lv["block"]]       # also ahead of the trim: the models may only cite levels from this menu
    return "\n".join(L)[:MAX_FACTS], names, lv


def main():
    ap = argparse.ArgumentParser(description=RETIRED)
    ap.add_argument("--topic", choices=["portfolio", "hot"])
    ap.add_argument("--dry-run", action="store_true")
    ap.parse_args()
    sys.exit(RETIRED)


if __name__ == "__main__":
    main()
