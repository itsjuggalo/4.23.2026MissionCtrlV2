#!/usr/bin/env python3
"""lot_engine.py — FIFO over the fills vault → open lots, closed round-trips, CB basis.

Generalizes rh_crypto_basis.py's deque-FIFO (incl. reconcile-to-live and the
`partial` flag) across ALL four sources. Derived tables (lots, round_trips) are
rebuilt from scratch each run — fills are the source of truth.

Also writes Coinbase remaining-lot basis into ~/portfolio/crypto_cost_basis.json
under broker-qualified keys ("coinbase:ETH") — portfolio_book._basis_for() already
reads those, so CB basis appears in unified_book with zero changes there.
Options: long-only matching (buy/open → sell/close per OCC); expired-open lots
emit a −100% round-trip at expiry. Transfers (synthetic) open lots flagged
synthetic → "basis est." downstream; sends consume lots without a round-trip
(a transfer is not a trade decision).

Stock splits (2026-12-01): a lot opened before a split and sold after it sits on a different share basis than the
sale (a share bought before a 10-for-1 and sold after it read as a loss of about 90% whatever really happened). The FIFO now moves
each lot onto the sale's basis before the return is computed: ratio = product of numerator/denominator of every split
with entry < split time <= exit (the rule the Exit Board display uses; splits come from the same free source, Yahoo
chart split events, labelled "not Robinhood"). A round-trip keeps entry_px and qty on the ENTRY basis and exit_px on the
exit basis; pnl_pct and pnl_usd are the corrected values and `split_ratio` / `split_dates` / `split_source` say why.
A symbol whose split data cannot be read is marked `UNCHECKED: <reason>` in split_source, never silently trusted.

Usage: lot_engine.py [--rebuild] [--write-basis]
       lot_engine.py --fix-splits --dry-run      print every stored round-trip whose numbers would change (read-only)
       lot_engine.py --fix-splits --apply        back up mike.sqlite, then write only those rows in one transaction
                                                 (old values kept in pnl_pct_presplit / pnl_usd_presplit / qty_presplit)
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
import urllib.request
from collections import Counter, defaultdict, deque
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from real_coach.fills import db  # noqa: E402
from real_coach import symbols as symmod  # noqa: E402

BASIS_OUT = Path.home() / "portfolio" / "crypto_cost_basis.json"
BOOK = Path.home() / "portfolio" / "unified_book.json"
OCC_RE = re.compile(r"^(?P<root>[A-Z.]{1,6})\s*(?P<d>\d{6})(?P<k>[CP])(?P<strike>\d{8})$")


def _dt(s: str) -> datetime:
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except Exception:
        return datetime(1970, 1, 1, tzinfo=timezone.utc)


def _occ_expiry(occ: str | None) -> datetime | None:
    if not occ:
        return None
    m = OCC_RE.match(occ.replace("  ", " ").strip())
    if not m:
        return None
    try:
        return datetime.strptime("20" + m.group("d"), "%Y%m%d").replace(tzinfo=timezone.utc)
    except Exception:
        return None


SPLIT_SOURCE = "Yahoo chart split events (yfinance), not Robinhood"
ET = ZoneInfo("America/New_York")
TRIP_FIELDS = ("broker", "asset_class", "symbol", "occ_symbol", "qty", "entry_px", "exit_px", "entry_at", "exit_at",
               "pnl_usd", "pnl_pct", "hold_days")
SPLIT_COLS = (("split_ratio", "REAL"), ("split_dates", "TEXT"), ("split_source", "TEXT"),
              ("pnl_pct_presplit", "REAL"), ("pnl_usd_presplit", "REAL"), ("qty_presplit", "REAL"))
_SPLIT_CACHE: dict[str, list] = {}


def ensure_split_columns(con) -> None:
    have = {r[1] for r in con.execute("PRAGMA table_info(round_trips)")}
    for name, typ in SPLIT_COLS:
        if name not in have:
            con.execute(f"ALTER TABLE round_trips ADD COLUMN {name} {typ}")


def yahoo_splits(symbol: str) -> list[tuple[float, float, float, str]]:
    """[(ts_ms, numerator, denominator, ET date)] oldest first. Raises on any failure (the caller marks UNCHECKED).
    KEPT ON YAHOO (not Robinhood), verified 2026-12-07 ~15:15 ET: Robinhood's per-instrument `splits` list is INCOMPLETE:
    ORLY (15:1 on 2025-06-10) and LCID (1-for-10 on 2024-09-02) both return empty lists, and `corp_actions/splits/` ignores
    the instrument filter. This engine exists to correct P&L for splits, so a source that silently misses them is worse."""
    if symbol in _SPLIT_CACHE:
        return _SPLIT_CACHE[symbol]
    ysym = symmod.RENAMED.get(symbol, symbol)      # a renamed ticker's splits live under its successor
    url = ("https://query1.finance.yahoo.com/v8/finance/chart/" + ysym.replace(".", "-") +
           "?range=max&interval=1mo&events=split")
    last_err: Exception | None = None
    for _ in range(2):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=10) as r:
                body = json.load(r)
            res = (body.get("chart", {}).get("result") or [None])[0]
            if not res:
                raise ValueError("no chart result")
            out = []
            for k, ev in (res.get("events", {}).get("splits") or {}).items():
                n, d, t = float(ev["numerator"]), float(ev["denominator"]), float(ev.get("date", k)) * 1000
                if not (n > 0 and d > 0):
                    raise ValueError("bad split event")
                if n != d:
                    out.append((t, n, d, datetime.fromtimestamp(t / 1000, ET).date().isoformat()))
            out.sort()
            _SPLIT_CACHE[symbol] = out
            return out
        except Exception as e:  # noqa: BLE001 — one retry, then the caller marks the symbol UNCHECKED
            last_err = e
    raise RuntimeError(str(last_err)[:80])


def _ratio(splits, t0_ms: float, t1_ms: float):
    """(product of num/den, [dates]) for every split with t0 < split <= t1 (1.0, [] when none)."""
    r, dates = 1.0, []
    for ts, n, d, day in splits:
        if t0_ms < ts <= t1_ms:
            r *= n / d
            dates.append(day)
    return r, dates


def compute_trips(fills, splits_for=None):
    """FIFO over the fills → (trips, open_lots, skipped_short, unchecked).
    `splits_for(symbol)` returns that stock's split list or raises; None = legacy behaviour (no split handling).
    trips are dicts (TRIP_FIELDS + split_ratio/split_dates/split_source)."""
    lots: dict[tuple, deque] = defaultdict(deque)   # key -> deque[[qty, px, at, synth]]
    trips: list[dict] = []
    skipped_short = 0
    unchecked: dict[str, str] = {}
    sp_cache: dict[str, list | None] = {}

    def splits_of(sym):
        if splits_for is None:
            return []
        if sym not in sp_cache:
            try:
                sp_cache[sym] = splits_for(sym)
            except Exception as e:  # noqa: BLE001
                sp_cache[sym] = None
                unchecked[sym] = str(e)[:80]
        return sp_cache[sym]

    for (broker, ac, sym, occ, side, effect, qty, px, amt, at, synth) in fills:
        mult = 100.0 if ac == "option" else 1.0
        key = (broker, ac, occ or sym) if ac == "option" else (broker, ac, sym)
        if ac == "option" and side == "sell" and (effect or "") == "open":
            skipped_short += 1          # short premium legs: not FIFO-long material
            continue
        is_open = (side == "buy") if ac != "option" else (side == "buy" and (effect or "open") != "close")
        if is_open:
            lots[key].append([qty, px, at, synth])
            continue
        # disposal: consume FIFO
        rem = qty
        dq = lots[key]
        sp = splits_of(sym) if (ac == "stock" and splits_for is not None) else []
        t_exit = _dt(at).timestamp() * 1000
        while rem > 1e-12 and dq:
            lot = dq[0]
            r, dates = _ratio(sp, _dt(lot[2]).timestamp() * 1000, t_exit) if sp else (1.0, [])
            avail = lot[0] * r                      # the lot's shares on the sale's basis
            take = min(rem, avail)
            take_entry = lot[0] if take >= avail else take / r      # same shares on the entry basis
            lot[0] = 0.0 if take >= avail else lot[0] - take_entry
            rem -= take
            entry_px, entry_at, lot_synth = lot[1], lot[2], lot[3]
            if synth == 0 and not (ac == "crypto" and (effect or "") == "send"):
                entry_adj = entry_px / r if r != 1.0 else entry_px
                pnl = (px - entry_adj) * take * mult
                pnl_pct = ((px / entry_adj) - 1) * 100 if entry_adj else None
                hold = (_dt(at) - _dt(entry_at)).total_seconds() / 86400.0
                t = dict(zip(TRIP_FIELDS, (broker, ac, sym, occ, take_entry if r != 1.0 else take, entry_px, px,
                                           entry_at, at, round(pnl, 2),
                                           round(pnl_pct, 2) if pnl_pct is not None else None, round(hold, 2))))
                t.update(split_ratio=r if r != 1.0 else None, split_dates=",".join(dates) or None,
                         split_source=SPLIT_SOURCE if r != 1.0 else None)
                if ac == "stock" and splits_for is not None and sp is None:
                    t["split_source"] = f"UNCHECKED: split data unreadable ({unchecked.get(sym, '?')})"
                trips.append(t)
            if lot[0] <= 1e-12:
                dq.popleft()
        # oversell (transfers FIFO never saw) — ignore remainder, reconcile handles it

    # expired-open option lots → −100% round-trips at expiry
    now = datetime.now(timezone.utc)
    for (broker, ac, key_sym), dq in list(lots.items()):
        if ac != "option":
            continue
        exp = _occ_expiry(key_sym)
        if exp and exp < now:
            for lot in dq:
                if lot[0] > 1e-12:
                    hold = (exp - _dt(lot[2])).total_seconds() / 86400.0
                    under = key_sym.split(" ")[0]
                    t = dict(zip(TRIP_FIELDS, (broker, ac, under, key_sym, lot[0], lot[1], 0.0, lot[2],
                                               exp.isoformat(), round(-lot[1] * lot[0] * 100, 2), -100.0,
                                               round(hold, 2))))
                    t.update(split_ratio=None, split_dates=None, split_source=None)
                    trips.append(t)
            lots[(broker, ac, key_sym)] = deque()
    return trips, lots, skipped_short, unchecked


def _pair_presplit(new_trips, old_trips) -> None:
    """Fill pnl_pct_presplit / pnl_usd_presplit / qty_presplit on the changed rows from the legacy (no-split) run.
    Pairs per symbol in generation order; a symbol whose two runs differ in length is left unpaired (values NULL)."""
    by_sym_old: dict[str, list] = defaultdict(list)
    by_sym_new: dict[str, list] = defaultdict(list)
    for t in old_trips:
        by_sym_old[(t["broker"], t["asset_class"], t["symbol"])].append(t)
    for t in new_trips:
        by_sym_new[(t["broker"], t["asset_class"], t["symbol"])].append(t)
    for k, news in by_sym_new.items():
        olds = by_sym_old.get(k, [])
        for i, n in enumerate(news):
            n.setdefault("pnl_pct_presplit", None); n.setdefault("pnl_usd_presplit", None); n.setdefault("qty_presplit", None)
            if len(olds) != len(news) or n["split_ratio"] is None:
                continue
            o = olds[i]
            n["pnl_pct_presplit"], n["pnl_usd_presplit"], n["qty_presplit"] = o["pnl_pct"], o["pnl_usd"], o["qty"]


def _fills(con):
    return con.execute(
        "SELECT broker, asset_class, symbol, occ_symbol, side, position_effect, qty, price,"
        " amount_usd, filled_at, synthetic FROM fills ORDER BY filled_at, id").fetchall()


def rebuild(con, splits_for=yahoo_splits) -> dict:
    ensure_split_columns(con)
    # preserve bias grades (fwd_ret_30d / max_drawdown_pct, written by bias_report.py)
    # across the wipe — rebuild is derived-data hygiene, not grade amnesia
    saved = {(r[0], r[1], r[2], str(r[3])[:19], str(r[4])[:19], round(r[5], 6)): (r[6], r[7])
             for r in con.execute(
                 "SELECT broker, asset_class, symbol, entry_at, exit_at, qty,"
                 " fwd_ret_30d, max_drawdown_pct FROM round_trips "
                 "WHERE fwd_ret_30d IS NOT NULL OR max_drawdown_pct IS NOT NULL")}
    saved_loose: dict[tuple, list] = defaultdict(list)       # same key without qty: a reverse split changes qty
    for k, v in saved.items():
        saved_loose[k[:5]].append(v)
    con.execute("DELETE FROM lots")
    con.execute("DELETE FROM round_trips")
    fills = _fills(con)
    trips, lots, skipped_short, unchecked = compute_trips(fills, splits_for)
    if splits_for is not None:
        _pair_presplit(trips, compute_trips(fills, None)[0])
    con.executemany(
        "INSERT INTO round_trips(broker,asset_class,symbol,occ_symbol,qty,entry_px,exit_px,"
        "entry_at,exit_at,pnl_usd,pnl_pct,hold_days,split_ratio,split_dates,split_source,"
        "pnl_pct_presplit,pnl_usd_presplit,qty_presplit) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        [tuple(t[f] for f in TRIP_FIELDS) + (t["split_ratio"], t["split_dates"], t["split_source"],
                                              t.get("pnl_pct_presplit"), t.get("pnl_usd_presplit"), t.get("qty_presplit"))
         for t in trips])
    if saved:
        regraded = 0
        for row in con.execute("SELECT id, broker, asset_class, symbol, entry_at, exit_at,"
                               " qty FROM round_trips").fetchall():
            key = (row[1], row[2], row[3], str(row[4])[:19], str(row[5])[:19],
                   round(row[6], 6))
            got = saved.get(key)
            if got is None and len(saved_loose.get(key[:5], [])) == 1:
                got = saved_loose[key[:5]][0]
            if got is not None:
                fwd, mdd = got
                con.execute("UPDATE round_trips SET fwd_ret_30d=?, max_drawdown_pct=? "
                            "WHERE id=?", (fwd, mdd, row[0]))
                regraded += 1
        print(f"grades preserved on {regraded}/{len(saved)} trips")
    lot_rows = [(b, a, s, l[0], l[1], l[2], l[3])
                for (b, a, s), dq in lots.items() for l in dq if l[0] > 1e-12]
    con.executemany(
        "INSERT INTO lots(broker,asset_class,symbol,qty,price,opened_at,synthetic) "
        "VALUES(?,?,?,?,?,?,?)", lot_rows)
    con.commit()
    return {"round_trips": len(trips), "open_lots": len(lot_rows),
            "skipped_short_option_legs": skipped_short, "split_unchecked_symbols": sorted(unchecked)}


# ── split fix on the STORED table: dry-run (read-only) and apply (backup + one transaction) ───────────────────────
def plan_split_fix(con, splits_for=yahoo_splits) -> dict:
    """Recompute from the fills and compare with the stored round_trips. Read-only.
    Returns {changes, review, unchecked, replay_match, stored_rows}. Each change carries the stored row id, the old and new
    values, and the split ratio / dates / source. A stored row is only changed when the no-split replay of the fills
    reproduces it exactly (so the pairing is certain); anything else is listed under `review`, never written."""
    fills = _fills(con)
    new, _, _, unchecked = compute_trips(fills, splits_for)
    old, _, _, _ = compute_trips(fills, None)
    stored = [dict(zip(("id",) + TRIP_FIELDS, r)) for r in con.execute(
        "SELECT id, broker, asset_class, symbol, occ_symbol, qty, entry_px, exit_px, entry_at, exit_at, pnl_usd, pnl_pct,"
        " hold_days FROM round_trips ORDER BY id")]
    sig = lambda t: (t["broker"], t["asset_class"], t["symbol"], t["occ_symbol"], str(t["entry_at"])[:19],  # noqa: E731
                     str(t["exit_at"])[:19], round(t["qty"], 6), round(t["exit_px"], 6), t["pnl_pct"], t["pnl_usd"])
    stored_by_sig: dict[tuple, list] = defaultdict(list)
    for r in stored:
        stored_by_sig[sig(r)].append(r)
    changes, review = [], []
    have = Counter(sig(r) for r in stored)
    # Already rebuilt on one share basis: the stored table IS the split-aware run. Nothing to fix, nothing to review.
    if len(new) == len(stored) and Counter(sig(t) for t in new) == have:
        return {"changes": [], "review": [], "unchecked": unchecked, "replay_match": len(stored), "stored_rows": len(stored),
                "replayed_rows": len(new), "rebuild_rows": len(new), "current": True}
    matched = sum(min(c, have.get(k, 0)) for k, c in Counter(sig(t) for t in old).items())
    by_old: dict[tuple, list] = defaultdict(list)
    by_new: dict[tuple, list] = defaultdict(list)
    for t in old:
        by_old[(t["broker"], t["asset_class"], t["symbol"])].append(t)
    for t in new:
        by_new[(t["broker"], t["asset_class"], t["symbol"])].append(t)
    for k, news in by_new.items():
        olds = by_old.get(k, [])
        if k[1] != "stock":
            continue
        if len(olds) != len(news):
            review.append({"symbol": k[2], "why": f"split-aware run makes {len(news)} round-trips, the stored basis {len(olds)}"})
            continue
        for o, n in zip(olds, news):
            if n["split_ratio"] is None:
                continue
            if (o["pnl_pct"], o["pnl_usd"], o["qty"]) == (n["pnl_pct"], n["pnl_usd"], n["qty"]):
                continue
            rows = stored_by_sig.get(sig(o)) or []
            if not rows:
                review.append({"symbol": k[2], "why": f"stored table has no row matching the replay ({str(o['entry_at'])[:10]} → {str(o['exit_at'])[:10]}); rebuild first"})
                continue
            row = rows.pop(0)
            changes.append({"id": row["id"], "symbol": k[2], "entry_at": o["entry_at"], "exit_at": o["exit_at"],
                            "old_pct": o["pnl_pct"], "new_pct": n["pnl_pct"], "old_usd": o["pnl_usd"], "new_usd": n["pnl_usd"],
                            "old_qty": o["qty"], "new_qty": n["qty"], "split_ratio": n["split_ratio"],
                            "split_dates": n["split_dates"], "split_source": n["split_source"]})
    return {"changes": sorted(changes, key=lambda c: c["id"]), "review": review, "unchecked": unchecked,
            "replay_match": matched, "stored_rows": len(stored), "replayed_rows": len(old),
            "rebuild_rows": len(new)}


def format_plan(p: dict) -> str:
    L = []
    for c in p["changes"]:
        L.append(f"id {c['id']:>5} {c['symbol']:<6} {str(c['entry_at'])[:10]} → {str(c['exit_at'])[:10]}  "
                 f"pnl_pct {c['old_pct']:+.2f}% → {c['new_pct']:+.2f}%  pnl_usd {c['old_usd']:+.2f} → {c['new_usd']:+.2f}  "
                 f"qty {c['old_qty']:g} → {c['new_qty']:g}  split ratio {c['split_ratio']:g} on {c['split_dates']}  [{c['split_source']}]")
    if p.get("current"):
        L.append(f"The stored table already matches the split-aware rebuild ({p['stored_rows']} of {p['rebuild_rows']} round-trips): "
                 "nothing to fix.")
        if p["unchecked"]:
            L.append(f"UNCHECKED symbols (split data unreadable): {len(p['unchecked'])}")
            L += [f"  {s}: {why}" for s, why in sorted(p["unchecked"].items())]
        return "\n".join(L)
    L.append(f"{len(p['changes'])} stored round-trip(s) would change.")
    L.append(f"replay check: the no-split replay of the fills reproduces {p['replay_match']} of {p['stored_rows']} stored rows "
             f"({p['replayed_rows']} replayed).")
    if p["review"]:
        L.append(f"REVIEW (not written; --apply never adds, drops or re-pairs rows): {len(p['review'])} symbol(s). Their lots pair "
                 f"differently once shares are on one basis, so only a full --rebuild fixes them (it would make "
                 f"{p['rebuild_rows']} round-trips, stored {p['stored_rows']}).")
        L += [f"  {r['symbol']}: {r['why']}" for r in p["review"]]
    if p["unchecked"]:
        L.append(f"UNCHECKED symbols (split data unreadable, rows left as stored): {len(p['unchecked'])}")
        L += [f"  {s}: {why}" for s, why in sorted(p["unchecked"].items())]
    return "\n".join(L)


def apply_split_fix(con, db_path: Path, plan: dict) -> dict:
    """Copy the DB aside (sqlite backup API), then write only the planned rows inside ONE transaction.
    The old pnl_pct / pnl_usd / qty stay in pnl_pct_presplit / pnl_usd_presplit / qty_presplit."""
    stamp = datetime.now(ET).strftime("%Y%m%d-%H%M%S")
    backup = db_path.with_name(f"{db_path.name}.bak-{stamp}")
    dst = sqlite3.connect(str(backup))
    try:
        con.backup(dst)
    finally:
        dst.close()
    con.isolation_level = None
    con.execute("BEGIN IMMEDIATE")
    try:
        ensure_split_columns(con)
        for c in plan["changes"]:
            con.execute(
                "UPDATE round_trips SET pnl_pct=?, pnl_usd=?, qty=?, pnl_pct_presplit=?, pnl_usd_presplit=?, qty_presplit=?,"
                " split_ratio=?, split_dates=?, split_source=? WHERE id=? AND pnl_pct IS ? AND pnl_usd IS ?",
                (c["new_pct"], c["new_usd"], c["new_qty"], c["old_pct"], c["old_usd"], c["old_qty"],
                 c["split_ratio"], c["split_dates"], c["split_source"], c["id"], c["old_pct"], c["old_usd"]))
            if con.execute("SELECT changes()").fetchone()[0] != 1:
                raise RuntimeError(f"round_trips id {c['id']} no longer matches the plan; nothing written")
        con.execute("COMMIT")
    except Exception:
        con.execute("ROLLBACK")
        raise
    return {"backup": str(backup), "rows_changed": len(plan["changes"])}


def write_cb_basis(con) -> int:
    """Remaining-lot CB basis → crypto_cost_basis.json coinbase:* keys (reconciled to live)."""
    live = {}
    try:
        book = json.loads(BOOK.read_text())
        for p in book.get("positions", []):
            if p.get("broker") == "coinbase" and p.get("asset_class") == "crypto":
                live[p["symbol"].upper()] = float(p.get("qty") or 0)
    except Exception:
        pass
    basis = {}
    try:
        basis = json.loads(BASIS_OUT.read_text())
    except Exception:
        pass
    rows = con.execute(
        "SELECT symbol, qty, price, synthetic FROM lots WHERE broker='coinbase' "
        "AND asset_class='crypto' ORDER BY opened_at").fetchall()
    per = defaultdict(list)
    for sym, qty, px, synth in rows:
        per[sym.upper()].append([qty, px, synth])
    wrote = 0
    for sym, dq0 in per.items():
        lq = live.get(sym)
        if lq is None or lq <= 1e-9:
            continue
        dq = deque(dq0)
        fifo_qty = sum(l[0] for l in dq)
        if fifo_qty > lq + 1e-9:      # transfers off CB: drop oldest lots to match live
            drop = fifo_qty - lq
            while drop > 1e-12 and dq:
                take = min(drop, dq[0][0])
                dq[0][0] -= take
                drop -= take
                if dq[0][0] <= 1e-12:
                    dq.popleft()
        qty = sum(l[0] for l in dq)
        cost = sum(l[0] * l[1] for l in dq)
        any_synth = any(l[2] for l in dq)
        partial = (lq > qty + 1e-6) or any_synth
        if qty > 1e-9 and cost > 0:
            basis[f"coinbase:{sym}"] = {
                "qty": round(qty, 8), "cost_basis": round(cost, 2),
                **({"partial": True, "live_qty": round(lq, 8)} if partial else {})}
            wrote += 1
            tag = "  ⚠ est/partial" if partial else ""
            print(f"  coinbase:{sym}  basis-qty {qty:.6f} / held {lq:.6f}  ${cost:,.2f}{tag}")
    BASIS_OUT.write_text(json.dumps(basis, indent=2))
    return wrote


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--rebuild", action="store_true")
    ap.add_argument("--write-basis", action="store_true")
    ap.add_argument("--fix-splits", action="store_true", help="recompute stored round-trips on one split basis")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--dry-run", action="store_true", help="with --fix-splits: print the rows that would change, write nothing")
    g.add_argument("--apply", action="store_true", help="with --fix-splits: back up the DB, then write only those rows")
    ap.add_argument("--db", type=Path, default=db.DB, help="SQLite file (default ~/portfolio/mike.sqlite)")
    a = ap.parse_args()
    if a.fix_splits:
        if not (a.dry_run or a.apply):
            ap.error("--fix-splits needs --dry-run or --apply")
        if a.dry_run:     # read-only connection: no schema script, no WAL write
            con = sqlite3.connect(f"file:{a.db}?mode=ro", uri=True, timeout=30)
        else:
            con = sqlite3.connect(str(a.db), timeout=30)
        plan = plan_split_fix(con)
        print(format_plan(plan))
        if a.apply:
            print("applied:", apply_split_fix(con, a.db, plan))
        return 2 if plan["unchecked"] else 0
    con = db.connect()
    if a.rebuild or not (a.write_basis,):
        info = rebuild(con)
        print(f"rebuilt: {info}")
    if a.write_basis:
        n = write_cb_basis(con)
        print(f"CB basis written for {n} symbols → {BASIS_OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
