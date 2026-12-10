#!/usr/bin/env python3
"""AInvest Data API client for the flow desk: key from file at run time, request budget that cannot be exceeded,
response cache, and one parser per endpoint. Every parser returns {"status": "ok", ...} or
{"status": "missing", "reason": ...}; nothing is guessed or zero-filled (market-data.md section 3).

API: https://openapi.ainvest.com/open/* , header Authorization: Bearer <key> (docs.ainvest.com).
Free plan, measured 2026-12-09: about 4 calls a minute (4014 beyond that); news wire and analyst history answer 5105
(not on this plan)."""
from __future__ import annotations

import fcntl
import hashlib
import json
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

BASE = "https://openapi.ainvest.com/open"
KEY_FILES = (Path.home() / ".openclaw" / "secrets" / "ainvest_api_key.txt",
             Path.home() / ".openclaw" / "secrets" / "ainvest_api_key")
ET = ZoneInfo("America/New_York")


class ApiError(Exception):
    pass


class RateLimited(ApiError):
    """AInvest answered 4014 (request frequency limited)."""


class BudgetExceeded(ApiError):
    """Our own request budget (per minute / per run / per day) would be exceeded."""


def now_et() -> str:
    return datetime.now(ET).strftime("%Y-%m-%d %H:%M ET")


def load_key() -> str:
    for p in KEY_FILES:
        try:
            k = p.read_text().strip()
            if k:
                return k
        except OSError:
            continue
    raise ApiError("no AInvest API key on disk (~/.openclaw/secrets/ainvest_api_key.txt)")


def missing(reason: str) -> dict:
    return {"status": "missing", "reason": reason}


# ------------------------------------------------------------------ budget
class Budget:
    """Calls per minute (sliding 60 s window, shared across processes through a state file), calls per run, calls per day.
    acquire() waits when the minute window is full and raises BudgetExceeded when the run or day limit is reached."""

    def __init__(self, cfg: dict, state_path: Path, clock=time.time, sleep=time.sleep, today=None):
        self.cpm = int(cfg["calls_per_minute"])
        self.cpr = int(cfg["calls_per_run"])
        self.cpd = int(cfg["calls_per_day"])
        self.path = Path(state_path)
        self.clock, self.sleep = clock, sleep
        self.today = today or (lambda: datetime.now(ET).strftime("%Y-%m-%d"))
        self.run_calls = 0

    def _load(self) -> dict:
        try:
            s = json.loads(self.path.read_text())
        except Exception:
            s = {}
        if s.get("day") != self.today():
            s = {"day": self.today(), "day_calls": 0, "stamps": s.get("stamps", [])}
        return s

    def _save(self, s: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(s))

    def acquire(self) -> None:
        if self.run_calls >= self.cpr:
            raise BudgetExceeded(f"per run limit {self.cpr} calls reached")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(str(self.path) + ".lock", "w") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)          # digest and t0 runs share one minute window
            s = self._load()
            if s["day_calls"] >= self.cpd:
                raise BudgetExceeded(f"per day limit {self.cpd} calls reached")
            while True:
                now = self.clock()
                win = [t for t in s["stamps"] if now - t < 60]
                if len(win) < self.cpm:
                    break
                self.sleep(max(0.5, 60 - (now - min(win)) + 0.5))
            s["stamps"] = [t for t in s["stamps"] if self.clock() - t < 60] + [self.clock()]
            s["day_calls"] += 1
            self._save(s)
            self.run_calls += 1


# ------------------------------------------------------------------ client
class Client:
    def __init__(self, key: str, budget: Budget, http=requests.get, cache_dir: Path | None = None,
                 clock=time.time, now_et=now_et):
        self.key, self.budget, self.http, self.clock, self.now_et = key, budget, http, clock, now_et
        self.cache_dir = Path(cache_dir) if cache_dir else None

    def _cache_file(self, path: str, params: dict) -> Path | None:
        if not self.cache_dir:
            return None
        h = hashlib.sha1((path + json.dumps(params, sort_keys=True)).encode()).hexdigest()[:16]
        return self.cache_dir / f"{path.replace('/', '_')}_{h}.json"

    def get(self, path: str, params: dict, ttl: int) -> dict:
        """Returns {"body", "fetched_et", "cached"}. Raises RateLimited / BudgetExceeded / ApiError."""
        cf = self._cache_file(path, params)
        if cf and cf.exists():
            try:
                c = json.loads(cf.read_text())
                if self.clock() - c["fetched_ts"] < ttl:
                    return {"body": c["body"], "fetched_et": c["fetched_et"], "cached": True}
            except Exception:
                pass
        self.budget.acquire()
        try:
            r = self.http(f"{BASE}/{path}", params=params, headers={"Authorization": f"Bearer {self.key}"}, timeout=20)
            body = r.json()
        except Exception as e:
            raise ApiError(f"{path}: {type(e).__name__}") from None
        code = body.get("status_code") if isinstance(body, dict) else None
        if code == 4014:
            raise RateLimited(f"{path}: AInvest 4014 request frequency limited")
        out = {"body": body, "fetched_et": self.now_et(), "cached": False}
        if code == 0 and cf:
            cf.parent.mkdir(parents=True, exist_ok=True)
            cf.write_text(json.dumps({"body": body, "fetched_et": out["fetched_et"], "fetched_ts": self.clock()}))
        return out


# ------------------------------------------------------------------ parsers
def _status(body) -> tuple[int | None, str]:
    if not isinstance(body, dict):
        return None, "unreadable response"
    return body.get("status_code"), str(body.get("status_msg") or "")


def _gate(body, what: str):
    """Common failure handling; returns a missing dict or None when the body is usable."""
    code, msg = _status(body)
    if code == 5105:
        return missing(f"{what}: not on this plan (AInvest status 5105)")
    if code not in (0, None):
        return missing(f"{what}: AInvest answered status {code}")
    return None


def _rows(body):
    d = body.get("data") if isinstance(body, dict) else None
    if isinstance(d, dict):
        d = d.get("data")
    return d if isinstance(d, list) else []


def parse_consensus(body) -> dict:
    bad = _gate(body, "analyst consensus")
    if bad:
        return bad
    d = body.get("data")
    if not isinstance(d, dict) or not d.get("analysts_ratings"):
        return missing("no analyst ratings returned by AInvest")
    ar, tp = d.get("analysts_ratings") or {}, d.get("target_price") or {}
    return {"status": "ok", "rating": ar.get("average_rating"), "count": ar.get("count"), "buy": ar.get("buy"),
            "hold": ar.get("hold"), "sell": ar.get("sell"), "tp_count": tp.get("count"), "tp_low": tp.get("low"),
            "tp_avg": tp.get("average"), "tp_high": tp.get("high"),
            "data_date": None}   # the endpoint carries no date field (docs.ainvest.com analysis-ratings)


def _trades(body, what: str, keep: tuple[str, ...]) -> dict:
    bad = _gate(body, what)
    if bad:
        return bad
    rows = [r for r in _rows(body) if isinstance(r, dict) and r.get("trade_date")]
    if not rows:
        return missing(f"no {what} returned by AInvest")
    # newest first; within one day the largest trade leads, so the row shown is never a 0-share line
    rows.sort(key=lambda r: (r["trade_date"], r.get("filing_date") or "",
                             abs(r["shares_chg"]) if isinstance(r.get("shares_chg"), (int, float)) else 0), reverse=True)
    t = [str(r.get("trade_type") or "").lower() for r in rows]
    return {"status": "ok", "n": len(rows), "buys": t.count("buy"), "sells": t.count("sell"),
            "other": len(t) - t.count("buy") - t.count("sell"), "latest_trade_date": rows[0]["trade_date"],
            "oldest_trade_date": rows[-1]["trade_date"],
            "latest_filing_date": max((r.get("filing_date") or "") for r in rows) or None,
            "rows": [{k: r.get(k) for k in keep} for r in rows]}


def parse_insider(body) -> dict:
    return _trades(body, "insider trades", ("name", "position", "trade_date", "filing_date", "trade_type",
                                            "shares_chg", "price", "shares_held"))


def parse_congress(body) -> dict:
    return _trades(body, "Congress trades", ("name", "party", "state", "trade_date", "filing_date", "trade_type", "size"))


def parse_news(body) -> dict:
    bad = _gate(body, "news headlines")
    if bad:
        return bad
    rows = _rows(body)
    if not rows:
        return missing("no news headlines returned by AInvest")
    out = []
    for r in rows:
        ts = r.get("publish_time")
        pub = datetime.fromtimestamp(ts / 1000, ET).strftime("%Y-%m-%d %H:%M ET") if isinstance(ts, (int, float)) else None
        out.append({"title": r.get("title"), "source": r.get("source"), "published_et": pub})
    return {"status": "ok", "n": len(out), "rows": out}
