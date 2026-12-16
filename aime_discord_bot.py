#!/usr/bin/env python3
"""aime_discord_bot.py — AIME in Discord (browserless, no window).

Mirrors the Telegram AIME bot for Discord. Ask AIME two ways:
  - Slash command:  /aime question:<text>        (works with no privileged intents)
  - Dedicated channel: set AIME_CHANNEL_ID and every message there is an AIME query
    (requires the Message Content intent enabled on the bot).

Uses the shared browserless client (~/scripts/aime_client.py) — pure HTTP + ainvest
cookie, never a browser. Bot token from ~/.openclaw/secrets/<DISCORD_AIME_TOKEN_FILE>.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import sys
import tempfile
from collections import Counter
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path.home() / "scripts"))
sys.path.insert(0, str(Path.home() / "05_AUTOMATION" / "scripts"))
import aime_client as aime  # noqa: E402
import discord  # noqa: E402
from discord import app_commands  # noqa: E402
from discord.ext import tasks  # noqa: E402
from lib.portfolio import add_watch, remove_watch, get_watchlist  # noqa: E402
from lib import x_search  # noqa: E402  — native Grok x_search w/ web fallback
from lib import alerts as price_alerts  # noqa: E402  — user-set price alerts (Set Alert btn)
from lib import card_mute  # noqa: E402  — per-ticker mute (Mute btn)
from lib import regime as regime_lib  # noqa: E402  — VIX+SPY+BTC regime read (presence/events)

ET = ZoneInfo("America/New_York")

SEC = Path.home() / ".openclaw" / "secrets"
TOKEN_FILE = os.environ.get("DISCORD_AIME_TOKEN_FILE", "discord_ops_bot_token")
TOKEN = (SEC / TOKEN_FILE).read_text(encoding="utf-8").strip()
CHANNEL_ID = int(os.environ.get("AIME_CHANNEL_ID", "0") or 0)
# Mike-only lock: this bot spends the claude.ai subscription + AInvest on every
# slash command / free-text reply / card button, so ONLY Mike may drive it.
MIKE_ID = int(os.environ.get("DISCORD_MIKE_ID", "733531188752285716"))
DISCORD_MAX = 2000


def _chunks(text: str):
    text = text or "[empty]"
    for i in range(0, len(text), DISCORD_MAX):
        yield text[i:i + DISCORD_MAX]


async def _answer(question: str) -> str:
    # ask_aime is blocking HTTP — run off the event loop
    return await asyncio.to_thread(aime.ask_aime, question)


# ─── HEADLESS SKILL BRIDGE ────────────────────────────────────────────────────
# Run any Claude skill via `claude -p`, billed to the claude.ai SUBSCRIPTION (the
# ANTHROPIC_API_KEY is stripped). Same proven pattern as antigravity_aime_bot.ask_local
# and flow_digest_cron.sh — cwd=$HOME + --allowedTools are mandatory or it's
# permission-blocked at runtime; use ~/.local/bin/claude (the sub CLI, not ~/bin wrapper).
CLAUDE_BIN = str(Path.home() / "bin/llm-route")
CLAUDE_CWD = str(Path.home())
CLAUDE_TOOLS = "Bash,Read,Grep,Glob,WebFetch,WebSearch,Skill,Agent,TodoWrite"


def _run_skill(prompt: str, model: str = "sonnet", timeout: int = 300) -> str:
    env = {k: v for k, v in os.environ.items() if k != "ANTHROPIC_API_KEY"}
    try:
        r = subprocess.run(
            [CLAUDE_BIN, "-p", prompt, "--model", model, "--effort", "high",
             "--output-format", "json", "--allowedTools", CLAUDE_TOOLS],
            capture_output=True, text=True, timeout=timeout, env=env, cwd=CLAUDE_CWD)
        if r.returncode != 0:
            return f"[skill error rc={r.returncode}] {r.stderr.strip()[:300]}"
        out = json.loads(r.stdout)
        return (out.get("result") or "").strip() or "[skill returned empty]"
    except subprocess.TimeoutExpired:
        return f"[skill timed out after {timeout}s]"
    except Exception as e:  # noqa: BLE001
        return f"[skill error] {e}"


async def _answer_skill(prompt: str, timeout: int = 300) -> str:
    return await asyncio.to_thread(_run_skill, prompt, "sonnet", timeout)


# ─── IMAGE CARDS (Mike 2026-11-14) ────────────────────────────────────────────
# Every slash-command reply is drawn as a dark Unusual-Whales-style PNG card
# (trade_charts/text_card.py) instead of plain text: same words and numbers, nothing added.
# Buttons, right-click menus and one-line errors stay text. Any render or upload failure
# falls back to the old text reply, so a card bug can never eat an answer.
# Off switches (env, then pm2 restart): SYNTH_CARDS=0 (all) · SYNTH_CARDS_OFF="oi,help" (per command).
CARDS_ON = os.environ.get("SYNTH_CARDS", "1") != "0"
CARDS_OFF = {c.strip().lstrip("/").lower() for c in os.environ.get("SYNTH_CARDS_OFF", "").split(",") if c.strip()}
_CARD_DIR = str(Path.home() / "05_AUTOMATION" / "scripts" / "trade_charts")
_CARD_LOCK = asyncio.Lock()
_NO_CARD = ("⚠️", "[skill error", "[skill timed out", "[skill returned empty", "[intel returned nothing",
            "[empty]", "[no output]")


def _card_label(interaction: discord.Interaction) -> Optional[str]:
    """'/oi NVDA' for a slash command. None for buttons, right-click menus and switched-off commands."""
    cmd = getattr(interaction, "command", None)
    if not CARDS_ON or not isinstance(cmd, app_commands.Command) or cmd.name.lower() in CARDS_OFF:
        return None
    vals = []
    try:
        for _k, v in interaction.namespace:
            if v is None or isinstance(v, (bool, discord.Attachment)):
                continue
            vals.append(str(v) if isinstance(v, (str, int, float)) else "#" + str(getattr(v, "name", v)))
    except Exception:  # noqa: BLE001
        pass
    label = " ".join(["/" + cmd.name, *vals])
    return label if len(label) <= 56 else label[:55].rstrip() + "…"


def _render_cards(label: str, text: str) -> dict:
    if _CARD_DIR not in sys.path:
        sys.path.insert(0, _CARD_DIR)
    import text_card
    return text_card.render_cards(label, text)


async def _send_card(interaction: discord.Interaction, text: str, label: Optional[str] = None) -> bool:
    """Send `text` as image card(s), one PNG per message in page order. True = all pages sent.
    False = the caller sends the text reply (not a slash command, switched off, one-line error, or a failure)."""
    auto = _card_label(interaction)
    body = (text or "").strip()
    if not auto or not body:
        return False
    if body.startswith(_NO_CARD) and len(body) <= 400 and body.count("\n") <= 2:
        return False
    try:
        async with _CARD_LOCK:
            r = await asyncio.to_thread(_render_cards, label or auto, body)
        links = " ".join(f"<{u}>" for u in r.get("links") or [])[:DISCORD_MAX]
        for i, png in enumerate(r["pngs"]):
            if i == 0 and links:
                await interaction.followup.send(content=links, file=discord.File(png))
            else:
                await interaction.followup.send(file=discord.File(png))
        return bool(r["pngs"])
    except Exception as e:  # noqa: BLE001
        print(f"[cards] {label or auto}: {e.__class__.__name__}: {e} -> text reply", flush=True)
        return False


async def _send_chunks(interaction: discord.Interaction, text: str, label: Optional[str] = None) -> None:
    if await _send_card(interaction, text, label):
        return
    parts = list(_chunks(text))
    await interaction.followup.send(parts[0])
    for p in parts[1:]:
        await interaction.followup.send(p)


# ─── INTERACTIVE PICK CARDS (persistent buttons) ──────────────────────────────
# A persistent View (timeout=None, static custom_ids) registered in on_ready so
# clicks keep working across bot restarts. The ticker is read back from the card
# text, so no per-message state is needed.
JOURNAL = Path.home() / ".openclaw" / "data" / "trade_journal.jsonl"


def _journal(ticker: str, action: str, user: str) -> None:
    try:
        JOURNAL.parent.mkdir(parents=True, exist_ok=True)
        rec = {"ts": datetime.now(timezone.utc).isoformat(), "ticker": ticker,
               "action": action, "user": user}
        with open(JOURNAL, "a") as f:
            f.write(json.dumps(rec) + "\n")
    except Exception as e:  # noqa: BLE001
        print(f"[pick] journal err: {e}", flush=True)


def _ticker_from_msg(msg) -> str:
    m = re.search(r"TRADE IDEA — ([A-Z.]{1,6})", (msg.content if msg else "") or "")
    return m.group(1) if m else "?"


class _MikeView(discord.ui.View):
    """Base for every card view — only Mike may click the buttons (some place
    paper orders / run skills)."""
    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != MIKE_ID:
            await interaction.response.send_message(
                "🔒 This deck is private to Mike.", ephemeral=True)
            return False
        return True


class PickView(_MikeView):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Took it", emoji="✅",
                       style=discord.ButtonStyle.success, custom_id="pk:took")
    async def b_took(self, interaction: discord.Interaction, button: discord.ui.Button):
        t = _ticker_from_msg(interaction.message)
        _journal(t, "took", interaction.user.display_name)
        await interaction.response.send_message(
            f"✅ Logged **{t}** as TAKEN by {interaction.user.display_name}.")

    @discord.ui.button(label="Skip", emoji="❌",
                       style=discord.ButtonStyle.danger, custom_id="pk:skip")
    async def b_skip(self, interaction: discord.Interaction, button: discord.ui.Button):
        t = _ticker_from_msg(interaction.message)
        _journal(t, "skip", interaction.user.display_name)
        await interaction.response.send_message(f"❌ **{t}** skipped.", ephemeral=True)

    @discord.ui.button(label="Analyze", emoji="📊",
                       style=discord.ButtonStyle.primary, custom_id="pk:analyze")
    async def b_analyze(self, interaction: discord.Interaction, button: discord.ui.Button):
        t = _ticker_from_msg(interaction.message)
        await interaction.response.defer(thinking=True)
        await _send_chunks(interaction, await _answer_skill(f"/ticker-research {t}"))


# ─── ACTION CARDS (Set Alert / Explain / Grade / Mute) ──────────────
# A second persistent View whose buttons carry the heavier actions. Static
# custom_ids so a card posted by cron (via the SAME SynthControl app token, with
# a raw components action-row) routes its clicks to this registered View. The
# ticker is read back from the card so no per-message state is needed.
ACT_ALERT, ACT_EXPLAIN, ACT_GRADE, ACT_MUTE = (
    "act:alert", "act:explain", "act:grade", "act:mute")
ACT_PAYOFF = "act:payoff"

def _card_ticker(msg) -> str:
    """Read the ticker off an action/pick card (embed footer token first, then
    title, then content). Returns '?' if none found."""
    if not msg:
        return "?"
    try:
        for e in (msg.embeds or []):
            foot = (e.footer.text if e.footer else "") or ""
            m = re.search(r"tk:([A-Z.]{1,6})", foot)
            if m:
                return m.group(1)
            m = re.search(r"\b([A-Z]{2,5})\b", e.title or "")
            if m and m.group(1) not in ("ACTION", "TRADE", "IDEA"):
                return m.group(1)
    except Exception:
        pass
    c = msg.content or ""
    for pat in (r"TRADE IDEA — ([A-Z.]{1,6})", r"ACTION[^A-Za-z]+([A-Z.]{1,6})",
                r"\$([A-Z]{1,5})\b"):
        m = re.search(pat, c)
        if m:
            return m.group(1)
    return "?"


_PX_SRC: dict[str, str] = {}   # ticker -> "Robinhood" | "Yahoo, not Robinhood" (named in the grade reply)


def _last_price(ticker: str):
    """Live underlying price: quote.v1 via price_guard.fresh (Robinhood first, send-guarded); Yahoo 5m/daily only as the
    labelled fallback (RH switch 2026-12-07). None on failure."""
    try:
        import price_guard
        q = price_guard.fresh([ticker]).get(ticker.upper()) or {}
        if q.get("ok") and q.get("provider") == "robinhood" and q.get("price") is not None:
            _PX_SRC[ticker.upper()] = "Robinhood"
            return float(q["price"])
    except Exception:
        pass
    _PX_SRC[ticker.upper()] = "Yahoo, not Robinhood"
    try:
        import yfinance as yf
        i = yf.Ticker(ticker).history(period="1d", interval="5m")
        if len(i):
            return float(i["Close"].iloc[-1])
        h = yf.Ticker(ticker).history(period="1d")
        return float(h["Close"].iloc[-1]) if len(h) else None
    except Exception:
        return None


def _grade_ticker(ticker: str) -> str:
    """Grade a name vs today's logged flow-pick entry (underlying move in the
    pick's direction). Falls back to a plain live read when not in the log."""
    t = ticker.upper().strip()
    date = datetime.now(ET).strftime("%Y-%m-%d")
    log = Path.home() / ".openclaw" / "state" / f"flow_picks_log_{date}.jsonl"
    entry, rec = None, None
    if log.exists():
        try:
            for ln in log.read_text().splitlines():
                r = json.loads(ln)
                if str(r.get("symbol", "")).upper() == t and r.get("spot"):
                    entry, rec = float(r["spot"]), r
                    break
        except Exception:
            pass
    now = _last_price(t)
    if not now:
        return f"📊 {t}: couldn't fetch a live price right now."
    src = "" if _PX_SRC.get(t) == "Robinhood" else f" ({_PX_SRC.get(t, 'Yahoo, not Robinhood')})"
    if entry and rec:
        move = (now - entry) / entry * 100
        is_call = str(rec.get("type", "C")).upper().startswith("C")
        fav = move if is_call else -move
        arrow = "🟢" if fav >= 0 else "🔴"
        return (f"📊 **GRADE — {t}**\nPicked at ${entry:,.2f} → now ${now:,.2f}{src} = "
                f"**{move:+.1f}%** underlying\n{arrow} {'favorable' if fav >= 0 else 'against'} the "
                f"{'bullish' if is_call else 'bearish'} pick (**{fav:+.1f}%** in your direction)")
    return (f"📊 **{t}** ${now:,.2f}{src} — not in today's pick log, no entry to grade against. "
            f"Use `/ticker {t}` for a fresh read.")


# ─── VIRTUAL JOURNAL (no broker — Alpaca retired as a book 2026-08-11) ────────
# /journal and /week used to read Alpaca account equity + the trade_journal table
# journal_sync.py synced from real Alpaca fills. Both the Alpaca account read and
# journal_sync are retired (2026-09-15) — there is no broker to report on anymore.
# These now read the local virtual-pick log instead: read-only, no account/order call.
PAPER_TRADES_FILE = Path.home() / "trading" / "signals" / "option-scraper" / "data" / "paper_trades.json"


def _virtual_trades() -> list[dict]:
    """Read-only load of the virtual pick/paper-trade log. [] on any error."""
    try:
        d = json.loads(PAPER_TRADES_FILE.read_text())
        if isinstance(d, dict):
            return d.get("trades", []) or []
        if isinstance(d, list):
            return d
    except Exception:
        pass
    return []


def virtual_journal_recap() -> str:
    """Today's virtual picks — no broker fills, advisory only."""
    trades = _virtual_trades()
    today = datetime.now(ET).strftime("%Y-%m-%d")
    todays = [t for t in trades if str(t.get("opened_at", "")).startswith(today)]
    lines = [f"📓 **VIRTUAL JOURNAL (no broker) — {datetime.now(ET):%a %b %-d}**"]
    if not todays:
        last = max((str(t.get("opened_at", "")) for t in trades), default="")
        lines.append("No virtual picks opened today." + (f" Last activity: {last[:10]}." if last else ""))
        return "\n".join(lines)
    wins = [t for t in todays if (t.get("pnl_pct") or 0) > 0]
    lines.append(f"{len(todays)} virtual pick(s) today · {len(wins)} green")
    for t in todays[:15]:
        pnl = t.get("pnl_pct")
        ic = "🟩" if (pnl or 0) >= 0 else "🟥"
        pnl_s = f"{pnl:+.1f}%" if pnl is not None else t.get("status", "?")
        lines.append(f"   {ic} {t.get('symbol', '?')} {t.get('type', '')} ${t.get('strike', '?')} · {pnl_s}")
    lines.append("_Virtual/paper picks only — no broker connected, nothing was actually bought._")
    return "\n".join(lines)


def virtual_weekly_review() -> str:
    """This week's virtual-pick performance — no broker, advisory only."""
    trades = _virtual_trades()
    now = datetime.now(ET)
    week_start = (now - timedelta(days=now.weekday())).strftime("%Y-%m-%d")
    wk = [t for t in trades if str(t.get("opened_at", "")) >= week_start]
    lines = [f"📅 **VIRTUAL WEEKLY REVIEW (no broker) — week of {week_start}**"]
    if not wk:
        last = max((str(t.get("opened_at", "")) for t in trades), default="")
        lines.append("No virtual picks this week." + (f" Last activity: {last[:10]}." if last else ""))
        return "\n".join(lines)
    pnls = [t.get("pnl_pct") for t in wk if t.get("pnl_pct") is not None]
    wins = [p for p in pnls if p > 0]
    avg = (sum(pnls) / len(pnls)) if pnls else 0.0
    most_active = Counter(t.get("symbol", "?") for t in wk).most_common(3)
    if pnls:
        lines.append(f"{len(wk)} picks · {len(wins)}/{len(pnls)} green "
                     f"({len(wins)/len(pnls)*100:.0f}%) · avg {avg:+.1f}%")
    else:
        lines.append(f"{len(wk)} picks (still open, no P&L yet)")
    if most_active:
        lines.append("Most active: " + ", ".join(f"{s} ({n})" for s, n in most_active))
    lines.append("_Virtual/paper picks only — no broker connected, this is not real P&L._")
    return "\n".join(lines)


class AlertModal(discord.ui.Modal):
    def __init__(self, ticker: str):
        super().__init__(title=f"Set Alert — {ticker}"[:45])
        self.ticker = ticker
        self.price = discord.ui.TextInput(label="Trigger price", required=True, max_length=12)
        self.direction = discord.ui.TextInput(label="Direction: above / below", default="above",
                                              required=True, max_length=6)
        self.note = discord.ui.TextInput(label="Note (optional)", required=False,
                                         style=discord.TextStyle.paragraph, max_length=120)
        for it in (self.price, self.direction, self.note):
            self.add_item(it)

    async def on_submit(self, interaction: discord.Interaction):
        try:
            p = float(str(self.price).replace("$", "").replace(",", ""))
        except ValueError:
            await interaction.response.send_message("⚠️ Couldn't read that price.", ephemeral=True)
            return
        d = "below" if str(self.direction).lower().startswith("b") else "above"
        await asyncio.to_thread(price_alerts.add_alert, self.ticker, p, d,
                                str(self.note), interaction.user.display_name)
        await interaction.response.send_message(
            f"🔔 Alert set: **{self.ticker}** {d} **${p:,.2f}**. I'll ping you when it crosses.",
            ephemeral=True)


# ─── OPTIONS PAYOFF (autofilled + interactive) ────────────────────────────────
def _card_contract(msg) -> dict:
    """Parse (ticker, strike, opt_type, expiry) off a card; missing fields → autofill defaults."""
    t = _card_ticker(msg)
    text = msg.content or ""
    if not text and getattr(msg, "embeds", None):
        e = msg.embeds[0]
        text = " ".join(x for x in (e.title, e.description,
                        (e.footer.text if e.footer else "")) if x)
    strike = opt_type = expiry = None
    m = re.search(r"\$([\d.]+)\s*([CP])\b", text)
    if m:
        strike = float(m.group(1)); opt_type = "call" if m.group(2) == "C" else "put"
    m2 = re.search(r"\b(\d{1,2})/(\d{1,2})\b", text)
    if m2:
        try:
            expiry = f"{datetime.now(ET).year}-{int(m2.group(1)):02d}-{int(m2.group(2)):02d}"
        except Exception:
            expiry = None
    return {"ticker": t, "strike": strike, "opt_type": opt_type, "expiry": expiry}


def _build_payoff(ticker, strike=None, opt_type=None, expiry=None, contracts=1):
    from lib import options
    return options.autofill(ticker, strike, opt_type, expiry, contracts)


def _payoff_token(spec) -> str:
    return f"pf:{spec['symbol']}|{spec['strike']:g}|{spec['opt_type']}|{spec['expiry']}|{spec['contracts']}"


def _parse_payoff_token(text):
    m = re.search(r"pf:([A-Z.]{1,6})\|([\d.]+)\|(call|put)\|([\d-]+)\|(\d+)", text or "")
    if not m:
        return None
    return {"symbol": m.group(1), "strike": float(m.group(2)), "opt_type": m.group(3),
            "expiry": m.group(4), "contracts": int(m.group(5))}


def _payoff_png_caption(spec):
    from lib import chart_renderer as cr
    png = cr.payoff_card(spec)
    cp = "C" if spec["opt_type"] == "call" else "P"
    cap = (f"📈 **{spec['symbol']} ${spec['strike']:g}{cp} {spec['expiry']}** · {spec['contracts']}x "
           f"· B/E ${spec['breakeven']} · Δ{spec['delta']} · θ{spec['theta']}\n`{_payoff_token(spec)}`")
    return png, cap


PAY_DEC, PAY_INC, PAY_FLIP = "pf:dec", "pf:inc", "pf:flip"


class PayoffView(_MikeView):
    """Interactive payoff — tweak contracts / flip C/P; the diagram re-renders in place."""
    def __init__(self):
        super().__init__(timeout=None)

    async def _adjust(self, interaction, dcontracts=0, flip=False):
        await interaction.response.defer()
        cur = _parse_payoff_token(interaction.message.content)
        if not cur:
            await interaction.followup.send("Can't read this payoff's parameters.", ephemeral=True)
            return
        ot = ("put" if cur["opt_type"] == "call" else "call") if flip else cur["opt_type"]
        ct = max(1, cur["contracts"] + dcontracts)
        spec = await asyncio.to_thread(_build_payoff, cur["symbol"], cur["strike"], ot, cur["expiry"], ct)
        if not spec:
            await interaction.followup.send("Couldn't rebuild the payoff.", ephemeral=True)
            return
        png, cap = _payoff_png_caption(spec)
        if png:
            from lib import ops_card as oc
            await asyncio.to_thread(oc.edit_message_image_bot, str(interaction.channel_id),
                                    TOKEN, str(interaction.message.id), png, cap)

    @discord.ui.button(label="−1", style=discord.ButtonStyle.secondary, custom_id=PAY_DEC)
    async def b_dec(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._adjust(interaction, dcontracts=-1)

    @discord.ui.button(label="+1", style=discord.ButtonStyle.secondary, custom_id=PAY_INC)
    async def b_inc(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._adjust(interaction, dcontracts=+1)

    @discord.ui.button(label="Flip C/P", emoji="🔁", style=discord.ButtonStyle.primary, custom_id=PAY_FLIP)
    async def b_flip(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._adjust(interaction, flip=True)


class ActionView(_MikeView):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Set Alert", emoji="🔔",
                       style=discord.ButtonStyle.secondary, custom_id=ACT_ALERT)
    async def b_alert(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(AlertModal(_card_ticker(interaction.message)))

    @discord.ui.button(label="Explain", emoji="📖",
                       style=discord.ButtonStyle.primary, custom_id=ACT_EXPLAIN)
    async def b_explain(self, interaction: discord.Interaction, button: discord.ui.Button):
        t = _card_ticker(interaction.message)
        await interaction.response.defer(thinking=True)
        await _send_chunks(interaction, await _answer_skill(f"/options-desk {t}", timeout=300))

    @discord.ui.button(label="Grade", emoji="📊",
                       style=discord.ButtonStyle.secondary, custom_id=ACT_GRADE)
    async def b_grade(self, interaction: discord.Interaction, button: discord.ui.Button):
        t = _card_ticker(interaction.message)
        await interaction.response.defer(thinking=True)
        await interaction.followup.send(await asyncio.to_thread(_grade_ticker, t))

    @discord.ui.button(label="Mute", emoji="🔇",
                       style=discord.ButtonStyle.danger, custom_id=ACT_MUTE)
    async def b_mute(self, interaction: discord.Interaction, button: discord.ui.Button):
        t = _card_ticker(interaction.message)
        await asyncio.to_thread(card_mute.mute, t, 6)
        await interaction.response.send_message(
            f"🔇 Muted **{t}** for ~6h — posters will skip it.", ephemeral=True)

    @discord.ui.button(label="Payoff", emoji="📈", row=1,
                       style=discord.ButtonStyle.primary, custom_id=ACT_PAYOFF)
    async def b_payoff(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(thinking=True)
        c = _card_contract(interaction.message)
        spec = await asyncio.to_thread(_build_payoff, c["ticker"], c.get("strike"),
                                       c.get("opt_type"), c.get("expiry"), 1)
        if not spec:
            await interaction.followup.send(f"Couldn't build a payoff for {c['ticker']}.")
            return
        png, cap = _payoff_png_caption(spec)
        if not png:
            await interaction.followup.send("Payoff render failed.")
            return
        await interaction.followup.send(content=cap, file=discord.File(png), view=PayoffView())


intents = discord.Intents.default()
# Only request the privileged message-content intent if a channel listener is configured.
if CHANNEL_ID:
    intents.message_content = True

client = discord.Client(intents=intents)
tree = app_commands.CommandTree(client)


async def _mike_only(interaction: discord.Interaction) -> bool:
    # Single chokepoint: every slash command + context menu is gated to Mike, so
    # no stranger can spend the subscription / AInvest via this bot.
    if interaction.user.id != MIKE_ID:
        try:
            await interaction.response.send_message(
                "🔒 This bot is private to Mike.", ephemeral=True)
        except discord.InteractionResponded:
            pass
        return False
    return True


# CommandTree gates every app command through interaction_check (returning False
# silently blocks it — no command body, no LLM/AInvest call runs).
tree.interaction_check = _mike_only


@tree.command(name="aime", description="Ask AInvest AIME (market/stock/options intelligence)")
@app_commands.describe(question="What do you want to ask AIME?")
async def aime_cmd(interaction: discord.Interaction, question: str):
    await interaction.response.defer(thinking=True)
    await _send_chunks(interaction, await _answer(question))


# ─── TRADING SLASH COMMANDS (each shells to a Claude skill on the subscription) ──
# Wave 1 — the daily-driver eight.
@tree.command(name="ainvest", description="AInvest copilot read on a ticker or question")
@app_commands.describe(query="ticker or question")
async def ainvest_cmd(interaction: discord.Interaction, query: str):
    await interaction.response.defer(thinking=True)
    await _send_chunks(interaction, await _answer_skill(f"/ainvest {query}"))


@tree.command(name="options", description="Options-desk verdict (optionally attach a chain/position screenshot)")
@app_commands.describe(ticker="ticker or options question", screenshot="optional chain/position screenshot")
async def options_cmd(interaction: discord.Interaction, ticker: str,
                      screenshot: Optional[discord.Attachment] = None):
    await interaction.response.defer(thinking=True)
    prompt = f"/options-desk {ticker}"
    if screenshot is not None:
        path = os.path.join(tempfile.gettempdir(), f"opt_{interaction.id}_{screenshot.filename}")
        await screenshot.save(path)
        prompt = f"/options-desk {ticker} — read the attached screenshot at {path} for the chain/position."
    await _send_chunks(interaction, await _answer_skill(prompt, timeout=420))


@tree.command(name="ticker", description="2-minute vet of the name behind a signal")
@app_commands.describe(symbol="ticker symbol")
async def ticker_cmd(interaction: discord.Interaction, symbol: str):
    await interaction.response.defer(thinking=True)
    await _send_chunks(interaction, await _answer_skill(f"/ticker-research {symbol}"))


@tree.command(name="regime", description="Market regime / macro lens (optional ticker)")
@app_commands.describe(symbol="optional ticker for context")
async def regime_cmd(interaction: discord.Interaction, symbol: Optional[str] = None):
    await interaction.response.defer(thinking=True)
    await _send_chunks(interaction, await _answer_skill(f"/market-context {symbol or ''}".strip()))


@tree.command(name="news", description="Market / company news + catalysts")
@app_commands.describe(query="ticker or topic")
async def news_cmd(interaction: discord.Interaction, query: str):
    await interaction.response.defer(thinking=True)
    await _send_chunks(interaction, await _answer_skill(f"/news-search {query}"))


@tree.command(name="trades", description="What fired today — flow alerts / auto-trader / top tickers")
@app_commands.describe(query="optional filter (e.g. 'NVDA' or 'top tickers')")
async def trades_cmd(interaction: discord.Interaction, query: Optional[str] = None):
    await interaction.response.defer(thinking=True)
    await _send_chunks(interaction, await _answer_skill(f"/mc-trades {query or 'what fired today'}"))


@tree.command(name="decide", description="Combined SQL+RAG buy/sell/hold decision packet")
@app_commands.describe(query="the trade question")
async def decide_cmd(interaction: discord.Interaction, query: str):
    await interaction.response.defer(thinking=True)
    await _send_chunks(interaction, await _answer_skill(f"/mc-decide {query}", timeout=540))


@tree.command(name="signals", description="Signal-source liveness sweep (is anything dead?)")
async def signals_cmd(interaction: discord.Interaction):
    await interaction.response.defer(thinking=True)
    await _send_chunks(interaction, await _answer_skill("/signal-liveness"))


# Wave 2 — heavier / scheduled skills, now also manually triggerable.
@tree.command(name="desk-eod", description="End-of-day desk wrap (P&L + hit-rate across pipelines)")
async def desk_eod_cmd(interaction: discord.Interaction):
    await interaction.response.defer(thinking=True)
    await _send_chunks(interaction, await _answer_skill("/desk-eod", timeout=540))


@tree.command(name="morning", description="Morning note — overnight SPY/QQQ/BTC + Fed + headlines")
async def morning_cmd(interaction: discord.Interaction):
    await interaction.response.defer(thinking=True)
    await _send_chunks(interaction, await _answer_skill("/morning-note", timeout=420))


@tree.command(name="crypto", description="Crypto desk read on a coin")
@app_commands.describe(coin="coin symbol (BTC, ETH, SOL...)")
async def crypto_cmd(interaction: discord.Interaction, coin: str):
    await interaction.response.defer(thinking=True)
    await _send_chunks(interaction, await _answer_skill(f"/crypto-desk {coin}"))


@tree.command(name="recall", description="Search the Mission Control knowledge base (docs/memory/bible)")
@app_commands.describe(query="what to look up")
async def recall_cmd(interaction: discord.Interaction, query: str):
    await interaction.response.defer(thinking=True)
    await _send_chunks(interaction, await _answer_skill(f"/mc-recall {query}", timeout=420))


@tree.command(name="summarize", description="TL;DR of recent activity in a channel (trader-relevant)")
@app_commands.describe(channel="channel to summarize (default: here)",
                       limit="how many recent messages (default 50, max 200)")
async def summarize_cmd(interaction: discord.Interaction,
                        channel: Optional[discord.TextChannel] = None,
                        limit: Optional[int] = None):
    await interaction.response.defer(thinking=True)
    ch = channel or interaction.channel
    chname = getattr(ch, "name", "channel")
    n = max(10, min(limit or 50, 200))
    try:
        # REST history returns message content WITHOUT the privileged intent
        msgs = [m async for m in ch.history(limit=n)]
    except discord.Forbidden:
        await interaction.followup.send(
            f"⚠️ I can't read #{chname} — missing View Channel / Read Message History permission there.")
        return
    except Exception as e:  # noqa: BLE001
        await interaction.followup.send(f"⚠️ Couldn't read #{chname}: {e}")
        return
    lines = []
    for m in reversed(msgs):  # oldest → newest
        content = (m.content or "").strip()
        if not content and m.embeds:
            e = m.embeds[0]
            content = " ".join(x for x in (e.title, e.description) if x).strip()
        if not content:
            continue
        author = getattr(m.author, "display_name", None) or m.author.name
        lines.append(f"[{author}] {content}")
    if not lines:
        await interaction.followup.send(f"Nothing readable in #{chname} (last {n} messages).")
        return
    transcript = "\n".join(lines)[-6000:]
    prompt = (f"Summarize this Discord trading channel (#{chname}) for a day trader. Tight TL;DR: "
              f"the key signals/alerts, tickers + setups mentioned, notable decisions or errors, and "
              f"the single most actionable takeaway. Bullet points, no fluff.\n\n"
              f"--- transcript (oldest→newest) ---\n{transcript}")
    summary = await _answer_skill(prompt, timeout=300)
    await _send_chunks(interaction, f"📋 **SUMMARY — #{chname}** (last {len(lines)} msgs)\n\n{summary}")


# ─── X / SOCIAL LANE (Tavily/WebSearch bridge until native Grok-on-subscription is wired) ──
@tree.command(name="x", description="What's X/Twitter saying about a ticker (social sentiment)")
@app_commands.describe(query="ticker or topic")
async def x_cmd(interaction: discord.Interaction, query: str):
    await interaction.response.defer(thinking=True)
    # Prefer native Grok x_search on the OAuth subscription (real X firehose); fall
    # back to the web/Tavily bridge until Mike mints the token via ~/bin/grok-sub-login.
    native = await asyncio.to_thread(x_search.x_sentiment, query)
    if native:
        await _send_chunks(interaction, f"🐦 **X SENTIMENT — {query}** _(native Grok)_\n{native}")
        return
    prompt = (f"Search X.com / Twitter for the most important trader-relevant posts about {query} "
              f"in the last 24h (use web search). Summarize the prevailing sentiment (bullish/"
              f"bearish), any notable accounts/posts, and catalysts. Keep it tight.")
    await _send_chunks(interaction, await _answer_skill(prompt, timeout=300))


@tree.command(name="flowpicks", description="Rank today's biggest options flow by risk-adjusted setup quality")
async def flowpicks_cmd(interaction: discord.Interaction):
    await interaction.response.defer(thinking=True)
    prompt = ("/ainvest rank the most significant options flow today by risk-adjusted setup "
              "quality — top 5 with ticker, contract, why it stands out, and entry logic.")
    await _send_chunks(interaction, await _answer_skill(prompt, timeout=420))


@tree.command(name="pick", description="Post an actionable trade-idea card with Took-it / Skip / Analyze buttons")
@app_commands.describe(ticker="ticker", note="optional thesis / contract / note")
async def pick_cmd(interaction: discord.Interaction, ticker: str, note: Optional[str] = None):
    ticker = ticker.upper().strip()
    body = f"🎯 **TRADE IDEA — {ticker}**"
    if note:
        body += f"\n{note}"
    body += "\n*Tap a button — log it, skip, or pull a full vet.*"
    await interaction.response.send_message(body, view=PickView())


@tree.command(name="deck", description="Action card for a ticker — Set Alert / Explain / Grade / Mute")
@app_commands.describe(ticker="ticker", note="optional context / contract")
async def deck_cmd(interaction: discord.Interaction, ticker: str, note: Optional[str] = None):
    t = ticker.upper().strip()
    body = f"⚡ **ACTION — {t}**"
    if note:
        body += f"\n{note}"
    body += "\n*Tap to act — advisory size · price alert · explain · grade · mute · payoff.*"
    await interaction.response.send_message(body, view=ActionView())


@tree.command(name="payoff", description="Options payoff diagram — autofilled from the live chain (just give a ticker)")
@app_commands.describe(ticker="ticker", strike="optional strike (default ATM)",
                       option_type="call or put (default call)", contracts="contracts (default 1)")
async def payoff_cmd(interaction: discord.Interaction, ticker: str, strike: Optional[float] = None,
                     option_type: Optional[str] = None, contracts: Optional[int] = 1):
    await interaction.response.defer(thinking=True)
    spec = await asyncio.to_thread(_build_payoff, ticker, strike, option_type, None, contracts or 1)
    if not spec:
        await interaction.followup.send(f"Couldn't build a payoff for {ticker.upper().strip()} "
                                        f"(no option chain / price).")
        return
    png, cap = _payoff_png_caption(spec)
    if not png:
        await interaction.followup.send("Payoff render failed.")
        return
    await interaction.followup.send(content=cap, file=discord.File(png), view=PayoffView())


@tree.command(name="positions", description="[retired] Real-money holdings review — portfolio views retired site-wide")
async def positions_cmd(interaction: discord.Interaction):
    # Was a live Robinhood+Coinbase holdings allocation card (positions_review.real_money_holdings).
    # Retired 2026-09-15 alongside the rest of the holdings sweep — portfolio views are retired
    # site-wide (2026-09-12), no live holdings feed exists to read. Command kept registered
    # (avoids a Discord command-sync churn) but no longer imports positions_review.
    await interaction.response.send_message(
        "🚫 **Portfolio views are retired.** No live holdings feed exists to show — "
        "check your book directly in Robinhood / Coinbase.")


@tree.command(name="watch", description="Add a ticker to your watchlist (feeds the scheduled intel)")
@app_commands.describe(ticker="ticker to watch")
async def watch_cmd(interaction: discord.Interaction, ticker: str):
    wl = await asyncio.to_thread(add_watch, ticker)
    await interaction.response.send_message(
        f"👁️ Watching **{ticker.upper().strip()}** — it'll show up in your X-sentiment, "
        f"opening read, and news feeds.\nWatchlist: {', '.join(wl) or '(empty)'}")


@tree.command(name="unwatch", description="Remove a ticker from your watchlist")
@app_commands.describe(ticker="ticker to remove")
async def unwatch_cmd(interaction: discord.Interaction, ticker: str):
    wl = await asyncio.to_thread(remove_watch, ticker)
    await interaction.response.send_message(
        f"✖️ Unwatched **{ticker.upper().strip()}**.\nWatchlist: {', '.join(wl) or '(empty)'}")


@tree.command(name="watchlist", description="Show your watchlist")
async def watchlist_cmd(interaction: discord.Interaction):
    wl = await asyncio.to_thread(get_watchlist)
    text = f"👁️ Watchlist: {', '.join(wl) or '(empty)'}"
    if _card_label(interaction):
        await interaction.response.defer(thinking=True)
        await _send_chunks(interaction, text)
    else:
        await interaction.response.send_message(text)


HELP_TEXT = (
    "⚡ **MISSION CONTROL — COMMAND DECK**\n\n"
    "**📊 Analysis (ask anytime)**\n"
    "`/ainvest <q>` read on anything · `/options <ticker>` options verdict (+screenshot)\n"
    "`/ticker <sym>` 2-min vet · `/decide <q>` buy/sell/hold · `/crypto <coin>` crypto read\n"
    "`/news <q>` catalysts · `/regime` market regime · `/recall <q>` knowledge base\n\n"
    "**💼 Trades & planning**\n"
    "`/scorecard` EOD book + pick grades · `/journal` recap · `/week` weekly · `/trades` fills\n"
    "`/levels <t>` computed levels + menu + hit rates (no AI) · `/dossier <t>` full dossier · `/pick <t>` action card\n"
    "`/flowpicks` ranked flow · `/signals` source liveness\n\n"
    "**🐳 Flow intel (instant, no AI)**\n"
    "`/lookup <ticker> [strike] [type] [expiration] [days]` one contract, e.g. `soxl 40 Call 1/15/27`: the strike and expiration lists show only what Robinhood lists; shows UW bot cards + FlowGreeks/Firebase prints + live Robinhood quote + close/OI by session (a ticker alone lists its contracts) · "
    "`/contracts <ticker|company>` every contract seen across Firebase/flow/UW/scrapers/decipher · "
    "`/intel <t>` one-screen · `/flow [t] [type: all/huge/unusual/repeated/weekly/etf/live/other/fg2/tape] [channel] [min/max premium] [days]` · `/tide` · `/hot` · `/gex <t>` · `/oi <t>` · `/voloi <t>` (vol + OI changes: Robinhood, OCC, flow) · `/analyze <t>` (data pack + separate Claude / Codex / Grok / Rallies.ai reads) · `/iv <t>` · "
    "`/darkpool <t>` · `/uw <t>` · `/sweeps` · `/odte` · `/winners`\n\n"
    "**📈 Charts, vol & rotation (instant, no AI unless you pick the AI mode)**\n"
    "`/ta <symbol> [timeframe] [mode] [strike expiry option_type]` chart + computed read for stocks, crypto or an option contract · "
    "`/optionvol <t>` IV rank, IV vs realized, skew, term structure · `/sectors [slow_money]` sector rotation · `/etf <etf>` % change of each holding · "
    "`/earnings [days]` · `/patterns <sym>` · `/correlation <a b c>` · `/sentiment`\n\n"
    "**👁️ Watchlist** (feeds your scheduled intel)\n"
    "`/watch <t>` · `/unwatch <t>` · `/watchlist`\n\n"
    "**🐦 Intel & briefs**\n"
    "`/x <ticker>` social sentiment · `/summarize [#chan]` channel TL;DR · `/desk-eod` EOD wrap · "
    "`/morning` morning note · `/aime <q>`\n\n"
    "**🛰️ Runs automatically:** morning briefing + events (8:05/8:15) · opening read (9:35) · "
    "**flow picks → #flow-picks (9:50/11/12:30/2/3:20)** · regime/news/X-sentiment (native Grok) · "
    "position-mgmt (11:30/2:00) · power hour (2:55) · "
    "risk/exit/shock alerts."
)


@tree.command(name="help", description="Show the full command deck + what runs automatically")
async def help_cmd(interaction: discord.Interaction):
    if _card_label(interaction):
        await interaction.response.defer(thinking=True)
        await _send_lines(interaction, HELP_TEXT)
    else:
        await interaction.response.send_message(HELP_TEXT)


@tree.command(name="journal", description="Today's virtual-pick recap (no broker — Alpaca retired as a book)")
async def journal_cmd(interaction: discord.Interaction):
    await interaction.response.defer(thinking=True)
    await _send_chunks(interaction, await asyncio.to_thread(virtual_journal_recap))


@tree.command(name="week", description="This week's virtual-pick review (no broker — Alpaca retired as a book)")
async def week_cmd(interaction: discord.Interaction):
    await interaction.response.defer(thinking=True)
    await _send_chunks(interaction, await asyncio.to_thread(virtual_weekly_review))


@tree.command(name="scorecard", description="EOD scorecard on demand — book P&L + today's flow-pick grades")
async def scorecard_cmd(interaction: discord.Interaction):
    await interaction.response.defer(thinking=True)

    def _run():
        r = subprocess.run(
            ["/home/itsju/.venv/bin/python",
             "/home/itsju/05_AUTOMATION/scripts/eod_scorecard.py", "--print"],
            capture_output=True, text=True, timeout=150)
        return (r.stdout or r.stderr or "[no output]").strip()

    await _send_chunks(interaction, _html_to_md(await asyncio.to_thread(_run)))


# ─── UW-STYLE INTEL (deterministic, no LLM / subscription spend) ──────────────
# Thin wrappers over MissionCtrl's pipeline/intel/query.py CLI (flow.db, Firebase,
# UW Discord reader, CBOE delayed chains, FINRA dark-pool layer). Read-only.
INTEL_PY = "/home/itsju/.venv/bin/python"
INTEL_CWD = "/AIWorkWSL/web/missionctrl"


def _run_intel(args: list[str], timeout: int = 90, module: str = "pipeline.intel.query") -> str:
    try:
        r = subprocess.run([INTEL_PY, "-m", module, *args], capture_output=True, text=True,
                           timeout=timeout, cwd=INTEL_CWD)
        out = (r.stdout or "").strip()
        if r.returncode != 0:
            return f"⚠️ intel error rc={r.returncode}: {(r.stderr or out).strip()[-400:]}"
        return out or "[intel returned nothing]"
    except subprocess.TimeoutExpired:
        return f"⚠️ intel timed out after {timeout}s"
    except Exception as e:  # noqa: BLE001
        return f"⚠️ intel error: {e}"


async def _send_lines(interaction: discord.Interaction, text: str, label: Optional[str] = None) -> None:
    """Like _send_chunks but splits on line boundaries so bold/links never break mid-line."""
    if await _send_card(interaction, text, label):
        return
    parts, cur = [], ""
    for line in (text or "[empty]").splitlines():
        line = line[:DISCORD_MAX]
        if len(cur) + len(line) + 1 > DISCORD_MAX:
            parts.append(cur)
            cur = ""
        cur += line + "\n"
    if cur.strip():
        parts.append(cur)
    for p in parts:
        await interaction.followup.send(p)


async def _intel(interaction: discord.Interaction, *args: str) -> None:
    await interaction.response.defer(thinking=True)
    await _send_lines(interaction, await asyncio.to_thread(_run_intel, [a for a in args if a]))


# R32 (Mike 2026-10-21): levels are computed from data, never written by an LLM or taken from a web search.
@tree.command(name="levels", description="Computed levels (levels.v1): entry, TP1/TP2/Final, SL, the full menu + hit rates")
@app_commands.describe(ticker="ticker or company name", side="long (default) or short")
@app_commands.choices(side=[app_commands.Choice(name="long", value="long"), app_commands.Choice(name="short", value="short")])
async def levels_cmd(interaction: discord.Interaction, ticker: str, side: Optional[app_commands.Choice[str]] = None):
    await _intel(interaction, "levels", ticker, "--side", side.value if side else "long")


@tree.command(name="dossier", description="One-ticker dossier: every intel block with its source + as_of")
@app_commands.describe(ticker="ticker or company name")
async def dossier_cmd(interaction: discord.Interaction, ticker: str):
    await _intel(interaction, "dossier", ticker)


# Same deterministic readers as Telegram's /sweeps /odte /winners (quantum_tg, flow_chase) — no LLM.
_TAGS = (("<b>", "**"), ("</b>", "**"), ("<i>", "*"), ("</i>", "*"), ("<code>", "`"), ("</code>", "`"))


def _html_to_md(text: str) -> str:
    import html as _html
    for a, b in _TAGS:
        text = text.replace(a, b)
    text = re.sub(r'<a href="([^"]+)">([^<]*)</a>', r"\2 (<\1>)", text)
    return _html.unescape(re.sub(r"</?(u|s|pre)(\s[^>]*)?>", "", text))


async def _deterministic(interaction: discord.Interaction, fn) -> None:
    await interaction.response.defer(thinking=True)
    try:
        out = await asyncio.to_thread(fn)
    except Exception as e:  # noqa: BLE001
        out = f"⚠️ error: {e}"
    await _send_lines(interaction, _html_to_md(out or "[empty]"))


@tree.command(name="sweeps", description="Live whale sweeps — big-money positioning (same as Telegram /sweeps)")
async def sweeps_cmd(interaction: discord.Interaction):
    import quantum_tg
    await _deterministic(interaction, quantum_tg.sweeps)


@tree.command(name="odte", description="0DTE / short-DTE flow (same as Telegram /odte)")
async def odte_cmd(interaction: discord.Interaction):
    import quantum_tg
    await _deterministic(interaction, quantum_tg.odte)


@tree.command(name="winners", description="App-pushed flow + chase-timing evidence (same as Telegram /winners)")
async def winners_cmd(interaction: discord.Interaction):
    import flow_chase
    await _deterministic(interaction, flow_chase.winners)


@tree.command(name="intel", description="One-screen intel on a ticker: flow, GEX, IV, dark pool")
@app_commands.describe(ticker="ticker or company name")
async def intel_cmd(interaction: discord.Interaction, ticker: str):
    await _intel(interaction, "intel", ticker)


@tree.command(name="contracts", description="Every contract seen for a ticker or company across Firebase, flow, UW, scrapers, decipher, OME")
@app_commands.describe(query="ticker or company name (e.g. NVDA or nvidia)", type="calls or puts only",
                       expiry="only this expiry, YYYY-MM-DD", days="look back N days (default 1 = latest session, max 14)")
@app_commands.choices(type=[app_commands.Choice(name="calls", value="call"), app_commands.Choice(name="puts", value="put")])
async def contracts_cmd(interaction: discord.Interaction, query: str, type: Optional[app_commands.Choice[str]] = None,
                        expiry: Optional[str] = None, days: Optional[int] = None):
    args = ["contracts", *query.split()]
    if type:
        args += ["--type", type.value]
    if expiry:
        args += ["--exp", expiry.strip()]
    if days:
        args += ["--days", str(days)]
    await _intel(interaction, *args)


# One contract (Mike 2026-12-16): the Unusual Whales bot cards read by the nightly review, the FlowGreeks / Firebase
# print tape, the live Robinhood quote and the stored open interest. No LLM. The fields run the way he says a
# contract: ticker, strike, type, expiration ("soxl 40 call 1/15/27", 2026-12-16 04:06 ET). Call/Put is a fixed choice;
# the strike list comes from Robinhood's chain and the expiration list shows only the expirations that list that
# strike and side, so a contract that does not exist cannot be picked. A typed value that is not listed
# is answered with the nearest ones that are (pipeline.intel.contract_lookup.check_listed).
def _lookup_choices(kind: str, ns, current: str) -> list[dict]:
    ticker = (getattr(ns, "ticker", None) or "").strip()
    if not ticker:
        return []
    args = ["--choices", kind, f"--typed={current or ''}"]
    if getattr(ns, "type", None) in ("call", "put"):
        args += ["--type", ns.type]
    if kind == "strike" and getattr(ns, "expiration", None):
        args += [f"--exp={ns.expiration}"]
    if kind == "expiry" and getattr(ns, "strike", None):
        args += [f"--strike={ns.strike}"]
    p = subprocess.Popen([INTEL_PY, "-m", "pipeline.intel.contract_lookup", *args, "--", *ticker.split()],
                         stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, cwd=INTEL_CWD)
    try:
        out, _ = p.communicate(timeout=2.5)                   # Discord allows 3 s
    except subprocess.TimeoutExpired:
        # a first read of a big chain can run longer: let it finish (it saves the list for 6 h), answer the next keystroke
        import threading
        threading.Thread(target=p.communicate, daemon=True).start()
        return []
    return json.loads(out) if p.returncode == 0 else []


async def _lookup_ac(kind: str, interaction: discord.Interaction, current: str):
    try:
        rows = await asyncio.to_thread(_lookup_choices, kind, interaction.namespace, current)
    except Exception as e:  # noqa: BLE001 — an empty list leaves the field typeable; the command still checks it
        print(f"[lookup] {kind} choices: {e.__class__.__name__}: {e}", flush=True)
        rows = []
    return [app_commands.Choice(name=str(r["name"])[:100], value=str(r["value"])[:100]) for r in rows[:25]]


async def _ac_lookup_expiry(interaction: discord.Interaction, current: str):
    return await _lookup_ac("expiry", interaction, current)


async def _ac_lookup_strike(interaction: discord.Interaction, current: str):
    return await _lookup_ac("strike", interaction, current)


@tree.command(name="lookup", description="One option contract: UW bot cards + FlowGreeks/Firebase + Robinhood. Ticker, strike, type, expiry")
@app_commands.describe(ticker="ticker, e.g. SOXL (a ticker alone lists the contracts seen)",
                       strike="strike, e.g. 40 (pick from the list; type to narrow)",
                       type="Call or Put",
                       expiration="pick one of the expirations Robinhood lists for that strike (type to narrow, e.g. 1/15)",
                       days="look back N days (default 14, max 60)")
@app_commands.choices(type=[app_commands.Choice(name="Call", value="call"), app_commands.Choice(name="Put", value="put")])
@app_commands.autocomplete(expiration=_ac_lookup_expiry, strike=_ac_lookup_strike)
async def lookup_cmd(interaction: discord.Interaction, ticker: str, strike: Optional[str] = None,
                     type: Optional[app_commands.Choice[str]] = None, expiration: Optional[str] = None,
                     days: Optional[app_commands.Range[int, 1, 60]] = None):
    await interaction.response.defer(thinking=True)
    args = [*(["--days", str(days)] if days else []), *(["--type", type.value] if type else []),
            *([f"--exp={expiration}"] if expiration else []), *([f"--strike={strike}"] if strike else []),
            "--", *ticker.split()]
    await _send_lines(interaction, await asyncio.to_thread(_run_intel, args, 90, "pipeline.intel.contract_lookup"))


_FLOW_TYPES = [app_commands.Choice(name=n, value=v) for n, v in (
    ("all FlowGreeks (default) — alerts + live trades + bull/bear", "all"),
    ("huge — FG high_flow alerts + green / $500K+ trades", "huge"),
    ("unusual — FG unusual_high_flow alerts + yellow / $150K+ trades", "unusual"),
    ("repeated — FG repeat_flow alerts", "repeated"), ("weekly — FG weekly_flow alerts", "weekly"),
    ("etf — FG *_etf alerts", "etf"), ("live — FG LiveFlows trades under huge/unusual", "live"),
    ("other — untyped FG alerts (#flow-fg-alerts)", "other"), ("fg2 — FlowGreeks2 alerts + trades", "fg2"),
    ("tape — flow.db prints only (net premium, OI check)", "tape"))]


@tree.command(name="flow", description="FlowGreeks flow: every Firebase FG resource, tagged with its type and channel")
@app_commands.describe(ticker="ticker (optional)",
                       type="which FlowGreeks flow (default all); every line says its resource and channel",
                       channel="instead read the posts in any channel of this server",
                       min_premium="only flow at or above this premium, e.g. 250K, 1M",
                       max_premium="only flow at or below this premium, e.g. 5M",
                       days="session days back, 1-5 (default 1 = today, or Friday on a weekend)")
@app_commands.choices(type=_FLOW_TYPES)
async def flow_cmd(interaction: discord.Interaction, ticker: Optional[str] = None,
                   type: Optional[app_commands.Choice[str]] = None, channel: Optional[discord.TextChannel] = None,
                   min_premium: Optional[str] = None, max_premium: Optional[str] = None,
                   days: Optional[app_commands.Range[int, 1, 5]] = None):
    from lib import discord_flow, flowgreeks
    lo = discord_flow.parse_premium(min_premium) if min_premium else None
    hi = discord_flow.parse_premium(max_premium) if max_premium else None
    if (min_premium and lo is None) or (max_premium and hi is None):
        await interaction.response.send_message("Premium must look like 250K, 1.5M or 500000.", ephemeral=True)
        return
    kind = type.value if type else "all"
    prem = [*(["--min-prem", f"{lo:.0f}"] if lo is not None else []), *(["--max-prem", f"{hi:.0f}"] if hi is not None else [])]
    if kind == "tape":
        if not ticker:
            await interaction.response.send_message("The flow.db tape needs a ticker.", ephemeral=True)
            return
        await _intel(interaction, "flow", ticker, *prem)
        return
    sym = (ticker or "").strip().upper().lstrip("$") or None
    await interaction.response.defer(thinking=True)
    try:
        if channel:
            out = await asyncio.to_thread(discord_flow.scan, TOKEN, channel_ids=[str(channel.id)],
                                          ticker=sym, lo=lo, hi=hi, days=days or 1)
        elif sym and kind == "all" and (days or 1) == 1:
            # default path (Mike 2026-11-11): evidence report (deduped prints, bull/bear/unclear checklists, context),
            # then the FlowGreeks block and the flow.db tape/OI block; after hours it queues the morning OI follow-up
            from lib import flow_report
            out = await asyncio.to_thread(flow_report.report, sym, lo=lo, hi=hi, channel_id=interaction.channel_id)
        else:
            out = await asyncio.to_thread(flowgreeks.scan, kind=kind, ticker=sym, lo=lo, hi=hi, days=days or 1,
                                          token=TOKEN)
            if sym and kind == "all":
                out += "\n\n" + await asyncio.to_thread(_run_intel, ["flow", sym, *prem])
    except Exception as e:  # noqa: BLE001
        out = f"⚠️ flow read failed: {e.__class__.__name__}: {e}"
    await _send_lines(interaction, out)


@tree.command(name="tide", description="Market tide: net call vs net put premium through the session (proxy)")
async def tide_cmd(interaction: discord.Interaction):
    await _intel(interaction, "tide")


@tree.command(name="hot", description="Top tickers by options premium this session")
async def hot_cmd(interaction: discord.Interaction):
    await _intel(interaction, "hot")


@tree.command(name="gex", description="Gamma exposure for any ticker: flip, call/put walls, regime (CBOE delayed)")
@app_commands.describe(ticker="ticker (SPX/NDX work too)")
async def gex_cmd(interaction: discord.Interaction, ticker: str):
    await _intel(interaction, "gex", ticker)


# Mike 2026-11-25: one command for volume + OI changes on any ticker from every readable source
# (Robinhood chain live, OCC official OI, flow.db $50K+ prints). Deterministic, no LLM. pipeline/intel/voloi.py.
@tree.command(name="voloi", description="Volume + OI changes for a ticker: Robinhood chain, OCC official OI, $50K+ flow")
@app_commands.describe(ticker="ticker symbol, e.g. SOXL", all_expiries="read every expiry (slower); default is 60 days out")
async def voloi_cmd(interaction: discord.Interaction, ticker: str, all_expiries: bool = False):
    await interaction.response.defer(thinking=True)
    args = [ticker] + (["--max-dte", "0"] if all_expiries else [])
    await _send_lines(interaction, await asyncio.to_thread(_run_intel, args, 150, "pipeline.intel.voloi"))


# Mike 2026-11-27: /analyze <ticker> = one deterministic data pack (price + extended hours, futures, technicals,
# put/call, call and put walls, max pain, OCC OI, flow.db / FlowGreeks / UW flow, ETF components, dossier), then ONE
# MESSAGE PER AI MODEL (Claude, Codex, Rallies.ai), each posted as it finishes, then a tally of their stances.
# The pack, prompts, lanes and output checks live in MissionCtrl pipeline/intel/analyze.py; a lane that cannot answer
# says UNAVAILABLE with the reason (never another model under its name). Advisory only, no proven edge.
ANALYZE_LANES = ("claude", "codex", "grok", "rallies")


@tree.command(name="analyze", description="Full read on a ticker: data pack, then separate Claude, Codex, Grok and Rallies.ai messages")
@app_commands.describe(ticker="ticker symbol, e.g. SOXL")
async def analyze_cmd(interaction: discord.Interaction, ticker: str):
    await interaction.response.defer(thinking=True)
    mod = "pipeline.intel.analyze"
    out = await asyncio.to_thread(_run_intel, [ticker, "--pack"], 240, mod)
    first, _, summary = out.partition("\n")
    if not first.startswith("PACK_DIR "):
        await _send_lines(interaction, out)                     # not a ticker, or an intel error: say it and stop
        return
    pack_dir = first[len("PACK_DIR "):].strip()
    sym = ticker.strip().upper().lstrip("$")
    await _send_lines(interaction, summary, label=f"/analyze {sym}")
    try:
        await interaction.followup.send(content="Full data pack every model reads:",
                                        file=discord.File(os.path.join(pack_dir, "pack.txt"), filename=f"{sym}_data_pack.txt"))
    except Exception as e:  # noqa: BLE001 — the attachment is a convenience; the reads still go out
        print(f"[analyze] pack attach failed: {e.__class__.__name__}", flush=True)

    async def lane(name: str) -> str:
        return await asyncio.to_thread(_run_intel, ["--lane", name, "--dir", pack_dir], 480, mod)

    for fut in asyncio.as_completed([lane(n) for n in ANALYZE_LANES]):
        text = await fut
        if "— UNAVAILABLE:" in text.split("\n", 1)[0]:
            text = "⚠️ " + text                                # one-line reason: plain text, not a card
        await _send_lines(interaction, text, label=f"/analyze {sym}")
    tally = await asyncio.to_thread(_run_intel, ["--tally", "--dir", pack_dir], 60, mod)
    await interaction.followup.send(tally[:DISCORD_MAX])


@tree.command(name="oi", description="Unusual volume vs open interest + biggest OI changes")
@app_commands.describe(ticker="ticker or company name")
async def oi_cmd(interaction: discord.Interaction, ticker: str):
    await _intel(interaction, "oi", ticker)


@tree.command(name="iv", description="ATM IV30 + IV rank / percentile")
@app_commands.describe(ticker="ticker or company name")
async def iv_cmd(interaction: discord.Interaction, ticker: str):
    await _intel(interaction, "iv", ticker)


@tree.command(name="darkpool", description="Dark pool: off-exchange share, short volume, ATS venues (FINRA)")
@app_commands.describe(ticker="ticker or company name")
async def darkpool_cmd(interaction: discord.Interaction, ticker: str):
    await _intel(interaction, "dp", ticker)


@tree.command(name="uw", description="Unusual Whales Discord flow posts + news mentions for a ticker")
@app_commands.describe(ticker="ticker or company name")
async def uw_cmd(interaction: discord.Interaction, ticker: str):
    await _intel(interaction, "uw", ticker)


# ─── TA / VOL / SECTORS / SCREENERS (2026-11-10, Mike) ───────────────────────
# Deterministic modules in trade_charts/ (no LLM in any number). These replace the dead Jazzy/Orion
# OpenClaw commands (option_vol_analysis, sector_rotation_detector, sector_overview, earnings_screener,
# intraday_pattern_scanner, correlation_analysis, market_sentiment); Synth Control is the one command bot.
sys.path.insert(0, str(Path.home() / "05_AUTOMATION" / "scripts" / "trade_charts"))

_TA_AI_PROMPT = (
    "You are writing a short technical read for Mike from COMPUTED FACTS. Do not use any tools, do not search, "
    "do not look anything up. Use ONLY numbers that appear in the facts below, copied exactly; never invent, "
    "round differently, or derive a new price. No position size, no risk cap, no 'buy'/'sell' order. "
    "Write at most 6 short bullets in plain English: trend, momentum, the nearest support and resistance, "
    "what would confirm the read, what would break it, and the opposite (bear or bull) case. "
    "If a fact says UNAVAILABLE, say it is unavailable.\n\nFACTS:\n")


def _ta_ai_read(facts: str) -> str:
    import ta_cmd
    out = _run_skill(_TA_AI_PROMPT + facts, "sonnet", 150)
    if out.startswith("[skill"):
        return f"🤖 AI read UNAVAILABLE — {out}"
    bad = ta_cmd.unsupported_numbers(out, facts)
    note = (f"\n⚠️ The AI read cites numbers that are not in the computed facts ({', '.join(bad[:8])}). "
            "Trust the computed block above, not those.") if bad else ""
    return f"🤖 **AI read** (LLM via llm-route, from the computed facts only; every number checked against them)\n{out}{note}"


@tree.command(name="ta", description="Technical analysis chart + computed read: stocks, crypto, or an option contract")
@app_commands.describe(symbol="ticker or coin (NVDA, SPY, BTC, ETH...)",
                       timeframe="bar size (default 1d)",
                       mode="chart + computed read (default), add an AI read, or text only",
                       asset="force the asset type (default: auto-detect)",
                       strike="option strike — with expiry and call/put charts the contract's own premium",
                       expiry="option expiry, YYYY-MM-DD",
                       option_type="call or put")
@app_commands.choices(
    timeframe=[app_commands.Choice(name=n, value=n) for n in ("5m", "1h", "1d", "1w")],
    mode=[app_commands.Choice(name="chart + computed read (default, no AI)", value="chart"),
          app_commands.Choice(name="chart + computed read + AI read (slower)", value="ai"),
          app_commands.Choice(name="text only, no image", value="text")],
    asset=[app_commands.Choice(name=n, value=n) for n in ("auto", "stock", "crypto", "option")],
    option_type=[app_commands.Choice(name="call", value="call"), app_commands.Choice(name="put", value="put")])
async def ta_cmd_(interaction: discord.Interaction, symbol: str,
                  timeframe: Optional[app_commands.Choice[str]] = None,
                  mode: Optional[app_commands.Choice[str]] = None,
                  asset: Optional[app_commands.Choice[str]] = None,
                  strike: Optional[float] = None, expiry: Optional[str] = None,
                  option_type: Optional[app_commands.Choice[str]] = None):
    import ta_cmd
    await interaction.response.defer(thinking=True)
    m = mode.value if mode else "chart"
    try:
        r = await asyncio.to_thread(ta_cmd.analyze, symbol, timeframe.value if timeframe else "1d",
                                    asset.value if asset else "auto", strike, (expiry or "").strip() or None,
                                    option_type.value if option_type else None, m != "text")
    except Exception as e:  # noqa: BLE001
        r = {"ok": False, "text": f"⚠️ /ta failed: {e.__class__.__name__}: {e}", "png": None, "facts": ""}
    text = r["text"]
    if r.get("png") and len(text) <= DISCORD_MAX and not _card_label(interaction):
        await interaction.followup.send(content=text, file=discord.File(r["png"]))
    elif r.get("png"):                       # cards on: the chart first, then the read as a card
        await interaction.followup.send(file=discord.File(r["png"]))
        await _send_lines(interaction, text, label=f"/ta {symbol.upper().strip()}"[:56])
    else:
        await _send_lines(interaction, text)
    if m == "ai" and r.get("ok"):
        await _send_lines(interaction, await asyncio.to_thread(_ta_ai_read, r["facts"]),
                          label=f"/ta {symbol.upper().strip()} AI read"[:56])


async def _det_text(interaction: discord.Interaction, fn, *args) -> None:
    """Run a deterministic text builder off the event loop and send it on line boundaries."""
    await interaction.response.defer(thinking=True)
    try:
        out = await asyncio.to_thread(fn, *args)
    except Exception as e:  # noqa: BLE001
        out = f"⚠️ error: {e.__class__.__name__}: {e}"
    await _send_lines(interaction, out or "[empty]")


@tree.command(name="optionvol", description="Option vol analysis: IV rank, IV vs realized, skew, term structure, expected move")
@app_commands.describe(ticker="ticker or company name")
async def optionvol_cmd(interaction: discord.Interaction, ticker: str):
    import optionvol
    await _det_text(interaction, optionvol.report, ticker)


@tree.command(name="sectors", description="Sector rotation: strength vs SPY, net option premium and dark pool by sector")
@app_commands.describe(slow_money="also show the weekly slow money (13F institutions + Congress by sector)")
async def sectors_cmd(interaction: discord.Interaction, slow_money: Optional[bool] = False):
    import sector_rotation
    await interaction.response.defer(thinking=True)
    try:
        r = await asyncio.to_thread(sector_rotation.build)
    except Exception as e:  # noqa: BLE001
        r = {"text": f"⚠️ /sectors failed: {e.__class__.__name__}: {e}", "png": None}
    if r.get("png") and _card_label(interaction):     # cards on: the chart first, then the table as a card
        await interaction.followup.send(file=discord.File(r["png"]))
        await _send_lines(interaction, r["text"], label="/sectors")
    elif r.get("png"):
        await interaction.followup.send(content=r["text"][:DISCORD_MAX], file=discord.File(r["png"]))
    else:
        await _send_lines(interaction, r["text"])
    if slow_money:
        await _send_lines(interaction, await asyncio.to_thread(sector_rotation.weekly), label="/sectors weekly")


@tree.command(name="etf", description="% change of every stock inside an ETF (e.g. SOXL): 1d / 5d / 20d + weight")
@app_commands.describe(symbol="ETF ticker (SOXL, XLK, SPY, SMH...)", sort="sort the table by (default 1d % change)",
                       top="how many holdings, largest first, 5-60 (default 30)")
@app_commands.choices(sort=[app_commands.Choice(name=n, value=v) for n, v in (
    ("1d % change (default)", "1d"), ("5d % change", "5d"), ("20d % change", "20d"), ("weight in the fund", "weight"))])
async def etf_cmd(interaction: discord.Interaction, symbol: str, sort: Optional[app_commands.Choice[str]] = None,
                  top: Optional[app_commands.Range[int, 5, 60]] = 30):
    import etf_holdings
    await interaction.response.defer(thinking=True)
    try:
        r = await asyncio.to_thread(etf_holdings.build, symbol, sort.value if sort else "1d", top or 30)
    except Exception as e:  # noqa: BLE001
        r = {"text": f"⚠️ /etf failed: {e.__class__.__name__}: {e}", "png": None}
    if r.get("png") and len(r["text"]) <= DISCORD_MAX and not _card_label(interaction):
        await interaction.followup.send(content=r["text"], file=discord.File(r["png"]))
    else:
        if r.get("png"):
            await interaction.followup.send(file=discord.File(r["png"]))
        await _send_lines(interaction, r["text"])


@tree.command(name="earnings", description="Upcoming earnings from the MissionCtrl calendar (flags unverified dates)")
@app_commands.describe(days="days ahead, 1-30 (default 7)")
async def earnings_cmd(interaction: discord.Interaction, days: Optional[app_commands.Range[int, 1, 30]] = 7):
    import screeners
    await _det_text(interaction, screeners.earnings, days or 7)


@tree.command(name="patterns", description="Chart-pattern scan for a ticker or coin (MissionCtrl pattern engine)")
@app_commands.describe(symbol="ticker or coin", timeframe="bar size (default 1d)")
@app_commands.choices(timeframe=[app_commands.Choice(name=n, value=n) for n in ("5m", "1h", "1d")])
async def patterns_cmd(interaction: discord.Interaction, symbol: str,
                       timeframe: Optional[app_commands.Choice[str]] = None):
    import screeners
    await _det_text(interaction, screeners.patterns, symbol, timeframe.value if timeframe else "1d")


@tree.command(name="correlation", description="Correlation matrix of daily returns for 2-8 tickers or coins")
@app_commands.describe(tickers="2 to 8 symbols separated by spaces or commas (e.g. NVDA AMD SPY BTC)",
                       days="sessions to compare, 20-250 (default 60)")
async def correlation_cmd(interaction: discord.Interaction, tickers: str,
                          days: Optional[app_commands.Range[int, 20, 250]] = 60):
    import screeners
    await _det_text(interaction, screeners.correlation, re.split(r"[\s,]+", tickers.strip()), days or 60)


@tree.command(name="sentiment", description="Market sentiment: Fear & Greed (stocks + crypto), breadth, options tide")
async def sentiment_cmd(interaction: discord.Interaction):
    import screeners
    await _det_text(interaction, screeners.sentiment)


# ─── POLISH: ticker autocomplete + right-click context menus (Phase 5) ────────
_AC_DEFAULTS = ["SPY", "QQQ", "NVDA", "TSLA", "AAPL", "AMD", "MSFT", "META",
                "AMZN", "GOOGL", "SOFI", "PLTR", "COIN", "MSTR"]


async def _ac_ticker(interaction: discord.Interaction, current: str):
    """Autocomplete tickers from the watchlist + common names."""
    cur = (current or "").upper()
    try:
        wl = await asyncio.to_thread(get_watchlist)
    except Exception:
        wl = []
    pool = list(dict.fromkeys([w.upper() for w in wl] + _AC_DEFAULTS))
    hits = [t for t in pool if cur in t][:25]
    return [app_commands.Choice(name=t, value=t) for t in hits]


# attach to every ticker-arg command (param names differ per command)
for _cmd, _param in ((ticker_cmd, "symbol"), (options_cmd, "ticker"), (levels_cmd, "ticker"),
                     (deck_cmd, "ticker"), (payoff_cmd, "ticker"), (watch_cmd, "ticker"),
                     (unwatch_cmd, "ticker"), (intel_cmd, "ticker"), (contracts_cmd, "query"), (lookup_cmd, "ticker"),
                     (flow_cmd, "ticker"), (gex_cmd, "ticker"), (oi_cmd, "ticker"), (iv_cmd, "ticker"),
                     (darkpool_cmd, "ticker"), (uw_cmd, "ticker"), (dossier_cmd, "ticker")):
    try:
        _cmd.autocomplete(_param)(_ac_ticker)
    except Exception as _e:  # noqa: BLE001
        print(f"[autocomplete] {_param}: {_e}", flush=True)


async def _ctx_explain(interaction: discord.Interaction, message: discord.Message):
    t = _card_ticker(message)
    if t == "?":
        await interaction.response.send_message("Couldn't find a ticker in that message.", ephemeral=True)
        return
    await interaction.response.defer(thinking=True)
    await _send_chunks(interaction, await _answer_skill(f"/options-desk {t}", timeout=300))


async def _ctx_grade(interaction: discord.Interaction, message: discord.Message):
    t = _card_ticker(message)
    if t == "?":
        await interaction.response.send_message("Couldn't find a ticker in that message.", ephemeral=True)
        return
    await interaction.response.defer(thinking=True)
    await interaction.followup.send(await asyncio.to_thread(_grade_ticker, t))


tree.add_command(app_commands.ContextMenu(name="Explain this", callback=_ctx_explain))
tree.add_command(app_commands.ContextMenu(name="Grade this", callback=_ctx_grade))


# ─── SCHEDULED EVENTS + SIDEBAR PRESENCE (Phase 4) ────────────────────────────
MACRO_CAL = Path.home() / "05_AUTOMATION" / "scripts" / "data" / "macro_calendar.json"
EVENTS_STATE = Path.home() / ".openclaw" / "state" / "discord_events.json"


def _macro_events() -> list[dict]:
    """Dated macro/OPEX events from the hardcoded calendar → [{key,title,start,note}]."""
    try:
        d = json.loads(MACRO_CAL.read_text())
    except Exception:
        return []
    out = []
    for e in d.get("events", []):
        try:
            dt = datetime.strptime(f"{e['date']} {e.get('time', '09:30')}",
                                   "%Y-%m-%d %H:%M").replace(tzinfo=ET)
        except Exception:
            continue
        out.append({"key": f"{e['date']}:{e.get('kind', '')}:{e['title']}",
                    "title": e["title"], "start": dt,
                    "note": (e.get("note") or e.get("kind") or "Macro").strip()})
    return out


def _load_events_state() -> dict:
    try:
        return json.loads(EVENTS_STATE.read_text())
    except Exception:
        return {}


def _save_events_state(d: dict) -> None:
    try:
        EVENTS_STATE.parent.mkdir(parents=True, exist_ok=True)
        EVENTS_STATE.write_text(json.dumps(d, indent=2))
    except Exception:
        pass


@tasks.loop(minutes=3)
async def presence_loop():
    """Sidebar ticker = live regime line (RISK-ON · SPY .. · VIX .. · BTC ..)."""
    try:
        r = await asyncio.to_thread(regime_lib.regime)
        txt = (r.get("line") or "")[:120]
        if txt:
            await client.change_presence(activity=discord.CustomActivity(name=txt))
    except Exception as e:  # noqa: BLE001
        print(f"[presence] {e}", flush=True)


@presence_loop.before_loop
async def _before_presence():
    await client.wait_until_ready()


@tasks.loop(hours=12)
async def events_loop():
    """Create Discord scheduled events for upcoming macro/OPEX dates (deduped)."""
    gid = os.environ.get("AIME_GUILD_ID")
    if not gid:
        return
    guild = client.get_guild(int(gid))
    if not guild:
        return
    created = _load_events_state()
    now = datetime.now(ET)
    horizon = now + timedelta(days=21)         # only create within ~3 weeks out
    changed = False
    for ev in _macro_events():
        if ev["key"] in created:
            continue
        start = ev["start"]
        if start <= now or start > horizon:
            continue
        try:
            await guild.create_scheduled_event(
                name=ev["title"][:100],
                start_time=start, end_time=start + timedelta(hours=1),
                entity_type=discord.EntityType.external,
                privacy_level=discord.PrivacyLevel.guild_only,
                location=(ev["note"] or "Macro calendar")[:100],
                description="Auto-scheduled from the Mission Control macro calendar.")
            created[ev["key"]] = now.isoformat()
            changed = True
            print(f"[events] created '{ev['title']}' @ {start:%b %-d %-I:%M%p ET}", flush=True)
        except Exception as e:  # noqa: BLE001
            print(f"[events] create err {ev['title']}: {e}", flush=True)
    if changed:
        _save_events_state(created)


@events_loop.before_loop
async def _before_events():
    await client.wait_until_ready()


_VIEWS_ADDED = False


@client.event
async def on_ready():
    global _VIEWS_ADDED
    if not _VIEWS_ADDED:
        client.add_view(PickView())     # persistent — buttons survive restarts
        client.add_view(ActionView())   # Set Alert / Explain / Grade / Mute / Payoff
        client.add_view(PayoffView())   # interactive payoff (−/+ contracts, flip C/P)
        _VIEWS_ADDED = True
        if not presence_loop.is_running():
            presence_loop.start()
        if not events_loop.is_running():
            events_loop.start()
    try:
        gid = os.environ.get("AIME_GUILD_ID")
        if gid:
            g = discord.Object(id=int(gid))
            tree.copy_global_to(guild=g)
            await tree.sync(guild=g)
        else:
            await tree.sync()
    except Exception as e:  # noqa: BLE001
        print(f"[aime-discord] slash sync failed: {e}", flush=True)
    print(f"[aime-discord] ready as {client.user} | channel_listen={'on' if CHANNEL_ID else 'off'}",
          flush=True)


@client.event
async def on_message(message: discord.Message):
    if message.author.bot or message.author.id != MIKE_ID:
        return  # Mike-only: never spend AIME/subscription on anyone else
    if not CHANNEL_ID or message.channel.id != CHANNEL_ID:
        return
    q = (message.content or "").strip()
    if not q or q.startswith("/"):
        return
    async with message.channel.typing():
        ans = await _answer(q)
    for p in _chunks(ans):
        await message.channel.send(p)


if __name__ == "__main__":
    client.run(TOKEN)
