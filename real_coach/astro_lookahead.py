#!/usr/bin/env python3
"""astro_lookahead.py — /week, /month and the daily sky-quality score.

  astro_lookahead.py week | month | quality
week/month: transit→natal aspects per day (slow bodies first, Moon excluded), peak day marked,
each hit with its Svehla thread when it has one. quality: 1-10 for LIFE decisions (never trading):
+ easy aspects, − hard aspects weighted by body slowness, − Mercury rx, − Moon void-of-course.
"""
from __future__ import annotations

import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import astro_truth as T  # noqa: E402

WEIGHT = {"Sun": 1.0, "Mercury": 0.6, "Venus": 0.8, "Mars": 1.2, "Jupiter": 1.5, "Saturn": 2.0,
          "Uranus": 1.8, "Neptune": 1.4, "Pluto": 2.0, "Chiron": 1.2, "Ceres": 0.6, "Juno": 0.8, "Moon": 0.3}
GLYPH = {"conjunct": "☌", "sextile": "﹡", "square": "□", "trine": "△", "opposite": "☍"}


_CANON: dict[str, list[dict]] = {}


def _canonical(d: datetime) -> list[dict]:
    """The day's hits = the SAME canonical events the daily ranks (review B5/C6): one hit per axis,
    Moon limited to luminaries + angles, priority order. Shaped {t, n, aspect, orb} for this module."""
    k = d.isoformat()
    if k not in _CANON:
        import astro_events as E
        _CANON[k] = [{"t": e["moving_body"], "n": e["target_body"], "aspect": e["aspect"], "orb": round(e["orb"], 2)}
                     for e in E.current_transits(d, with_passes=False)]
    return _CANON[k]


def day_hits(d: datetime) -> list[dict]:
    return [h for h in _canonical(d) if h["t"] != "Moon"]


def score(d: datetime) -> tuple[int, list[str]]:
    hits = _canonical(d)
    s, why = 6.0, []
    for h in hits:
        w = WEIGHT.get(h["t"], 1.0) * (1.0 - h["orb"] / 3.0)
        if h["aspect"] in ("trine", "sextile"):
            s += 0.8 * w; why.append(f"+ {h['t']} {h['aspect']} {h['n']}")
        elif h["aspect"] in ("square", "opposite"):
            s -= 1.0 * w; why.append(f"− {h['t']} {h['aspect']} {h['n']}")
        else:
            # conjunctions follow astro_events._tone (2026-12-15): benefic +, hard planets −,
            # Moon/Mercury/Ceres/Juno… neutral — was −0.4, so "Moon conjunct Moon" read as
            # challenging here while the Threads line in the same send counted it neutral.
            if h["t"] in ("Venus", "Jupiter", "Sun"):
                s += 0.3 * w; why.append(f"+ {h['t']} conjunct {h['n']}")
            elif h["t"] in ("Saturn", "Mars", "Pluto", "Uranus", "Neptune", "Chiron"):
                s -= 0.4 * w; why.append(f"− {h['t']} conjunct {h['n']}")
    tr = T.transits(d)
    if tr["Mercury"]["rx"]:
        s -= 1.0; why.append("− Mercury retrograde")
    try:
        import astro_sky
        v = astro_sky.void_of_course(d)
        if v.get("is_voc_now"):
            s -= 0.8; why.append("− Moon void-of-course")
    except Exception:
        pass
    return max(1, min(10, round(s))), why


def quality_block(d: datetime | None = None) -> str:
    d = d or datetime.now(T.ET)
    n, why = score(d)
    label = {1: "stay small", 2: "stay small", 3: "defensive", 4: "careful", 5: "neutral", 6: "neutral",
             7: "constructive", 8: "green light", 9: "green light", 10: "rare — use it"}[n]
    return (f"🎚 SKY QUALITY {d:%a %b %-d}: {n}/10 — {label} (life decisions)\n" +
            "\n".join(why[:6]))


def lookahead_block(days: int, d: datetime | None = None, compact: bool = False) -> str:
    """compact=True (the 1st-of-month morning packet): each aspect only on the day it first comes
    into orb, days with nothing new skipped, then the best and hardest days by sky quality."""
    d = (d or datetime.now(T.ET)).replace(hour=12, minute=0)
    try:
        import svehla
        fit = svehla.fit_for
    except Exception:
        fit = lambda *a, **k: ""  # noqa: E731
    lines = [f"📅 NEXT {days} DAYS — transits to your chart (slow bodies first)", ""]
    seen, best_day, best_n, qual = set(), None, -1, []
    # 2026-12-15: seed with yesterday's hits so day 1 doesn't tag months-old transits "← new"
    seen.update((h["t"], h["n"], h["aspect"]) for h in day_hits(d - timedelta(days=1)))
    for i in range(days):
        dd = d + timedelta(days=i)
        hits = day_hits(dd)
        if not hits:
            continue
        n, _ = score(dd)
        qual.append((n, dd))
        if len(hits) > best_n:
            best_n, best_day = len(hits), dd
        if compact:
            new = [h for h in hits if (h["t"], h["n"], h["aspect"]) not in seen]
            seen.update((h["t"], h["n"], h["aspect"]) for h in hits)
            asc_t = {h["t"] for h in hits if h["n"] == "ASC"}
            new = [h for h in new if not (h["n"] == "DSC" and h["t"] in asc_t)]   # DSC = the ASC axis
            if not new:
                continue
            lines.append(f"{dd:%a %b %-d} · quality {n}/10")
            for h in new[:3]:
                name = f"{h['t']} {h['aspect']} natal {h['n']}"
                lab = fit(h["t"], h["n"], dd.date(), h["aspect"]).split(":")[0]
                lines.append(f"  {GLYPH[h['aspect']]} {name}" + (f" — {lab}" if lab and lab.lower() != name.lower() else ""))
            continue
        lines.append(f"{dd:%a %b %-d} · quality {n}/10")
        for h in hits[:4]:
            key = (h["t"], h["n"], h["aspect"])
            tag = "" if key in seen else " ← new"
            f = fit(h["t"], h["n"], dd.date(), h["aspect"])
            lines.append(f"  {GLYPH[h['aspect']]} {h['t']} {h['aspect']} natal {h['n']} (orb {h['orb']}°){tag}" + (f" — {f.split(':')[0]}" if f else ""))
        if len(hits) > 4:
            lines.append(f"  … +{len(hits) - 4} more in orb")
        seen.update((h["t"], h["n"], h["aspect"]) for h in hits)     # all hits, not only the 4 shown
    if compact and qual:
        top = sorted(qual, key=lambda x: (-x[0], x[1]))[:3]
        low = sorted(qual, key=lambda x: (x[0], x[1]))[:3]
        lines.append("")
        lines.append("✅ Best days: " + ", ".join(f"{dd:%a %b %-d} ({n})" for n, dd in sorted(top, key=lambda x: x[1])))
        lines.append("🛑 Hardest days: " + ", ".join(f"{dd:%a %b %-d} ({n})" for n, dd in sorted(low, key=lambda x: x[1])))
        return "\n".join(lines)
    if best_day:
        lines.append(""); lines.append(f"Peak day: {best_day:%a %b %-d} ({best_n} aspects in orb). /explain on the day for the full read.")
    return "\n".join(lines)


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "week"
    if "--send" in sys.argv:
        import io, contextlib
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            sys.argv = [a for a in sys.argv if a != "--send"]
            import importlib, runpy
            fn = {"week": lambda: print(lookahead_block(7)), "month": lambda: print(lookahead_block(30)), "quality": lambda: print(quality_block())}.get(cmd)
            fn() if fn else print(__doc__)
        from svehla import send_to_lane
        out = buf.getvalue()
        print(out)
        for chunk in (out[i:i + 3900] for i in range(0, len(out), 3900)):
            send_to_lane(chunk)
        sys.exit(0)
    print({"week": lambda: lookahead_block(7), "month": lambda: lookahead_block(30), "quality": quality_block}[cmd]())
