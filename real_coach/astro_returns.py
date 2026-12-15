#!/usr/bin/env python3
"""astro_returns.py — solar returns, lunar returns, progressed lunation phase, and solar-arc
directions for Mike's chart. Builds on astro_truth.py (the one source of truth for the natal
chart + secondary progressions) and astro_lexicon.py (house/planet meanings), and follows
svehla.py's plain-text, Telegram-friendly style — no markdown.

Everything here is real astronomy (pyswisseph), Placidus houses, Dunedin FL by default,
secondary progressions = day-for-a-year from astro_truth.NATAL_JD at birth-hour.

CLI:  astro_returns.py solar [year] | lunar | phase | arc
"""
from __future__ import annotations

import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import swisseph as swe

swe.set_ephe_path(str(Path.home() / ".local/share/swisseph"))

import astro_truth as T
import astro_lexicon as lex

# ── shared helpers ──────────────────────────────────────────────────────────
ASPECT_SUBSET = {"conjunct": 0, "square": 90, "opposite": 180}


def _signed_diff(a: float, b: float) -> float:
    """a - b folded to (-180, 180]."""
    return (a - b + 180) % 360 - 180


def _house_of(lon: float, cusps: list[float]) -> int:
    """1-based house of `lon` under an arbitrary set of 12 cusps (Placidus)."""
    lon %= 360
    for i in range(12):
        a, b = cusps[i], cusps[(i + 1) % 12]
        if (a <= lon < b) if a < b else (lon >= a or lon < b):
            return i + 1
    return 12


def _sign_deg(lon: float) -> str:
    lon %= 360
    return f"{int(lon % 30)}° {T.SIGNS[int(lon // 30)]}"


def _jd_of(d: date, hour_et: float = 12.0) -> float:
    """Civil date (at hour_et ET) → Julian Day (UT)."""
    from zoneinfo import ZoneInfo
    dt = datetime(d.year, d.month, d.day, tzinfo=T.ET) + timedelta(hours=hour_et)
    u = dt.astimezone(timezone.utc)
    return swe.julday(u.year, u.month, u.day, u.hour + u.minute / 60 + u.second / 3600)


def _jd_to_et(jd: float) -> datetime:
    """Display instant: the engine's zoneinfo conversion rounded to the minute (review A8 — was
    truncated, so 17:14:51 showed 5:14 PM)."""
    return T.round_minute(T.jd_to_local(jd))


def _raw_natal_lon(body: int) -> float:
    """Unrounded natal longitude (T.natal() rounds to 4 dp → a 1–2 s bias in return instants)."""
    return swe.calc_ut(T.NATAL_JD, body)[0][0] % 360


def _prog_lon(d: date, body: int) -> float:
    """Secondary-progressed longitude of `body` for civil date d — astro_truth's progression
    calculator at LOCAL NOON on d (was a 03:46-UT sample = the evening before in ET)."""
    return swe.calc_ut(T.progressed_jd(T.jd_local(d, 12)), body)[0][0] % 360


def _interp_line(prefix: str, name: str, house: int) -> str:
    """One tight line using astro_lexicon's own planet + house meanings."""
    p_is = lex.PLANETS[name]["is"]
    h_is = lex.HOUSES[house - 1]["is"]
    return f"{prefix} {name} in the {T.ordinal(house)}: {p_is} — focused on {h_is}."


# ═══════════════════════════════════════════════════════════════════════════
# 1. SOLAR RETURN
# ═══════════════════════════════════════════════════════════════════════════
def solar_return(year: int, lat: float = T.LAT, lon: float = T.LON) -> dict:
    """Exact moment (bisected to the second) transiting Sun == natal Sun longitude in `year`,
    then the full Placidus chart for that moment at (lat, lon)."""
    natal = T.natal()
    natal_sun = _raw_natal_lon(swe.SUN)

    def sun_lon(jd: float) -> float:
        return swe.calc_ut(jd, swe.SUN)[0][0] % 360

    def f(jd: float) -> float:
        return _signed_diff(sun_lon(jd), natal_sun)

    # Sun's tropical longitude is monotonic (no retrograde) — one crossing per year.
    # Scan from Jan 1 of `year` in 4-day steps, then bisect to the second.
    step = 4.0
    lo_jd = swe.julday(year, 1, 1, 0.0)
    prev = f(lo_jd)
    hi_jd = None
    jd = lo_jd
    for _ in range(100):  # up to 400 days of coverage
        jd2 = jd + step
        cur = f(jd2)
        if prev == 0 or ((prev < 0) != (cur < 0) and abs(cur - prev) < 90):
            lo_jd, hi_jd = jd, jd2
            break
        jd, prev = jd2, cur
    if hi_jd is None:
        raise RuntimeError(f"solar return crossing not found in {year}")
    lo, hi = lo_jd, hi_jd
    flo = f(lo)
    tol = 1 / 86400  # 1 second
    while (hi - lo) > tol:
        mid = (lo + hi) / 2
        fm = f(mid)
        if (flo < 0) == (fm < 0):
            lo, flo = mid, fm
        else:
            hi = mid
    sr_jd = (lo + hi) / 2

    cusps = list(swe.houses(sr_jd, lat, lon, b"P")[0])
    asc, mc = cusps[0], cusps[9]

    planets = {}
    for name, body in T.BODIES.items():
        r = swe.calc_ut(sr_jd, body)[0]
        plon = r[0] % 360
        planets[name] = {
            "lon": round(plon, 4), "sign": T.SIGNS[int(plon // 30)], "deg_f": round(plon % 30, 2),
            "sr_house": _house_of(plon, cusps), "natal_house": T.house_of(plon), "rx": r[3] < 0,
        }

    conjunctions = []
    for pname, pv in planets.items():
        for nname, nv in natal.items():
            d = T.angle(pv["lon"], nv["lon"])
            if d <= 2.0:
                conjunctions.append({"sr": pname, "natal": nname, "orb": round(d, 2)})
    conjunctions.sort(key=lambda h: h["orb"])

    return {
        "year": year, "jd": sr_jd, "when_et": _jd_to_et(sr_jd),
        "asc_lon": round(asc, 4), "mc_lon": round(mc, 4), "cusps": [round(c, 3) for c in cusps],
        "asc_natal_house": T.house_of(asc),
        "planets": planets,
        "sr_sun_house": planets["Sun"]["sr_house"],
        "sr_moon_sign": planets["Moon"]["sign"], "sr_moon_house": planets["Moon"]["sr_house"],
        "conjunctions": conjunctions,
        "check_sun_orb": round(T.angle(planets["Sun"]["lon"], natal_sun), 6),
    }


def solar_return_block(year: int) -> str:
    sr = solar_return(year)
    when = sr["when_et"]
    lines = [f"☀️ SOLAR RETURN {year} — exact {when:%b %-d %Y %-I:%M%p} ET, Dunedin FL chart (Placidus)", ""]
    lines.append(f"SR ASC {_sign_deg(sr['asc_lon'])} — falls in your natal {T.ordinal(sr['asc_natal_house'])} house "
                 f"({lex.HOUSES[sr['asc_natal_house'] - 1]['is']})")
    lines.append(f"SR MC {_sign_deg(sr['mc_lon'])}")
    lines.append("")
    lines.append("SR PLANETS (sign · SR house / your natal house):")
    for name in T.BODIES:
        p = sr["planets"][name]
        rx = " ℞" if p["rx"] else ""
        lines.append(f"• {name} {int(p['deg_f'])}° {p['sign']}{rx} — SR {T.ordinal(p['sr_house'])} / natal {T.ordinal(p['natal_house'])}")
    lines.append("")
    lines.append("WHAT THE YEAR EMPHASIZES:")
    try:
        for k in (f"Solar return ASC in {T.SIGNS[int(sr['asc_lon'] // 30)]}", f"Solar return Sun in the {T.ordinal(sr['sr_sun_house'])} house"):
            for ln in lex.entry_lines(k, full=True)[:4]:
                lines.append(ln)
    except Exception:
        pass
    lines.append(_interp_line("SR", "Sun", sr["sr_sun_house"]))
    lines.append(_interp_line("SR", "Moon", sr["sr_moon_house"]))
    for name in ("Mercury", "Venus", "Mars", "Jupiter", "Saturn", "Uranus", "Neptune", "Pluto",
                 "Chiron", "Ceres", "Juno", "Hades", "Apollon"):
        lines.append(_interp_line("SR", name, sr["planets"][name]["sr_house"]))
    lines.append(_interp_line("SR", "ASC", sr["asc_natal_house"]))
    if sr["conjunctions"]:
        lines.append("")
        lines.append("SR PLANETS CONJUNCT NATAL (within 2°):")
        for c in sr["conjunctions"]:
            lines.append(f"• SR {c['sr']} conjunct natal {c['natal']} (orb {c['orb']}°)")
    return "\n".join(lines)


# ═══════════════════════════════════════════════════════════════════════════
# 2. LUNAR RETURN
# ═══════════════════════════════════════════════════════════════════════════
def _lunar_chart(lr_jd: float, lat: float = T.LAT, lon: float = T.LON) -> dict:
    cusps = list(swe.houses(lr_jd, lat, lon, b"P")[0])
    asc, mc = cusps[0], cusps[9]
    natal = T.natal()
    moon_lon = swe.calc_ut(lr_jd, swe.MOON)[0][0] % 360

    hits = []
    for pname, pbody in T.BODIES.items():
        plon = swe.calc_ut(lr_jd, pbody)[0][0] % 360
        for nname, nv in natal.items():
            if nname == "IC":
                continue
            for aname, adeg in T.ASPECTS.items():
                orb = abs(T.angle(plon, nv["lon"]) - adeg)
                if orb <= 2.0:
                    hits.append({"lr": pname, "natal": nname, "aspect": aname, "orb": round(orb, 2)})
    hits.sort(key=lambda h: h["orb"])

    return {
        "jd": lr_jd, "when_et": _jd_to_et(lr_jd),
        "asc_lon": round(asc, 4), "mc_lon": round(mc, 4),
        "asc_natal_house": T.house_of(asc),
        "moon_lon": round(moon_lon, 4), "moon_sign": T.SIGNS[int(moon_lon // 30)],
        "moon_lr_house": _house_of(moon_lon, cusps),
        "check_moon_orb": round(T.angle(moon_lon, natal["Moon"]["lon"]), 6),
        "aspects": hits,
    }


def lunar_return(d: date | None = None) -> dict:
    """Most recent LR before `d` and the next one after, each as a full LR chart (Dunedin FL, Placidus)."""
    d = d or datetime.now(T.ET).date()
    natal_moon = _raw_natal_lon(swe.MOON)

    def moon_lon(jd: float) -> float:
        return swe.calc_ut(jd, swe.MOON)[0][0] % 360

    def f(jd: float) -> float:
        return _signed_diff(moon_lon(jd), natal_moon)

    def scan(direction: int) -> float:
        step = 0.5
        anchor = _jd_of(d)
        prev_jd, prev = anchor, f(anchor)
        jd = anchor
        for _ in range(160):  # up to 80 days either way
            jd2 = jd + direction * step
            cur = f(jd2)
            if prev == 0 or ((prev < 0) != (cur < 0) and abs(cur - prev) < 90):
                lo, hi = (jd, jd2) if direction > 0 else (jd2, jd)
                flo = f(lo)
                tol = 1 / 86400
                while (hi - lo) > tol:
                    mid = (lo + hi) / 2
                    fm = f(mid)
                    if (flo < 0) == (fm < 0):
                        lo, flo = mid, fm
                    else:
                        hi = mid
                return (lo + hi) / 2
            jd, prev = jd2, cur
        raise RuntimeError("lunar return crossing not found")

    prev_jd = scan(-1)
    next_jd = scan(1)
    return {"previous": _lunar_chart(prev_jd), "next": _lunar_chart(next_jd)}


def lunar_return_today(d: date) -> bool:
    """True when a lunar return falls on civil date d (ET). lunar_return() anchors its search at
    noon, so a return before noon is "previous" — checking only "next" missed today's 2:06 AM
    return and would miss Jan 11 2027 8:07 AM (2026-12-15 review)."""
    lr = lunar_return(d)
    return any(str((lr.get(k) or {}).get("when_et", ""))[:10] == d.isoformat() for k in ("previous", "next"))


def lunar_return_block(d: date | None = None) -> str:
    d = d or datetime.now(T.ET).date()
    lr = lunar_return(d)
    lines = [f"\U0001f319 LUNAR RETURN — around {d:%b %-d %Y} (Dunedin FL, Placidus)", ""]
    for label, r in (("PREVIOUS", lr["previous"]), ("NEXT", lr["next"])):
        lines.append(f"{label}: {r['when_et']:%b %-d %Y %-I:%M%p} ET")
        lines.append(f"  LR Moon {_sign_deg(r['moon_lon'])} — LR {T.ordinal(r['moon_lr_house'])} house")
        lines.append(f"  LR ASC {_sign_deg(r['asc_lon'])} — falls in your natal {T.ordinal(r['asc_natal_house'])} house")
        if r["aspects"]:
            lines.append("  Tight LR aspects to natal (≤2°):")
            for h in r["aspects"][:6]:
                lines.append(f"   • LR {h['lr']} {h['aspect']} natal {h['natal']} (orb {h['orb']}°)")
        lines.append("")
    return "\n".join(lines).rstrip()


# ═══════════════════════════════════════════════════════════════════════════
# 3. PROGRESSED LUNATION PHASE
# ═══════════════════════════════════════════════════════════════════════════
PHASE_NAMES = ["new", "crescent", "first_quarter", "gibbous", "full", "disseminating",
               "last_quarter", "balsamic"]

PHASE_MEANINGS = {
    "new": ("A new cycle is seeded in the dark, its shape not yet visible even to you.",
            "This is a season for planting rather than judging results — trust the impulse before you can defend it."),
    "crescent": ("Expansion: the new impulse breaks through the surface of the old pattern for the first time, fragile but real.",
                 "Growth here is uneven and effortful — keep pushing through inertia rather than waiting for it to feel easy."),
    "first_quarter": ("A crisis in action: the new direction meets the old structure head-on and something has to give.",
                       "Decisive, sometimes uncomfortable choices made now determine whether the cycle's intention survives contact with the world."),
    "gibbous": ("Overcoming: you refine and perfect the work by confronting exactly what still resists you, detail by detail.",
                "This is where discipline and self-correction turn effort into something that can withstand being seen."),
    "full": ("Illumination: what was planted in darkness is now fully lit and visible, seen by others as well as yourself.",
             "Relationship and reflection matter most now — the meaning of the cycle becomes objective through contact with the outer world."),
    "disseminating": ("Having seen the light of the full phase, you now carry it outward — teaching, sharing, distributing what you've learned.",
                       "The emphasis shifts from personal experience to social usefulness: what you know now serves a wider circle."),
    "last_quarter": ("A crisis in consciousness: old beliefs and structures that no longer fit the person you've become must be released.",
                      "This is reorientation, not collapse — clearing the ground of outworn commitments so the next cycle has room to begin."),
    "balsamic": ("Release and quiet withdrawal, seeding a future not yet visible even to the seer of the phase before.",
                 "What matters now is faith in what comes after you, not what you can still finish — let go before the new cycle needs the space."),
}


def _prog_angle(d: date) -> float:
    return (_prog_lon(d, swe.MOON) - _prog_lon(d, swe.SUN)) % 360


def _phase_of(ang: float) -> str:
    idx = min(int(ang // 45), 7)
    return PHASE_NAMES[idx]


def _find_angle_crossing(target_deg: float, d: date, direction: int, max_days: int) -> date | None:
    """ET date of the real instant the progressed lunation angle (pMoon − pSun) crosses target_deg,
    searching from local noon of d in `direction` — the engine's root finder (review A3: the old
    daily scan returned the first noon AFTER the crossing, often a day late)."""
    def g(jd: float) -> float:
        return _signed_diff((T.progressed_lon(jd, "Moon") - T.progressed_lon(jd, "Sun")) % 360, target_deg)

    j = T.jd_local(d, 12)
    lo, hi = (j, j + max_days) if direction > 0 else (j - max_days, j)
    xs = T.find_crossings(g, lo, hi, step=10.0)
    if not xs:
        return None
    return T.local_date(xs[0] if direction > 0 else xs[-1])


def progressed_phase(d: date | None = None) -> dict:
    d = d or datetime.now(T.ET).date()
    ang = _prog_angle(d)
    idx = min(int(ang // 45), 7)
    phase, phase_lo = PHASE_NAMES[idx], idx * 45
    phase_hi = (idx + 1) * 45 % 360
    next_phase = PHASE_NAMES[(idx + 1) % 8]

    phase_start = _find_angle_crossing(phase_lo, d, -1, 1825)
    next_phase_start = _find_angle_crossing(phase_hi, d, 1, 1825)
    last_new_moon = _find_angle_crossing(0, d, -1, 11680)
    next_new_moon = _find_angle_crossing(0, d, 1, 11680)
    next_full_moon = _find_angle_crossing(180, d, 1, 11680)
    candidates = [x for x in (next_new_moon, next_full_moon) if x]
    next_new_or_full = min(candidates) if candidates else None

    return {
        "date": d, "angle": round(ang, 3), "phase": phase,
        "phase_start": phase_start, "next_phase": next_phase, "next_phase_start": next_phase_start,
        "last_new_moon": last_new_moon, "next_new_moon": next_new_moon,
        "next_full_moon": next_full_moon, "next_new_or_full_moon": next_new_or_full,
    }


def progressed_phase_block(d: date | None = None) -> str:
    d = d or datetime.now(T.ET).date()
    ph = progressed_phase(d)
    m1, m2 = PHASE_MEANINGS[ph["phase"]]
    lines = [f"\U0001f317 PROGRESSED LUNATION PHASE — {d:%b %-d %Y}", ""]
    lines.append(f"Phase: {ph['phase'].upper().replace('_', ' ')} ({round(ph['angle'])}° progressed Moon from progressed Sun)")
    if ph["phase_start"]:
        lines.append(f"Started {ph['phase_start']:%b %-d %Y}")
    if ph["next_phase_start"]:
        lines.append(f"Next phase ({ph['next_phase'].replace('_', ' ')}) begins {ph['next_phase_start']:%b %-d %Y}")
    lines.append("")
    lines.append(m1)
    lines.append(m2)
    lines.append("")
    if ph["last_new_moon"]:
        lines.append(f"Last progressed New Moon: {ph['last_new_moon']:%b %-d %Y}")
    if ph["next_new_or_full_moon"]:
        kind = "New" if ph["next_new_or_full_moon"] == ph["next_new_moon"] else "Full"
        lines.append(f"Next progressed {kind} Moon: {ph['next_new_or_full_moon']:%b %-d %Y}")
    return "\n".join(lines)


# ═══════════════════════════════════════════════════════════════════════════
# 4. SOLAR ARC
# ═══════════════════════════════════════════════════════════════════════════
def solar_arc(d: date | None = None) -> dict:
    """Directed positions = natal + (progressed Sun lon - natal Sun lon), every natal body/angle."""
    d = d or datetime.now(T.ET).date()
    natal = T.natal()
    arc = (_prog_lon(d, swe.SUN) - natal["Sun"]["lon"]) % 360
    directed = {name: (v["lon"] + arc) % 360 for name, v in natal.items()}
    return {"date": d, "arc": round(arc, 4), "directed": directed}


def solar_arc_hits(start: date, years: int = 5) -> list[dict]:
    """Directed body exactly conjunct/square/opposite a natal body or angle (0° orb). The real
    instant comes from the engine's root finder on arc(jd) = progressed Sun − natal Sun and is dated
    in ET (review A3: the old monthly scan stored the first local noon after the crossing). DSC and IC
    are left out as movers and targets: they are the ASC/MC axis (review A4 — no double counting)."""
    raw = {n: swe.calc_ut(T.NATAL_JD, b)[0][0] % 360 for n, b in T.BODIES.items()}
    raw.update({"ASC": T.ANGLES["ASC"], "MC": T.ANGLES["MC"]})
    natal_sun = raw["Sun"]
    end = date(start.year + years, start.month, min(start.day, 28))
    j0, j1 = T.jd_local(start, 12), T.jd_local(end, 12)

    def arc(jd: float) -> float:
        return (T.progressed_lon(jd, "Sun") - natal_sun) % 360

    hits = []
    for xname, xlon0 in raw.items():
        for yname, ylon0 in raw.items():
            for aname, adeg in ASPECT_SUBSET.items():
                for target in sorted({(ylon0 + adeg) % 360, (ylon0 - adeg) % 360}):
                    f = lambda jd, x=xlon0, t=target: _signed_diff((x + arc(jd)) % 360, t)
                    for jx in T.find_crossings(f, j0, j1, step=30.0):
                        hits.append({"date": T.local_date(jx).isoformat(), "jd": jx,
                                     "what": f"Solar-arc {xname} {aname} natal {yname}"})
    hits.sort(key=lambda h: h["jd"])
    return hits


def solar_arc_block(d: date | None = None) -> str:
    d = d or datetime.now(T.ET).date()
    sa = solar_arc(d)
    hits = [h for h in solar_arc_hits(d, years=10) if h["date"] >= d.isoformat()][:12]
    lines = [f"➡️ SOLAR ARC DIRECTIONS — from {d:%b %-d %Y}", ""]
    lines.append(f"Current solar arc: {sa['arc']}° applied to every natal point (roughly 1° per year lived)")
    lines.append("")
    lines.append("NEXT 12 HITS (0° orb, conjunct/square/opposite only):")
    for h in hits:
        lines.append(f"• {date.fromisoformat(h['date']):%b %-d %Y}: {h['what']}")
    return "\n".join(lines)


# ═══════════════════════════════════════════════════════════════════════════
if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if a not in ("--send", "--send-if-today")]
    send = "--send" in sys.argv
    if "--send-if-today" in sys.argv:            # monthly lunar-return brief, cron'd daily: send only on the return day
        today = datetime.now(T.ET).date()
        if not lunar_return_today(today):
            sys.exit(0)
        send = True
    cmd = args[0] if args else "phase"
    today = datetime.now(T.ET).date()
    if cmd == "solar":
        year = int(args[1]) if len(args) > 1 else today.year
        out = solar_return_block(year)
    elif cmd == "lunar":
        out = lunar_return_block(today)
    elif cmd == "phase":
        out = progressed_phase_block(today)
    elif cmd == "arc":
        out = solar_arc_block(today)
    else:
        out = __doc__
    print(out)
    if send:
        # Telegram cap is 4096; chunk on blank lines like daily_transits does.
        chunks, cur = [], ""
        for para in out.split("\n\n"):
            if len(cur) + len(para) + 2 > 3900 and cur:
                chunks.append(cur); cur = para
            else:
                cur = f"{cur}\n\n{para}" if cur else para
        if cur:
            chunks.append(cur)
        from svehla import send_to_lane
        for c in chunks:
            send_to_lane(c)
