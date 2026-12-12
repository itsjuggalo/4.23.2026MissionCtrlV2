#!/usr/bin/env python3
"""
AInvest cron-cache writer  (Phase-4 of the MissionCtrl block overhaul).

Pulls AInvest-grade data (analyst consensus + Congress/PTR trades) for a
watchlist of liquid tickers via the AInvest MCP gateway, and writes a single
freshness-stamped JSON the Next.js routes read. This is the "cron-cache"
approach Mike picked: a plain HTTP client (no `claude -p` token burn, no
fragile tech.ainvest.com web-gateway reverse-engineering) talking MCP
Streamable-HTTP directly with the operator's Bearer key.

Transport: POST initialize -> get Mcp-Session-Id -> tools/call. Responses are
SSE-framed (`event: message\\ndata: {...}`); we parse the `data:` line, then the
tool payload lives in result.content[0].text as a JSON string.

Output: ~/web/missionctrl/data/ainvest_cache.json  (data/*.json is gitignored)
  { asOf, generatedMs, checkedAt, tickers[], analyst:{TICKER:{...}}, analystAt:{TICKER: iso},
    congress:{TICKER:[...]}, congressAt:{TICKER: iso},
    errors:{TICKER:msg} }

Never raises; on a partial/failed run it MERGES over the prior cache so the
routes never lose good data. Since 2026-12-12: every request takes its turn in the
flow desk's shared request budget (ainvest_api.Budget: per minute and per day, one
state file for every AInvest job), a row read less than MIN_AGE_H ago is not asked
again, each row keeps the time it was really read, and the day's active flow names
from the enrichment file join the fixed ticker list. Run: python3 ~/scripts/ainvest_cache.py
"""
# /// script
# requires-python = ">=3.10"
# dependencies = []
# ///
from __future__ import annotations

import json
import os
import sys
import time
import urllib.request
import urllib.error
from datetime import datetime, timezone
from pathlib import Path

try:                                    # the flow desk's request budget: per minute, per day, shared state file
    from ainvest_api import Budget, BudgetExceeded
except ImportError:                     # not importable: the run still paces itself with RATE_SLEEP
    Budget = None

    class BudgetExceeded(Exception):
        pass

KEY_PATH = Path.home() / ".openclaw" / "secrets" / "ainvest_api_key.txt"
GATEWAY = os.environ.get("AINVEST_MCP_URL", "https://docsmcp.ainvest.com")
OUT_PATH = Path(os.environ.get(
    "AINVEST_CACHE_PATH",
    str(Path.home() / "web" / "missionctrl" / "data" / "ainvest_cache.json"),
))

# Liquid universe: indices + mega-caps + the popular flow names. Override with
# AINVEST_CACHE_TICKERS="A,B,C". Kept lean (16) — the gateway rate-limits hard
# (~5 calls / 30s), so we pace + back off; merge-over-prior refills throttled
# tickers next run. Cron runs 2x/day, so a partial run is harmless.
DEFAULT_TICKERS = [
    "SPY", "QQQ", "IWM", "NVDA", "TSLA", "AAPL", "MSFT", "AMZN",
    "META", "GOOGL", "AMD", "AVGO", "PLTR", "COIN", "MSTR", "JPM",
]

RATE_SLEEP = float(os.environ.get("AINVEST_RATE_SLEEP", "7"))   # base pace between calls
RATE_BACKOFF = float(os.environ.get("AINVEST_RATE_BACKOFF", "30"))  # wait on a 4014
RATE_RETRIES = int(os.environ.get("AINVEST_RATE_RETRIES", "2"))
MAX_SECONDS = float(os.environ.get("AINVEST_MAX_SECONDS", "1500"))  # hard runtime cap (3 calls a minute is slow)
# One read per row per day (2026-12-12): a row read less than this long ago is not asked again, so the second run of
# the day only fills what the first could not, and the day's requests are left for the other AInvest readers.
MIN_AGE_H = float(os.environ.get("AINVEST_MIN_AGE_H", "20"))
TICKER_CAP = int(os.environ.get("AINVEST_TICKER_CAP", "40"))
# The day's active flow names (written by the enrichment job) join the fixed list, so their pages have rows too.
ENRICH_FILE = Path.home() / ".openclaw" / "workspace" / "directives" / "ainvest_enrichment.json"
BUDGET_CFG = Path(__file__).resolve().parent / "ainvest_flow_desk_config.json"
BUDGET_STATE = Path.home() / ".openclaw" / "state" / "ainvest_flow_desk" / "budget.json"


def load_key() -> str:
    return KEY_PATH.read_text().strip()


def _parse_sse_json(raw: str) -> dict | None:
    """Pull the JSON object out of an SSE `data:` frame (or plain JSON body)."""
    raw = raw.strip()
    if not raw:
        return None
    if raw[0] == "{":
        try:
            return json.loads(raw)
        except Exception:
            return None
    payload = None
    for line in raw.splitlines():
        line = line.strip()
        if line.startswith("data:"):
            payload = line[5:].strip()
    if not payload:
        return None
    try:
        return json.loads(payload)
    except Exception:
        return None


class McpClient:
    def __init__(self, url: str, key: str, budget=None):
        self.url = url
        self.key = key
        self.budget = budget
        self.sid: str | None = None

    def _post(self, method: str, params: dict) -> tuple[int, dict, str]:
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
        h = {
            "Authorization": f"Bearer {self.key}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if self.sid:
            h["Mcp-Session-Id"] = self.sid
        req = urllib.request.Request(self.url, data=body, headers=h, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.status, dict(r.headers), r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            return e.code, dict(e.headers or {}), (e.read().decode("utf-8", "replace") if e.fp else "")
        except Exception as e:
            return 0, {}, f"EXC {e}"

    def connect(self) -> bool:
        s, hd, _ = self._post("initialize", {
            "protocolVersion": "2024-11-05", "capabilities": {},
            "clientInfo": {"name": "missionctrl-cron", "version": "1"},
        })
        self.sid = hd.get("Mcp-Session-Id") or hd.get("mcp-session-id")
        if s == 200 and self.sid:
            self._post("notifications/initialized", {})  # best-effort
            return True
        return False

    def _raw(self, name: str, args: dict) -> dict | None:
        """One tool call; return the parsed inner payload (content[0].text object). Takes its turn in the shared
        request budget first (waits when the minute is full; BudgetExceeded when our own day cap is reached)."""
        if self.budget is not None:
            self.budget.acquire()
        s, _, raw = self._post("tools/call", {"name": name, "arguments": args})
        if s != 200:
            return None
        env = _parse_sse_json(raw)
        if not isinstance(env, dict):
            return None
        try:
            return json.loads(env["result"]["content"][0]["text"])
        except Exception:
            return None

    def tool(self, name: str, args: dict) -> dict | None:
        """Call a tool, retrying on the gateway's 4014 frequency limit with backoff."""
        for attempt in range(RATE_RETRIES + 1):
            d = self._raw(name, args)
            if isinstance(d, dict) and d.get("status_code") == 4014:
                if attempt < RATE_RETRIES:
                    time.sleep(RATE_BACKOFF)
                    continue
                return d  # exhausted — caller treats as no-data
            return d


# AInvest answered "success" with no data: no analyst covers the ticker (index ETFs such as SPY, QQQ, IWM).
# That is an answer. Before 2026-12-12 it was counted as a failed request, so those rows were asked again on every run.
NO_COVERAGE = "no-coverage"


def fetch_analyst(c: McpClient, tk: str) -> dict | str | None:
    """The consensus row, NO_COVERAGE when AInvest has none for the ticker, or None when the request failed."""
    d = c.tool("get-analyst-ratings", {"ticker": tk})
    if not isinstance(d, dict) or d.get("status_code") not in (0, None):
        return None
    body = d.get("data") or {}
    ar = body.get("analysts_ratings") or {}
    tp = body.get("target_price") or {}
    if not ar and not tp:
        return NO_COVERAGE
    return {
        "count": ar.get("count"),
        "buy": ar.get("buy"), "hold": ar.get("hold"), "sell": ar.get("sell"),
        "average_rating": ar.get("average_rating"),
        "target": {
            "count": tp.get("count"), "high": tp.get("high"),
            "average": tp.get("average"), "low": tp.get("low"),
        },
    }


def fetch_congress(c: McpClient, tk: str, size: int = 12) -> list | None:
    d = c.tool("get-ownership-congress", {"ticker": tk, "size": size})
    # 2026-11-13: an API error (e.g. status_code 5000 "Request info error") is NOT "no trades".
    # Before this check it came back as [] and wiped the cached congress rows on every run.
    if not isinstance(d, dict) or d.get("status_code") not in (0, None):
        return None
    rows = (((d.get("data") or {}).get("data")) if isinstance(d.get("data"), dict) else None) or []
    out = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        out.append({
            "name": r.get("name"), "party": r.get("party"), "state": r.get("state"),
            "trade_type": r.get("trade_type"), "size": r.get("size"),
            "trade_date": r.get("trade_date"), "filing_date": r.get("filing_date"),
            "reporting_gap": r.get("reporting_gap"),
        })
    return out


def load_prior() -> dict:
    try:
        return json.loads(OUT_PATH.read_text())
    except Exception:
        return {"analyst": {}, "congress": {}}


def assemble(prior: dict, tickers: list, results: dict, now_iso: str) -> dict:
    """Merge this run's answers over the stored file. Pure: no network, no clock.

    results = {TICKER: {"analyst": row | None, "congress": list | None}} for each ticker the run reached; None means
    the request failed (the stored row is kept); a key that is absent means that half was not asked (still fresh).
    A ticker missing from results was never reached (runtime cap or our own request cap).
    Every row keeps the time it was really read (analystAt / congressAt). asOf moves only when this run read
    something; checkedAt is always this run. Before 2026-12-12 asOf was re-stamped on every run, so rows carried
    over from an earlier run (a used-up daily limit answers nothing) read as fresh.
    """
    analyst = dict(prior.get("analyst") or {})
    congress = dict(prior.get("congress") or {})
    analyst_at = dict(prior.get("analystAt") or {})
    analyst_none = dict(prior.get("analystNone") or {})     # ticker -> when AInvest last answered "no analyst coverage"
    none_a = 0
    congress_at = dict(prior.get("congressAt") or {})
    errors: dict[str, str] = {}
    ok_a = ok_c = 0
    for tk in tickers:
        r = results.get(tk)
        if r is None:
            continue
        at = r.get("at") or {}                   # the minute each half was read; the end of the run when absent
        if "analyst" in r:                       # a half that was not asked (still fresh) is absent: no error
            if r["analyst"] == NO_COVERAGE:      # an answer, not an error; a row stored earlier is kept
                analyst_none[tk] = at.get("analyst") or now_iso
                none_a += 1
            elif r["analyst"]:
                analyst_none.pop(tk, None)
                analyst[tk], analyst_at[tk] = r["analyst"], at.get("analyst") or now_iso
                ok_a += 1
            else:
                errors[tk] = errors.get(tk, "") + "analyst;"
        if "congress" in r:
            if r["congress"] is not None:
                congress[tk], congress_at[tk] = r["congress"], at.get("congress") or now_iso      # [] is valid (no trades)
                ok_c += 1
            else:
                errors[tk] = errors.get(tk, "") + "congress;"
    read_something = bool(ok_a or ok_c)
    now_ms = int(datetime.fromisoformat(now_iso).timestamp() * 1000)
    return {
        "asOf": now_iso if read_something else prior.get("asOf"),
        "generatedMs": now_ms if read_something else prior.get("generatedMs"),
        "checkedAt": now_iso,
        "source": "ainvest-mcp",
        "tickers": tickers,
        "analyst": analyst,
        "analystAt": analyst_at,
        "congress": congress,
        "congressAt": congress_at,
        "errors": errors,
        "analystNone": analyst_none,
        "stats": {"analyst_ok": ok_a, "congress_ok": ok_c, "tickers": len(tickers), **({"analyst_none": none_a} if none_a else {})},
    }


def _age_h(iso, now_iso: str) -> float:
    try:
        return (datetime.fromisoformat(now_iso) - datetime.fromisoformat(iso)).total_seconds() / 3600
    except (TypeError, ValueError):              # no time stored, or not a time: treat the row as never read
        return float("inf")


def plan(prior: dict, tickers: list, now_iso: str, min_age_h: float = MIN_AGE_H) -> list:
    """[(ticker, ask_analyst, ask_congress)] for the rows that are missing or were read more than min_age_h ago."""
    todo = []
    for tk in tickers:
        if tk in (prior.get("analyst") or {}):
            want_a = _age_h((prior.get("analystAt") or {}).get(tk), now_iso) >= min_age_h
        else:                                    # no row: ask, unless AInvest said "no coverage" less than min_age_h ago
            want_a = _age_h((prior.get("analystNone") or {}).get(tk), now_iso) >= min_age_h
        want_c = tk not in (prior.get("congress") or {}) or _age_h((prior.get("congressAt") or {}).get(tk), now_iso) >= min_age_h
        if want_a or want_c:
            todo.append((tk, want_a, want_c))
    return todo


def ticker_list(defaults: list, enrich_file: Path = ENRICH_FILE, cap: int = TICKER_CAP) -> list:
    """The fixed list, then the day's active flow names from the enrichment file, no repeats, at most cap."""
    out = list(dict.fromkeys(defaults))
    try:
        extra = list((json.loads(Path(enrich_file).read_text()).get("tickers") or {}).keys())
    except (OSError, ValueError, AttributeError):        # no file, not JSON, or not the expected shape
        extra = []
    for t in extra:
        t = str(t).strip().upper()
        if t.isalnum() and len(t) <= 6 and t not in out:
            out.append(t)
    return out[:cap]


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def collect(c, todo: list, sleep=time.sleep, clock=time.monotonic, wall=_utc_now) -> dict:
    """Ask each planned row. Stops early at the runtime cap or our own request cap; what was read so far is kept.
    Each half that was asked carries the time it was read under "at" (a run of 40 rows takes about 14 minutes)."""
    results: dict[str, dict] = {}
    t0 = clock()
    for tk, want_a, want_c in todo:
        if clock() - t0 > MAX_SECONDS:
            print(f"  [runtime cap {MAX_SECONDS}s hit — remaining tickers keep prior cache]")
            break
        r: dict = {"at": {}}
        try:
            if want_a:
                r["analyst"] = fetch_analyst(c, tk)
                r["at"]["analyst"] = wall()
                sleep(RATE_SLEEP)
            if want_c:
                r["congress"] = fetch_congress(c, tk)
                r["at"]["congress"] = wall()
                sleep(RATE_SLEEP)
        except BudgetExceeded as e:
            if r["at"]:
                results[tk] = r
            print(f"  [our own request limit reached ({e}) — remaining rows keep prior cache]")
            break
        results[tk] = r
        a, g = r.get("analyst"), r.get("congress")
        print(f"  {tk:6} analyst={'none covers it' if a == NO_COVERAGE else 'ok' if a else ('—' if want_a else 'fresh')} "
              f"congress={len(g) if g is not None else ('—' if want_c else 'fresh')}")
    return results


def run_failed(stats: dict, asked: int) -> bool:
    """A run failed only when it asked for rows and not one came back as a row or as a "no coverage" answer."""
    return bool(asked) and not (stats.get("analyst_ok") or stats.get("congress_ok") or stats.get("analyst_none"))


def load_budget(n_rows: int):
    """The shared budget with a per-run cap sized for this run, or None when it cannot be built."""
    if Budget is None:
        return None
    try:
        cfg = dict(json.loads(BUDGET_CFG.read_text())["budget"])
        cfg["calls_per_run"] = n_rows * (RATE_RETRIES + 1) + 4
        return Budget(cfg, BUDGET_STATE)
    except (OSError, ValueError, KeyError, TypeError) as e:
        print(f"  [shared request budget not loaded ({type(e).__name__}); pacing with RATE_SLEEP only]", file=sys.stderr)
        return None


def main() -> int:
    env = os.environ.get("AINVEST_CACHE_TICKERS")
    tickers = [t.strip().upper() for t in env.split(",") if t.strip()] if env else ticker_list(DEFAULT_TICKERS)

    prior = load_prior()
    now_iso = _utc_now()
    todo = plan(prior, tickers, now_iso)
    n_rows = sum(int(a) + int(g) for _, a, g in todo)
    print(f"{len(tickers)} tickers, {n_rows} rows to read ({len(tickers) * 2 - n_rows} read less than {MIN_AGE_H:g} h ago are kept)")
    results: dict = {}
    if todo:
        key = load_key()
        c = McpClient(GATEWAY, key, budget=load_budget(n_rows))
        if not c.connect():
            print("FATAL: MCP initialize failed (gateway/key).", file=sys.stderr)
            return 2
        results = collect(c, todo)
    else:
        print("nothing to read: every row was read less than the minimum age ago")
    out = assemble(prior, tickers, results, _utc_now())
    ok_a, ok_c = out["stats"]["analyst_ok"], out["stats"]["congress_ok"]
    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = OUT_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(out, indent=2, default=str))
    tmp.replace(OUT_PATH)
    print(f"\nwrote {OUT_PATH}  read this run (asked {n_rows}): analyst {ok_a}, congress {ok_c}, "
          f"no analyst coverage {out['stats'].get('analyst_none', 0)}; "
          f"file holds {len(out['analyst'])} analyst rows and {len(out['congress'])} congress lists")
    return 1 if run_failed(out["stats"], asked=n_rows) else 0


if __name__ == "__main__":
    sys.exit(main())
