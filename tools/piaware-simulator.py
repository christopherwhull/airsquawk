#!/usr/bin/env python3
"""
PiAware / dump1090-fa Simulator for AirSquawk
=============================================

Serves a dump1090-fa-compatible API with simulated ADS-B traffic.

Simulation details:
  - Starts with empty skies.
  - VFR aircraft launch from airports at --vfr-per-minute rate (default 50/min).
  - Each aircraft picks a destination airport roughly 1 hour away at VFR speed,
    flies there, lands, and disappears (squawk 1200 drops on touchdown).
  - Aircraft use REAL ICAO24 hex codes from opensky_aircraft_cache.json when
    present so the dashboard's OpenSky enrichment resolves real registrations.

Usage:
    python tools/piaware-simulator.py
    python tools/piaware-simulator.py --vfr-per-minute 50
    npm run start:piaware-sim

Point the dashboard at it with:
    PIAWARE_URL=http://localhost:8080/data/aircraft.json
"""

import argparse
import collections
import io
import json
import math
import os
import random
import re
import sys
import threading
import time as _real_time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class _SimClock:
    """Stands in for the time module everywhere in this file (it is bound to
    the name `time`), so the whole sim runs on one clock that --speed can
    make faster than real time. time() is sim time; sleep() waits sim seconds
    (real seconds / speed); strftime/localtime with no time given show sim
    time. Sim time may run ahead of the wall clock after a fast run; the saved
    state carries it (sim_clock) so a restart carries on from there."""

    def __init__(self):
        self.speed = 1.0
        self._real0 = _real_time.time()
        self._sim0 = self._real0

    def time(self):
        return self._sim0 + (_real_time.time() - self._real0) * self.speed

    def set(self, sim_now=None, speed=None):
        now = self.time()
        self._real0 = _real_time.time()
        self._sim0 = max(now, sim_now) if sim_now is not None else now
        if speed is not None:
            self.speed = max(0.1, float(speed))

    def sleep(self, s):
        _real_time.sleep(max(0.0, s) / self.speed)

    def localtime(self, t=None):
        return _real_time.localtime(self.time() if t is None else t)

    def strftime(self, fmt, t=None):
        return _real_time.strftime(fmt, self.localtime() if t is None else t)

    def __getattr__(self, name):          # gmtime, monotonic, perf_counter, ...
        return getattr(_real_time, name)


time = _SimClock()

# Ensure UTF-8 output on Windows so non-ASCII log characters don't crash the loop thread.
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

_AWY_RE = re.compile(r'^[A-Z]{1,2}\d+$')

def _route_narrative(route: str) -> str:
    """Convert 'KDFW TXO J42 OKC KOKC' → 'direct TXO, then J42 to OKC'."""
    parts = route.split()
    if len(parts) <= 2:
        return "direct"
    middle = parts[1:-1]
    segs = []
    i = 0
    while i < len(middle):
        tok = middle[i]
        if _AWY_RE.match(tok):
            if i + 1 < len(middle):
                segs.append(f"{tok} to {middle[i + 1]}")
                i += 2
            else:
                segs.append(tok)
                i += 1
        else:
            if not segs:
                segs.append(f"direct {tok}")
            i += 1
    return ", then ".join(segs) if segs else "direct"

CACHE_PATH  = os.path.join(os.path.dirname(__file__), "..", "opensky_aircraft_cache.json")
STATE_PATH  = os.path.join(os.path.dirname(__file__), "sim_state.json")
LANDINGS_LOG = os.path.join(os.path.dirname(__file__), "landings.ndjson")
INCIDENTS_LOG = os.path.join(os.path.dirname(__file__), "incidents.ndjson")
EVENTS_LOG = os.path.join(os.path.dirname(__file__), "events.ndjson")
_INCIDENTS = collections.deque(maxlen=5000)   # recent incidents, newest last
_INCIDENTS_LOCK = threading.Lock()
_EVENTS = collections.deque(maxlen=50000)
_EVENTS_LOCK = threading.Lock()


_RECENT_LANDINGS = collections.deque(maxlen=20000)   # (ts, dst, rwy), for airport load
# Latest landing record per hex, so a flight-plan lookup for a flight that has
# just landed can say so (HTTP 410 with the record) instead of a bare 404.
_LANDED_BY_HEX = collections.OrderedDict()
_LANDED_BY_HEX_MAX = 2000
_LANDED_LOCK = threading.Lock()


def _remember_landing(rec):
    hx = rec.get("hex")
    if not hx:
        return
    with _LANDED_LOCK:
        _LANDED_BY_HEX.pop(hx, None)
        _LANDED_BY_HEX[hx] = rec
        while len(_LANDED_BY_HEX) > _LANDED_BY_HEX_MAX:
            _LANDED_BY_HEX.popitem(last=False)


def _landing_for_hex(hexid):
    with _LANDED_LOCK:
        return _LANDED_BY_HEX.get(hexid)


def _load_recent_landings():
    """Prime recent landings from the landings log: the last 2 h for
    /data/airport/<icao>/load, and the latest per hex for flight-plan lookups."""
    cutoff = time.time() - 7200
    try:
        with open(LANDINGS_LOG, encoding="utf-8") as fh:
            for line in collections.deque(fh, maxlen=_RECENT_LANDINGS.maxlen):
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if r.get("ts", 0) >= cutoff:
                    _RECENT_LANDINGS.append((r["ts"], r.get("dst"), r.get("rwy")))
                _remember_landing(r)
    except FileNotFoundError:
        pass


def _load_recent_incidents():
    """Prime the in-memory list from the tail of the log so /data/incidents
    survives a sim restart."""
    try:
        with open(INCIDENTS_LOG, encoding="utf-8") as fh:
            for line in collections.deque(fh, maxlen=_INCIDENTS.maxlen):
                try:
                    _INCIDENTS.append(json.loads(line))
                except ValueError:
                    pass
    except FileNotFoundError:
        pass


def _load_recent_events():
    """Prime the unified simulator event stream for the REST API."""
    try:
        with open(EVENTS_LOG, encoding="utf-8") as fh:
            for line in collections.deque(fh, maxlen=_EVENTS.maxlen):
                try:
                    _EVENTS.append(json.loads(line))
                except ValueError:
                    continue
    except FileNotFoundError:
        pass


def _log_event(event_type, flight=None, **fields):
    """Append one timestamped simulator event to events.ndjson."""
    rec = {"ts": round(time.time(), 1), "type": event_type}
    if flight is not None:
        rec.update({
            "flight": flight.flight.strip(),
            "hex": flight.hex,
            "flight_type": "VFR" if isinstance(flight, VFRFlight) else "IFR",
            "dep": getattr(flight, "dep_name", None),
            "dst": getattr(flight, "dst_name", None),
            "lat": round(getattr(flight, "lat", 0), 4),
            "lon": round(getattr(flight, "lon", 0), 4),
            "alt": round(getattr(flight, "alt", 0)),
            "phase": getattr(flight, "phase", None),
        })
    rec.update(fields)
    with _EVENTS_LOCK:
        _EVENTS.append(rec)
        try:
            with open(EVENTS_LOG, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec) + "\n")
        except OSError as e:
            print(f"[piaware-sim] event log write failed: {e}")


def _log_incident(_kind, flight=None, **fields):
    """Record one incident: appended to incidents.ndjson and kept in memory
    for the /data/incidents endpoint. kind: off_airport_landing, conflict,
    go_around, separation (landed 30-89 s behind the previous landing)."""
    rec = {"ts": round(time.time(), 1), "type": _kind}
    if flight is not None:
        rec.update({
            "flight": flight.flight.strip(), "hex": flight.hex,
            "flight_type": "VFR" if isinstance(flight, VFRFlight) else "IFR",
            "dep": flight.dep_name, "dst": flight.dst_name,
            "lat": round(flight.lat, 4), "lon": round(flight.lon, 4),
            "alt": round(flight.alt), "phase": flight.phase,
        })
    rec.update(fields)
    _log_event(_kind, flight, incident_type=_kind, **fields)
    with _INCIDENTS_LOCK:
        _INCIDENTS.append(rec)
        try:
            with open(INCIDENTS_LOG, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec) + "\n")
        except OSError as e:
            print(f"[piaware-sim] incident log write failed: {e}")

# Fallback GA fleet if OpenSky cache is unavailable.
FALLBACK_GA = [
    ("a1b2c3", "N12345"), ("a4d5e6", "N23456"), ("a7f8a9", "N34567"),
    ("ab1cd2", "N45678"), ("ae3f45", "N56789"), ("b12345", "N67890"),
    ("b4a5b6", "N78901"), ("b7c8d9", "N89012"), ("ba1bc2", "N90123"),
    ("bd3ef4", "N01234"),
]

AIRPORTS_JSON         = os.path.join(os.path.dirname(__file__), "airports.json")
IFR_ROUTES_JSON       = os.path.join(os.path.dirname(__file__), "ifr-routes.json")
AIRLINE_NETWORKS_JSON = os.path.join(os.path.dirname(__file__), "airline-networks.json")
SIDS_STARS_JSON     = os.path.join(os.path.dirname(__file__), "sids-stars.json")
RUNWAYS_JSON        = os.path.join(os.path.dirname(__file__), "runways.json")
MSA_GRID_JSON       = os.path.join(os.path.dirname(__file__), "msa-grid.json")
AIRWAYS_PAIRS_JSON  = os.path.join(os.path.dirname(__file__), "airways-pairs.json")

def _load_ifr_routes() -> dict:
    try:
        with open(IFR_ROUTES_JSON, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}

IFR_ROUTES = _load_ifr_routes()
if IFR_ROUTES:
    print(f"[piaware-sim] {len(IFR_ROUTES)} real IFR routes loaded from ifr-routes.json")
else:
    print("[piaware-sim] ifr-routes.json not found — IFR flights will use DCT routes")

def _load_sids_stars() -> dict:
    try:
        with open(SIDS_STARS_JSON, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}

SIDS_STARS = _load_sids_stars()

def _load_runways() -> dict:
    try:
        with open(RUNWAYS_JSON, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}

RUNWAYS = _load_runways()

# Airport elevations (ft MSL) for AGL computations
AIRPORT_ELEV = {
    "KORD":668,"KATL":1026,"KDFW":603,"KDEN":5431,"KLAX":126,"KJFK":13,
    "KSFO":13,"KLAS":2141,"KPHX":1135,"KMCO":96,"KSEA":433,"KMIA":8,
    "KBOS":19,"KDTW":645,"KMSP":841,"KMDW":619,"KIAH":97,"KSTL":618,
    "KCLE":791,"KIND":797,"KMKE":723,"KPIT":1203,"KBWI":146,"KIAD":313,
    "KDCA":15,"KPHL":36,"KEWR":18,"KLGA":22,"KCLT":748,"KRDU":435,
    "KRIC":167,"KMEM":341,"KBNA":599,"KGRR":794,"KCVG":896,"KCMH":815,
    "KSDF":501,"KBHM":644,"KMSN":887,"KDSM":958,"KOMA":984,"KMCI":1026,
    "KTUL":677,"KOKC":1295,"KSAT":809,"KAUS":542,"KDAL":487,"KHOU":46,
    "KABQ":5355,"KELP":3959,"KSLC":4227,"KBOI":2871,"KPDX":30,"KGEG":2376,
    "KSMF":27,"KSJC":62,"KOAK":9,"KBUR":778,"KSNA":56,"KSAN":17,
    "KTUS":2641,"KFAT":336,"KBFL":510,"KRNO":4415,"KFLL":9,"KTPA":26,
    "KRSW":30,"KPBI":19,"KJAX":30,"KGNV":152,"KTLH":81,"KPNS":121,
    "KMOB":219,"KNEW":4,"KJAN":234,"KLFT":42,"KBTR":70,"KCHA":683,
    "KTYS":981,"KAVL":2165,"KGSP":964,"KCAE":236,"KCHS":46,"KSAV":50,
    "KALB":285,"KBDL":173,"KPVD":55,"KBGR":192,"KPWM":76,"KBTV":335,
    "KSYR":421,"KROC":559,"KBUF":724,"KFAR":902,"KRAP":3204,"KBIS":1660,
    "KDLH":1428,"KFCA":2969,"KMSO":3206,"KBZN":4474,"KBIL":3652,"KCOD":5102,
    "PHNL":13,"PHOG":54,"PHKO":44,"PHTO":38,"PHJR":18,"PANC":152,
    "PAFA":434,"PAJN":25,"PAOM":37,"PAKN":73,"PADQ":73,"PAKT":21,
    "KCOS":6187,"KPUB":1402,"KRAP":3204,"KGJT":4858,"KEGE":6548,"KASE":7820,
    "KSLC":4227,"KRNO":4415,"KTVL":6264,"KBZN":4474,
}

if RUNWAYS:
    n_rwys = sum(len(v) for v in RUNWAYS.values())
    print(f"[piaware-sim] runway data loaded: {len(RUNWAYS)} airports, {n_rwys} thresholds")

def _load_airways_pairs() -> dict:
    try:
        with open(AIRWAYS_PAIRS_JSON, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}

AIRWAYS_PAIRS = _load_airways_pairs()
if AIRWAYS_PAIRS:
    print(f"[piaware-sim] {len(AIRWAYS_PAIRS)} airway fix-pairs loaded")

def _prevailing_wind(lat: float, lon: float) -> float:
    """Return prevailing wind direction (degrees FROM) for a lat/lon.

    Rough global model:
      - 0–30°N:  trade winds from ~100° (ENE) — blows W
      - 30–60°N: westerlies from ~260° (W)   — blows E  (most US airports)
      - 60–90°N: polar easterlies from ~080°
      - Alaska/Hawaii get the same treatment by latitude
    A stable per-airport hash offsets direction ±25° for realism.
    """
    if lat < 30:
        base = 100.0   # trade winds — ENE
    elif lat < 60:
        base = 260.0   # westerlies — W
    else:
        base = 080.0   # polar easterlies
    # Deterministic jitter per airport (±25°) so runways vary but don't change each step
    jitter = (hash(lon) % 51) - 25
    return (base + jitter) % 360

def _pick_runway(icao: str, ac_lat: float, ac_lon: float, dst_lat: float, dst_lon: float):
    """Pick the runway best aligned for landing.

    Prefers runways whose heading faces the approaching aircraft (within 90°
    of the inbound bearing), then among those picks the one best aligned
    into the prevailing wind.  This prevents assigning the wrong runway end
    which would cause the aircraft to track the outbound heading.
    """
    rwys = RUNWAYS.get(icao, [])
    if not rwys:
        return None
    # Inbound bearing: direction from aircraft toward airport
    inbound = _bearing(ac_lat, ac_lon, dst_lat, dst_lon)
    wind_from = _prevailing_wind(dst_lat, dst_lon)
    def inbound_diff(r):
        d = abs(r["hdg"] - inbound)
        return min(d, 360 - d)
    def wind_diff(r):
        d = abs(r["hdg"] - wind_from)
        return min(d, 360 - d)
    # Only consider runways facing the approaching aircraft (within 90°)
    facing = [r for r in rwys if inbound_diff(r) <= 90]
    candidates = facing if facing else rwys  # fall back to all if none qualify
    return min(candidates, key=wind_diff)

# ---------------------------------------------------------------------------
# ILS geometry. Each airport lands on one primary runway (best aligned into
# the prevailing wind), so every IFR arrival flies the same final approach.
# ---------------------------------------------------------------------------
ILS_FIX_NM       = 16.0   # intercept fix: this far out on the extended centerline...
ILS_FIX_OFFSET   = 3.0    # ...and this far to the side the aircraft comes from
ILS_MAX_INTCPT   = 30.0   # max intercept angle onto the localizer, degrees
ILS_GS_FT_PER_NM = math.tan(math.radians(3.0)) * 6076.0   # 3° glideslope ≈ 318 ft/nm
_PRIMARY_RWY = {}

def _reciprocal_rwy_id(rid: str) -> str:
    num = "".join(ch for ch in rid if ch.isdigit())
    side = rid[len(num):]
    if not num:
        return ""
    recip = (int(num) + 18 - 1) % 36 + 1
    side = {"L": "R", "R": "L"}.get(side, side)
    return f"{recip:02d}{side}"

def _primary_runway(icao: str):
    """The airport's landing runway, with its true final approach course
    ('crs', from the threshold toward the far end). None if no runway data."""
    if icao in _PRIMARY_RWY:
        return _PRIMARY_RWY[icao]
    rwys = RUNWAYS.get(icao, [])
    rwy = None
    if rwys:
        r0 = rwys[0]
        wind_from = _prevailing_wind(r0["lat"], r0["lon"])
        best = min(rwys, key=lambda r: (min(abs(r["hdg"] - wind_from), 360 - abs(r["hdg"] - wind_from)), r["id"]))
        rwy = dict(best)
        opp = next((r for r in rwys if r["id"] == _reciprocal_rwy_id(best["id"])), None)
        if opp is not None and _distance_nm(best["lat"], best["lon"], opp["lat"], opp["lon"]) > 0.2:
            rwy["crs"] = round(_bearing(best["lat"], best["lon"], opp["lat"], opp["lon"]), 1)
        else:
            rwy["crs"] = float(best["hdg"])
    _PRIMARY_RWY[icao] = rwy
    return rwy

# Airports landing on two parallel runways. Arrivals are split between them
# (least loaded first), each runway keeps its own landing spacing, and each
# intercept fix sits on that runway's outer side so the approaches never cross.
PARALLEL_LANDING_RWYS = {
    "KORD": ("27L", "27R"),
    "KLAX": ("24R", "25L"),
}
_LANDING_RWYS = {}
_RWY_LOAD = {}   # (airport, runway id) -> arrivals currently assigned

def _rwy_with_course(icao: str, rid: str):
    rwys = RUNWAYS.get(icao, [])
    best = next((r for r in rwys if r["id"] == rid), None)
    if best is None:
        return None
    rwy = dict(best)
    opp = next((r for r in rwys if r["id"] == _reciprocal_rwy_id(rid)), None)
    if opp is not None and _distance_nm(best["lat"], best["lon"], opp["lat"], opp["lon"]) > 0.2:
        rwy["crs"] = round(_bearing(best["lat"], best["lon"], opp["lat"], opp["lon"]), 1)
    else:
        rwy["crs"] = float(best["hdg"])
    return rwy

# ---------------------------------------------------------------------------
# Runway closures. A closure covers the whole physical runway (both ends:
# closing 27L also closes 09R). Arrivals and departures only use open
# runways; if every configured landing runway is closed the airport falls
# back to the best open runway into the wind, and if no runway is open the
# airport is closed: arrivals hold, departures wait.
# ---------------------------------------------------------------------------
_RWY_CLOSED = {}          # icao -> {runway id (both ends): {"since", "reason"}}
_RWY_CLOSURE_VER = [0]    # bumped on every change; invalidates _OPEN_RWY_CACHE
_OPEN_RWY_CACHE = {}      # icao -> (version, [runways])


def _rwy_closed(icao: str, rid: str) -> bool:
    return rid in _RWY_CLOSED.get(icao, {})


def _airport_closed(icao: str) -> bool:
    """Has runway data, but no runway is open."""
    rwys = RUNWAYS.get(icao, [])
    return bool(rwys) and all(_rwy_closed(icao, r["id"]) for r in rwys)


def _physical_runways(icao: str):
    """Runways as physical strips: [(id, reciprocal id or None)], each once."""
    seen, out = set(), []
    ids = {r["id"] for r in RUNWAYS.get(icao, [])}
    for r in sorted(RUNWAYS.get(icao, []), key=lambda r: r["id"]):
        if r["id"] in seen:
            continue
        rec = _reciprocal_rwy_id(r["id"])
        rec = rec if rec in ids else None
        seen.update({r["id"], rec} - {None})
        out.append((r["id"], rec))
    return out


def set_runway_closed(icao: str, rid: str, closed: bool, reason: str = ""):
    """Open or close a physical runway. Returns the ids affected (both ends);
    raises ValueError for an unknown airport or runway."""
    icao, rid = icao.upper(), rid.upper()
    ids = {r["id"] for r in RUNWAYS.get(icao, [])}
    if not ids:
        raise ValueError(f"no runway data for {icao}")
    if rid not in ids:
        raise ValueError(f"{icao} has no runway {rid} (has {', '.join(sorted(ids))})")
    ends = [rid] + ([_reciprocal_rwy_id(rid)] if _reciprocal_rwy_id(rid) in ids else [])
    cur = _RWY_CLOSED.setdefault(icao, {})
    for e in ends:
        if closed:
            cur.setdefault(e, {"since": round(time.time()), "reason": reason or ""})
        else:
            cur.pop(e, None)
    if not cur:
        _RWY_CLOSED.pop(icao, None)
    _RWY_CLOSURE_VER[0] += 1
    return ends


def _norm_rwy_id(icao: str, rid) -> str:
    """'4l' -> '04L' when the airport names it that way."""
    rid = str(rid or "").strip().upper()
    ids = {r["id"] for r in RUNWAYS.get(str(icao or "").upper(), [])}
    if rid and rid not in ids and ("0" + rid) in ids:
        return "0" + rid
    return rid


def set_approach(icao: str, rid: str, action: str):
    """Open ('approach_on') or stop ('approach_off') arrivals to one runway
    end, or go back to the airport's normal runways ('approach_reset').
    Returns the active approach ids; raises ValueError if refused."""
    icao, rid = icao.upper(), (rid or "").upper()
    ids = {r["id"] for r in RUNWAYS.get(icao, [])}
    if not ids:
        raise ValueError(f"no runway data for {icao}")
    if action == "approach_reset":
        _LANDING_OVERRIDE.pop(icao, None)
        _RWY_CLOSURE_VER[0] += 1
        return [r["id"] for r in _landing_runways(icao)]
    if rid not in ids:
        raise ValueError(f"{icao} has no runway {rid} (has {', '.join(sorted(ids))})")
    active = list(_LANDING_OVERRIDE.get(icao) or [r["id"] for r in _configured_landing_runways(icao)])
    if action == "approach_on":
        recip = _reciprocal_rwy_id(rid)
        if recip in active:
            raise ValueError(f"{recip} is in use for arrivals on the same runway; stop the {recip} approach first")
        if _rwy_closed(icao, rid):
            set_runway_closed(icao, rid, False)        # opening the approach opens the runway
        if rid not in active:
            active.append(rid)
    elif action == "approach_off":
        if rid not in active:
            raise ValueError(f"{rid} is not in use for arrivals")
        rest = [i for i in active if i != rid and not _rwy_closed(icao, i)]
        if not rest:
            raise ValueError(f"{rid} is the only open approach; open another first, or close the runway")
        active.remove(rid)
    else:
        raise ValueError("unknown approach action")
    _LANDING_OVERRIDE[icao] = active
    _RWY_CLOSURE_VER[0] += 1
    return [r["id"] for r in _landing_runways(icao)]


def _configured_landing_runways(icao: str):
    """The airport's normal landing runways (ignores closures)."""
    if icao in _LANDING_RWYS:
        return _LANDING_RWYS[icao]
    out = []
    pair = PARALLEL_LANDING_RWYS.get(icao)
    if pair:
        a, b = (_rwy_with_course(icao, rid) for rid in pair)
        if a and b:
            # side = which side of the other runway's centerline this one is on
            _, xa = _ils_geom(b, a["lat"], a["lon"])
            a["side"] = 1.0 if xa >= 0 else -1.0
            b["side"] = -a["side"]
            out = [a, b]
    if not out:
        p = _primary_runway(icao)
        out = [p] if p else []
    _LANDING_RWYS[icao] = out
    return out


# Approaches opened by command: icao -> [runway end ids used for arrivals],
# replacing the airport's configured landing runways until reset.
_LANDING_OVERRIDE = {}


def _build_landing_set(icao: str, ids):
    """Runway dicts (with course) for these ends. Parallel ends (courses
    within 15°) get intercept fixes on their outer sides so their
    approaches never cross; a runway with no parallel uses both sides."""
    rws = [r for r in (_rwy_with_course(icao, i) for i in ids) if r]
    groups = []
    for r in rws:
        for g in groups:
            d = abs((r["crs"] - g[0]["crs"] + 540) % 360 - 180)
            if d <= 15.0:
                g.append(r)
                break
        else:
            groups.append([r])
    for g in groups:
        if len(g) < 2:
            continue
        ref = g[0]
        g.sort(key=lambda r: _ils_geom(ref, r["lat"], r["lon"])[1])   # left to right
        g[0]["side"] = -1.0            # outermost left / right take the outer fixes
        g[-1]["side"] = 1.0            # (any middle runway keeps both sides)
    return rws


def _landing_runways(icao: str):
    """Runways arrivals may be assigned right now: the open approaches set
    by command, else the configured landing runways that are open; if none
    are, the open runway best aligned into the wind. Empty if no runway
    data or every runway is closed."""
    configured = _configured_landing_runways(icao)
    if icao not in _RWY_CLOSED and icao not in _LANDING_OVERRIDE:
        return configured
    hit = _OPEN_RWY_CACHE.get(icao)
    if hit and hit[0] == _RWY_CLOSURE_VER[0]:
        return hit[1]
    if icao in _LANDING_OVERRIDE:
        open_cfg = _build_landing_set(icao, [i for i in _LANDING_OVERRIDE[icao] if not _rwy_closed(icao, i)])
    else:
        open_cfg = [r for r in configured if not _rwy_closed(icao, r["id"])]
        if len(open_cfg) == 1 and open_cfg[0].get("side") is not None:
            # One of a parallel pair left: it takes both sides' traffic
            open_cfg = [{k: v for k, v in open_cfg[0].items() if k != "side"}]
    out = open_cfg
    if not out:
        cand = [r for r in RUNWAYS.get(icao, []) if not _rwy_closed(icao, r["id"])]
        if cand:
            wind_from = _prevailing_wind(cand[0]["lat"], cand[0]["lon"])
            best = min(cand, key=lambda r: (min(abs(r["hdg"] - wind_from), 360 - abs(r["hdg"] - wind_from)), r["id"]))
            out = [_rwy_with_course(icao, best["id"])]
    _OPEN_RWY_CACHE[icao] = (_RWY_CLOSURE_VER[0], out)
    return out

DEP_ALIGN_DEG = 30.0   # a departure-only runway must face within this of the landing flow


def _departure_only_runways(icao: str):
    """Open runway ends with no arrivals that face the same way as the
    landing runways (within DEP_ALIGN_DEG): e.g. 27C at KORD once its
    approach is stopped. Not the far end of a landing runway (same strip,
    head-on), and not a closed runway."""
    landing = _landing_runways(icao)
    if not landing:
        return []
    land_ids = {r["id"] for r in landing}
    out = []
    for r in RUNWAYS.get(icao, []):
        rid = r["id"]
        if rid in land_ids or _reciprocal_rwy_id(rid) in land_ids or _rwy_closed(icao, rid):
            continue
        rc = _rwy_with_course(icao, rid)
        if rc and any(abs((rc["crs"] - l["crs"] + 540) % 360 - 180) <= DEP_ALIGN_DEG for l in landing):
            out.append(rc)
    return out


def _departure_runways(icao: str):
    """Runways departures may use: departure-only runways first, then the
    landing runways (where takeoffs wait for gaps between arrivals)."""
    return _departure_only_runways(icao) + list(_landing_runways(icao))


def _assign_landing_runway(f):
    """Least-loaded landing runway; ties go to the centerline nearest the aircraft."""
    pin = getattr(f, "_divert_rwy", None)
    if pin and not _rwy_closed(f.dst_name, pin):
        # Runway chosen by a divert command: land there even if it is not a
        # runway the airport is landing on now
        r = next((x for x in _landing_runways(f.dst_name) if x["id"] == pin), None) \
            or _rwy_with_course(f.dst_name, pin)
        if r:
            _RWY_LOAD[(f.dst_name, r["id"])] = _RWY_LOAD.get((f.dst_name, r["id"]), 0) + 1
            return r
    rwys = _landing_runways(f.dst_name)
    if not rwys:
        return None
    def key(r):
        _, xte = _ils_geom(r, f.lat, f.lon)
        return (_RWY_LOAD.get((f.dst_name, r["id"]), 0), abs(xte))
    r = min(rwys, key=key)
    _RWY_LOAD[(f.dst_name, r["id"])] = _RWY_LOAD.get((f.dst_name, r["id"]), 0) + 1
    return r

def _ils_geom(rwy, lat: float, lon: float):
    """(along, xte) in nm: along = distance before the threshold measured along
    the final approach course (positive on final); xte = signed offset from
    the centerline, positive = right of course when facing the runway."""
    crs = math.radians(rwy.get("crs", rwy["hdg"]))
    dx = (lon - rwy["lon"]) * 60.0 * math.cos(math.radians(rwy["lat"]))
    dy = (lat - rwy["lat"]) * 60.0
    ux, uy = math.sin(crs), math.cos(crs)      # landing direction
    along = -(dx * ux + dy * uy)
    xte = dx * uy - dy * ux                     # right vector = (cos, -sin)
    return along, xte

def _ils_point(rwy, along: float, xte: float):
    """lat/lon of a point given in (along, xte) runway coordinates."""
    crs = math.radians(rwy.get("crs", rwy["hdg"]))
    ux, uy = math.sin(crs), math.cos(crs)
    dx = -along * ux + xte * uy
    dy = -along * uy - xte * ux
    lat = rwy["lat"] + dy / 60.0
    lon = rwy["lon"] + dx / (60.0 * math.cos(math.radians(rwy["lat"])))
    return lat, lon

def _load_msa_grid():
    try:
        with open(MSA_GRID_JSON, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None

_MSA = _load_msa_grid()
if _MSA:
    print(f"[piaware-sim] MSA grid loaded ({_MSA['lat_min']}-{_MSA['lat_max']}N, "
          f"{_MSA['lon_min']}-{_MSA['lon_max']}E)")

def msa_for(lat: float, lon: float) -> float:
    """Return Minimum Safe Altitude in feet for a lat/lon, or 0 if unknown."""
    if _MSA is None:
        return 0.0
    ri = int((lat - _MSA["lat_min"]) / _MSA["cell_deg"])
    ci = int((lon - _MSA["lon_min"]) / _MSA["cell_deg"])
    rows = len(_MSA["grid"])
    cols = len(_MSA["grid"][0]) if rows else 0
    if 0 <= ri < rows and 0 <= ci < cols:
        return float(_MSA["grid"][ri][ci])
    return 0.0

def _proc_alt(icao: str, name: str, kind: str):
    """Return formatted altitude string for a SID/STAR, or None."""
    if not name:
        return None
    for p in SIDS_STARS.get(icao, {}).get(kind, []):
        if p["name"] == name:
            return p.get("initial_alt") if kind == "sids" else p.get("entry_alt")
    return None

def _star_waypoints(icao: str, star_name: str) -> list:
    """Return (lat, lon) tuples for the STAR common-route waypoints, or []."""
    if not star_name:
        return []
    for proc in SIDS_STARS.get(icao, {}).get("stars", []):
        if proc["name"] == star_name:
            return [(w["lat"], w["lon"]) for w in proc.get("waypoints", [])]
    return []

def _star_waypoints_full(icao: str, star_name: str, trans: str = None,
                         ref_lat: float = None, ref_lon: float = None) -> list:
    """Return full waypoint dicts {id, lat, lon} for a STAR.
    If trans is given, uses transition_routes[trans] + common waypoints.
    If trans is None but ref coords are given, picks nearest transition route."""
    if not star_name:
        return []
    for proc in SIDS_STARS.get(icao, {}).get("stars", []):
        if proc["name"] == star_name:
            common = proc.get("waypoints", [])
            tr_routes = proc.get("transition_routes", {})
            if not trans and ref_lat is not None and tr_routes:
                # Pick nearest transition by first fix coordinates
                best_tid, best_dist = None, float("inf")
                for tid, wpts in tr_routes.items():
                    if wpts:
                        d = _haversine_nm(ref_lat, ref_lon, wpts[0]["lat"], wpts[0]["lon"])
                        if d < best_dist:
                            best_dist = d
                            best_tid = tid
                trans = best_tid
            if trans and trans in tr_routes:
                tr = tr_routes[trans]
                seen = {w["id"] for w in tr}
                merged = list(tr) + [w for w in common if w["id"] not in seen]
            else:
                merged = list(common)
            # Append nearest runway transition fixes (the last 3-12 nm to the airport)
            rwy_routes = proc.get("runway_routes", {})
            if rwy_routes and ref_lat is not None:
                # Pick runway transition whose first fix is closest to airport
                best_rwy, best_dist = None, float("inf")
                for rwy_id, wpts in rwy_routes.items():
                    if wpts:
                        d = _haversine_nm(ref_lat, ref_lon, wpts[-1]["lat"], wpts[-1]["lon"])
                        if d < best_dist:
                            best_dist = d
                            best_rwy = rwy_id
                if best_rwy:
                    rwy_wpts = rwy_routes[best_rwy]
                    seen2 = {w["id"] for w in merged}
                    merged = merged + [w for w in rwy_wpts if w["id"] not in seen2]
            return merged if merged else common
    return []

def _sid_waypoints_full(icao: str, sid_name: str, trans: str = None) -> list:
    """Return full waypoint dicts {id, lat, lon} for a SID.
    SID order: common route (closest to airport) first, then transition outbound.
    If trans is given, appends transition_routes[trans] after common waypoints."""
    if not sid_name:
        return []
    for proc in SIDS_STARS.get(icao, {}).get("sids", []):
        if proc["name"] == sid_name:
            common = proc.get("waypoints", [])
            if trans:
                tr = proc.get("transition_routes", {}).get(trans, [])
                # SID: common first, then transition outbound (dedup)
                seen = {w["id"] for w in common}
                merged = list(common) + [w for w in tr if w["id"] not in seen]
                return merged if merged else common
            return common
    return []

def _proc_transitions(icao: str, proc_name: str, kind: str) -> list:
    """Return transition fix list for a SID or STAR procedure."""
    for proc in SIDS_STARS.get(icao, {}).get(kind, []):
        if proc["name"] == proc_name:
            return proc.get("transitions", [])
    return []

def _proc_trans_waypoints(icao: str, proc_name: str, kind: str) -> list:
    """Return trans_waypoints [{id,lat,lon}] for a procedure, or []."""
    for proc in SIDS_STARS.get(icao, {}).get(kind, []):
        if proc["name"] == proc_name:
            return proc.get("trans_waypoints", [])
    return []

def _haversine_nm(lat1, lon1, lat2, lon2) -> float:
    R = 3440.065
    la1, la2 = math.radians(lat1), math.radians(lat2)
    dlat = la2 - la1
    dlon = math.radians(lon2 - lon1)
    a = math.sin(dlat/2)**2 + math.cos(la1)*math.cos(la2)*math.sin(dlon/2)**2
    return R * 2 * math.asin(math.sqrt(max(0.0, a)))

def _annotate_airways(fix_list: list) -> list:
    """Insert airway names between consecutive fixes that share one. Returns mixed list of fix/airway tokens."""
    if not fix_list or not AIRWAYS_PAIRS:
        return list(fix_list)
    result = [fix_list[0]]
    for i in range(1, len(fix_list)):
        awy = AIRWAYS_PAIRS.get(f"{fix_list[i-1]}:{fix_list[i]}")
        if awy:
            # Only insert if previous token isn't already the same airway
            if result and result[-1] != awy:
                result.append(awy)
        result.append(fix_list[i])
    return result

def _build_route_block(dep: str, dst: str, sid: str, dep_icao: str,
                       star: str, dst_icao: str, enroute_wpts: list) -> str:
    """Build a standard filed-route block string with SID.TRANS, airways, and TRANS.STAR notation."""
    fix_ids = [w["id"] if isinstance(w, dict) else w for w in enroute_wpts]

    sid_part = sid or ""
    star_part = star or ""
    route_fixes = list(fix_ids)

    if sid:
        sid_trans = _proc_transitions(dep_icao, sid, "sids")
        trans_fix = next((f for f in route_fixes if f in sid_trans), None)
        if trans_fix:
            sid_part = f"{sid}.{trans_fix}"
            route_fixes = [f for f in route_fixes if f != trans_fix]

    if star:
        star_trans = _proc_transitions(dst_icao, star, "stars")
        # First try to find an enroute fix that is already a STAR transition
        trans_fix = next((f for f in reversed(route_fixes) if f in star_trans), None)
        if trans_fix:
            star_part = f"{trans_fix}.{star}"
            route_fixes = [f for f in route_fixes if f != trans_fix]
        else:
            # Find the nearest STAR transition to the last enroute waypoint and insert it
            trans_wpts = _proc_trans_waypoints(dst_icao, star, "stars")
            if trans_wpts and route_fixes:
                last_wpt = next((w for w in reversed(enroute_wpts) if isinstance(w, dict)), None)
                if last_wpt:
                    nearest = min(trans_wpts,
                                  key=lambda t: _haversine_nm(last_wpt["lat"], last_wpt["lon"],
                                                               t["lat"], t["lon"]))
                    star_part = f"{nearest['id']}.{star}"

    # Annotate airways between enroute fixes
    annotated = _annotate_airways(route_fixes)

    parts = [dep]
    if sid_part:
        parts.append(sid_part)
    parts.extend(annotated)
    if star_part:
        parts.append(star_part)
    parts.append(dst)
    return " ".join(parts)


def _pick_procedure(icao: str, fixes: list, kind: str,
                    ref_lat: float = None, ref_lon: float = None) -> str:
    """Pick a SID/STAR by transition-fix name overlap, falling back to nearest
    transition by great-circle distance when ref_lat/ref_lon are supplied.
    Returns (proc_name, matched_trans) tuple."""
    procs = SIDS_STARS.get(icao, {}).get(kind, [])
    if not procs:
        return None, None
    # 1. Name overlap (original logic)
    fix_set = set(fixes)
    for proc in procs:
        matched = fix_set & set(proc["transitions"])
        if matched:
            return proc["name"], next(iter(matched))
    # 2. Nearest-transition fallback (requires coordinates)
    if ref_lat is None or ref_lon is None:
        return None, None
    best_name, best_trans, best_dist = None, None, float("inf")
    for proc in procs:
        for tw in proc.get("trans_waypoints", []):
            d = _haversine_nm(ref_lat, ref_lon, tw["lat"], tw["lon"])
            if d < best_dist:
                best_dist = d
                best_name = proc["name"]
                best_trans = tw["id"]
    return best_name, best_trans


# STARs closed by command: icao -> {STAR name: {"since": t, "reason": str}}.
# A closed STAR is not given to new arrivals; flights already on it fly it.
_STAR_CLOSED = {}


def _star_runways(proc) -> list:
    """Runway keys a STAR's published runway transitions serve, e.g.
    ['27L', '28B'] ('B' = every runway with that number). [] = not stated."""
    return sorted(k[2:] for k in (proc.get("runway_routes") or {}) if k.upper().startswith("RW"))


def _star_serves(proc, rid: str) -> bool:
    """Does the STAR serve landing runway end rid (e.g. '27L')? A STAR with
    no runway transitions is taken to serve every runway."""
    keys = _star_runways(proc)
    if not keys:
        return True
    num = rid.rstrip("LCR")
    for k in keys:
        k = k.upper()
        if k == rid or (k.endswith("B") and k[:-1] == num):
            return True
    return False


def _star_open(icao: str, name: str) -> bool:
    return name not in _STAR_CLOSED.get(icao, {})


def _usable_stars(icao: str) -> list:
    """STARs new arrivals may get: open ones serving a runway in use; else any
    open STAR (no runway data, or none serves the runways in use); [] if every
    STAR is closed."""
    procs = [p for p in SIDS_STARS.get(icao, {}).get("stars", []) if _star_open(icao, p["name"])]
    if not procs:
        return []
    in_use = [r["id"] for r in _landing_runways(icao)] if RUNWAYS.get(icao) else []
    serving = [p for p in procs if any(_star_serves(p, r) for r in in_use)]
    return serving or procs


def _pick_star_for_wind(icao: str, dst_lat: float, dst_lon: float) -> str:
    """Pick the STAR whose final-segment inbound heading best matches the
    prevailing wind at the destination (aircraft land into the wind), from the
    open STARs serving the runways in use."""
    procs = _usable_stars(icao)
    if not procs:
        return None
    wind_from = _prevailing_wind(dst_lat, dst_lon)
    best_name, best_diff = None, 361.0
    for proc in procs:
        wpts = proc.get("waypoints", [])
        if wpts:
            # Bearing from last STAR waypoint toward destination = final inbound heading
            last = wpts[-1]
            inbound = _bearing(last["lat"], last["lon"], dst_lat, dst_lon)
        else:
            # No waypoints — use transition bearing if possible
            inbound = wind_from  # neutral fallback
        diff = abs(inbound - wind_from)
        diff = min(diff, 360 - diff)
        if diff < best_diff:
            best_diff = diff
            best_name = proc["name"]
    return best_name

STAR_TIE_NM = 10.0   # detours this close count as equal; the wind decides


def _pick_star_by_direction(icao: str, dst_lat: float, dst_lon: float,
                            from_lat: float, from_lon: float):
    """(STAR, transition) for an arrival coming from (from_lat, from_lon): of the
    open STARs serving the runways in use, the entry (first fix of a transition,
    or of the common route) that adds the least distance to the trip
    from -> entry -> airport. Near-ties go to the STAR that best fits the wind.
    Transition is None when the common route is the best entry."""
    procs = _usable_stars(icao)
    if not procs:
        return None, None
    direct = _haversine_nm(from_lat, from_lon, dst_lat, dst_lon)
    wind_from = _prevailing_wind(dst_lat, dst_lon)
    cands = []   # (detour nm, wind misfit deg, name, transition)
    for proc in procs:
        common = proc.get("waypoints", [])
        entries = [(tid, w[0]) for tid, w in (proc.get("transition_routes") or {}).items() if w]
        if common:
            entries.append((None, common[0]))
        if not entries:
            continue
        last = common[-1] if common else None
        if last:
            fit = abs(_bearing(last["lat"], last["lon"], dst_lat, dst_lon) - wind_from) % 360
            fit = min(fit, 360 - fit)
        else:
            fit = 180.0
        for tid, e in entries:
            detour = (_haversine_nm(from_lat, from_lon, e["lat"], e["lon"])
                      + _haversine_nm(e["lat"], e["lon"], dst_lat, dst_lon) - direct)
            cands.append((detour, fit, proc["name"], tid))
    if not cands:
        return _pick_star_for_wind(icao, dst_lat, dst_lon), None
    best = min(c[0] for c in cands)
    near = [c for c in cands if c[0] <= best + STAR_TIE_NM]
    c = min(near, key=lambda c: (c[1], c[0]))
    return c[2], c[3]


def _load_airports():
    with open(AIRPORTS_JSON, encoding="utf-8") as fh:
        data = json.load(fh)
    ifr = [tuple(a) for a in data["ifr"]]
    ga  = [tuple(a) for a in data["ga"]]
    # deduplicate within each list
    seen, ifr_out = set(), []
    for a in ifr:
        if a[0] not in seen:
            seen.add(a[0]); ifr_out.append(a)
    seen, ga_out = set(), []
    for a in ga:
        if a[0] not in seen:
            seen.add(a[0]); ga_out.append(a)
    return ifr_out, ga_out

IFR_AIRPORTS, GA_AIRPORTS = _load_airports()

# Canada's major airports (tools/airports-canada.json, built from OurAirports by
# tools/build-canada-airports.py): FAA data has no Canadian runways, so these
# are merged into the airport, runway, elevation and parallel-runway tables.
AIRPORTS_CANADA_JSON = os.path.join(os.path.dirname(__file__), "airports-canada.json")
# International destinations (tools/airports-intl.json, same builder, "intl"
# set): flown only to and from North American airports, up to INTL_MAX_NM.
AIRPORTS_INTL_JSON = os.path.join(os.path.dirname(__file__), "airports-intl.json")
_EXTRA_AIRPORTS = set()   # airports merged from these files (get generated procedures)

def _merge_extra_airports(path: str) -> int:
    try:
        with open(path, encoding="utf-8") as fh:
            extra = json.load(fh).get("airports", {})
    except (OSError, ValueError):
        return 0
    have = {a[0] for a in IFR_AIRPORTS}
    _EXTRA_AIRPORTS.update(extra)
    for icao, a in extra.items():
        if icao not in have:
            IFR_AIRPORTS.append((icao, a["lat"], a["lon"]))
        if a.get("runways"):
            RUNWAYS[icao] = a["runways"]
        if a.get("elev") is not None:
            AIRPORT_ELEV[icao] = a["elev"]
        if a.get("parallel_landing"):
            PARALLEL_LANDING_RWYS[icao] = tuple(a["parallel_landing"])
    return len(extra)

_n_canada = _merge_extra_airports(AIRPORTS_CANADA_JSON)
if _n_canada:
    print(f"[piaware-sim] {_n_canada} Canadian airports added from airports-canada.json")
_before_intl = set(_EXTRA_AIRPORTS)
_n_intl = _merge_extra_airports(AIRPORTS_INTL_JSON)
INTL_AIRPORTS = _EXTRA_AIRPORTS - _before_intl
if _n_intl:
    print(f"[piaware-sim] {_n_intl} international airports added from airports-intl.json: "
          + ", ".join(sorted(INTL_AIRPORTS)))


# ---------------------------------------------------------------------------
# Generated (simulated, NOT published) SIDs and STARs, for airports that have
# no procedure data (the Canadian airports: FAA CIFP has none for them).
# One STAR and one SID per compass quadrant. Names start with SIM and fix
# idents have 6 characters (AAAQnn), so they can never match a real fix
# (real idents are at most 5). Procedures carry "generated": True.
#   STAR SIMARR<Q>: entry fixes AAAQ01-03 at 80 nm (quadrant bearing -30/0/+30),
#                   then AAAQ04 at 40 nm and AAAQ05 at 25 nm on the bearing.
#   SID  SIMDEP<Q>: climb fix AAAD00 6 nm out on the departure course, then
#                   AAAQ11 at 20 nm and exit fixes AAAQ12-14 at 40 nm.
# ---------------------------------------------------------------------------
_QUADS = (("N", 0.0), ("E", 90.0), ("S", 180.0), ("W", 270.0))


def _dest_point(lat, lon, brg, nm):
    R = 3440.065
    d = nm / R
    p1, l1, b = math.radians(lat), math.radians(lon), math.radians(brg)
    p2 = math.asin(math.sin(p1) * math.cos(d) + math.cos(p1) * math.sin(d) * math.cos(b))
    l2 = l1 + math.atan2(math.sin(b) * math.sin(d) * math.cos(p1), math.cos(d) - math.sin(p1) * math.sin(p2))
    return round(math.degrees(p2), 5), round((math.degrees(l2) + 540) % 360 - 180, 5)


def _generate_procedures(icao: str, lat: float, lon: float):
    tag = icao[1:] if len(icao) == 4 else icao
    rw = _configured_landing_runways(icao)
    dep_crs = float(rw[0]["crs"]) if rw else 270.0
    def fix(ident, brg, nm):
        la, lo = _dest_point(lat, lon, brg, nm)
        return {"id": ident, "lat": la, "lon": lo}
    climb = fix(f"{tag}D00", dep_crs, 6.0)
    stars, sids = [], []
    for q, c in _QUADS:
        entries = [fix(f"{tag}{q}0{i + 1}", c + off, 80.0) for i, off in enumerate((-30.0, 0.0, 30.0))]
        common = [fix(f"{tag}{q}04", c, 40.0), fix(f"{tag}{q}05", c, 25.0)]
        stars.append({"name": f"SIMARR{q}", "generated": True,
                      "transitions": [e["id"] for e in entries], "trans_waypoints": entries,
                      "waypoints": common, "transition_routes": {e["id"]: [e] for e in entries}})
        exits = [fix(f"{tag}{q}1{i + 2}", c + off, 40.0) for i, off in enumerate((-30.0, 0.0, 30.0))]
        mid = fix(f"{tag}{q}11", c, 20.0)
        sids.append({"name": f"SIMDEP{q}", "generated": True,
                     "transitions": [e["id"] for e in exits], "trans_waypoints": exits,
                     "waypoints": [climb],
                     "transition_routes": {e["id"]: [mid, e] for e in exits}})
    return {"sids": sids, "stars": stars, "generated": True}


def _has_generated_procs(icao: str) -> bool:
    return bool(SIDS_STARS.get(icao, {}).get("generated"))


def _pick_generated_star(icao: str, from_lat: float, from_lon: float):
    """(STAR, entry fix) whose entry is nearest the point the flight comes from."""
    best = (None, None, float("inf"))
    for p in _usable_stars(icao):
        for tw in p.get("trans_waypoints", []):
            d = _haversine_nm(from_lat, from_lon, tw["lat"], tw["lon"])
            if d < best[2]:
                best = (p["name"], tw["id"], d)
    return best[0], best[1]



VFR_CRUISE_KT   = 110.0
VFR_MIN_NM      = 70
VFR_MAX_NM      = 160
VFR_CRUISE_ALT  = list(range(2500, 17501, 1000))
VFR_CLIMB_FPM   = 700
VFR_DESCENT_FPM = 500
VFR_TOD_NM      = 25

IFR_CRUISE_KT   = 450.0
IFR_MIN_NM      = 300
IFR_MAX_NM      = 3000
IFR_CRUISE_ALT  = [28000, 30000, 32000, 34000, 36000, 38000, 40000]
IFR_ALT_CEILING = 42000   # hard ceiling — ATC may never climb above this
IFR_CLIMB_FPM   = 2000
IFR_DESCENT_FPM = 1500
IFR_TOD_NM      = 120

def _vfr_altitude(minimum):
    altitude = max(500, math.ceil((minimum - 500) / 1000) * 1000 + 500)
    if altitude > 17500:
        raise ValueError(f"VFR minimum altitude {minimum:g} ft exceeds 17500 ft")
    return float(altitude)

def _ifr_altitude(minimum):
    return float(min(IFR_ALT_CEILING, math.ceil(minimum / 1000) * 1000))

def _short_route_target_alt(dep_lat, dep_lon, dst_lat, dst_lon):
    """Cruise altitude for IFR flights too short for a normal enroute level."""
    route_nm = _distance_nm(dep_lat, dep_lon, dst_lat, dst_lon)
    if route_nm <= 20:
        return 5000.0
    if route_nm <= 50:
        return 7000.0
    if route_nm <= IFR_TOD_NM:
        return 10000.0
    return None

AIRLINE_PREFIXES = [
    ("american airlines", "AAL"), ("delta air lines", "DAL"),
    ("united airlines", "UAL"),   ("southwest airlines", "SWA"),
    ("jetblue", "JBU"),           ("alaska airlines", "ASA"),
    ("spirit airlines", "NKS"),   ("frontier airlines", "FFT"),
    ("skywest", "SKW"),           ("republic airways", "RPA"),
    ("envoy air", "ENY"),         ("fedex", "FDX"),
    ("united parcel", "UPS"),     ("air canada", "ACA"),
    ("ryanair", "RYR"),           ("hawaiian airlines", "HAL"),
    ("sun country", "SUN"),       ("allegiant", "G4"),
    ("endeavor air", "EDV"),      ("westjet", "WJA"),
    ("philippine airlines", "PAL"), ("qantas", "QFA"),
    ("british airways", "BAW"),   ("lufthansa", "DLH"),
    ("air france", "AFR"),
    ("aer lingus", "EIN"),        ("emirates", "UAE"),
    ("japan airlines", "JAL"),    ("all nippon", "ANA"),
    ("singapore airlines", "SIA"),
]
# Operator names containing these are never airline fleets (e.g. "United Arab
# Emirates Air Force", "Emirates Flight Training Academy")
AIRLINE_OPERATOR_EXCLUDE = ("air force", "training", "academy", "navy", "army")

def _load_airline_networks() -> dict:
    try:
        with open(AIRLINE_NETWORKS_JSON, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}

_AIRLINE_NETWORKS_RAW = _load_airline_networks()

RESERVED_SQUAWKS = {"0000", "1200", "1202", "1255", "1277", "4000",
                    "7400", "7500", "7600", "7700", "7777"}
SIM_EMERGENCY_CODES = {"7500": "unlawful", "7600": "nordo", "7700": "general"}
SIM_EMERGENCY_INTERVAL = 3600.0
SIM_EMERGENCY_DURATION = 60.0
_assigned_squawks = set()

class SquawkAllocationError(ValueError):
    pass

def allocate_squawk():
    for _ in range(32):
        code = "".join(random.choice("01234567") for _ in range(4))
        if code not in RESERVED_SQUAWKS and code not in _assigned_squawks:
            _assigned_squawks.add(code)
            return code
    available = [f"{i:04o}" for i in range(0o10000)
                 if f"{i:04o}" not in RESERVED_SQUAWKS and f"{i:04o}" not in _assigned_squawks]
    if not available:
        raise SquawkAllocationError("no discrete squawk codes available")
    code = random.choice(available)
    _assigned_squawks.add(code)
    return code

def release_squawk(code):
    _assigned_squawks.discard(code)


def _bearing(lat1, lon1, lat2, lon2):
    lat1, lat2 = math.radians(lat1), math.radians(lat2)
    dlon = math.radians(lon2 - lon1)
    x = math.sin(dlon) * math.cos(lat2)
    y = math.cos(lat1) * math.sin(lat2) - math.sin(lat1) * math.cos(lat2) * math.cos(dlon)
    return math.degrees(math.atan2(x, y)) % 360


def _distance_nm(lat1, lon1, lat2, lon2):
    R = 3440.065
    lat1, lat2 = math.radians(lat1), math.radians(lat2)
    dlat = lat2 - lat1
    dlon = math.radians(lon2 - lon1)
    a = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
    return R * 2 * math.asin(math.sqrt(max(0.0, a)))


# Simulated SIDs/STARs (see _generate_procedures) for airports outside FAA
# coverage that have runway data but no procedures. Runs here because the
# runway helpers it uses need _bearing / _distance_nm.
_n_gen = 0
for _icao, _lat, _lon in [a for a in IFR_AIRPORTS if a[0] in RUNWAYS]:
    current = SIDS_STARS.setdefault(_icao, {})
    generated = _generate_procedures(_icao, float(_lat), float(_lon))
    changed = False
    if not current.get("sids"):
        current["sids"] = generated["sids"]
        changed = True
    if not current.get("stars"):
        current["stars"] = generated["stars"]
        changed = True
    if changed:
        _n_gen += 1
if _n_gen:
    print(f"[piaware-sim] generated simulated SIDs/STARs for {_n_gen} airports (not published procedures)")


# Precompute eligible airport pairs (within 1-hour VFR flying distance).
AIRPORT_PAIRS = [
    (dep, dst)
    for i, dep in enumerate(GA_AIRPORTS)
    for dst in GA_AIRPORTS[i + 1:]
    if VFR_MIN_NM <= _distance_nm(dep[1], dep[2], dst[1], dst[2]) <= VFR_MAX_NM
]
AIRPORT_PAIRS += [(b, a) for a, b in AIRPORT_PAIRS]

_NA_AIRPORTS = [a for a in IFR_AIRPORTS if a[0] not in INTL_AIRPORTS]
IFR_PAIRS = [
    (dep, dst)
    for i, dep in enumerate(_NA_AIRPORTS)
    for dst in _NA_AIRPORTS[i + 1:]
    if IFR_MIN_NM <= _distance_nm(dep[1], dep[2], dst[1], dst[2]) <= IFR_MAX_NM
]
# International: each destination to and from North American airports
# (K/C/P idents), great circle up to INTL_MAX_NM (Singapore-New York is ~8,300)
INTL_MAX_NM = 9000
INTL_PAIRS = [
    (na, ia)
    for ia in IFR_AIRPORTS if ia[0] in INTL_AIRPORTS
    for na in _NA_AIRPORTS if na[0][0] in "KCP"
    if IFR_MIN_NM <= _distance_nm(na[1], na[2], ia[1], ia[2]) <= INTL_MAX_NM
]
IFR_PAIRS += INTL_PAIRS
IFR_PAIRS += [(b, a) for a, b in IFR_PAIRS]


# ---------------------------------------------------------------------------
# North Atlantic Tracks (the day's Organised Track System), pulled from the
# FAA NMS portal at every start (load_nat_tracks) and cached in
# tools/nat-tracks.json for starts without network. Flights between North
# America and the European destinations fly the track that adds the least
# distance, if one is open in their direction, at one of its flight levels.
# ---------------------------------------------------------------------------
NAT_URL = "https://nms.aim.faa.gov/datanat/nat.json"
NAT_CACHE = os.path.join(os.path.dirname(__file__), "nat-tracks.json")
NAT_EUROPE = {"EIDW", "EGLL", "LFPG", "EDDM"}
NAT_MAX_DETOUR = 1.15        # use a track only if it adds at most 15% to the great circle
NAT_TRACKS = []              # [{"id", "points": [{id, lat, lon}] east->west, "east": [ft], "west": [ft]}]
NAT_INFO = {"source": None, "valid": None, "fetched": None}


def _nat_fix_table():
    """Named fix -> (lat, lon), from the route and procedure data."""
    table = {}
    for r in IFR_ROUTES.values():
        for w in r.get("waypoints", []):
            if "id" in w and "lat" in w:
                table.setdefault(w["id"], (w["lat"], w["lon"]))
    for procs in SIDS_STARS.values():
        for kind in ("sids", "stars"):
            for p in procs.get(kind, []):
                for w in list(p.get("waypoints", [])) + list(p.get("trans_waypoints", [])):
                    if "id" in w and "lat" in w:
                        table.setdefault(w["id"], (w["lat"], w["lon"]))
    return table


def _parse_nat(parts) -> list:
    """Tracks from the NAT message parts (the FAA JSON list)."""
    text = "\n".join(p.get("condition_message", "") for p in
                     sorted(parts, key=lambda p: (p.get("part_no") or 0)))
    fixes = None
    tracks, cur = [], None
    for line in (l.strip().rstrip("-") for l in text.replace("\r", "").split("\n")):
        m = re.match(r"^([A-Z]) ((?:\S+ ?)+)$", line)
        if m and "/" in m.group(2):
            pts = []
            for tok in m.group(2).split():
                c = re.fullmatch(r"(\d{2})(\d{2})?/(\d{2,3})", tok)
                if c:
                    pts.append({"id": tok, "lat": int(c.group(1)) + int(c.group(2) or 0) / 60.0,
                                "lon": -float(c.group(3))})
                elif re.fullmatch(r"[A-Z]{2,5}", tok):
                    if fixes is None:
                        fixes = _nat_fix_table()
                    if tok in fixes:   # named entry/exit fix we have coordinates for
                        pts.append({"id": tok, "lat": fixes[tok][0], "lon": fixes[tok][1]})
            cur = {"id": m.group(1), "points": pts, "east": [], "west": []}
            tracks.append(cur)
        elif cur and (line.startswith("EAST LVLS") or line.startswith("WEST LVLS")):
            lv = [int(x) * 100 for x in line.split()[2:] if x.isdigit()]
            cur["east" if line.startswith("EAST") else "west"] = lv
    return [t for t in tracks if len(t["points"]) >= 2]


def load_nat_tracks(fetch=True) -> int:
    """Pull the current tracks (or use the cache); returns how many."""
    parts, src = None, None
    if fetch:
        try:
            import urllib.request as _ur
            req = _ur.Request(NAT_URL, headers={"User-Agent": "piaware-simulator", "Accept": "application/json"})
            with _ur.urlopen(req, timeout=10) as r:
                parts = json.load(r)
            if not isinstance(parts, list) or not parts:
                raise ValueError("no track message in the response")
            with open(NAT_CACHE, "w", encoding="utf-8") as fh:
                json.dump({"fetched": round(_real_time.time()), "url": NAT_URL, "parts": parts}, fh)
            src, fetched = "FAA NMS", _real_time.time()
        except Exception as e:
            print(f"[piaware-sim] NAT tracks: fetch failed ({e}); trying the cache")
            parts = None
    if parts is None:
        try:
            with open(NAT_CACHE, encoding="utf-8") as fh:
                c = json.load(fh)
            parts, src, fetched = c.get("parts") or [], "cache", c.get("fetched")
        except (OSError, ValueError):
            print("[piaware-sim] NAT tracks: none available; transatlantic flights fly the great circle")
            NAT_TRACKS.clear()
            return 0
    NAT_TRACKS[:] = _parse_nat(parts)
    starts = [p.get("start_datetime") for p in parts if p.get("start_datetime")]
    ends = [p.get("end_datetime") for p in parts if p.get("end_datetime")]
    NAT_INFO.update(source=src, fetched=fetched,
                    valid=f"{min(starts)} to {max(ends)}" if starts and ends else None)
    desc = ", ".join(f"{t['id']}({'E' if t['east'] else ''}{'W' if t['west'] else ''})" for t in NAT_TRACKS)
    print(f"[piaware-sim] NAT tracks from {src}: {len(NAT_TRACKS)} ({desc}), valid {NAT_INFO['valid']}")
    return len(NAT_TRACKS)


def _pick_nat_track(dep, dst, key=None):
    """(track, points in flying order, flight levels in ft) for a flight
    between North America and NAT_EUROPE, or None for the great circle.
    With key (e.g. the aircraft hex) the pick among near-equal tracks is the
    same every call, so a preview, the route and its level agree."""
    if not NAT_TRACKS:
        return None
    if dep[0] in NAT_EUROPE and dst[0] not in INTL_AIRPORTS:
        way = "west"
    elif dst[0] in NAT_EUROPE and dep[0] not in INTL_AIRPORTS:
        way = "east"
    else:
        return None
    direct = _distance_nm(dep[1], dep[2], dst[1], dst[2])
    best = []
    for t in NAT_TRACKS:
        if not t[way]:
            continue
        pts = t["points"] if way == "west" else list(reversed(t["points"]))
        d = _distance_nm(dep[1], dep[2], pts[0]["lat"], pts[0]["lon"])
        d += sum(_distance_nm(a["lat"], a["lon"], b["lat"], b["lon"]) for a, b in zip(pts, pts[1:]))
        d += _distance_nm(pts[-1]["lat"], pts[-1]["lon"], dst[1], dst[2])
        if d <= direct * NAT_MAX_DETOUR:
            best.append((d, t, pts))
    if not best:
        return None
    lo = min(b[0] for b in best)
    near = sorted((b for b in best if b[0] <= lo * 1.03), key=lambda b: b[1]["id"])   # near-equal tracks
    if key is None:
        d, t, pts = random.choice(near)
    else:
        import zlib
        d, t, pts = near[zlib.crc32(str(key).encode()) % len(near)]
    return t, pts, t[way]


def _nat_ahead(dep, dst, lat, lon, key=None):
    """For an aircraft already en route at (lat, lon): (track, all points in
    flying order, the points still ahead, flight levels), or None if no track
    applies or it is already past the last track point."""
    if not NAT_TRACKS or not _pick_nat_track(dep, dst, key):
        return None
    way = "west" if dep[0] in NAT_EUROPE else "east"
    here = _distance_nm(lat, lon, dst[1], dst[2])
    # Score each open track from where the aircraft is now, not from departure
    best = []
    for t in NAT_TRACKS:
        if not t[way]:
            continue
        pts = t["points"] if way == "west" else list(reversed(t["points"]))
        ahead = [p for p in pts if _distance_nm(p["lat"], p["lon"], dst[1], dst[2]) < here - 5]
        if not ahead:
            continue
        d = _distance_nm(lat, lon, ahead[0]["lat"], ahead[0]["lon"])
        d += sum(_distance_nm(a["lat"], a["lon"], b["lat"], b["lon"]) for a, b in zip(ahead, ahead[1:]))
        d += _distance_nm(ahead[-1]["lat"], ahead[-1]["lon"], dst[1], dst[2])
        if d <= here * NAT_MAX_DETOUR:
            best.append((d, t, pts, ahead))
    if not best:
        return None
    lo = min(b[0] for b in best)
    near = sorted((b for b in best if b[0] <= lo + 20), key=lambda b: b[1]["id"])   # en route: only true ties
    if key is None:
        _, t, pts, ahead = random.choice(near)
    else:
        import zlib
        _, t, pts, ahead = near[zlib.crc32(str(key).encode()) % len(near)]
    levels = t[way]
    pts = [{"id": p["id"], "lat": round(p["lat"], 5), "lon": round(p["lon"], 5)} for p in pts]
    ahead = [{"id": p["id"], "lat": round(p["lat"], 5), "lon": round(p["lon"], 5)} for p in ahead]
    return t, pts, ahead, levels


# International flights fly filed US airways at the North American end: out of
# a US airport along the start of one of its filed routes, and into one along
# the end of a filed route to it. Each leg may add at most INTL_US_DETOUR to
# flying direct between the airport and the ocean part (track or great circle).
INTL_US_DETOUR = 1.08
_ROUTES_FROM, _ROUTES_TO = {}, {}


def _route_index():
    if _ROUTES_FROM or not IFR_ROUTES:
        return
    for k, r in IFR_ROUTES.items():
        a, _, b = k.partition(":")
        w = [{"id": p.get("id", "?"), "lat": round(p["lat"], 5), "lon": round(p["lon"], 5)}
             for p in r.get("waypoints", []) if "lat" in p]
        if w and a and b:
            _ROUTES_FROM.setdefault(a, []).append(w)
            _ROUTES_TO.setdefault(b, []).append(w)


def _path_nm(pts) -> float:
    return sum(_distance_nm(a[0], a[1], b[0], b[1]) for a, b in zip(pts, pts[1:]))


def _us_leg_out(dep, target) -> list:
    """Airway fixes out of dep (icao, lat, lon) toward target (lat, lon): the
    start of a route filed from dep, up to its fix nearest target. The route
    that gets furthest toward target within INTL_US_DETOUR wins. [] if none."""
    _route_index()
    direct = _distance_nm(dep[1], dep[2], target[0], target[1])
    best, best_key = [], None
    for w in _ROUTES_FROM.get(dep[0], []):
        i = min(range(len(w)), key=lambda k: _distance_nm(w[k]["lat"], w[k]["lon"], target[0], target[1]))
        pre = w[:i + 1]
        left = _distance_nm(pre[-1]["lat"], pre[-1]["lon"], target[0], target[1])
        if left > direct - 50:
            continue
        length = _path_nm([(dep[1], dep[2])] + [(p["lat"], p["lon"]) for p in pre] + [target])
        if length > direct * INTL_US_DETOUR:
            continue
        key = (round(left / 25), length)
        if best_key is None or key < best_key:
            best, best_key = pre, key
    return best


def _us_leg_in(source, dst) -> list:
    """Airway fixes into dst (icao, lat, lon) from source (lat, lon): the end of
    a route filed to dst, from its fix nearest source. [] if none."""
    _route_index()
    direct = _distance_nm(source[0], source[1], dst[1], dst[2])
    best, best_key = [], None
    for w in _ROUTES_TO.get(dst[0], []):
        i = min(range(len(w)), key=lambda k: _distance_nm(w[k]["lat"], w[k]["lon"], source[0], source[1]))
        suf = w[i:]
        gap = _distance_nm(source[0], source[1], suf[0]["lat"], suf[0]["lon"])
        if gap > direct - 50:
            continue
        length = _path_nm([source] + [(p["lat"], p["lon"]) for p in suf] + [(dst[1], dst[2])])
        if length > direct * INTL_US_DETOUR:
            continue
        key = (round(gap / 25), length)
        if best_key is None or key < best_key:
            best, best_key = suf, key
    return best


def _is_intl(dep_icao, dst_icao) -> bool:
    return dep_icao in INTL_AIRPORTS or dst_icao in INTL_AIRPORTS


def _intl_plan(dep, dst, ocean=None, track=None):
    """(waypoints, route string) for an international flight: US airways out of
    a North American departure, the ocean part (North Atlantic Track points, or
    nothing for a great circle), US airways into a North American destination."""
    ocean = ocean or []
    out = [] if dep[0] in INTL_AIRPORTS else _us_leg_out(
        dep, (ocean[0]["lat"], ocean[0]["lon"]) if ocean else (dst[1], dst[2]))
    src = ((ocean[-1]["lat"], ocean[-1]["lon"]) if ocean else
           (out[-1]["lat"], out[-1]["lon"]) if out else (dep[1], dep[2]))
    inn = [] if dst[0] in INTL_AIRPORTS else _us_leg_in(src, dst)
    parts = [dep[0]] + [w["id"] for w in out]
    parts += [w["id"] for w in ocean] + ([f"NAT{track}"] if ocean and track else [])
    parts += [w["id"] for w in inn] + [dst[0]]
    if len(parts) == 2:
        parts.insert(1, "DCT")
    return out + list(ocean) + inn, " ".join(parts)

# Build per-airline pair pools from airline-networks.json
def _build_airline_pair_pools(ifr_pairs: list, networks: dict) -> dict:
    pools = {}
    for prefix, net in networks.items():
        if isinstance(net, dict):
            ids = set(net.get("airports", []))
        else:
            continue
        filtered = [p for p in ifr_pairs if p[0][0] in ids and p[1][0] in ids]
        pools[prefix] = filtered if len(filtered) >= 5 else ifr_pairs
    return pools

AIRLINE_PAIR_POOLS = _build_airline_pair_pools(IFR_PAIRS, _AIRLINE_NETWORKS_RAW)

_CLIMB, _CRUISE, _DESCEND, _APPROACH, _LANDED = "climb", "cruise", "descend", "approach", "landed"

_GO_AROUND = "go_around"
# Go-around: runway heading until at least GA_MIN_AGL and GA_LEG_NM from the
# go-around point, then to the least-loaded outer fix >= GA_FIX_MIN_NM away.
GA_MIN_AGL    = 3000.0
GA_LEG_NM     = 5.0
GA_FIX_MIN_NM = 10.0
GA_GS         = 210.0
_FIX_LOAD = {}   # (airport, runway id, side) -> aircraft headed to that intercept fix

# Minimum time between IFR landings on one runway, enforced at touchdown.
# Settable at run time (POST /data/spacing) as seconds, or as nautical miles
# on final, converted to the time the follower takes to fly that distance on
# the approach speed profile (APPROACH_GS_FAR_KT beyond 3 nm, NEAR inside).
RUNWAY_SEP_S = 90.0         # default
RUNWAY_GA_S  = 30.0   # closer than this behind the last landing: go around;
                      # between this and the spacing: land and log a separation incident
APPROACH_GS_FAR_KT  = 200.0   # ILS maximum: speed on the localizer beyond 3 nm
APPROACH_GS_NEAR_KT = 160.0   # landing speed: inside 3 nm and on short final
ILS_MIN_KT          = 160.0   # ILS minimum: spacing never slows an aircraft on the localizer below this
# Settable at run time (POST /data/speeds); must keep landing <= ils_min <= ils_max
SPEED_LIMITS = {"ils_min_kt": (120.0, 250.0), "ils_max_kt": (140.0, 250.0), "landing_kt": (100.0, 200.0)}


def speeds_status() -> dict:
    return {"ils_min_kt": ILS_MIN_KT, "ils_max_kt": APPROACH_GS_FAR_KT, "landing_kt": APPROACH_GS_NEAR_KT,
            "limits": {k: list(v) for k, v in SPEED_LIMITS.items()},
            "notes": {"ils_max_kt": "speed on the localizer until 3 nm from the threshold",
                      "ils_min_kt": "slowest ATC may slow an aircraft on the localizer for spacing",
                      "landing_kt": "speed inside 3 nm, through touchdown"}}


def set_speeds(**kw) -> dict:
    """Change any of ils_min_kt, ils_max_kt, landing_kt. Raises ValueError, changing nothing,
    if a value is out of range or the result breaks landing <= ils_min <= ils_max."""
    global ILS_MIN_KT, APPROACH_GS_FAR_KT, APPROACH_GS_NEAR_KT
    new = {"ils_min_kt": ILS_MIN_KT, "ils_max_kt": APPROACH_GS_FAR_KT, "landing_kt": APPROACH_GS_NEAR_KT}
    for k, v in kw.items():
        if v is None:
            continue
        if k not in SPEED_LIMITS:
            raise ValueError(f"unknown speed '{k}' (use ils_min_kt, ils_max_kt, landing_kt)")
        try:
            v = float(v)
        except (TypeError, ValueError):
            raise ValueError(f"{k} must be a number")
        lo, hi = SPEED_LIMITS[k]
        if not (lo <= v <= hi):
            raise ValueError(f"{k} must be between {lo:g} and {hi:g} kt")
        new[k] = v
    if not (new["landing_kt"] <= new["ils_min_kt"] <= new["ils_max_kt"]):
        raise ValueError(f"need landing ({new['landing_kt']:g}) <= ILS min ({new['ils_min_kt']:g}) "
                         f"<= ILS max ({new['ils_max_kt']:g}) kt")
    ILS_MIN_KT, APPROACH_GS_FAR_KT, APPROACH_GS_NEAR_KT = new["ils_min_kt"], new["ils_max_kt"], new["landing_kt"]
    # Spacing set in miles depends on the approach speeds: recompute its seconds
    if _SPACING["mode"] == "nm":
        _SPACING["sep_s"] = round(_nm_to_sep_s(_SPACING["value"]), 1)
    return speeds_status()
SPACING_LIMITS = {"seconds": (30.0, 600.0), "nm": (1.5, 15.0)}
_SPACING = {"mode": "seconds", "value": RUNWAY_SEP_S, "sep_s": RUNWAY_SEP_S}
_RUNWAY_LAST_LANDING = {}   # airport -> time of last IFR touchdown


def _nm_to_sep_s(nm: float) -> float:
    """Seconds an arrival takes to fly its last `nm` miles of final."""
    near = min(nm, 3.0)
    far = max(nm - 3.0, 0.0)
    return near / APPROACH_GS_NEAR_KT * 3600.0 + far / APPROACH_GS_FAR_KT * 3600.0


def _sep_s() -> float:
    """Landing spacing in force, in seconds."""
    return _SPACING["sep_s"]


def _ga_s() -> float:
    """Go around if closer than this behind the last landing on the runway."""
    return min(RUNWAY_GA_S, _sep_s() * 0.5)


def set_spacing(mode: str, value) -> dict:
    """Set landing spacing: mode 'seconds' or 'nm'. Raises ValueError if out of range."""
    mode = str(mode or "").lower()
    if mode in ("s", "sec", "secs", "second"):
        mode = "seconds"
    if mode in ("mi", "miles", "nmi"):
        mode = "nm"
    if mode not in SPACING_LIMITS:
        raise ValueError("mode must be 'seconds' or 'nm'")
    try:
        v = float(value)
    except (TypeError, ValueError):
        raise ValueError("value must be a number")
    lo, hi = SPACING_LIMITS[mode]
    if not (lo <= v <= hi):
        raise ValueError(f"{mode} spacing must be between {lo:g} and {hi:g}")
    sep = v if mode == "seconds" else _nm_to_sep_s(v)
    _SPACING.update({"mode": mode, "value": v, "sep_s": round(sep, 1)})
    return spacing_status()


def spacing_status() -> dict:
    sep = _sep_s()
    return {"mode": _SPACING["mode"], "value": _SPACING["value"], "sep_s": sep,
            "go_around_below_s": round(_ga_s(), 1),
            "nm_equivalent": round(min(sep, 3.0 / APPROACH_GS_NEAR_KT * 3600.0) * APPROACH_GS_NEAR_KT / 3600.0
                                   + max(sep - 3.0 / APPROACH_GS_NEAR_KT * 3600.0, 0.0) * APPROACH_GS_FAR_KT / 3600.0, 2),
            "landings_per_hr_per_runway": round(3600.0 / sep, 1),
            "approach_speeds_kt": {"beyond_3nm": APPROACH_GS_FAR_KT, "inside_3nm": APPROACH_GS_NEAR_KT},
            "limits": {k: list(v) for k, v in SPACING_LIMITS.items()}}


def load_fleet():
    """Return (ga_fleet, airline_fleet) tuples from the OpenSky cache."""
    try:
        with open(CACHE_PATH, encoding="utf-8") as fh:
            data = json.load(fh)["aircraft"]
    except (OSError, ValueError, KeyError):
        print("[piaware-sim] OpenSky cache not found; using built-in GA fleet")
        return [(h, t) for h, t in FALLBACK_GA], []

    ga_pool, airline_pool = [], []
    items = list(data.items())
    random.shuffle(items)
    for icao24, ac in items:
        reg = ac.get("registration") or ""
        typecode = ac.get("typecode") or ""
        operator = (ac.get("operator") or "").lower()
        prefix = None if any(x in operator for x in AIRLINE_OPERATOR_EXCLUDE) else \
            next((p for frag, p in AIRLINE_PREFIXES if frag in operator), None)
        if prefix and typecode and len(airline_pool) < 5000:
            airline_pool.append((icao24, prefix, False))
        elif reg.startswith("N") and typecode and typecode[0] in ("C", "P", "B") and len(ga_pool) < 5000:
            ga_pool.append((icao24, reg))

    if not ga_pool:
        ga_pool = [(h, t) for h, t in FALLBACK_GA]
    print(f"[piaware-sim] fleet loaded: {len(ga_pool)} GA, {len(airline_pool)} airline aircraft")
    return ga_pool, airline_pool


class VFRFlight:
    """A VFR GA aircraft that departs an airport, cruises at VFR altitude,
    lands at the destination, and disappears on touchdown."""

    def __init__(self, hexid, tail, center_lat, center_lon):
        self.hex = hexid
        self.flight = tail        # GA flies tail number, no callsign
        self.squawk = "1200"
        self.emergency = "none"
        self.normal_squawk = None
        self.emergency_left = 0.0
        self.category = "A1"
        self.messages = random.randint(10, 100)
        self.center_lat, self.center_lon = center_lat, center_lon

        if not AIRPORT_PAIRS:
            raise RuntimeError("No airport pairs within VFR range — add more airports")

        dep, dst = random.choice(AIRPORT_PAIRS)
        self.dep_name = dep[0]
        self.dst_name = dst[0]
        self.dep_lat, self.dep_lon = dep[1], dep[2]
        self.dst_lat, self.dst_lon = dst[1], dst[2]

        # Start at departure airport with small position jitter.
        self.lat = self.dep_lat + random.uniform(-0.005, 0.005)
        self.lon = self.dep_lon + random.uniform(-0.005, 0.005)
        self.alt = 0.0
        base_alt = float(random.choice(VFR_CRUISE_ALT))
        self.target_alt = _vfr_altitude(max(base_alt, msa_for(self.dep_lat, self.dep_lon),
                                            msa_for(self.dst_lat, self.dst_lon)))
        self.gs = random.uniform(95.0, 125.0)
        self.track = _bearing(self.dep_lat, self.dep_lon, self.dst_lat, self.dst_lon)
        self.baro_rate = VFR_CLIMB_FPM
        self.phase = _CLIMB
        self.ifr_transition_fraction = (random.uniform(0.15, 0.30)
                                        if SIDS_STARS.get(self.dst_name, {}).get("stars")
                                        and random.random() < 0.20 else None)
        self.direct_runway = None

    def step(self, dt):
        if self.direct_runway:
            if _rwy_closed(self.dst_name, self.direct_runway["id"]):
                runway = _assign_landing_runway(self)
                if runway is None:
                    self.baro_rate = 0
                    return
                self.direct_runway = runway
            rwy = self.direct_runway
            dist = _distance_nm(self.lat, self.lon, rwy["lat"], rwy["lon"])
            self.track = _bearing(self.lat, self.lon, rwy["lat"], rwy["lon"])
            travel = self.gs * dt / 3600.0
            elev = AIRPORT_ELEV.get(self.dst_name, 0)
            if dist <= travel:
                self.lat, self.lon = rwy["lat"], rwy["lon"]
                self.alt = float(elev)
                self.baro_rate = 0
                self.phase = _LANDED
                return
            self.baro_rate = -max(0.0, self.alt - elev) * self.gs / max(dist * 60.0, 0.01)
            self.alt = max(float(elev), self.alt + self.baro_rate * dt / 60.0)
            self.lat += (travel / 60.0) * math.cos(math.radians(self.track))
            self.lon += (travel / 60.0) * math.sin(math.radians(self.track)) / max(
                0.2, math.cos(math.radians(self.lat)))
            self.messages += random.randint(1, 3)
            return
        dist_to_dst = _distance_nm(self.lat, self.lon, self.dst_lat, self.dst_lon)

        if self.phase == _CLIMB:
            self.baro_rate = VFR_CLIMB_FPM
            self.alt = min(self.alt + VFR_CLIMB_FPM * dt / 60.0, self.target_alt)
            if self.alt >= self.target_alt:
                self.baro_rate = 0
                self.phase = _CRUISE

        elif self.phase == _CRUISE:
            # Enforce terrain clearance en-route
            local_msa = msa_for(self.lat, self.lon)
            if local_msa > self.target_alt:
                self.target_alt = _vfr_altitude(local_msa)
                self.phase = _CLIMB
            else:
                self.baro_rate = 0
                if dist_to_dst <= VFR_TOD_NM:
                    self.phase = _DESCEND

        elif self.phase == _DESCEND:
            self.baro_rate = -VFR_DESCENT_FPM
            self.alt = max(0.0, self.alt - VFR_DESCENT_FPM * dt / 60.0)
            if self.alt <= 0.0:
                self.phase = _LANDED
                dist_to_dst_vfr = _distance_nm(self.lat, self.lon, self.dst_lat, self.dst_lon)
                if dist_to_dst_vfr > 2.0:
                    ts = time.strftime('%H:%M:%S')
                    print(f"[INCIDENT {ts}] {self.flight.strip()} {self.dep_name}->{self.dst_name} "
                          f"landed {dist_to_dst_vfr:.1f}nm from airport (VFR)")
                    _log_incident("off_airport_landing", self,
                                  dist_from_airport_nm=round(dist_to_dst_vfr, 1))
                return

        # Steer continuously toward destination.
        self.track = _bearing(self.lat, self.lon, self.dst_lat, self.dst_lon)

        # Slow down on short final.
        gs = self.gs * (0.7 + 0.3 * min(1.0, dist_to_dst / 10.0)) if self.phase == _DESCEND else self.gs

        nm = gs * dt / 3600.0
        self.lat += (nm / 60.0) * math.cos(math.radians(self.track))
        self.lon += (nm / 60.0) * math.sin(math.radians(self.track)) / max(
            0.2, math.cos(math.radians(self.lat)))
        self.messages += random.randint(1, 3)

    @property
    def landed(self):
        return self.phase == _LANDED

    def distance_nm(self):
        dlat = (self.lat - self.center_lat) * 60.0
        dlon = (self.lon - self.center_lon) * 60.0 * math.cos(math.radians(self.center_lat))
        return math.hypot(dlat, dlon)

    def to_state(self):
        return {
            "type": "VFR", "hex": self.hex, "flight": self.flight,
            "squawk": self.squawk, "emergency": self.emergency,
            "category": self.category, "messages": self.messages,
            "center_lat": self.center_lat, "center_lon": self.center_lon,
            "dep_name": self.dep_name, "dst_name": self.dst_name,
            "dep_lat": self.dep_lat, "dep_lon": self.dep_lon,
            "dst_lat": self.dst_lat, "dst_lon": self.dst_lon,
            "lat": self.lat, "lon": self.lon, "alt": self.alt,
            "target_alt": self.target_alt, "gs": self.gs,
            "track": self.track, "baro_rate": self.baro_rate, "phase": self.phase,
            "ifr_transition_fraction": self.ifr_transition_fraction,
            "direct_runway": self.direct_runway,
        }

    @classmethod
    def from_state(cls, d):
        obj = object.__new__(cls)
        obj.hex = d["hex"]; obj.flight = d["flight"]
        obj.squawk = d["squawk"]; obj.emergency = d.get("emergency", "none")
        obj.normal_squawk = None; obj.emergency_left = 0.0
        obj.category = d.get("category", "A1"); obj.messages = d["messages"]
        obj.center_lat = d["center_lat"]; obj.center_lon = d["center_lon"]
        obj.dep_name = d["dep_name"]; obj.dst_name = d["dst_name"]
        obj.dep_lat = d["dep_lat"]; obj.dep_lon = d["dep_lon"]
        obj.dst_lat = d["dst_lat"]; obj.dst_lon = d["dst_lon"]
        obj.lat = d["lat"]; obj.lon = d["lon"]; obj.alt = d["alt"]
        obj.target_alt = _vfr_altitude(min(d["target_alt"], 17500)); obj.gs = d["gs"]
        obj.track = d["track"]; obj.baro_rate = d["baro_rate"]; obj.phase = d["phase"]
        obj.ifr_transition_fraction = d.get("ifr_transition_fraction")
        obj.direct_runway = d.get("direct_runway")
        return obj

    def flightplan_json(self):
        call = self.flight.strip()
        # MSA along the route: highest of dep, dst, and current position
        msa = max(msa_for(self.dep_lat, self.dep_lon),
                  msa_for(self.dst_lat, self.dst_lon),
                  msa_for(self.lat, self.lon))
        msa_str = f"{int(msa):,}"
        return {
            "hex": self.hex,
            "flight": call,
            "type": "VFR",
            "dep": self.dep_name,
            "dst": self.dst_name,
            "dep_lat": self.dep_lat,
            "dep_lon": self.dep_lon,
            "dst_lat": self.dst_lat,
            "dst_lon": self.dst_lon,
            "phase": self.phase,
            "target_alt": int(self.target_alt),
            "squawk": self.squawk,
            "route": (f"{self.dep_name} DCT RWY {self.direct_runway['id']}"
                      if self.direct_runway else f"{self.dep_name} DCT {self.dst_name}"),
            "waypoints": [],
            "msa_ft": int(msa),
            "msa": msa_str,
            "clearance": (
                f"{call}, squawk 1200, VFR to {self.dst_name}. "
                f"MSA en-route {msa_str} ft. Altitude at pilot's discretion. "
                f"Frequency change approved."
            ),
        }

    def to_json(self):
        dist = max(1.0, self.distance_nm())
        slant = math.hypot(dist, max(0.0, self.alt) / 6076.0)
        rssi = max(-34.5, min(-2.5, -3.0 - 22.0 * math.log10(max(1.0, slant))
                              + random.uniform(-1.5, 1.5)))
        return {
            "hex": self.hex,
            "flight": f"{self.flight:<8}",
            "alt_baro": int(round(max(0.0, self.alt) / 25.0) * 25),
            "alt_geom": int(round(max(0.0, self.alt) / 25.0) * 25) + 50,
            "gs": round(self.gs + random.uniform(-2, 2), 1),
            "track": round(self.track, 1),
            "baro_rate": int(self.baro_rate),
            "squawk": self.squawk,
            "emergency": self.emergency,
            "category": self.category,
            "lat": round(self.lat, 6),
            "lon": round(self.lon, 6),
            "nic": 8,
            "rc": 186,
            "seen_pos": round(random.uniform(0.0, 1.5), 1),
            "version": 2,
            "nac_p": 9,
            "nac_v": 1,
            "sil": 3,
            "sil_type": "perhour",
            "mlat": [],
            "tisb": [],
            "messages": self.messages,
            "seen": round(random.uniform(0.0, 0.8), 1),
            "rssi": round(rssi, 1),
        }


class IFRFlight:
    """An IFR airliner: departs an airport, climbs to FL, cruises, lands. Squawk released on touchdown."""

    def __init__(self, hexid, prefix, center_lat, center_lon, pair_pool=None):
        self.hex = hexid
        self.flight = f"{prefix}{random.randint(100, 4999)}"
        self.squawk = allocate_squawk()
        self.emergency = "none"
        self.normal_squawk = None
        self.emergency_left = 0.0
        self._sid_squawk_changed = False
        self._star_squawk_changed = False
        self._from_vfr = False
        self._vfr_cancel_decided = False
        self._vfr_cancel_pending = False
        self.category = random.choice(["A3", "A3", "A4", "A5"])
        self.messages = random.randint(50, 300)
        self.center_lat, self.center_lon = center_lat, center_lon

        pool = pair_pool if pair_pool else IFR_PAIRS
        dep, dst = random.choice(pool)
        self.dep_name = dep[0]
        self.dst_name = dst[0]
        self.dep_lat, self.dep_lon = dep[1], dep[2]
        self.dst_lat, self.dst_lon = dst[1], dst[2]

        self.lat = self.dep_lat + random.uniform(-0.01, 0.01)
        self.lon = self.dep_lon + random.uniform(-0.01, 0.01)
        self.alt = 0.0
        short_alt = _short_route_target_alt(self.dep_lat, self.dep_lon,
                                            self.dst_lat, self.dst_lon)
        self.target_alt = short_alt if short_alt is not None else float(random.choice(IFR_CRUISE_ALT))
        short_local_route = short_alt is not None
        self.gs = random.uniform(420.0, 490.0)
        self.baro_rate = IFR_CLIMB_FPM
        self.phase = _CLIMB

        # Load airway waypoints for this pair; fall back to direct if none.
        rdata = IFR_ROUTES.get(f"{self.dep_name}:{self.dst_name}", {})
        raw_wpts = [] if short_local_route else rdata.get("waypoints", [])
        # Transatlantic: fly a North Atlantic Track at one of its levels
        self.nat_track, self.nat_wpts = None, None
        nat = _pick_nat_track(dep, dst) if not raw_wpts else None
        if nat:
            t, pts, levels = nat
            self.nat_track = t["id"]
            self.nat_wpts = [{"id": p["id"], "lat": round(p["lat"], 5), "lon": round(p["lon"], 5)} for p in pts]
            raw_wpts = self.nat_wpts
            self.target_alt = float(random.choice(levels))
        # International: US airways and a standard departure / arrival at the
        # North American end, around the ocean part
        self.intl_wpts = self.intl_route = None
        if not rdata.get("waypoints") and _is_intl(self.dep_name, self.dst_name):
            full, self.intl_route = _intl_plan(dep, dst, self.nat_wpts, self.nat_track)
            if full:
                self.intl_wpts = raw_wpts = full
        self.waypoints = [(w["lat"], w["lon"]) for w in raw_wpts if "lat" in w]
        self.wpt_idx = 0   # index into self.waypoints

        # Pick SID from route overlap; fall back to nearest transition from first enroute fix.
        # Pick STAR by prevailing wind at destination.
        wpt_ids = [w["id"] for w in raw_wpts if "id" in w]
        first_wpt = next((w for w in raw_wpts if "lat" in w), None)
        ref_lat = first_wpt["lat"] if first_wpt else self.dst_lat
        ref_lon = first_wpt["lon"] if first_wpt else self.dst_lon
        if short_local_route:
            self.sid, self.sid_trans = None, None
            self.star, self.star_trans = None, None
        else:
            self.sid, self.sid_trans = _pick_procedure(self.dep_name, wpt_ids[:3], "sids",
                                                        ref_lat=ref_lat, ref_lon=ref_lon)
        if not short_local_route:
            # STAR and transition by the direction the flight arrives from: the
            # last enroute fix (or the departure airport when there is no route)
            last = self.waypoints[-1] if self.waypoints else (self.dep_lat, self.dep_lon)
            self.star, self.star_trans = _pick_star_by_direction(self.dst_name, self.dst_lat, self.dst_lon,
                                                                 last[0], last[1])
            if _has_generated_procs(self.dst_name):
                # Simulated STARs: the one whose entry faces where the flight comes from
                last = self.waypoints[-1] if self.waypoints else (self.dep_lat, self.dep_lon)
                self.star, self.star_trans = _pick_generated_star(self.dst_name, last[0], last[1])

        # Append full STAR (transition + common + runway transition) waypoints.
        full_star_wpts = [] if short_local_route else _star_waypoints_full(
            self.dst_name, self.star,
            getattr(self, 'star_trans', None),
            self.dst_lat, self.dst_lon)
        star_wpts = [(w['lat'], w['lon']) for w in full_star_wpts]
        if star_wpts:
            self.star_entry_lat = star_wpts[0][0]
            self.star_entry_lon = star_wpts[0][1]
            before = len(self.waypoints)
            star_entry_dist = _distance_nm(star_wpts[0][0], star_wpts[0][1],
                                           self.dst_lat, self.dst_lon)
            self.waypoints = [
                w for w in self.waypoints
                if _distance_nm(w[0], w[1], self.dst_lat, self.dst_lon) > star_entry_dist
            ]
            trimmed = before - len(self.waypoints)
            if trimmed:
                ts = time.strftime('%H:%M:%S')
                print(f'[FPL {ts}] {self.flight.strip()} {self.dep_name}->{self.dst_name}: '
                      f'trimmed {trimmed} overshoot fix(es) before {self.star} entry '
                      f'({star_entry_dist:.0f}nm from {self.dst_name})')
            self.waypoints.extend(star_wpts)

        # Remove enroute waypoints behind departure position (keep STAR fixes).
        if self.waypoints:
            dep_to_dst = _distance_nm(self.dep_lat, self.dep_lon, self.dst_lat, self.dst_lon)
            before = len(self.waypoints)
            self.waypoints = [
                w for w in self.waypoints
                if _distance_nm(w[0], w[1], self.dst_lat, self.dst_lon) < dep_to_dst
            ]
            dropped = before - len(self.waypoints)
            if dropped:
                ts = time.strftime('%H:%M:%S')
                print(f'[FPL {ts}] {self.flight.strip()} {self.dep_name}->{self.dst_name}: '
                      f'dropped {dropped} backwards fix(es) beyond dep distance '
                      f'({dep_to_dst:.0f}nm)')

        # Prepend SID waypoints (after backwards filter since they're near departure).
        if not short_local_route:
            sid_full = _sid_waypoints_full(self.dep_name, self.sid,
                                           getattr(self, 'sid_trans', None))
            if sid_full:
                self.waypoints = [(w['lat'], w['lon']) for w in sid_full] + self.waypoints

        self.dep_time = time.time()   # Unix timestamp when flight departed

        # Initial track toward first waypoint (or destination directly).
        first = self.waypoints[0] if self.waypoints else (self.dst_lat, self.dst_lon)
        self.track = _bearing(self.lat, self.lon, first[0], first[1])
        self.rwy = None   # picked ILS runway (set when transitioning to _APPROACH)
        self.dep_rwy = None      # departure runway id (set by take_off_from)
        self._dep_crs = None     # runway heading flown until 1000 ft AGL
        self._on_centerline = False
        self._prev_desired = None
        self._fp_cache = None
        self._fp_cache_key = None

    def adopt_intl_plan(self) -> bool:
        """An international flight saved without US airway legs (before they
        existed) gets the part of the airway plan still ahead of it."""
        if (getattr(self, "intl_route", None) or getattr(self, "divert", None)
                or IFR_ROUTES.get(f"{self.dep_name}:{self.dst_name}")
                or not _is_intl(self.dep_name, self.dst_name)):
            return False
        dep, dst = (self.dep_name, self.dep_lat, self.dep_lon), (self.dst_name, self.dst_lat, self.dst_lon)
        full, rstr = _intl_plan(dep, dst, getattr(self, "nat_wpts", None), getattr(self, "nat_track", None))
        if not full:
            return False
        here = _distance_nm(self.lat, self.lon, self.dst_lat, self.dst_lon)
        to_dst = _bearing(self.lat, self.lon, self.dst_lat, self.dst_lon)
        ahead = [(p["lat"], p["lon"]) for p in full
                 if _distance_nm(p["lat"], p["lon"], self.dst_lat, self.dst_lon) < here - 5]
        while ahead and abs((_bearing(self.lat, self.lon, *ahead[0]) - to_dst + 540) % 360 - 180) > 100:
            ahead.pop(0)
        self.intl_wpts, self.intl_route = full, rstr
        self.waypoints, self.wpt_idx = ahead, 0
        self._fp_cache = self._fp_cache_key = None
        return True

    def repair_flightplan(self):
        """Re-apply STAR and waypoint sanity fixes to a flight loaded from state."""
        short_local_route = _distance_nm(self.dep_lat, self.dep_lon,
                                         self.dst_lat, self.dst_lon) <= IFR_TOD_NM
        # Take the old STAR's fixes out of the route, then re-pick the STAR and
        # transition by the direction the flight now comes from
        old_sw = _star_waypoints_full(self.dst_name, getattr(self, "star", None),
                                      getattr(self, "star_trans", None),
                                      self.dst_lat, self.dst_lon) if getattr(self, "star", None) else []
        old_pts = {(round(w["lat"], 5), round(w["lon"], 5)) for w in old_sw}
        if old_pts:
            ahead = self.waypoints[self.wpt_idx:]
            kept = [w for w in ahead if (round(w[0], 5), round(w[1], 5)) not in old_pts]
            if len(kept) != len(ahead):
                self.waypoints = self.waypoints[:self.wpt_idx] + kept
        enroute = self.waypoints[self.wpt_idx:]
        frm = enroute[-1] if enroute else (self.lat, self.lon)
        new_star, self.star_trans = _pick_star_by_direction(self.dst_name, self.dst_lat, self.dst_lon,
                                                            frm[0], frm[1])
        if _has_generated_procs(self.dst_name):
            names = {p["name"] for p in SIDS_STARS[self.dst_name].get("stars", [])}
            if getattr(self, "star", None) in names and getattr(self, "star_trans", None):
                new_star = self.star
            else:
                new_star, self.star_trans = _pick_generated_star(self.dst_name, self.lat, self.lon)
        dv = getattr(self, "divert", None)
        if dv and dv.get("star"):
            # Keep the STAR and entry chosen by the divert command
            new_star, self.star_trans = dv["star"], dv.get("transition")
        full_sw = _star_waypoints_full(self.dst_name, new_star,
                                       getattr(self, 'star_trans', None),
                                       self.dst_lat, self.dst_lon) if new_star else []
        star_wpts = [(w['lat'], w['lon']) for w in full_sw]

        # Remaining waypoints from current position onward
        remaining = self.waypoints[self.wpt_idx:]

        if star_wpts:
            self.star_entry_lat = star_wpts[0][0]
            self.star_entry_lon = star_wpts[0][1]
            star_entry_dist = _distance_nm(star_wpts[0][0], star_wpts[0][1],
                                           self.dst_lat, self.dst_lon)
            before = len(remaining)
            remaining = [
                w for w in remaining
                if _distance_nm(w[0], w[1], self.dst_lat, self.dst_lon) > star_entry_dist
            ]
            trimmed = before - len(remaining)
            remaining.extend(star_wpts)
            self.star = new_star
        else:
            trimmed = 0

        dep_to_dst = _distance_nm(self.dep_lat, self.dep_lon, self.dst_lat, self.dst_lon)
        short_alt = _short_route_target_alt(self.dep_lat, self.dep_lon,
                                            self.dst_lat, self.dst_lon)
        if short_alt is not None:
            self.target_alt = min(float(getattr(self, "target_alt", short_alt)), short_alt)
        before2 = len(remaining)
        remaining = [
            w for w in remaining
            if _distance_nm(w[0], w[1], self.dst_lat, self.dst_lon) < dep_to_dst
        ]
        dropped = before2 - len(remaining)

        if trimmed or dropped:
            ts = time.strftime("%H:%M:%S")
            parts = []
            if trimmed:
                parts.append(f"trimmed {trimmed} overshoot fix(es) before {self.star}")
            if dropped:
                parts.append(f"dropped {dropped} backwards fix(es)")
            print(f"[FPL-FIX {ts}] {self.flight.strip()} {self.dep_name}->{self.dst_name}: "
                  + "; ".join(parts))

        self.waypoints = remaining
        self.wpt_idx = 0

    # ------------------------------------------------------------------
    # Steering target: current waypoint, advancing on capture, then dst.
    # ------------------------------------------------------------------
    def _current_target(self):
        while self.wpt_idx < len(self.waypoints):
            wlat, wlon = self.waypoints[self.wpt_idx]
            dist = _distance_nm(self.lat, self.lon, wlat, wlon)
            capture = 3.0 if _distance_nm(self.lat, self.lon, self.dst_lat, self.dst_lon) < 80 else 10.0
            if dist < capture:
                self.wpt_idx += 1
                continue
            if self._from_vfr and not self._vfr_cancel_decided and self.wpt_idx == 0:
                return wlat, wlon, dist
            # Skip a fix that lies well back up the route: much farther from
            # the destination than the aircraft already is (a stale index
            # from an older saved state can point at one 1000+ nm behind).
            d_ac_dst = _distance_nm(self.lat, self.lon, self.dst_lat, self.dst_lon)
            d_w_dst = _distance_nm(wlat, wlon, self.dst_lat, self.dst_lon)
            if d_w_dst > d_ac_dst + 100.0 and d_w_dst > 1.5 * d_ac_dst:
                self.wpt_idx += 1
                continue
            # Skip waypoints that are genuinely behind: >150° off nose AND
            # already closer to departure than the aircraft is (truly past).
            brg = _bearing(self.lat, self.lon, wlat, wlon)
            angle_off = abs((brg - self.track + 540) % 360 - 180)
            if angle_off > 150:
                d_wpt_dep = _distance_nm(wlat, wlon, self.dep_lat, self.dep_lon)
                d_ac_dep  = _distance_nm(self.lat, self.lon, self.dep_lat, self.dep_lon)
                if d_wpt_dep < d_ac_dep:
                    self.wpt_idx += 1
                    continue
            return wlat, wlon, dist
        # All waypoints passed — steer for destination.
        dist = _distance_nm(self.lat, self.lon, self.dst_lat, self.dst_lon)
        return self.dst_lat, self.dst_lon, dist

    def take_off_from(self, rwy):
        """Start the takeoff roll at the runway threshold, on runway heading."""
        elev = AIRPORT_ELEV.get(self.dep_name, 0)
        self.dep_rwy = rwy["id"]
        self._dep_crs = float(rwy.get("crs", rwy["hdg"]))
        self.lat, self.lon = rwy["lat"], rwy["lon"]
        self.alt = float(elev)
        self.track = self._dep_crs
        self.phase = _CLIMB
        self.baro_rate = IFR_CLIMB_FPM
        self._current_gs = 150.0          # rotate speed; accelerates from here
        self._effective_gs = 150.0
        self.dep_time = time.time()
        # Manually inserted flights can contain the SID and STAR as two separate
        # route blocks. Normalize the index at takeoff so it never starts on a
        # distant procedure fix that is behind the runway or is already farther
        # from the destination than the departure point.
        if getattr(self, "_procedure_selection_explicit", False) and self.waypoints:
            normalized = []
            dep_to_dst = _distance_nm(self.dep_lat, self.dep_lon,
                                      self.dst_lat, self.dst_lon)
            route_brg = _bearing(self.dep_lat, self.dep_lon,
                                 self.dst_lat, self.dst_lon)
            for w in self.waypoints:
                lat, lon = (w[0], w[1]) if isinstance(w, (list, tuple)) else (w["lat"], w["lon"])
                d_to_dst = _distance_nm(lat, lon, self.dst_lat, self.dst_lon)
                brg_from_dep = _bearing(self.dep_lat, self.dep_lon, lat, lon)
                angle_from_route = abs((brg_from_dep - route_brg + 540) % 360 - 180)
                if d_to_dst > dep_to_dst + 100.0:
                    continue
                if angle_from_route <= 145.0:
                    normalized.append((lat, lon))
            if normalized:
                self.waypoints = normalized
                self.wpt_idx = 0
                first = self.waypoints[0]
                self.track = _bearing(self.lat, self.lon, first[0], first[1])

    def _claim_runway(self):
        """Touchdown check against the last landing on this runway:
          >= spacing (_sep_s)      land normally
          _ga_s .. spacing         land, but log a loss-of-separation incident
          < _ga_s                  go around (runway still occupied)
        Returns True and books the runway, or False after a missed approach."""
        sep_s, ga_s = _sep_s(), _ga_s()
        now = time.time()
        if self.rwy is not None and _rwy_closed(self.dst_name, self.rwy["id"]):
            self._missed_approach(f"runway {self.rwy['id']} closed")
            return False
        key = (self.dst_name, self.rwy["id"] if self.rwy else None)   # spacing is per runway
        last = _RUNWAY_LAST_LANDING.get(key, 0.0)
        gap = now - last
        if gap >= sep_s:
            _RUNWAY_LAST_LANDING[key] = now
            return True
        if gap >= ga_s:
            _RUNWAY_LAST_LANDING[key] = now
            rid = self.rwy["id"] if self.rwy else None
            print(f"[INCIDENT {time.strftime('%H:%M:%S')}] {self.flight.strip()} {self.dst_name} "
                  f"rwy {rid or '-'}: landed {gap:.0f}s after the previous landing "
                  f"(minimum {sep_s:.0f}s)")
            _log_incident("separation", self, rwy=rid, gap_s=round(gap),
                          min_s=round(sep_s),
                          reason=f"landed {gap:.0f}s after previous landing")
            return True
        self._missed_approach(f"runway busy ({gap:.0f}s after last landing)")
        return False

    def _missed_approach(self, reason):
        """Enter the GO AROUND phase: climb on runway heading to at least
        GA_MIN_AGL (and at least GA_LEG_NM out), then fly to the least-loaded
        outer intercept fix GA_FIX_MIN_NM or more away and rejoin from there."""
        elev = AIRPORT_ELEV.get(self.dst_name, 0)
        self.alt = max(self.alt, elev + 50.0)
        self.phase = _GO_AROUND
        self.target_alt = _ifr_altitude(max(self.alt, elev + GA_MIN_AGL))
        self.baro_rate = IFR_CLIMB_FPM
        self._on_centerline = False
        self._fix_orbit = False
        self._holding = False
        self._ga_from = (self.lat, self.lon)
        self._ga_crs = (float(self.rwy.get("crs", self.rwy["hdg"])) if self.rwy is not None
                        else self.track)
        self._ga_fix = None
        rid = self.rwy["id"] if self.rwy else "-"
        print(f"[GO-AROUND {time.strftime('%H:%M:%S')}] {self.flight.strip()} "
              f"{self.dst_name} rwy {rid}: {reason}")
        _log_incident("go_around", self, rwy=None if rid == "-" else rid, reason=reason)

    def _ga_choose_fix(self):
        """Least-loaded outer intercept fix at least GA_FIX_MIN_NM away.
        Sets the runway and side that fix belongs to."""
        cands = []
        rwys = _landing_runways(self.dst_name)
        # Moved to a chosen runway by ATC (approach_move): rejoin that one only
        pin = getattr(self, "_rwy_pin", None)
        if pin and any(r["id"] == pin for r in rwys):
            rwys = [r for r in rwys if r["id"] == pin]
        self._rwy_pin = None
        dpin = getattr(self, "_divert_rwy", None)       # runway chosen by a divert
        if dpin and not _rwy_closed(self.dst_name, dpin):
            r = next((x for x in rwys if x["id"] == dpin), None) or _rwy_with_course(self.dst_name, dpin)
            if r:
                rwys = [r]
        for r in rwys:
            sides = [r["side"]] if r.get("side") is not None else [1.0, -1.0]
            for s in sides:
                flat, flon = _ils_point(r, ILS_FIX_NM, s * ILS_FIX_OFFSET)
                d = _distance_nm(self.lat, self.lon, flat, flon)
                load = _FIX_LOAD.get((self.dst_name, r["id"], s), 0)
                cands.append((d >= GA_FIX_MIN_NM, load, d, r, s, (flat, flon)))
        if not cands:
            return None
        far = [c for c in cands if c[0]] or cands
        _, load, d, r, s, fix = min(far, key=lambda c: (c[1], c[2]))
        self.rwy = r
        self._ils_side = s
        _FIX_LOAD[(self.dst_name, r["id"], s)] = load + 1
        print(f"[GO-AROUND {time.strftime('%H:%M:%S')}] {self.flight.strip()} "
              f"{self.dst_name}: to rwy {r['id']} fix ({'right' if s > 0 else 'left'} side), "
              f"{d:.0f}nm, {load} already inbound to it")
        return fix

    # ---- ILS vectoring -------------------------------------------------
    def _ils_fix(self):
        """Intercept fix on the side of the centerline the aircraft is on."""
        if self.rwy.get("side") is not None:
            self._ils_side = self.rwy["side"]   # parallel runway: its outer side only
        elif getattr(self, "_ils_side", None) is None:
            _, xte = _ils_geom(self.rwy, self.lat, self.lon)
            self._ils_side = 1.0 if xte >= 0 else -1.0
        return _ils_point(self.rwy, ILS_FIX_NM, self._ils_side * ILS_FIX_OFFSET)

    def _fix_max_alt(self):
        """Highest altitude from which the localizer may be joined at the fix."""
        return AIRPORT_ELEV.get(self.dst_name, 0) + ILS_FIX_NM * ILS_GS_FT_PER_NM + 1000.0

    def _localizer_heading(self):
        """Heading that joins the localizer at no more than ILS_MAX_INTCPT
        degrees, shallowing as the centerline is reached."""
        _, xte = _ils_geom(self.rwy, self.lat, self.lon)
        crs = float(self.rwy.get("crs", self.rwy["hdg"]))
        cut = min(ILS_MAX_INTCPT, abs(xte) * 20.0)
        return (crs - math.copysign(cut, xte)) % 360

    def _ils_try_capture(self):
        """Switch to _APPROACH once the aircraft can join the localizer within
        the intercept limit: at the fix, or already pointing within 15° of
        the intercept heading while in the capture window."""
        along, xte = _ils_geom(self.rwy, self.lat, self.lon)
        if not (4.0 <= along <= 22.0 and abs(xte) <= 4.0):
            return False
        fix_lat, fix_lon = self._ils_fix()
        at_fix = _distance_nm(self.lat, self.lon, fix_lat, fix_lon) <= 1.5
        elev = AIRPORT_ELEV.get(self.dst_name, 0)
        too_high = self.alt > elev + along * ILS_GS_FT_PER_NM + 1000.0
        if too_high:
            if at_fix and not getattr(self, "_fix_orbit", False):
                self._fix_orbit = True      # lose height in an orbit over the fix
                print(f"[FIX-ORBIT {time.strftime('%H:%M:%S')}] {self.flight.strip()} "
                      f"{self.dst_name}: {self.alt - elev:.0f}ft AGL at intercept fix, descending in orbit")
            return False
        hdg_err = abs((self.track - self._localizer_heading() + 540) % 360 - 180)
        if at_fix or hdg_err <= 15.0:
            self._fix_orbit = False
            self.phase = _APPROACH
            self._holding = False
            return True
        return False

    def step(self, dt):
        tgt_lat, tgt_lon, dist_to_tgt = self._current_target()
        dist_to_dst = _distance_nm(self.lat, self.lon, self.dst_lat, self.dst_lon)

        if self.phase == _CLIMB:
            self.target_alt = min(self.target_alt, float(IFR_ALT_CEILING))
            self.baro_rate = IFR_CLIMB_FPM
            self.alt = min(self.alt + IFR_CLIMB_FPM * dt / 60.0, self.target_alt)
            if self.alt >= self.target_alt:
                self.baro_rate = 0
                self.phase = _CRUISE
            elif (dist_to_dst <= IFR_TOD_NM and getattr(self, "_dep_crs", None) is None
                  and (_distance_nm(self.dep_lat, self.dep_lon, self.dst_lat, self.dst_lon)
                       <= IFR_TOD_NM
                       or _distance_nm(self.lat, self.lon, self.dep_lat, self.dep_lon) > 40.0)):
                # Already inside top of descent (e.g. recovering from a low
                # cruise): stop climbing and start down.
                self.baro_rate = 0
                self.phase = _DESCEND

        elif self.phase == _CRUISE:
            self.baro_rate = 0
            # Recover aircraft that were pushed above the ceiling by old ATC code
            if self.alt > IFR_ALT_CEILING:
                self.target_alt = float(IFR_ALT_CEILING)
                self.phase = _DESCEND
            elif dist_to_dst <= IFR_TOD_NM:
                self.phase = _DESCEND
            else:
                # Terrain clearance en route, and recover aircraft left below
                # their cruise altitude (e.g. bounced from descent back to
                # cruise far from the destination): climb back up.
                self.target_alt = _ifr_altitude(max(self.target_alt or 0.0, msa_for(self.lat, self.lon)))
                if self.alt < self.target_alt - 100.0:
                    self.phase = _CLIMB

        elif self.phase == _GO_AROUND:
            elev = AIRPORT_ELEV.get(self.dst_name, 0)
            # Climb to at least 3000 ft AGL
            if self.alt < self.target_alt:
                self.baro_rate = IFR_CLIMB_FPM
                self.alt = min(self.target_alt, self.alt + IFR_CLIMB_FPM * dt / 60.0)
            else:
                self.baro_rate = 0
            if getattr(self, "_ga_fix", None) is None:
                ga_from = getattr(self, "_ga_from", None)
                leg_nm = (_distance_nm(self.lat, self.lon, ga_from[0], ga_from[1])
                          if ga_from else GA_LEG_NM)
                if self.alt >= elev + GA_MIN_AGL - 1.0 and leg_nm >= GA_LEG_NM:
                    self._ga_fix = self._ga_choose_fix()
                    if self._ga_fix is None:            # no runway data: just descend
                        self.phase = _DESCEND
                        self._ga_from = None
            if getattr(self, "_ga_fix", None) is not None:
                tgt_lat, tgt_lon = self._ga_fix
                if _distance_nm(self.lat, self.lon, tgt_lat, tgt_lon) <= 2.0:
                    # At the outer fix: rejoin the normal arrival from here
                    self.phase = _DESCEND
                    self._ga_fix = None
                    self._ga_from = None

        elif self.phase == _DESCEND:
            dst_elev_descend = AIRPORT_ELEV.get(self.dst_name, 0)
            # Assigned the airport's primary runway on arrival
            if self.rwy is None and dist_to_dst <= 40.0:
                self.rwy = _assign_landing_runway(self)
            near_field = (self.rwy is not None and dist_to_dst <= 30.0
                          and not (self._from_vfr and not self._vfr_cancel_decided))
            if near_field:
                # Vector to the intercept fix; capture the localizer from there
                # (capture switches to _APPROACH from the next tick). Not while
                # holding or still on the go-around runway-heading leg.
                if not getattr(self, "_holding", False) and not getattr(self, "_ga_from", None):
                    self._ils_try_capture()
                tgt_lat, tgt_lon = self._ils_fix()
            # 3000 ft AGL floor until within 12 nm; always at least airport elevation.
            # With a runway assigned, never below 2500 ft AGL before the ILS.
            apt_closed = self.rwy is None and _airport_closed(self.dst_name)
            if self.rwy is not None:
                min_alt = dst_elev_descend + (3000.0 if dist_to_dst > 12.0 else 2500.0)
            elif dist_to_dst > 12.0 or apt_closed:
                # (all runways closed: stay at holding altitude)
                min_alt = dst_elev_descend + 3000.0
            else:
                min_alt = dst_elev_descend  # still never go underground
            # Recovery: too far from STAR entry to be descending — go back to cruise
            _selat = getattr(self, 'star_entry_lat', None)
            _selon = getattr(self, 'star_entry_lon', None)
            # (never near the destination: that flip-flopped arrivals between
            #  cruise and descent and left them circling high over the field)
            if (_selat is not None and dist_to_dst > 40.0
                    and _distance_nm(self.lat, self.lon, _selat, _selon) > 200.0):
                self.phase = _CRUISE
                self.baro_rate = 0
                return
            # Recovery: drifted past TOD distance (heading wrong way) — re-enter climb
            if dist_to_dst > IFR_TOD_NM:
                self.phase = _CLIMB
                if not self.target_alt:
                    self.target_alt = float(random.choice(IFR_CRUISE_ALT))
                self._go_around_until = 0
                self.track = _bearing(self.lat, self.lon, self.dst_lat, self.dst_lon)
                return
            stack_alt = getattr(self, "_stack_alt", None) if getattr(self, "_holding", False) else None
            if stack_alt is not None:
                # Cleared up to a holding-stack level: climb (or settle) to it
                if self.alt < stack_alt - 1.0:
                    self.baro_rate = IFR_CLIMB_FPM
                    self.alt = min(stack_alt, self.alt + IFR_CLIMB_FPM * dt / 60.0)
                elif self.alt > stack_alt + 1.0:
                    self.baro_rate = -IFR_DESCENT_FPM
                    self.alt = max(stack_alt, self.alt - IFR_DESCENT_FPM * dt / 60.0)
                else:
                    self.baro_rate = 0
            # Overhead airport but too high — descend aggressively and redirect outbound
            # (only without a runway: assigned aircraft are vectored to the ILS)
            elif (not apt_closed and self.rwy is None and dist_to_dst < 3.0
                    and (self.alt - dst_elev_descend) > 2000):
                self.baro_rate = -3000
                self.alt = max(dst_elev_descend, self.alt - 3000 * dt / 60.0)
                if not getattr(self, '_go_around_until', 0):
                    outbound_brg = _bearing(self.dst_lat, self.dst_lon, self.lat, self.lon)
                    out_lat = self.lat + (15.0 / 60.0) * math.cos(math.radians(outbound_brg))
                    out_lon = self.lon + (15.0 / 60.0) * math.sin(math.radians(outbound_brg)) / max(0.2, math.cos(math.radians(self.lat)))
                    tgt_lat, tgt_lon = out_lat, out_lon
                    self._go_around_until = 15.0
            elif self.alt > min_alt:
                # Near the field (or orbiting the fix to lose height) descend
                # faster so arrivals reach the intercept fix low enough.
                rate = 2500 if (near_field or getattr(self, "_fix_orbit", False)) else IFR_DESCENT_FPM
                self.baro_rate = -rate
                self.alt = max(min_alt, self.alt - rate * dt / 60.0)
            else:
                self.baro_rate = 0
            # Too high at the intercept fix: orbit there until low enough
            if getattr(self, "_fix_orbit", False):
                if self.rwy is None or self.alt <= self._fix_max_alt() - 400.0:
                    self._fix_orbit = False
            # Clear go-around suppression once we've gotten back to 15 nm out
            if getattr(self, '_go_around_until', 0) and dist_to_dst >= self._go_around_until:
                self._go_around_until = 0
            # Airports without runway data: land on the airport point
            if self.rwy is None and not apt_closed and self.alt <= dst_elev_descend:  # touched down
                if not self._claim_runway():
                    return              # runway busy: went around
                self.phase = _LANDED
                if dist_to_dst > 2.0:
                    ts = time.strftime('%H:%M:%S')
                    print(f"[INCIDENT {ts}] {self.flight.strip()} {self.dep_name}->{self.dst_name} "
                          f"landed {dist_to_dst:.1f}nm from airport alt={self.alt:.0f}ft")
                    _log_incident("off_airport_landing", self,
                                  dist_from_airport_nm=round(dist_to_dst, 1))
                return

        elif self.phase == _APPROACH:
            rwy = self.rwy
            dst_elev_agl = AIRPORT_ELEV.get(self.dst_name, 0)
            if rwy is None:
                self.phase = _DESCEND           # no runway: descend to the airport
            else:
                along, xte = _ils_geom(rwy, self.lat, self.lon)
                tgt_lat, tgt_lon = rwy["lat"], rwy["lon"]
                if along <= 0.3 and abs(xte) <= 0.5:     # over the threshold → touchdown
                    if self.alt > dst_elev_agl + 400:
                        self._missed_approach(f"too high at threshold ({self.alt - dst_elev_agl:.0f}ft AGL)")
                        return
                    if not self._claim_runway():
                        return          # runway busy: went around
                    self.alt = float(dst_elev_agl)
                    self.phase = _LANDED
                    ts = time.strftime('%H:%M:%S')
                    dur = int(time.time() - getattr(self, 'dep_time', time.time()))
                    h, m, s = dur // 3600, (dur % 3600) // 60, dur % 60
                    print(f"[LAND {ts}] {self.flight.strip()} {self.dep_name}->{self.dst_name} "
                          f"rwy={rwy['id']} crs={rwy.get('crs', rwy['hdg'])}° dur={h}h{m:02d}m{s:02d}s")
                    return
                if along < 0.3 or along > 25.0 or abs(xte) > 6.0:
                    # Lost the localizer (passed the runway or drifted off): missed approach
                    self._missed_approach(f"lost ILS along={along:.1f}nm xte={xte:+.1f}nm")
                    return
                crs = float(rwy.get("crs", rwy["hdg"]))
                hdg_err = abs((self.track - crs + 540) % 360 - 180)
                self._on_centerline = abs(xte) <= 0.3 and hdg_err <= 10.0
                # Glideslope: capture from below, then follow it down
                gs_alt = dst_elev_agl + along * ILS_GS_FT_PER_NM
                if self.alt > gs_alt + 50:
                    self.baro_rate = -IFR_DESCENT_FPM
                    self.alt = max(gs_alt, self.alt - IFR_DESCENT_FPM * dt / 60.0)
                elif self.alt > gs_alt - 50 or self._on_centerline:
                    new_alt = min(self.alt, gs_alt)
                    self.baro_rate = int((new_alt - self.alt) * 60.0 / max(dt, 0.1))
                    self.alt = new_alt
                else:
                    self.baro_rate = 0          # level until the glideslope comes down to us

        # Below 2000 ft AGL: 7°/s for quick maneuvering; above: 7°/s intercept, 3°/s final
        dst_elev = AIRPORT_ELEV.get(self.dst_name, 0)
        agl = self.alt - dst_elev
        low_alt = (self.phase == _APPROACH and agl < 2000)
        MAX_TURN_RATE = 7.0 if low_alt else 3.0
        if self.phase == _APPROACH and self.rwy is not None:
            desired = self._localizer_heading()
        else:
            desired = _bearing(self.lat, self.lon, tgt_lat, tgt_lon)
        if getattr(self, "_dep_crs", None) is not None and self.phase == _CLIMB:
            # Departure: fly runway heading until 1000 ft AGL, then join the SID
            if self.alt - AIRPORT_ELEV.get(self.dep_name, 0) < 1000.0:
                desired = self._dep_crs
                self._prev_desired = desired
            else:
                self._dep_crs = None
        if self.phase == _GO_AROUND and getattr(self, "_ga_fix", None) is None:
            # Go-around leg: runway heading until 3000 ft AGL and 5 nm out
            desired = getattr(self, "_ga_crs", self.track)
            self._prev_desired = desired
        if self.rwy is not None and self.phase in (_CLIMB, _CRUISE, _DESCEND):
            if dist_to_dst <= 30.0:
                if getattr(self, "_fix_orbit", False) and self.phase == _DESCEND:
                    desired = (self.track + 90.0) % 360      # orbit over the fix
                    self._prev_desired = desired
                elif self.phase != _DESCEND:
                    # Climbing/cruising near the field (e.g. after a go-around):
                    # head out to the approach's first fix, not the airport
                    fix_lat, fix_lon = self._ils_fix()
                    desired = _bearing(self.lat, self.lon, fix_lat, fix_lon)
        if getattr(self, "_holding", False) and self.phase in (_CRUISE, _DESCEND):
            # ATC hold: standard-rate right-hand orbit (~2 min per turn)
            desired = (self.track + 90.0) % 360
            self._prev_desired = desired
        diff = (desired - self.track + 540) % 360 - 180   # signed -180..180
        max_turn = MAX_TURN_RATE * dt
        # Log when desired course jumps more than 7°/s between ticks
        prev_desired = self._prev_desired if self._prev_desired is not None else desired
        desired_change = abs((desired - prev_desired + 540) % 360 - 180)
        if desired_change > 7.0 * dt:
            ts = time.strftime('%H:%M:%S')
            brg_to_apt = _bearing(self.lat, self.lon, self.dst_lat, self.dst_lon)
            rwy_id  = self.rwy["id"]  if self.rwy else "none"
            rwy_hdg_log = self.rwy["hdg"] if self.rwy else "n/a"
            on_cl   = getattr(self, '_on_centerline', False)
            _log_event("course_change", self,
                       previous_desired_heading=round(prev_desired, 1),
                       desired_heading=round(desired, 1),
                       change_deg=round(desired_change, 1),
                       rwy=rwy_id,
                       on_centerline=on_cl,
                       dist_dst_nm=round(dist_to_dst, 1),
                       agl_ft=round(agl))
            print(f"[DES {ts}] {self.flight.strip()} {self.dep_name}->{self.dst_name} "
                  f"ph={self.phase} trk={self.track:.1f} des={prev_desired:.1f}->{desired:.1f} "
                  f"({desired_change:.1f}°) apt={brg_to_apt:.1f} rwy={rwy_id}/{rwy_hdg_log} "
                  f"cl={on_cl} agl={agl:.0f} dist_dst={dist_to_dst:.1f}nm "
                  f"tgt=({tgt_lat:.4f},{tgt_lon:.4f})")
        self._prev_desired = desired
        self.track = (self.track + math.copysign(min(abs(diff), max_turn), diff)) % 360
        gs_target = self.gs * (0.6 + 0.4 * min(1.0, dist_to_dst / 30.0)) if self.phase == _DESCEND else self.gs
        if self.phase == _APPROACH:
            # Up to 200 kt on the approach until 3 nm from the threshold, then 160 kt
            if self.rwy is not None:
                along_thr, _ = _ils_geom(self.rwy, self.lat, self.lon)
            else:
                along_thr = dist_to_dst
            gs_target = min(APPROACH_GS_FAR_KT if along_thr > 3.0 else APPROACH_GS_NEAR_KT, gs_target)
        if self.phase == _GO_AROUND:
            gs_target = min(gs_target, GA_GS)
        # Arrival spacing cap (set by Simulation.step spacing pre-pass)
        cap = getattr(self, "gs_cap", None)
        if cap is not None:
            gs_target = min(gs_target, cap)
            # On the localizer beyond 3 nm, never slower than the ILS minimum
            if self.phase == _APPROACH and along_thr > 3.0:
                gs_target = max(gs_target, min(ILS_MIN_KT, APPROACH_GS_FAR_KT))
        # FAA 91.117: 250 kt max below 10,000 ft
        if self.alt < 10000:
            gs_target = min(gs_target, 250.0)
        # Landing speed on short final / flare
        if self.phase == _APPROACH and self.alt - AIRPORT_ELEV.get(self.dst_name, 0) < 400:
            gs_target = min(gs_target, APPROACH_GS_NEAR_KT)
        elif self.alt < 400:
            gs_target = min(gs_target, 180.0)
        # Ramp current groundspeed toward target — fast deceleration on approach
        RAMP_KTS = 50.0 if (self.phase == _APPROACH and gs_target < getattr(self, "_current_gs", self.gs)) else 10.0
        cur = getattr(self, "_current_gs", self.gs)
        delta = gs_target - cur
        step = min(abs(delta), RAMP_KTS * dt)
        cur = cur + math.copysign(step, delta)
        self._current_gs = cur
        self._effective_gs = cur

        nm = cur * dt / 3600.0
        self.lat += (nm / 60.0) * math.cos(math.radians(self.track))
        self.lon += (nm / 60.0) * math.sin(math.radians(self.track)) / max(
            0.2, math.cos(math.radians(self.lat)))
        if self.lon >= 180.0 or self.lon < -180.0:      # across the dateline
            self.lon = (self.lon + 540.0) % 360.0 - 180.0
        self.messages += random.randint(1, 4)
        # Hard ceiling — clamp altitude and force descent if exceeded
        if self.alt > IFR_ALT_CEILING and self.phase not in (_DESCEND, _APPROACH, _LANDED):
            self.alt = float(IFR_ALT_CEILING)
            self.target_alt = float(IFR_ALT_CEILING)
            self.phase = _DESCEND

    @property
    def landed(self):
        return self.phase == _LANDED

    def release(self):
        release_squawk(self.normal_squawk or self.squawk)

    def distance_nm(self):
        dlat = (self.lat - self.center_lat) * 60.0
        dlon = (self.lon - self.center_lon) * 60.0 * math.cos(math.radians(self.center_lat))
        return math.hypot(dlat, dlon)

    def to_state(self):
        return {
            "type": "IFR", "hex": self.hex, "flight": self.flight,
            "squawk": self.squawk, "emergency": self.emergency,
            "normal_squawk": self.normal_squawk, "emergency_left": self.emergency_left,
            "category": self.category, "messages": self.messages,
            "center_lat": self.center_lat, "center_lon": self.center_lon,
            "dep_name": self.dep_name, "dst_name": self.dst_name,
            "dep_lat": self.dep_lat, "dep_lon": self.dep_lon,
            "dst_lat": self.dst_lat, "dst_lon": self.dst_lon,
            "lat": self.lat, "lon": self.lon, "alt": self.alt,
            "target_alt": self.target_alt, "gs": self.gs,
            "track": self.track, "baro_rate": self.baro_rate,
            "phase": self.phase, "wpt_idx": self.wpt_idx,
            # The live list, which flight-plan repair trims: wpt_idx indexes it
            "waypoints": [[round(a, 6), round(b, 6)] for a, b in self.waypoints],
            "nat_track": getattr(self, "nat_track", None), "nat_wpts": getattr(self, "nat_wpts", None),
            "intl_wpts": getattr(self, "intl_wpts", None), "intl_route": getattr(self, "intl_route", None),
            "divert": getattr(self, "divert", None), "divert_wpts": getattr(self, "divert_wpts", None),
            "divert_rwy": getattr(self, "_divert_rwy", None),
            "sid": self.sid, "sid_trans": getattr(self, "sid_trans", None),
            "star": self.star, "star_trans": getattr(self, "star_trans", None),
            "sid_squawk_changed": self._sid_squawk_changed,
            "star_squawk_changed": self._star_squawk_changed,
            "from_vfr": self._from_vfr, "vfr_cancel_decided": self._vfr_cancel_decided,
            "vfr_cancel_pending": self._vfr_cancel_pending,
            "rwy": self.rwy,
            "dep_rwy": getattr(self, "dep_rwy", None),
            "dep_time": getattr(self, "dep_time", None),
        }

    @classmethod
    def from_state(cls, d):
        obj = object.__new__(cls)
        obj.hex = d["hex"]; obj.flight = d["flight"]
        obj.squawk = d["squawk"]; obj.emergency = d.get("emergency", "none")
        obj.normal_squawk = d.get("normal_squawk")
        obj.emergency_left = d.get("emergency_left", 0.0)
        obj._sid_squawk_changed = d.get("sid_squawk_changed", False)
        obj._star_squawk_changed = d.get("star_squawk_changed", False)
        obj._from_vfr = d.get("from_vfr", False)
        obj._vfr_cancel_decided = d.get("vfr_cancel_decided", False)
        obj._vfr_cancel_pending = d.get("vfr_cancel_pending", False)
        obj.category = d.get("category", "A3"); obj.messages = d["messages"]
        obj.center_lat = d["center_lat"]; obj.center_lon = d["center_lon"]
        obj.dep_name = d["dep_name"]; obj.dst_name = d["dst_name"]
        obj.dep_lat = d["dep_lat"]; obj.dep_lon = d["dep_lon"]
        obj.dst_lat = d["dst_lat"]; obj.dst_lon = d["dst_lon"]
        obj.lat = d["lat"]; obj.lon = d["lon"]; obj.alt = d["alt"]
        obj.target_alt = _ifr_altitude(d["target_alt"]); obj.gs = d["gs"]
        obj.track = d["track"]; obj.baro_rate = d["baro_rate"]
        obj.phase = d["phase"]; obj.wpt_idx = d.get("wpt_idx", 0)
        obj.nat_track, obj.nat_wpts = d.get("nat_track"), d.get("nat_wpts")
        obj.divert, obj.divert_wpts = d.get("divert"), d.get("divert_wpts")
        obj._divert_rwy = d.get("divert_rwy")
        obj.intl_wpts, obj.intl_route = d.get("intl_wpts"), d.get("intl_route")
        rdata = IFR_ROUTES.get(f"{obj.dep_name}:{obj.dst_name}", {})
        raw_wpts = rdata.get("waypoints", []) or obj.intl_wpts or obj.nat_wpts or []
        obj.waypoints = [(w["lat"], w["lon"]) for w in raw_wpts if "lat" in w]
        wpt_ids = [w["id"] for w in raw_wpts if "id" in w]
        first_wpt = next((w for w in raw_wpts if "lat" in w), None)
        ref_lat = first_wpt["lat"] if first_wpt else obj.dst_lat
        ref_lon = first_wpt["lon"] if first_wpt else obj.dst_lon
        _sid, _sid_trans = _pick_procedure(obj.dep_name, wpt_ids[:3], "sids",
                                            ref_lat=ref_lat, ref_lon=ref_lon)
        obj.sid       = d["sid"] if "sid" in d else _sid
        obj.sid_trans = d["sid_trans"] if "sid_trans" in d else _sid_trans
        if d.get("star"):
            obj.star, obj.star_trans = d.get("star"), d.get("star_trans")
        else:
            obj.star, obj.star_trans = _pick_star_by_direction(
                obj.dst_name, obj.dst_lat, obj.dst_lon,
                d.get("lat", obj.dep_lat), d.get("lon", obj.dep_lon))
        if _has_generated_procs(obj.dst_name) and not (d.get("star") and d.get("star_trans")):
            obj.star, obj.star_trans = _pick_generated_star(obj.dst_name, obj.dep_lat, obj.dep_lon)
        # Append STAR waypoints if they haven't already been baked in
        # (old state files have waypoints without STAR appended)
        saved_wpts = d.get("waypoints")
        if isinstance(saved_wpts, list) and all(
                isinstance(w, (list, tuple)) and len(w) == 2 for w in saved_wpts):
            # wpt_idx indexes the list as it was saved (possibly trimmed by
            # flight-plan repair), so restore exactly that list.
            obj.waypoints = [(float(a), float(b)) for a, b in saved_wpts]
        else:
            star_wpts = _star_waypoints(obj.dst_name, obj.star)
            if star_wpts:
                obj.waypoints.extend(star_wpts)
        obj.rwy = d.get("rwy")
        obj.dep_rwy = d.get("dep_rwy")
        obj._dep_crs = None
        obj.dep_time = d.get("dep_time") or time.time()
        obj._on_centerline = False
        obj._prev_desired = None
        obj._fp_cache = None
        obj._fp_cache_key = None
        # Advance wpt_idx past waypoints already behind the aircraft.
        # Handles old state files where wpt_idx defaulted to 0.
        # Only skip a waypoint if it is clearly behind (>150°) — avoids
        # skipping ahead-but-close waypoints for recently departed aircraft.
        while obj.wpt_idx < len(obj.waypoints):
            if obj._from_vfr and not obj._vfr_cancel_decided and obj.wpt_idx == 0:
                break
            wlat, wlon = obj.waypoints[obj.wpt_idx]
            brg = _bearing(obj.lat, obj.lon, wlat, wlon)
            behind = abs((brg - obj.track + 540) % 360 - 180) > 150
            if behind:
                obj.wpt_idx += 1
            else:
                break
        return obj

    def _build_fp_static_cache(self):
        """Compute and cache the parts of flightplan_json that never change mid-flight."""
        key = f"{self.dep_name}:{self.dst_name}"
        rdata = IFR_ROUTES.get(key, {})
        nat_wpts = getattr(self, "nat_wpts", None)
        if getattr(self, "divert", None):
            # Diverted: the route flown from the divert point
            dw = getattr(self, "divert_wpts", None) or []
            rdata = {"waypoints": dw,
                     "route": f"{self.dep_name} " + (" ".join(w["id"] for w in dw) if dw else "DCT")
                              + f" {self.dst_name}"}
        elif not rdata and getattr(self, "intl_route", None):
            # International: US airways around the ocean part
            rdata = {"waypoints": self.intl_wpts or [], "route": self.intl_route}
        elif not rdata and nat_wpts:
            # Route along a North Atlantic Track
            rdata = {"waypoints": nat_wpts,
                     "route": f"{self.dep_name} " + " ".join(w["id"] for w in nat_wpts)
                              + f" NAT{self.nat_track} {self.dst_name}"}
        route = rdata.get("route", f"{self.dep_name} DCT {self.dst_name}")
        route_parts = route.split()
        first_enroute = route_parts[1] if len(route_parts) > 2 else None
        sid_part  = f"{self.sid} departure, " if self.sid else ""
        star_part = f", {self.star} arrival" if self.star else ""
        route_desc = (f"direct {first_enroute}, then as filed" if first_enroute
                      else _route_narrative(route))
        self._fp_cache = {
            "hex": self.hex,
            "flight": self.flight.strip(),
            "type": "IFR",
            "dep": self.dep_name,
            "dst": self.dst_name,
            "dep_lat": self.dep_lat,
            "dep_lon": self.dep_lon,
            "dst_lat": self.dst_lat,
            "dst_lon": self.dst_lon,
            "squawk": self.squawk,
            "route": route,
            "nat_track": getattr(self, "nat_track", None),
            "divert": getattr(self, "divert", None),
            "sid": self.sid,
            "sid_alt": _proc_alt(self.dep_name, self.sid, "sids"),
            "star": self.star,
            "star_alt": _proc_alt(self.dst_name, self.star, "stars"),
            "waypoints": [{"id": w["id"], "lat": w["lat"], "lon": w["lon"]}
                          for w in rdata.get("waypoints", []) if "id" in w and "lat" in w],
            "sid_waypoints": [{"id": w["id"], "lat": w["lat"], "lon": w["lon"]}
                              for w in _sid_waypoints_full(self.dep_name, self.sid,
                                                           getattr(self, "sid_trans", None))],
            "star_waypoints": [{"id": w["id"], "lat": w["lat"], "lon": w["lon"]}
                               for w in _star_waypoints_full(self.dst_name, self.star,
                                                             getattr(self, "star_trans", None),
                                                             self.dst_lat, self.dst_lon)],
            "dep_time": round(self.dep_time) if hasattr(self, "dep_time") and self.dep_time else None,
            "route_block": _build_route_block(
                self.dep_name, self.dst_name,
                self.sid, self.dep_name,
                self.star, self.dst_name,
                rdata.get("waypoints", [])
            ),
            "_clearance_tmpl": (
                f"{self.flight.strip()}, ATC clears you to {self.dst_name} "
                f"via {sid_part}{route_desc}{star_part}. "
                f"Climb and maintain 10,000, expect {{alt_str}} 10 minutes after departure. "
                f"Squawk {self.squawk}."
            ),
        }

    def _intercept_fix_info(self, side=None):
        """Name and position of the intercept fix this aircraft is vectored to,
        e.g. IF27L-S (runway 27L, south side of the extended centerline)."""
        r = self.rwy
        if side is None:
            side = r.get("side") if r.get("side") is not None else getattr(self, "_ils_side", None)
        if side is None:
            _, xte = _ils_geom(r, self.lat, self.lon)
            side = 1.0 if xte >= 0 else -1.0
        lat, lon = _ils_point(r, ILS_FIX_NM, side * ILS_FIX_OFFSET)
        brg = (float(r.get("crs", r["hdg"])) + 90.0 * side) % 360
        compass = "NESW"[int(((brg + 45) % 360) // 90)]
        return f"IF{r['id']}-{compass}", lat, lon

    def next_fix(self):
        """What the aircraft is actually flying to right now (ATC vector
        targets first, then the filed route): {id, kind, lat, lon, dist_nm}."""
        def mk(fid, kind, lat=None, lon=None):
            d = round(_distance_nm(self.lat, self.lon, lat, lon), 1) if lat is not None else None
            return {"id": fid, "kind": kind, "lat": lat, "lon": lon, "dist_nm": d}
        if self.phase == _LANDED:
            return None
        if getattr(self, "_holding", False):
            return mk("HOLD", "hold")
        if self.phase == _GO_AROUND:
            if getattr(self, "_ga_fix", None) is None:
                return mk(f"RWY HDG {getattr(self, '_ga_crs', self.track):03.0f}°", "heading")
            fid, lat, lon = self._intercept_fix_info()
            return mk(fid, "intercept", lat, lon)
        if self.phase == _APPROACH and self.rwy is not None:
            return mk(f"RWY {self.rwy['id']}", "runway", self.rwy["lat"], self.rwy["lon"])
        if self.phase == _CLIMB and getattr(self, "_dep_crs", None) is not None:
            return mk(f"RWY HDG {self._dep_crs:03.0f}°", "heading")
        if (self.rwy is not None and self.phase in (_DESCEND, _CRUISE, _CLIMB)
                and _distance_nm(self.lat, self.lon, self.dst_lat, self.dst_lon) <= 30.0):
            fid, lat, lon = self._intercept_fix_info()
            return mk(fid, "orbit" if getattr(self, "_fix_orbit", False) else "intercept", lat, lon)
        vector = getattr(self, "_send_to_fix", None)
        if (vector and vector.get("reason") == "separation"
                and self.wpt_idx < len(self.waypoints)):
            target = self.waypoints[self.wpt_idx]
            if (abs(float(target[0]) - float(vector["lat"])) < 0.0001
                    and abs(float(target[1]) - float(vector["lon"])) < 0.0001):
                return mk(vector["name"], "vector", vector["lat"], vector["lon"])
        # Filed route: current waypoint, named from the flight plan's fix lists
        if self.wpt_idx < len(self.waypoints):
            wlat, wlon = self.waypoints[self.wpt_idx]
            if self._fp_cache is None:
                self._build_fp_static_cache()
            c = self._fp_cache or {}
            for w in (c.get("sid_waypoints", []) + c.get("waypoints", []) + c.get("star_waypoints", [])):
                if abs(w["lat"] - wlat) < 0.01 and abs(w["lon"] - wlon) < 0.01:
                    return mk(w["id"], "waypoint", wlat, wlon)
            return mk(f"{wlat:.2f},{wlon:.2f}", "waypoint", wlat, wlon)
        return mk(self.dst_name, "airport", self.dst_lat, self.dst_lon)

    def flightplan_json(self):
        if self._fp_cache is None:
            self._build_fp_static_cache()
        c = self._fp_cache
        fl = int(self.target_alt / 100)
        alt_str = f"FL{fl}" if self.target_alt >= 18000 else f"{int(self.target_alt):,} feet"
        result = dict(c)
        result.pop("_clearance_tmpl", None)
        result.update({
            "phase": self.phase,
            "target_alt": int(self.target_alt),
            "ac_lat": round(self.lat, 5),
            "ac_lon": round(self.lon, 5),
            "ac_gs": round(self.gs, 1),
            "next_wpt_idx": self.wpt_idx,
            "last_wpt_idx": self.wpt_idx - 1,
            "rwy": self.rwy.get("id") if self.rwy else None,
            "dep_rwy": getattr(self, "dep_rwy", None),
            "next_fix": self.next_fix(),
            "atc": self._atc_status(),
            "clearance": c["_clearance_tmpl"].format(alt_str=alt_str),
        })
        return result

    def _atc_status(self):
        """Spacing instructions in force, for the arrivals board:
        holding (with queue position and estimated release) or a speed cap."""
        cap = getattr(self, "gs_cap", None)
        if getattr(self, "_holding", False):
            start = getattr(self, "_hold_start", time.time())
            rel = getattr(self, "_hold_release_s", None)
            return {
                "status": "holding",
                "held_s": round(time.time() - start),
                "hold_pos": getattr(self, "_hold_pos", None),
                "hold_of": getattr(self, "_hold_of", None),
                "release_in_s": round(rel) if rel is not None else None,
                "max_hold_s": Simulation.HOLD_MAX_S,
                "delay_needed_s": round(getattr(self, "_hold_delay_s", 0) or 0),
                "stack_ft": getattr(self, "_stack_alt", None),
                "speed_kt": round(cap) if cap else None,
            }
        if cap is not None and cap < self.gs - 1:
            return {"status": "slowed", "speed_kt": round(cap)}
        return None

    def to_json(self):
        dist = max(1.0, self.distance_nm())
        slant = math.hypot(dist, max(0.0, self.alt) / 6076.0)
        rssi = max(-34.5, min(-2.5, -3.0 - 22.0 * math.log10(max(1.0, slant))
                              + random.uniform(-1.5, 1.5)))
        return {
            "hex": self.hex,
            "flight": f"{self.flight:<8}",
            "alt_baro": int(round(max(0.0, self.alt) / 25.0) * 25),
            "alt_geom": int(round(max(0.0, self.alt) / 25.0) * 25) + 75,
            "gs": round(getattr(self, "_effective_gs", self.gs) + random.uniform(-3, 3), 1),
            "track": round(self.track, 1),
            "baro_rate": int(self.baro_rate),
            "squawk": self.squawk,
            "emergency": self.emergency,
            "category": self.category,
            "lat": round(self.lat, 6),
            "lon": round(self.lon, 6),
            "nic": 8,
            "rc": 186,
            "seen_pos": round(random.uniform(0.0, 1.5), 1),
            "version": 2,
            "nac_p": 9,
            "nac_v": 1,
            "sil": 3,
            "sil_type": "perhour",
            "mlat": [],
            "tisb": [],
            "messages": self.messages,
            "seen": round(random.uniform(0.0, 0.8), 1),
            "rssi": round(rssi, 1),
            "atc_speed_cap": round(self.gs_cap) if getattr(self, "gs_cap", None) is not None else None,
        }


def _log_landings(flights):
    """Append landed IFR flights to the NDJSON landings log."""
    now = round(time.time())
    with open(LANDINGS_LOG, 'a', encoding='utf-8') as fh:
        for f in flights:
            rec = {
                'ts':         now,
                'flight':     f.flight.strip(),
                'hex':        f.hex,
                'dep':        f.dep_name,
                'dst':        f.dst_name,
                'dep_time':   round(f.dep_time) if getattr(f, 'dep_time', None) else None,
                'arr_time':   now,
                'duration_s': round(now - f.dep_time) if getattr(f, 'dep_time', None) else None,
                'sid':        getattr(f, 'sid', None),
                'star':       getattr(f, 'star', None),
                'rwy':        f.rwy.get('id') if getattr(f, 'rwy', None) else None,
                # 'ils' = landed off a runway approach; 'direct' = descended onto
                # the airport point (no runway data, or approach abandoned)
                'landed_via': 'ils' if getattr(f, 'rwy', None) else 'direct',
                'sid_waypoints':  [{'id': w['id'], 'lat': w['lat'], 'lon': w['lon']}
                                   for w in _sid_waypoints_full(f.dep_name, getattr(f, 'sid', None), getattr(f, 'sid_trans', None))],
                'star_waypoints': [{'id': w['id'], 'lat': w['lat'], 'lon': w['lon']}
                                   for w in _star_waypoints_full(f.dst_name, getattr(f, 'star', None), getattr(f, 'star_trans', None), f.dst_lat, f.dst_lon)],
                'waypoints':      [{'id': w['id'], 'lat': w['lat'], 'lon': w['lon']}
                                   for w in IFR_ROUTES.get(f.dep_name + ':' + f.dst_name, {}).get('waypoints', []) if 'id' in w],
            }
            fh.write(json.dumps(rec) + '\n')
            _RECENT_LANDINGS.append((rec['ts'], rec['dst'], rec['rwy']))
            _remember_landing(rec)
            _log_event("landing", f, airport=rec["dst"], rwy=rec["rwy"],
                       duration_s=rec["duration_s"], dep=rec["dep"], dst=rec["dst"],
                       landed_via=rec["landed_via"])
            ts = time.strftime('%H:%M:%S')
            print(f'[LANDED {ts}] {rec["flight"]} {rec["dep"]}->{rec["dst"]}'
                  + (f' rwy={rec["rwy"]}' if rec['rwy'] else '')
                  + (f' {rec["duration_s"]}s' if rec['duration_s'] else ''))


HISTORY_INTERVAL_SECONDS = 30
HISTORY_SIZE = 120


class Simulation:
    def __init__(self, ga_fleet, airline_fleet, lat, lon,
                 vfr_per_minute=50, ifr_per_minute=10, max_vfr=None, max_ifr=None,
                 max_flights=None):
        self.ga_fleet = ga_fleet
        self.airline_fleet = airline_fleet
        self.lat, self.lon = lat, lon
        self.vfr_per_minute = vfr_per_minute
        self.ifr_per_minute = ifr_per_minute
        self.max_vfr = max_vfr  # None = unlimited
        self.max_ifr = max_ifr  # None = unlimited
        self.max_flights = max_flights  # cap on VFR + IFR together; None = unlimited
        self.pub_proc_ratio = 0.70  # target fraction of IFR flights with both SID+STAR
        self._ifr_spawned = 0       # total IFR flights spawned
        self._ifr_pub_proc = 0      # IFR flights with both SID+STAR
        self.lock = threading.Lock()
        self.total_messages = 0
        self.vfr_flights = []
        self.ifr_flights = []
        self._history = []
        self._next_history = 0
        self._dep_queue = []      # IFR departures waiting for a clear runway
        self._last_dep = {}       # (airport, runway id) -> time of last takeoff
        self._active_hexes = set()
        self._vfr_acc = 0.0
        self._ifr_acc = 0.0
        self._emergency_acc = 0.0

        restricted = {k: len(v) for k, v in AIRLINE_PAIR_POOLS.items() if len(v) < len(IFR_PAIRS)}
        print(f"[piaware-sim] {len(AIRPORT_PAIRS)} VFR pairs ({VFR_MIN_NM}–{VFR_MAX_NM} nm), "
              f"{len(IFR_PAIRS)} IFR pairs ({IFR_MIN_NM}–{IFR_MAX_NM} nm, "
              f"{2 * len(INTL_PAIRS)} international up to {INTL_MAX_NM} nm); "
              f"airline network pools: { {k: v for k, v in restricted.items()} }")
        vfr_hr = round(vfr_per_minute * 60)
        ifr_hr = round(ifr_per_minute * 60)
        print(f"[piaware-sim] {vfr_hr} VFR/hr + {ifr_hr} IFR/hr spawn rate; skies start empty")
        if max_flights is not None:
            print(f"[piaware-sim] total flight cap: {max_flights}")

    def _at_total_cap(self):
        return (self.max_flights is not None and
                len(self.vfr_flights) + len(self.ifr_flights)
                + len(getattr(self, "_dep_queue", [])) >= self.max_flights)

    # ------------------------------------------------------------------
    # Departures: each IFR departure is given a runway (the airport's landing
    # runways, same flow) and starts its takeoff roll at that threshold, but
    # only when no arrival on that runway is due within DEP_ARR_CLEAR_S and
    # the last takeoff from it was at least DEP_SPACING_S ago.
    # ------------------------------------------------------------------
    DEP_ARR_CLEAR_S = 90.0   # no arrival on final due within this
    DEP_SPACING_S   = 60.0   # since the last departure on the runway
    DEP_AFTER_LAND_S = 60.0  # since the last landing on the runway

    def _arrivals_clear(self, icao, rid):
        for g in self.ifr_flights:
            if (g.dst_name == icao and g.phase == _APPROACH and g.rwy is not None
                    and g.rwy["id"] == rid):
                along, _ = _ils_geom(g.rwy, g.lat, g.lon)
                # Once the aircraft is past the threshold it is on the runway
                # rollout, not still due for a departure clearance.
                if along < -0.5:
                    continue
                gs = max(getattr(g, "_effective_gs", g.gs), 120.0)
                time_on_final = max(along, 0.0) / gs * 3600.0
                if time_on_final < self.DEP_ARR_CLEAR_S:
                    return False
        return True

    def _release_departures(self):
        now = time.time()
        waiting = []
        for f in self._dep_queue:
            rwys = _departure_runways(f.dep_name)
            if not rwys and _airport_closed(f.dep_name):
                waiting.append(f)             # every runway closed: wait
                continue
            if not rwys:                      # no runway data: depart as before
                f.dep_time = now
                self.ifr_flights.append(f)
                continue
            ready = [r for r in rwys
                     if now - self._last_dep.get((f.dep_name, r["id"]), 0.0) >= self.DEP_SPACING_S
                     and now - _RUNWAY_LAST_LANDING.get((f.dep_name, r["id"]), 0.0) >= self.DEP_AFTER_LAND_S
                     and self._arrivals_clear(f.dep_name, r["id"])]
            if not ready:
                if not getattr(f, "_dep_hold_logged", False):
                    f._dep_hold_logged = True
                    print(f"[DEP-HOLD {time.strftime('%H:%M:%S')}] {f.flight.strip()} "
                          f"{f.dep_name}: holding short, arrival due within "
                          f"{self.DEP_ARR_CLEAR_S:.0f}s, landing in the last "
                          f"{self.DEP_AFTER_LAND_S:.0f}s, or departure in the last "
                          f"{self.DEP_SPACING_S:.0f}s")
                waiting.append(f)
                continue
            # Departure-only runways first (no arrivals to wait for), then the
            # runway that has gone longest without a departure
            dep_only = {x["id"] for x in _departure_only_runways(f.dep_name)}
            r = min(ready, key=lambda r: (r["id"] not in dep_only,
                                          self._last_dep.get((f.dep_name, r["id"]), 0.0)))
            f.take_off_from(r)
            self._last_dep[(f.dep_name, r["id"])] = now
            self.ifr_flights.append(f)
            waited = now - getattr(f, "_queued_at", now)
            _log_event("takeoff", f, airport=f.dep_name, rwy=r["id"],
                       waited_s=round(waited, 1) if waited >= 1 else 0)
            print(f"[DEP {time.strftime('%H:%M:%S')}] {f.flight.strip()} {f.dep_name}->{f.dst_name} "
                  f"rwy {r['id']} crs {r['crs']}°" + (f" (waited {waited:.0f}s)" if waited >= 1 else ""))
        self._dep_queue = waiting

    # ------------------------------------------------------------------
    # Arrival spacing: keep >= SEP_S between landings at each airport.
    # Every inbound IFR flight within ARR_ZONE_NM (approach phase included)
    # gets a landing slot in ETA order. A trailer that can't reach its slot
    # by slowing (floor MIN_GS) is sent into a holding orbit until it can.
    # ------------------------------------------------------------------
    @property
    def SEP_S(self):
        """Minimum landing separation in force, seconds (see set_spacing)."""
        return _sep_s()

    ARR_ZONE_NM  = 60.0    # sequence aircraft within this path distance
    MIN_GS       = 160.0   # slowest speed ATC will assign
    HOLD_MIN_NM  = 15.0    # never start a hold closer than this (path to fly)
    HOLD_NO_NM   = 20.0    # no holding within this straight-line distance of the destination
    STACK_AFTER_S = 180.0  # held this long down low ...
    STACK_LOW_AGL = 3000.0 # ... at or below this height above the field ...
    STACK_STEP_FT = 1000.0 # ... climbs to a holding level: 1000 ft steps ...
    STACK_TOP_FT  = 12000.0  # ... up to this altitude
    HOLD_MAX_S   = 900.0   # give up holding after 15 min
    HOLD_GS      = 210.0   # holding speed
    ZONE_EXIT_MARGIN_NM      = 10.0   # sequenced aircraft leave only past ARR_ZONE_NM + this (straight line)
    ZONE_EXIT_PATH_MARGIN_NM = 25.0   # ...or past ARR_ZONE_NM + this by path (covers the via-fix path inside 30 nm)

    @staticmethod
    def _path_nm(f):
        """Distance left to fly: approach -> threshold, else via remaining waypoints."""
        if f.phase == _APPROACH and f.rwy is not None:
            along, _ = _ils_geom(f.rwy, f.lat, f.lon)
            return max(along, 0.0)
        if f.rwy is not None and _distance_nm(f.lat, f.lon, f.dst_lat, f.dst_lon) <= 30.0:
            fix_lat, fix_lon = f._ils_fix()
            return _distance_nm(f.lat, f.lon, fix_lat, fix_lon) + ILS_FIX_NM
        lat, lon, total = f.lat, f.lon, 0.0
        for wlat, wlon in f.waypoints[f.wpt_idx:]:
            total += _distance_nm(lat, lon, wlat, wlon)
            lat, lon = wlat, wlon
        return total + _distance_nm(lat, lon, f.dst_lat, f.dst_lon)

    def _arrival_spacing(self):
        now = time.time()
        # Current load per landing runway, rebuilt each tick
        _RWY_LOAD.clear()
        _FIX_LOAD.clear()
        for f in self.ifr_flights:
            if f.rwy is not None:
                k = (f.dst_name, f.rwy["id"])
                _RWY_LOAD[k] = _RWY_LOAD.get(k, 0) + 1
                # Load on each intercept fix: aircraft still to fly it
                if f.phase in (_DESCEND, _GO_AROUND):
                    side = f.rwy.get("side")
                    if side is None:
                        side = getattr(f, "_ils_side", None)
                    if side is not None:
                        fk = (f.dst_name, f.rwy["id"], side)
                        _FIX_LOAD[fk] = _FIX_LOAD.get(fk, 0) + 1
        by_dst = {}
        for f in self.ifr_flights:
            if f.phase not in (_CRUISE, _DESCEND, _APPROACH):
                continue
            # Hysteresis: an aircraft already sequenced stays in until clearly
            # out. A holding orbit (~7 nm across) near the zone edge, or the
            # switch to measuring via the intercept fix inside 30 nm (a west-
            # side aircraft's path jumps past 60 nm), used to drop it from the
            # sequence and back in every few minutes, cancelling its hold and
            # re-holding it at the back of the queue.
            in_zone = getattr(f, "_in_zone", False)
            zone_nm = self.ARR_ZONE_NM + (self.ZONE_EXIT_MARGIN_NM if in_zone else 0.0)
            path_zone_nm = self.ARR_ZONE_NM + (self.ZONE_EXIT_PATH_MARGIN_NM if in_zone else 0.0)
            # Cheap straight-line pre-filter before walking the route
            if _distance_nm(f.lat, f.lon, f.dst_lat, f.dst_lon) > zone_nm:
                f.gs_cap = None
                f._holding = False
                f._released = False
                f._in_zone = False
                # A runway belongs to the arrival zone only: a stale one far
                # out pins the descent floor to the field and hides the
                # aircraft from the watchdog.
                if f.rwy is not None and f.phase != _APPROACH:
                    f.rwy = None
                    f._ils_side = None
                    f._fix_orbit = False
                continue
            # Landing runway is assigned on entering the arrival zone, so each
            # runway is sequenced on its own.
            if f.rwy is not None and f.phase != _APPROACH:
                # Drop a stale assignment (e.g. from an older saved state)
                current = {r["id"]: r for r in _landing_runways(f.dst_name)}
                if f.rwy["id"] == getattr(f, "_divert_rwy", None) and not _rwy_closed(f.dst_name, f.rwy["id"]):
                    pass                     # runway chosen by a divert command
                elif f.rwy["id"] not in current:
                    f.rwy = None
                else:
                    f.rwy = current[f.rwy["id"]]
            if f.rwy is None:
                f.rwy = _assign_landing_runway(f)
            if f.rwy is None and _airport_closed(f.dst_name):
                # Every runway closed: hold until one reopens
                if not getattr(f, "_holding", False):
                    f._holding = True
                    f._hold_start = now
                    f._hold_pos = None
                    f._hold_release_s = None
                    _log_event("hold_entered", f, airport=f.dst_name,
                               reason="no_open_runway", hold_type="arrival")
                    print(f"[ATC-HOLD {time.strftime('%H:%M:%S')}] {f.flight.strip()} "
                          f"holding: {f.dst_name} has no open runway")
                f.gs_cap = self.HOLD_GS
                continue
            path = self._path_nm(f)
            if path > path_zone_nm and f.phase != _APPROACH:
                f.gs_cap = None
                f._holding = False
                f._released = False
                f._in_zone = False
                continue
            f._in_zone = True
            gs = max(getattr(f, "_effective_gs", f.gs), 120.0)
            key = (f.dst_name, f.rwy["id"] if f.rwy else None)
            by_dst.setdefault(key, []).append([path / gs * 3600.0, path, f])

        if not hasattr(self, "_hold_released"):
            self._hold_released = {}    # (dst, rwy) -> time the last holder was released

        for dst, group in by_dst.items():
            # No holding within HOLD_NO_NM of the field: a hold that has drifted
            # inside it ends, and the aircraft absorbs any delay by slowing
            for x in group:
                f = x[2]
                if (getattr(f, "_holding", False)
                        and _distance_nm(f.lat, f.lon, f.dst_lat, f.dst_lon) < self.HOLD_NO_NM):
                    f._holding = False
                    f._released = True
                    f._stack_alt = None
                    _log_event("hold_cancelled", f, airport=dst[0],
                               reason="inside_hold_minimum",
                               held_s=round(now-getattr(f,"_hold_start",now),1))
                    print(f"[ATC-HOLD {time.strftime('%H:%M:%S')}] {f.flight.strip()} "
                          f"hold cancelled inside {self.HOLD_NO_NM:.0f}nm of {dst[0]}; slowing instead")
            holders = sorted((x for x in group if getattr(x[2], "_holding", False)),
                             key=lambda x: getattr(x[2], "_hold_start", now))
            seq = [x for x in group if not getattr(x[2], "_holding", False)]

            # 1. Release at most one holder (first in, first out) per SEP_S,
            #    and only if it fits behind the traffic already sequenced.
            if holders and now - self._hold_released.get(dst, 0.0) >= self.SEP_S:
                eta, path, f = holders[0]
                eta_slow = path / self.MIN_GS * 3600.0
                ahead = [x[0] for x in seq if x[0] <= eta_slow]
                fits = not ahead or eta_slow >= max(ahead) + self.SEP_S
                held_for = now - getattr(f, "_hold_start", now)
                if fits or held_for > self.HOLD_MAX_S:
                    held_s=held_for
                    f._holding = False
                    f._no_hold_until = now + 180.0  # don't put it straight back in
                    # ...nor later: a released holder absorbs any further delay by
                    # slowing. Re-holding it (newer arrivals closer in push its
                    # slot back) restarted its hold clock at the back of the
                    # queue, so holders cycled hold -> release -> hold and the
                    # runways starved while hundreds orbited.
                    f._released = True
                    self._hold_released[dst] = now
                    holders.pop(0)
                    seq.append([eta, path, f])
                    _log_event("hold_released", f, airport=dst[0],
                               reason="max_duration" if held_s > self.HOLD_MAX_S else "fit_for_sequence",
                               held_s=round(held_s,1), rwy=dst[1])
            # Queue position for display: 1 = next to be released. Releases go
            # one per SEP_S, so a holder's earliest release is roughly
            # (time until the next release slot) + SEP_S per holder ahead of it.
            next_slot = max(0.0, self.SEP_S - (now - self._hold_released.get(dst, 0.0)))
            for pos, (_, _, f) in enumerate(holders, start=1):
                f.gs_cap = self.HOLD_GS
                f._hold_pos = pos
                f._hold_of = len(holders)
                # ...but nobody holds past HOLD_MAX_S: it is let out then regardless
                held = now - getattr(f, "_hold_start", now)
                f._hold_release_s = min(next_slot + (pos - 1) * self.SEP_S,
                                        max(0.0, self.HOLD_MAX_S - held))
                if f.phase == _APPROACH:            # never hold on approach
                    f._holding = False

            # 2. Sequence everyone else; aircraft on approach keep the front.
            seq.sort(key=lambda x: (x[2].phase != _APPROACH, x[0]))
            slot_prev = None
            for eta, path, f in seq:
                slot = eta if slot_prev is None else max(eta, slot_prev + self.SEP_S)
                # Latest arrival this aircraft can make by slowing to MIN_GS
                eta_slow = path / self.MIN_GS * 3600.0
                if f.phase == _APPROACH:
                    f._released = False     # on the localizer: a go-around is sequenced afresh
                can_hold = (f.phase != _APPROACH and path >= self.HOLD_MIN_NM
                            and _distance_nm(f.lat, f.lon, f.dst_lat, f.dst_lon) >= self.HOLD_NO_NM
                            and not getattr(f, "_released", False)
                            and now >= getattr(f, "_no_hold_until", 0.0))
                if can_hold and eta_slow < slot - 20.0:
                    # Can't absorb the delay by slowing: hold. A holder takes no
                    # slot, so the traffic behind it may pass.
                    f._holding = True
                    f._hold_start = now
                    f._hold_delay_s = slot - eta_slow
                    f._hold_pos = None              # numbered on the next tick
                    f.gs_cap = self.HOLD_GS
                    _log_event("hold_entered", f, airport=dst[0], rwy=dst[1],
                               reason="arrival_spacing", hold_type="arrival",
                               required_delay_s=round(slot-eta_slow,1),
                               distance_nm=round(path,1))
                    print(f"[ATC-HOLD {time.strftime('%H:%M:%S')}] {f.flight.strip()} "
                          f"holding {path:.0f}nm from {dst[0]} rwy {dst[1] or '-'}, needs "
                          f"{slot - eta_slow:.0f}s delay")
                    continue
                if slot_prev is None or slot <= eta:
                    f.gs_cap = None                 # leader, or gap already enough
                else:
                    required = path / slot * 3600.0
                    f.gs_cap = max(self.MIN_GS, min(f.gs, required))
                    # If even MIN_GS can't make it, the slot is wherever we land
                    slot = max(slot, path / f.gs_cap * 3600.0)
                slot_prev = slot

        self._assign_hold_stack(now)

    def _assign_hold_stack(self, now):
        """Holding stack: an aircraft held more than STACK_AFTER_S at or below
        STACK_LOW_AGL above its destination is cleared up to a holding level,
        1000 ft apart, from the first one above that height up to STACK_TOP_FT,
        filling the least used level (lowest first). It keeps that level until
        released from the hold, then descends normally."""
        by_apt = {}
        for f in self.ifr_flights:
            if not getattr(f, "_holding", False):
                if getattr(f, "_stack_alt", None) is not None:
                    f._stack_alt = None
                continue
            by_apt.setdefault(f.dst_name, []).append(f)
        for icao, hs in by_apt.items():
            elev = AIRPORT_ELEV.get(icao, 0)
            floor = elev + self.STACK_LOW_AGL
            first = (math.floor(floor / self.STACK_STEP_FT) + 1) * self.STACK_STEP_FT
            levels = []
            lv = first
            while lv <= self.STACK_TOP_FT:
                levels.append(lv)
                lv += self.STACK_STEP_FT
            if not levels:
                continue                      # field too high for a stack below the top
            use = collections.Counter(f._stack_alt for f in hs if getattr(f, "_stack_alt", None) is not None)
            for f in sorted(hs, key=lambda f: getattr(f, "_hold_start", now)):
                if getattr(f, "_stack_alt", None) is not None:
                    continue
                if now - getattr(f, "_hold_start", now) <= self.STACK_AFTER_S:
                    continue
                if f.alt > floor + 100.0:
                    continue
                lvl = min(levels, key=lambda l: (use[l], l))
                use[lvl] += 1
                f._stack_alt = lvl
                print(f"[ATC-HOLD {time.strftime('%H:%M:%S')}] {f.flight.strip()} "
                      f"held {now - f._hold_start:.0f}s at {f.alt - elev:.0f}ft AGL: "
                      f"climb and maintain {lvl:.0f}ft in the {icao} hold")

    def _spawn_vfr(self):
        if self.max_vfr is not None and len(self.vfr_flights) >= self.max_vfr:
            return
        if self._at_total_cap():
            return
        candidates = [(h, t) for h, t in self.ga_fleet if h not in self._active_hexes]
        if not candidates:
            return
        hexid, tail = random.choice(candidates)
        f = VFRFlight(hexid, tail, self.lat, self.lon)
        self.vfr_flights.append(f)
        self._active_hexes.add(hexid)
        _log_event("spawn", f, category="VFR")

    def _spawn_ifr(self):
        if not IFR_PAIRS:
            return
        if self.max_ifr is not None and len(self.ifr_flights) + len(self._dep_queue) >= self.max_ifr:
            return
        if self._at_total_cap():
            return
        candidates = [(h, p, g) for h, p, g in self.airline_fleet if h not in self._active_hexes]
        if not candidates:
            return
        # Bias toward published-procedure pairs to hit pub_proc_ratio target.
        # Current ratio below target → try up to 5 candidates, keep first with both SID+STAR.
        current_ratio = (self._ifr_pub_proc / self._ifr_spawned) if self._ifr_spawned else 0.0
        need_pub = current_ratio < self.pub_proc_ratio
        f = None
        for attempt in range(5 if need_pub else 1):
            hexid, prefix, _ = random.choice(candidates)
            pool = AIRLINE_PAIR_POOLS.get(prefix)  # None → use default IFR_PAIRS
            try:
                candidate_f = IFRFlight(hexid, prefix, self.lat, self.lon, pair_pool=pool)
            except SquawkAllocationError as e:
                now = _real_time.time()
                if now - getattr(self, "_last_squawk_exhaustion_log", 0) >= 60:
                    print(f"[piaware-sim] cannot spawn IFR flight: {e}", flush=True)
                    self._last_squawk_exhaustion_log = now
                return
            if not need_pub or (candidate_f.sid and candidate_f.star) or attempt == 4:
                f = candidate_f
                break
            candidate_f.release()
        self._ifr_spawned += 1
        if f.sid and f.star:
            self._ifr_pub_proc += 1
        # Wait at the departure airport until a runway is clear (see _release_departures)
        f._queued_at = time.time()
        self._dep_queue.append(f)
        self._active_hexes.add(f.hex)
        _log_event("departure_queued", f, airport=f.dep_name)
        self._release_departures()

    def step(self, dt):
        with self.lock:
            landed = set()

            self._update_emergencies(dt)

            converted_ifr = []
            for f in self.vfr_flights:
                f.step(dt)
                self.total_messages += 2
                if f.landed:
                    landed.add(f.hex)
                elif f.ifr_transition_fraction is not None:
                    total = _distance_nm(f.dep_lat, f.dep_lon, f.dst_lat, f.dst_lon)
                    remaining = _distance_nm(f.lat, f.lon, f.dst_lat, f.dst_lon)
                    if total and remaining <= total * (1.0 - f.ifr_transition_fraction):
                        converted = self._vfr_to_ifr(f)
                        if converted:
                            converted_ifr.append(converted)
            converted_hexes = {f.hex for f in converted_ifr}
            self.vfr_flights = [f for f in self.vfr_flights if not f.landed and f.hex not in converted_hexes]
            self.ifr_flights.extend(converted_ifr)

            self._arrival_spacing()
            if self._dep_queue:
                self._release_departures()

            ifr_just_landed = []
            converted_vfr = []
            for f in self.ifr_flights:
                previous_wpt_idx = f.wpt_idx
                f.step(dt)
                self._procedure_squawk_changes(f, previous_wpt_idx)
                self.total_messages += 3
                if f.landed:
                    ifr_just_landed.append(f)
                    f.release()
                    landed.add(f.hex)
                elif f._vfr_cancel_pending and not f.normal_squawk:
                    converted = self._ifr_to_vfr(f)
                    if converted:
                        converted_vfr.append(converted)
            converted_hexes = {f.hex for f in converted_vfr}
            self.ifr_flights = [f for f in self.ifr_flights if not f.landed and f.hex not in converted_hexes]
            self.vfr_flights.extend(converted_vfr)
            if ifr_just_landed:
                _log_landings(ifr_just_landed)

            self._active_hexes -= landed

            # Watchdog: fix aircraft heading away from their destination.
            # Runs every 60 s. Finds IFR aircraft in DESCEND/CRUISE/APPROACH that are
            # heading >90° away from their destination, snaps them back on course, and
            # advances wpt_idx to the nearest remaining waypoint.
            self._watchdog_acc = getattr(self, '_watchdog_acc', 0.0) + dt
            if self._watchdog_acc >= 60.0:
                self._watchdog_acc = 0.0
                ts = time.strftime('%H:%M:%S')
                fixed = 0
                for f in self.ifr_flights:
                    if f.phase in (_LANDED,):
                        continue
                    # Leave arrivals under ATC control alone: vectors to the
                    # intercept fix, holds, fix orbits and go-arounds all point
                    # away from the airport on purpose.
                    # (an assigned runway counts only inside the arrival zone,
                    #  covered by the distance test below)
                    if (getattr(f, "_holding", False)
                            or getattr(f, "_ga_from", None)
                            or (f._from_vfr and not f._vfr_cancel_decided)
                            or getattr(f, "_dep_crs", None) is not None
                            or _distance_nm(f.lat, f.lon, f.dep_lat, f.dep_lon) <= 30.0
                            or _distance_nm(f.lat, f.lon, f.dst_lat, f.dst_lon) <= self.ARR_ZONE_NM):
                        continue
                    dist = _distance_nm(f.lat, f.lon, f.dst_lat, f.dst_lon)
                    brg_to_dst = _bearing(f.lat, f.lon, f.dst_lat, f.dst_lon)
                    off = abs((brg_to_dst - f.track + 540) % 360 - 180)
                    # Only intervene when clearly heading wrong way AND not close to destination
                    if off > 90 and dist > 20.0:
                        f.track = brg_to_dst
                        f._go_around_until = 0
                        # Advance wpt_idx to nearest waypoint that is between aircraft and destination
                        best_idx = len(f.waypoints)
                        best_dist = dist
                        for i, (wlat, wlon) in enumerate(f.waypoints):
                            d_wpt_to_dst = _distance_nm(wlat, wlon, f.dst_lat, f.dst_lon)
                            d_ac_to_wpt  = _distance_nm(f.lat, f.lon, wlat, wlon)
                            if d_wpt_to_dst < dist and d_ac_to_wpt < best_dist:
                                best_dist = d_ac_to_wpt
                                best_idx = i
                        f.wpt_idx = best_idx
                        # Re-enter cruise/climb if past TOD so the altitude can recover
                        if dist > IFR_TOD_NM and f.phase == _DESCEND:
                            f.phase = _CLIMB
                            if not f.target_alt:
                                f.target_alt = float(random.choice(IFR_CRUISE_ALT))
                        fixed += 1
                        _log_event("course_correction", f,
                                   correction_type="watchdog",
                                   previous_heading=round((brg_to_dst - off) % 360, 1),
                                   corrected_heading=round(brg_to_dst, 1),
                                   course_error_deg=round(off, 1),
                                   distance_nm=round(dist, 1),
                                   waypoint_index=f.wpt_idx)
                        print(f"[WATCHDOG {ts}] {f.flight.strip()} {f.dep_name}->{f.dst_name} "
                              f"was off by {off:.0f}° at {dist:.0f}nm — corrected, wpt_idx={f.wpt_idx}", flush=True)
                if fixed:
                    print(f"[WATCHDOG {ts}] fixed {fixed} wrong-direction aircraft", flush=True)

            self._vfr_acc += dt * (self.vfr_per_minute / 60.0)
            while self._vfr_acc >= 1.0:
                self._vfr_acc -= 1.0
                self._spawn_vfr()

            self._ifr_acc += dt * (self.ifr_per_minute / 60.0)
            while self._ifr_acc >= 1.0:
                self._ifr_acc -= 1.0
                self._spawn_ifr()

    def _deconflict_loop(self, interval=5.0):
        """Background thread: scan for IFR/IFR and IFR/VFR conflicts every `interval` seconds.
        Snapshots flight state under the lock, then scans outside the lock to avoid blocking HTTP."""
        CONF_H = 3.0
        CONF_V = 1000
        APPROX = 0.08
        while True:
            time.sleep(interval)
            ts = time.strftime('%H:%M:%S')
            print(f'[deconflict {ts}]', flush=True)
            # Snapshot positions under lock — release before O(n²) scan
            with self.lock:
                enroute = [(f, f.lat, f.lon, f.alt, f.target_alt)
                           for f in self.ifr_flights
                           if f.alt >= 10000 and f.phase in (_CLIMB, _CRUISE)]
                vfr_hi  = [(f, f.lat, f.lon, f.alt, None)
                           for f in self.vfr_flights if f.alt >= 10000]
            enroute_ids = set(id(t[0]) for t in enroute)
            pairs = [(e1, e2) for i, e1 in enumerate(enroute)
                     for e2 in enroute[i+1:]] +                     [(e_ifr, e_vfr) for e_ifr in enroute for e_vfr in vfr_hi]
            resolutions = []
            lateral_targets = set()
            for t1, t2 in pairs:
                f1, lat1, lon1, alt1, tgt1 = t1
                f2, lat2, lon2, alt2, tgt2 = t2
                if abs(lat1 - lat2) > APPROX:
                    continue
                cos_lat = max(0.1, math.cos(math.radians(lat1)))
                if abs(lon1 - lon2) > APPROX / cos_lat:
                    continue
                if abs(alt1 - alt2) >= CONF_V:
                    continue
                if _distance_nm(lat1, lon1, lat2, lon2) >= CONF_H:
                    continue
                f1_ifr = id(f1) in enroute_ids
                f2_ifr = id(f2) in enroute_ids
                sep_nm = _distance_nm(lat1, lon1, lat2, lon2)
                kind = 'IFR/VFR' if (f1_ifr != f2_ifr) else 'IFR/IFR'
                if f1_ifr and f2_ifr:
                    candidates = sorted(
                        (f1, f2),
                        key=lambda flight: (
                            self._separation_vector_active(flight),
                            flight.hex
                        ),
                        reverse=False
                    )
                    target = next((flight for flight in candidates
                                   if id(flight) not in lateral_targets
                                   and not self._separation_vector_active(flight)), None)
                    if target is not None:
                        other_f = f2 if target is f1 else f1
                        target_heading = target.track
                        other_bearing = _bearing(target.lat, target.lon, other_f.lat, other_f.lon)
                        relative = (other_bearing - target_heading + 540.0) % 360.0 - 180.0
                        turn = -45.0 if relative >= 0 else 45.0
                        vector_bearing = (target_heading + turn) % 360.0
                        fix_lat, fix_lon = _dest_point(target.lat, target.lon, vector_bearing, 12.0)
                        fix_name = f"SEP{target.hex[-4:].upper()}"
                        detail = {
                            "conflict_kind": kind,
                            "other_flight": other_f.flight.strip(),
                            "other_hex": other_f.hex,
                            "other_alt": round(other_f.alt),
                            "sep_nm": round(sep_nm, 2),
                            "dalt_ft": round(abs(f1.alt - f2.alt)),
                            "resolution": f"fly {target.flight.strip()} to {fix_name}",
                            "fix": fix_name,
                            "fix_lat": round(fix_lat, 5),
                            "fix_lon": round(fix_lon, 5),
                            "vector_bearing": round(vector_bearing, 1),
                            "vector_nm": 12.0
                        }
                        log = (f'[ATC-CONF {ts}] {kind} CONFLICT {f1.flight.strip()} / '
                               f'{f2.flight.strip()}: sep={sep_nm:.1f}nm  '
                               f'dalt={abs(alt1-alt2):.0f}ft  -> FLY '
                               f'{target.flight.strip()} TO {fix_name} '
                               f'({vector_bearing:.0f}° / 12nm)')
                        lateral_targets.add(id(target))
                        resolutions.append(("lateral", target, fix_name, fix_lat, fix_lon,
                                            log, detail))
                    continue
                if f1_ifr and not f2_ifr:
                    lower_t, upper_t = t1, t2
                elif f2_ifr and not f1_ifr:
                    lower_t, upper_t = t2, t1
                else:
                    lower_t, upper_t = (t1, t2) if alt1 <= alt2 else (t2, t1)
                lower_f, _, _, lower_alt, lower_tgt = lower_t
                _, _, _, upper_alt, _ = upper_t
                new_alt = min(42000, round((lower_alt + 1000) / 1000) * 1000)
                if (lower_tgt or lower_alt) < new_alt:
                    log = (f'[ATC-CONF {ts}] {kind} CONFLICT {lower_f.flight.strip()} / {t2[0].flight.strip() if lower_t is t1 else t1[0].flight.strip()}: '
                           f'sep={sep_nm:.1f}nm  dalt={abs(alt1-alt2):.0f}ft  '
                           f'-> CLIMB {lower_f.flight.strip()} {lower_alt:.0f}ft -> {new_alt}ft')
                    other_f = upper_t[0]
                    detail = {"conflict_kind": kind, "other_flight": other_f.flight.strip(),
                              "other_hex": other_f.hex,
                              "other_alt": round(upper_alt),
                              "sep_nm": round(sep_nm, 2), "dalt_ft": round(abs(alt1 - alt2)),
                              "resolution": f"climb {lower_f.flight.strip()} to {new_alt} ft"}
                    resolutions.append(("vertical", lower_f, new_alt, None, None, log, detail))
            # Apply resolutions under lock
            if resolutions:
                with self.lock:
                    for resolution, target, value, lat, lon, log, detail in resolutions:
                        if resolution == "lateral":
                            if target not in self.ifr_flights or self._separation_vector_active(target):
                                continue
                            idx = max(0, min(getattr(target, "wpt_idx", 0), len(target.waypoints)))
                            target.waypoints = list(target.waypoints[:idx]) + [
                                (lat, lon)
                            ] + list(target.waypoints[idx:])
                            target.wpt_idx = idx
                            target.track = _bearing(target.lat, target.lon, lat, lon)
                            target._fp_cache = None
                            target._fp_cache_key = None
                            target._send_to_fix = {
                                "name": value,
                                "lat": lat,
                                "lon": lon,
                                "at": time.time(),
                                "reason": "separation"
                            }
                            print(log)
                            _log_incident("conflict", target, **detail)
                        else:
                            if target.target_alt < value:
                                print(log)
                                _log_incident("conflict", target, **detail)
                                target.target_alt = float(value)
                                target.phase = _CLIMB

    @staticmethod
    def _separation_vector_active(flight):
        vector = getattr(flight, "_send_to_fix", None)
        if not vector or vector.get("reason") != "separation":
            return False
        if time.time() - float(vector.get("at", 0)) > 180:
            return False
        idx = getattr(flight, "wpt_idx", 0)
        if idx >= len(flight.waypoints):
            return False
        target = flight.waypoints[idx]
        return (abs(float(target[0]) - float(vector["lat"])) < 0.0001
                and abs(float(target[1]) - float(vector["lon"])) < 0.0001)

    def aircraft_json(self):
        with self.lock:
            all_ac = [f.to_json() for f in self.vfr_flights] + \
                     [f.to_json() for f in self.ifr_flights]
            return json.dumps({
                "now": round(_real_time.time(), 1),   # feed stays on wall time for the server's records
                "sim_now": round(time.time(), 1),
                "sim_speed": time.speed,
                "messages": self.total_messages,
                "aircraft": all_ac,
            })

    def record_history(self):
        snapshot = self.aircraft_json()
        with self.lock:
            if len(self._history) < HISTORY_SIZE:
                self._history.append(snapshot)
            else:
                self._history[self._next_history] = snapshot
            self._next_history = (self._next_history + 1) % HISTORY_SIZE

    def history_json(self, index):
        with self.lock:
            return self._history[index] if 0 <= index < len(self._history) else None

    def collect_history(self, stop_event):
        while not stop_event.wait(HISTORY_INTERVAL_SECONDS):
            self.record_history()

    def aircraft_for_hex(self, hexid):
        with self.lock:
            for f in list(self.vfr_flights) + list(self.ifr_flights):
                if f.hex == hexid:
                    return f.to_json()
        return None

    def flightplans_json(self):
        with self.lock:
            plans = [f.flightplan_json() for f in self.vfr_flights] + \
                    [f.flightplan_json() for f in self.ifr_flights] + \
                    [dict(f.flightplan_json(), phase="departure_queue",
                          queued_at=getattr(f, "_queued_at", None))
                     for f in self._dep_queue]
            return json.dumps({"now": round(time.time(), 1), "flightplans": plans})

    def flightplan_for_hex(self, hexid):
        with self.lock:
            for f in self.vfr_flights:
                if f.hex == hexid:
                    return json.dumps(f.flightplan_json())
            for f in self.ifr_flights:
                if f.hex == hexid:
                    return json.dumps(f.flightplan_json())
        return None

    def save_state(self, path=STATE_PATH):
        with self.lock:
            flights = [f.to_state() for f in self.vfr_flights] + \
                      [f.to_state() for f in self.ifr_flights]
            # Departures still on the ground, in queue order, with when they joined it
            dep_queue = [dict(f.to_state(), queued_at=getattr(f, "_queued_at", None),
                              inserted_dep=bool(getattr(f, "_inserted_dep", False)))
                         for f in self._dep_queue]
            emergency_acc = self._emergency_acc
        state = {
            "saved_at": time.time(),
            "sim_clock": time.time(),
            "wall_clock": _real_time.time(),
            "total_messages": self.total_messages,
            "vfr_acc": self._vfr_acc,
            "ifr_acc": self._ifr_acc,
            "emergency_acc": emergency_acc,
            "runway_closures": _RWY_CLOSED,
            "approach_overrides": _LANDING_OVERRIDE,
            "star_closures": _STAR_CLOSED,
            "spacing": {"mode": _SPACING["mode"], "value": _SPACING["value"]},
            "speeds": {"ils_min_kt": ILS_MIN_KT, "ils_max_kt": APPROACH_GS_FAR_KT, "landing_kt": APPROACH_GS_NEAR_KT},
            "flights": flights,
            "dep_queue": dep_queue,
        }
        # Write to a temp file and atomically swap it in, so a kill mid-write
        # can never leave a truncated/partial sim_state.json behind.
        tmp = path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(state, fh)
            os.replace(tmp, path)
            print(f"[piaware-sim] state saved ({len(flights)} flights"
                  + (f", {len(dep_queue)} queued for takeoff" if dep_queue else "") + f" → {path})")
        except OSError as e:
            print(f"[piaware-sim] WARNING: could not save state: {e}")

    def load_state(self, path=STATE_PATH):
        try:
            with open(path, encoding="utf-8") as fh:
                state = json.load(fh)
        except FileNotFoundError:
            return
        except (OSError, ValueError) as e:
            # Don't start silently empty and then autosave over the evidence:
            # keep the unreadable file aside and say so.
            bad = path + f".corrupt-{int(time.time())}"
            try:
                os.replace(path, bad)
            except OSError:
                bad = "(could not move it aside)"
            print(f"[piaware-sim] WARNING: could not read saved state ({e}); "
                  f"starting empty. Bad file kept as {bad}", flush=True)
            return
        # Carry on from the saved sim time if it is ahead of the wall clock
        # (a --speed run), plus the real time since the save.
        if state.get("sim_clock") and state.get("wall_clock"):
            ahead = float(state["sim_clock"]) - float(state["wall_clock"])
            if ahead > 1.0:
                time.set(sim_now=_real_time.time() + ahead)
                print(f"[piaware-sim] sim clock is {ahead / 60:.0f} min ahead of the wall clock "
                      f"(from an earlier --speed run); carrying on from "
                      f"{time.strftime('%H:%M:%S')}", flush=True)
        spd = state.get("speeds")
        if isinstance(spd, dict):
            try:
                set_speeds(**{k: spd.get(k) for k in SPEED_LIMITS})
                print(f"[piaware-sim] approach speeds restored: ILS {ILS_MIN_KT:g}-{APPROACH_GS_FAR_KT:g} kt, "
                      f"landing {APPROACH_GS_NEAR_KT:g} kt")
            except ValueError:
                pass
        sp = state.get("spacing")
        if isinstance(sp, dict):
            try:
                set_spacing(sp.get("mode"), sp.get("value"))
                if (_SPACING["mode"], _SPACING["value"]) != ("seconds", RUNWAY_SEP_S):
                    print(f"[piaware-sim] landing spacing restored: {_SPACING['value']:g} "
                          f"{_SPACING['mode']} ({_sep_s():.0f}s)")
            except ValueError:
                pass
        # STAR closures first: restored flights re-pick their STAR below
        stars = state.get("star_closures") or {}
        if isinstance(stars, dict):
            _STAR_CLOSED.clear()
            _STAR_CLOSED.update({k: dict(v) for k, v in stars.items() if isinstance(v, dict) and v})
            if _STAR_CLOSED:
                print(f"[piaware-sim] STAR closures restored: "
                      + "; ".join(f"{a} {', '.join(sorted(v))}" for a, v in _STAR_CLOSED.items()))
        loaded = 0
        for d in state.get("flights", []):
            try:
                if d.get("phase") == _LANDED:
                    continue
                if d["type"] == "VFR":
                    f = VFRFlight.from_state(d)
                    self.vfr_flights.append(f)
                    self._active_hexes.add(f.hex)
                    loaded += 1
                elif d["type"] == "IFR":
                    f = IFRFlight.from_state(d)
                    if f.phase != _APPROACH:  # don't rebuild plan for aircraft already on approach
                        f.adopt_intl_plan()
                        f.repair_flightplan()
                    _assigned_squawks.add(f.normal_squawk or f.squawk)
                    self.ifr_flights.append(f)
                    self._active_hexes.add(f.hex)
                    loaded += 1
            except (KeyError, TypeError):
                pass
        # Departures waiting on the ground: back in the queue as filed, in order
        queued = 0
        for d in state.get("dep_queue") or []:
            try:
                if d.get("hex") in self._active_hexes:
                    continue
                f = IFRFlight.from_state(d)
                f._queued_at = d.get("queued_at") or time.time()
                f._inserted_dep = bool(d.get("inserted_dep"))
                _assigned_squawks.add(f.squawk)
                self._dep_queue.append(f)
                self._active_hexes.add(f.hex)
                queued += 1
            except (KeyError, TypeError, ValueError):
                pass
        if queued:
            print(f"[piaware-sim] restored {queued} departures queued for takeoff")
        self._vfr_acc = state.get("vfr_acc", 0.0)
        self._ifr_acc = state.get("ifr_acc", 0.0)
        self._emergency_acc = state.get("emergency_acc", 0.0)
        closures = state.get("runway_closures") or {}
        if isinstance(closures, dict):
            _RWY_CLOSED.clear()
            _RWY_CLOSED.update({k: dict(v) for k, v in closures.items() if isinstance(v, dict) and v})
            _RWY_CLOSURE_VER[0] += 1
            if _RWY_CLOSED:
                print(f"[piaware-sim] runway closures restored: "
                      + "; ".join(f"{a} {', '.join(sorted(v))}" for a, v in _RWY_CLOSED.items()))
        ovr = state.get("approach_overrides") or {}
        if isinstance(ovr, dict):
            _LANDING_OVERRIDE.clear()
            _LANDING_OVERRIDE.update({k: [str(i) for i in v] for k, v in ovr.items() if isinstance(v, list) and v})
            _RWY_CLOSURE_VER[0] += 1
            if _LANDING_OVERRIDE:
                print(f"[piaware-sim] approaches restored: "
                      + "; ".join(f"{a} {', '.join(v)}" for a, v in _LANDING_OVERRIDE.items()))
        self.total_messages = state.get("total_messages", 0)
        if loaded:
            print(f"[piaware-sim] restored {loaded} flights from {path}")
        if self.max_vfr is not None and len(self.vfr_flights) > self.max_vfr:
            excess = self.vfr_flights[self.max_vfr:]
            self.vfr_flights = self.vfr_flights[:self.max_vfr]
            for f in excess:
                self._active_hexes.discard(f.hex)
            print(f"[piaware-sim] trimmed VFR to {self.max_vfr} (removed {len(excess)})")

    # ---- Flight insertion API ---------------------------------------------
    INSERT_MAX = 1000                    # flights per request
    INSERT_AIRLINES = ["AAL", "UAL", "DAL", "SKW", "SWA", "JBU", "ASA", "ENY", "RPA", "FFT"]

    @classmethod
    def _insert_airline(cls, dep, dst):
        """An airline for an inserted flight that serves both airports in
        airline-networks.json (so no Southwest into O'Hare); then any airline
        in that file serving both; then one serving the international end
        (Singapore Airlines for Singapore-O'Hare); then one serving dst, then
        dep; never one whose network leaves out both airports, if avoidable."""
        def serves(p, *apts):
            net = _AIRLINE_NETWORKS_RAW.get(p)
            return isinstance(net, dict) and all(a in net.get("airports", []) for a in apts)
        everyone = [p for p in _AIRLINE_NETWORKS_RAW if not p.startswith("_")]
        intl = tuple(a for a in (dep, dst) if a in INTL_AIRPORTS)
        steps = [(cls.INSERT_AIRLINES, (dep, dst)), (everyone, (dep, dst))]
        steps += [(everyone, (a,)) for a in intl]
        steps += [(cls.INSERT_AIRLINES, (dst,)), (cls.INSERT_AIRLINES, (dep,)),
                  (everyone, (dst,)), (everyone, (dep,))]
        for pool, apts in steps:
            ok = [p for p in pool if serves(p, *apts)]
            if ok:
                return random.choice(ok)
        return random.choice([p for p in cls.INSERT_AIRLINES if p not in _AIRLINE_NETWORKS_RAW]
                             or cls.INSERT_AIRLINES)

    @staticmethod
    def _airport_pos(icao):
        icao = (icao or "").upper()
        for a in IFR_AIRPORTS + GA_AIRPORTS:
            if a[0] == icao:
                return float(a[1]), float(a[2])
        return None

    def insert_flights(self, spec):
        """Insert IFR flights on demand (POST /data/flights).

        spec is one flight, a list of flights, or {"flights": [...]}. Each item:
          dst      destination ICAO (required, must be a sim airport)
          dep      departure ICAO (default: random other airport)
          count    how many to make from this item (default 1)
          lat, lon position; if omitted, a random spot on the dep->dst line
                   between min_nm and max_nm from dst (default 35-120 nm),
                   within ±spread_deg of that bearing (default 18)
          alt      feet (default: random 6000-17000; 5000-10000 inside 50 nm),
                   or alt_min / alt_max
          gs       knots (default 300); phase: descend|cruise (default descend
                   within 200 nm of dst, else cruise), or "departure": on the
                   ground at dep, queued for takeoff under the departure rules
                   with a filed SID/route/STAR (position, alt and gs ignored)
          flight, hex, squawk  optional; generated if missing (count must be 1
                   to give flight or hex)
        Returns (inserted, errors): summaries of the new flights, and
        {"index", "error"} for items that were rejected."""
        items = spec.get("flights", spec) if isinstance(spec, dict) else spec
        if isinstance(items, dict):
            items = [items]
        if not isinstance(items, list):
            return [], [{"index": None, "error": "body must be a flight, a list, or {\"flights\": [...]}"}]
        total = 0
        for it in items:
            if isinstance(it, dict):
                try:
                    total += max(1, int(it.get("count", 1)))
                except (TypeError, ValueError):
                    pass
        if total > self.INSERT_MAX:
            return [], [{"index": None, "error": f"at most {self.INSERT_MAX} flights per request ({total} asked)"}]

        inserted, errors, new = [], [], []
        now = time.time()
        with self.lock:
            used = set(self._active_hexes) | {f.hex for f in self.ifr_flights} | {f.hex for f in self.vfr_flights}
            for i, it in enumerate(items):
                item_new, item_out = [], []
                try:
                    if not isinstance(it, dict):
                        raise ValueError("each flight must be an object")
                    dst = str(it.get("dst", "")).upper()
                    dpos = self._airport_pos(dst)
                    if not dpos:
                        raise ValueError(f"unknown destination airport {dst!r}")
                    count = int(it.get("count", 1))
                    if count < 1:
                        raise ValueError("count must be 1 or more")
                    if count > 1 and (it.get("hex") or it.get("flight")):
                        raise ValueError("flight and hex can only be given when count is 1")
                    min_nm = float(it.get("min_nm", 35.0)); max_nm = float(it.get("max_nm", 120.0))
                    spread = float(it.get("spread_deg", 18.0))
                    if not (0 <= min_nm <= max_nm):
                        raise ValueError("need 0 <= min_nm <= max_nm")
                    phase = it.get("phase")
                    if phase not in (None, _DESCEND, _CRUISE, "departure"):
                        raise ValueError("phase must be 'descend', 'cruise' or 'departure'")
                    for _ in range(count):          # an item goes in whole or not at all
                        dep = str(it.get("dep") or "").upper()
                        if not dep:
                            dep = random.choice([a[0] for a in _NA_AIRPORTS if a[0] != dst])
                        ppos = self._airport_pos(dep)
                        if not ppos:
                            raise ValueError(f"unknown departure airport {dep!r}")
                        if phase == "departure":
                            # On the ground at dep, queued for takeoff like a spawned flight
                            if dep == dst:
                                raise ValueError("dep and dst must differ")
                            sid = str(it.get("sid") or "").upper()
                            star = str(it.get("star") or "").upper()
                            sid_info = next((p for p in SIDS_STARS.get(dep, {}).get("sids", [])
                                             if p["name"].upper() == sid), None)
                            star_info = next((p for p in SIDS_STARS.get(dst, {}).get("stars", [])
                                              if p["name"].upper() == star), None)
                            if not sid:
                                raise ValueError("sid is required for ground departures")
                            if sid_info is None:
                                raise ValueError(f"unknown SID {sid!r} for departure airport {dep}")
                            if not star:
                                raise ValueError("star is required for ground departures")
                            if star_info is None:
                                raise ValueError(f"unknown STAR {star!r} for destination airport {dst}")
                            while True:
                                hx = f"{random.randint(0xA00000, 0xAFFFFF):06x}"
                                if hx not in used:
                                    break
                            used.add(hx)
                            pair = ((dep, ppos[0], ppos[1]), (dst, dpos[0], dpos[1]))
                            f = IFRFlight(hx, self._insert_airline(dep, dst),
                                          self.lat, self.lon, pair_pool=[pair])
                            f.sid = sid
                            f.sid_trans = None
                            f.star = star
                            f.star_trans = None
                            f._procedure_selection_explicit = True
                            sid_full = _sid_waypoints_full(dep, sid, None)
                            star_full = _star_waypoints_full(dst, star, None)
                            f.waypoints = ([(w["lat"], w["lon"]) for w in sid_full]
                                           + [(w["lat"], w["lon"]) for w in star_full])
                            f.wpt_idx = 0
                            f._queued_at = now
                            f._inserted_dep = True
                            item_new.append(f)
                            item_out.append({"hex": hx, "flight": f.flight.strip(), "dep": dep, "dst": dst,
                                             "lat": round(ppos[0], 4), "lon": round(ppos[1], 4), "alt": 0,
                                             "dist_nm": round(_distance_nm(ppos[0], ppos[1], dpos[0], dpos[1]), 1),
                                             "phase": "departure_queue", "sid": f.sid, "star": f.star})
                            continue
                        if "lat" in it and "lon" in it:
                            lat, lon = float(it["lat"]), float(it["lon"])
                            if not (-90 <= lat <= 90 and -180 <= lon <= 180):
                                raise ValueError("lat/lon out of range")
                        else:
                            brg = _bearing(dpos[0], dpos[1], ppos[0], ppos[1]) + random.uniform(-spread, spread)
                            nm = random.uniform(min_nm, max_nm)
                            lat = dpos[0] + nm / 60.0 * math.cos(math.radians(brg))
                            lon = dpos[1] + nm / 60.0 * math.sin(math.radians(brg)) / math.cos(math.radians(dpos[0]))
                        dist = _distance_nm(lat, lon, dpos[0], dpos[1])
                        if "alt" in it:
                            alt = float(it["alt"])
                        elif "alt_min" in it or "alt_max" in it:
                            alt = float(random.randint(int(it.get("alt_min", 6000)) // 1000,
                                                       int(it.get("alt_max", 17000)) // 1000) * 1000)
                        else:
                            alt = float(random.choice(range(6000, 17001, 1000)) if dist > 50
                                        else random.choice(range(5000, 10001, 1000)))
                        if not (0 <= alt <= IFR_ALT_CEILING):
                            raise ValueError(f"alt must be 0-{IFR_ALT_CEILING}")
                        hx = str(it.get("hex") or "").lower()
                        if hx:
                            if not re.fullmatch(r"[0-9a-f]{6}", hx):
                                raise ValueError("hex must be 6 hex digits")
                            if hx in used:
                                raise ValueError(f"hex {hx} is already in use")
                        else:
                            while True:
                                hx = f"{random.randint(0xA00000, 0xAFFFFF):06x}"
                                if hx not in used:
                                    break
                        used.add(hx)
                        flight = str(it.get("flight") or
                                     f"{self._insert_airline(dep, dst)}{random.randint(100, 4999)}").upper()[:8]
                        squawk = str(it.get("squawk") or allocate_squawk())
                        _assigned_squawks.add(squawk)
                        d = {
                            "type": "IFR", "hex": hx, "flight": flight, "squawk": squawk,
                            "emergency": "none", "category": "A3", "messages": 0,
                            "center_lat": self.lat, "center_lon": self.lon,
                            "dep_name": dep, "dst_name": dst,
                            "dep_lat": ppos[0], "dep_lon": ppos[1], "dst_lat": dpos[0], "dst_lon": dpos[1],
                            "lat": lat, "lon": lon, "alt": alt, "target_alt": alt,
                            "gs": float(it.get("gs", 300.0)),
                            "track": _bearing(lat, lon, dpos[0], dpos[1]), "baro_rate": 0,
                            "phase": phase or (_DESCEND if dist <= 200 else _CRUISE),
                            "wpt_idx": 999, "rwy": None, "dep_rwy": None,
                            "dep_time": now - float(it.get("airborne_s", 2400)),
                        }
                        # International with no airway route: the rest of a North Atlantic
                        # Track (if one applies) and US airways at the North American end
                        nat = None
                        if not IFR_ROUTES.get(f"{dep}:{dst}") and _is_intl(dep, dst):
                            nat = _nat_ahead((dep, *ppos), (dst, *dpos), lat, lon)
                            full, rstr = _intl_plan((dep, *ppos), (dst, *dpos), nat[1] if nat else None,
                                                    nat[0]["id"] if nat else None)
                            ahead = [p for p in full if _distance_nm(p["lat"], p["lon"], dpos[0], dpos[1]) < dist - 5]
                            if full:
                                d.update(intl_wpts=full, intl_route=rstr)
                            if ahead:
                                d.update(wpt_idx=0, waypoints=[[p["lat"], p["lon"]] for p in ahead],
                                         track=_bearing(lat, lon, ahead[0]["lat"], ahead[0]["lon"]))
                        if nat:
                            t, pts, _, levels = nat
                            d.update(nat_track=t["id"], nat_wpts=pts)
                            if alt >= 28000 and "alt" not in it:
                                d["alt"] = d["target_alt"] = float(random.choice(levels))
                            elif alt >= 28000:
                                d["target_alt"] = float(min(levels, key=lambda lv: abs(lv - alt)))
                        f = IFRFlight.from_state(d)
                        f.repair_flightplan()
                        item_new.append(f)
                        item_out.append({"hex": hx, "flight": flight, "dep": dep, "dst": dst,
                                         "lat": round(lat, 4), "lon": round(lon, 4), "alt": round(alt),
                                         "dist_nm": round(dist, 1), "phase": f.phase})
                    new.extend(item_new)
                    inserted.extend(item_out)
                except (ValueError, TypeError, KeyError) as e:
                    for f in item_new:
                        release_squawk(f.squawk)
                    errors.append({"index": i, "error": str(e)})
            for f in new:
                if getattr(f, "_inserted_dep", False):
                    self._dep_queue.append(f)
                else:
                    self.ifr_flights.append(f)
                self._active_hexes.add(f.hex)
            if any(getattr(f, "_inserted_dep", False) for f in new):
                self._release_departures()
        if inserted:
            by = collections.Counter(f"{x['dep']}->{x['dst']}" for x in inserted)
            print(f"[INSERT {time.strftime('%H:%M:%S')}] {len(inserted)} flights: "
                  + ", ".join(f"{k} x{v}" for k, v in by.most_common()), flush=True)
        return inserted, errors

    # ---- Runway commands ---------------------------------------------------
    def runways_status(self, icao):
        """Physical runways at an airport, open/closed, and which ends are in
        use for landing right now. None if the airport has no runway data."""
        icao = icao.upper()
        if not RUNWAYS.get(icao):
            return None
        landing = {r["id"] for r in _landing_runways(icao)}
        dep_only = {r["id"] for r in _departure_only_runways(icao)}
        configured = {r["id"] for r in _configured_landing_runways(icao)}
        crs = {r["id"]: r["crs"] for r in (_rwy_with_course(icao, x["id"]) for x in RUNWAYS[icao]) if r}
        pos = {r["id"]: [round(r["lat"], 6), round(r["lon"], 6)] for r in RUNWAYS[icao]}
        out = []
        for a, b in _physical_runways(icao):
            info = _RWY_CLOSED.get(icao, {}).get(a)
            out.append({
                "runway": f"{a}/{b}" if b else a, "ends": [e for e in (a, b) if e],
                "end_crs": {e: round(crs[e]) for e in (a, b) if e in crs},
                "end_pos": {e: pos[e] for e in (a, b) if e in pos},   # threshold [lat, lon]
                "closed": info is not None,
                "since": info["since"] if info else None,
                "reason": info["reason"] if info else None,
                "landing_end": next((e for e in (a, b) if e in landing), None),
                "normal_landing_end": next((e for e in (a, b) if e in configured), None),
                "departure_end": next((e for e in (a, b) if e in dep_only), None),
            })
        return {"icao": icao, "airport_closed": _airport_closed(icao),
                "landing_rwys": sorted(landing), "normal_landing_rwys": sorted(configured),
                "departure_only_rwys": sorted(dep_only),
                "approaches_set_by_command": icao in _LANDING_OVERRIDE, "runways": out,
                "stars": self.stars_status(icao, landing)}

    def stars_status(self, icao, landing=None):
        """The airport's STARs: runways each serves, which of the runways in
        use it serves, open/closed, and flights on it now. Caller may hold the lock."""
        if landing is None:
            landing = {r["id"] for r in _landing_runways(icao)} if RUNWAYS.get(icao) else set()
        on = collections.Counter(f.star for f in self.ifr_flights
                                 if f.dst_name == icao and f.phase != _LANDED and getattr(f, "star", None))
        out = []
        for p in SIDS_STARS.get(icao, {}).get("stars", []):
            info = _STAR_CLOSED.get(icao, {}).get(p["name"])
            out.append({
                "name": p["name"], "runways": _star_runways(p),
                "serves_in_use": sorted(r for r in landing if _star_serves(p, r)),
                "closed": info is not None,
                "since": info["since"] if info else None,
                "reason": info["reason"] if info else None,
                "flights": on.get(p["name"], 0),
            })
        return {"generated": _has_generated_procs(icao), "list": out}

    def star_command(self, icao, name, action, reason=""):
        """Open or close a STAR for new arrivals. Flights already on it keep
        flying it. Refuses to close the last open STAR serving the runways in use
        while other STARs exist, so arrivals always have a published route in."""
        icao = str(icao or "").upper()
        name = str(name or "").upper()
        reason = str(reason or "")[:120]
        procs = {p["name"]: p for p in SIDS_STARS.get(icao, {}).get("stars", [])}
        if name not in procs:
            return None, f"{icao} has no STAR named {name or '(none)'}"
        with self.lock:
            closed = _STAR_CLOSED.setdefault(icao, {})
            was_closed = name in closed
            if action == "star_close" and not was_closed:
                landing = [r["id"] for r in _landing_runways(icao)] if RUNWAYS.get(icao) else []
                others = [n for n in procs if n != name and n not in closed]
                serving = [n for n in others if any(_star_serves(procs[n], r) for r in landing)]
                serves_now = any(_star_serves(procs[name], r) for r in landing)
                if not others or (serves_now and not serving):
                    if not closed:
                        _STAR_CLOSED.pop(icao, None)
                    return None, (f"{name} is the last open STAR serving "
                                  f"{'runways ' + ', '.join(landing) if landing else 'this airport'}; open another first")
                closed[name] = {"since": time.time(), "reason": reason}
            elif action == "star_open" and was_closed:
                del closed[name]
            if not closed:
                _STAR_CLOSED.pop(icao, None)
            changed = was_closed != (action == "star_close")
            status = self.runways_status(icao) if RUNWAYS.get(icao) else {"icao": icao, "stars": self.stars_status(icao)}
        if changed:
            word = "CLOSED" if action == "star_close" else "OPENED"
            print(f"[STAR {time.strftime('%H:%M:%S')}] {icao} {name} {word} for new arrivals"
                  + (f" ({reason})" if reason else ""), flush=True)
            _log_incident("star_closed" if action == "star_close" else "star_opened", None,
                          dst=icao, star=name, reason=reason or None)
        status.update({"changed": changed, "affected": []})
        return status, None

    def runway_command(self, icao, rid, action, reason="", to=None):
        """Open or close a runway and move traffic off it: aircraft on its
        approach go around; those vectored to it are re-assigned next tick.
        Returns (status dict, None) or (None, error message)."""
        if action in ("approach_on", "approach_off", "approach_reset"):
            return self._approach_command(icao, rid, action, reason)
        if action == "approach_move":
            return self.move_arrivals(icao, rid, to, reason)
        if action not in ("open", "close"):
            return None, ("action must be open, close, approach_on, approach_off, approach_reset, "
                          "approach_move, star_open or star_close")
        icao = str(icao or "").upper()
        reason = str(reason or "")[:120]
        rid = _norm_rwy_id(icao, rid)
        with self.lock:
            before = {r["id"] for r in _landing_runways(icao)}
            was_closed = _rwy_closed(icao, rid)
            try:
                ends = set_runway_closed(icao, rid, action == "close", reason)
            except ValueError as e:
                return None, str(e)
            changed = was_closed != (action == "close")
            moved = []
            if action == "open" and changed:
                added = {r["id"] for r in _landing_runways(icao)} - before
                self._rebalance_arrivals(icao, added)
            if action == "close" and changed:
                for f in self.ifr_flights:
                    if f.dst_name != icao or f.rwy is None or f.rwy["id"] not in ends:
                        continue
                    if f.phase == _APPROACH:
                        f._missed_approach(f"runway {f.rwy['id']} closed")
                        moved.append(f.flight.strip())
                    elif f.phase == _GO_AROUND:
                        f._ga_fix = None          # re-pick an open runway's fix
                        moved.append(f.flight.strip())
            status = self.runways_status(icao)
        word = "CLOSED" if action == "close" else "OPENED"
        if changed:
            print(f"[RUNWAY {time.strftime('%H:%M:%S')}] {icao} {'/'.join(ends)} {word}"
                  + (f" ({reason})" if reason else "")
                  + f"; landing now {', '.join(status['landing_rwys']) or 'NONE (airport closed)'}"
                  + (f"; {len(moved)} sent around" if moved else ""), flush=True)
            _log_incident("runway_closed" if action == "close" else "runway_opened", None,
                          dst=icao, rwy="/".join(ends), reason=reason or None,
                          landing_rwys=status["landing_rwys"], go_arounds=moved)
        status.update({"changed": changed, "affected": moved})
        return status, None

    def move_arrivals(self, icao, rid, to, reason=""):
        """Cancel arrival clearances for runway end rid and send every arrival
        assigned to it to runway end `to` (another runway in use for arrivals).
        rid stops taking arrivals. Aircraft vectoring or holding for rid are
        re-cleared to `to` at once (keeping their place in its sequence by
        distance); aircraft already on the rid localizer break off with a
        missed approach and rejoin at a `to` intercept fix.
        Returns (status dict, None) or (None, error message)."""
        icao = str(icao or "").upper()
        rid, to = _norm_rwy_id(icao, rid), _norm_rwy_id(icao, to)
        reason = str(reason or "")[:120]
        with self.lock:
            before = [r["id"] for r in _landing_runways(icao)]
            if rid not in before:
                return None, f"{rid or '(none)'} is not in use for arrivals at {icao}"
            if not to or to == rid:
                return None, "choose another arrival runway to move the arrivals to"
            if to not in before:
                return None, f"{to} is not in use for arrivals; open its approach first"
            try:
                set_approach(icao, rid, "approach_off")
            except ValueError as e:
                return None, str(e)
            target = next(r for r in _landing_runways(icao) if r["id"] == to)
            moved, broke_off = [], []
            for f in self.ifr_flights:
                if f.dst_name != icao or f.rwy is None or f.rwy["id"] != rid:
                    continue
                if f.phase == _APPROACH:
                    f._missed_approach(f"arrival clearance for {rid} cancelled; re-cleared to {to}")
                    f._rwy_pin = to
                    broke_off.append(f.flight.strip())
                elif f.phase == _GO_AROUND:
                    f._ga_fix = None
                    f._rwy_pin = to
                    moved.append(f.flight.strip())
                else:
                    f.rwy = target
                    f._ils_side = None
                    f._fix_orbit = False
                    moved.append(f.flight.strip())
            status = self.runways_status(icao)
        after = status["landing_rwys"]
        print(f"[RUNWAY {time.strftime('%H:%M:%S')}] {icao} arrivals for {rid} CANCELLED, moved to {to}: "
              f"{len(moved)} re-cleared, {len(broke_off)} broke off the approach; arrivals now {', '.join(after)}"
              + (f" ({reason})" if reason else ""), flush=True)
        _log_incident("approach_move", None, dst=icao, rwy=rid, to=to, reason=reason or None,
                      landing_rwys=after, moved=moved, go_arounds=broke_off)
        status.update({"changed": True, "affected": moved + broke_off,
                       "moved": moved, "broke_off": broke_off, "to": to})
        return status, None

    # ---- Divert ------------------------------------------------------------
    DIVERT_FAVORABLE_DEG = 60     # runway within this of the wind direction: landing into the wind
    DIVERT_JOIN_SLACK = 1.08      # filed-route divert: join the earliest fix within 8% of the shortest trip

    def _find_ifr(self, hexid):
        hexid = str(hexid or "").lower()
        return next((f for f in self.ifr_flights if f.hex == hexid), None)

    def _vfr_to_ifr(self, f):
        star, trans = _pick_star_by_direction(f.dst_name, f.dst_lat, f.dst_lon, f.lat, f.lon)
        fixes = _star_waypoints_full(f.dst_name, star, trans, f.dst_lat, f.dst_lon)
        if not fixes:
            return None
        try:
            code = self._allocate_available_squawk_locked()
        except SquawkAllocationError as e:
            now = _real_time.time()
            if now - getattr(self, "_last_vfr_ifr_wait_log", 0) >= 60:
                print(f"[piaware-sim] cannot transition VFR flight to IFR: {e}", flush=True)
                self._last_vfr_ifr_wait_log = now
            return None
        state = dict(f.to_state(), type="IFR", squawk=code, sid=None, sid_trans=None,
                     star=star, star_trans=trans, from_vfr=True,
                     waypoints=[[w["lat"], w["lon"]] for w in fixes], wpt_idx=0)
        try:
            converted = IFRFlight.from_state(state)
        except (KeyError, TypeError, ValueError):
            release_squawk(code)
            raise
        _log_event("squawk_change", converted, from_squawk=f.squawk, to_squawk=code,
                   reason="vfr_to_ifr")
        return converted

    def _ifr_to_vfr(self, f):
        runway = f.rwy if f.rwy and not _rwy_closed(f.dst_name, f.rwy["id"]) else _assign_landing_runway(f)
        if not runway:
            return None
        old = f.squawk
        state = dict(f.to_state(), type="VFR", squawk="1200", emergency="none",
                     phase=_DESCEND, ifr_transition_fraction=None, direct_runway=runway)
        converted = VFRFlight.from_state(state)
        if not any(other is not f and
                   (other.squawk == old or getattr(other, "normal_squawk", None) == old)
                   for other in self.ifr_flights + self._dep_queue + self.vfr_flights):
            release_squawk(old)
        _log_event("squawk_change", converted, from_squawk=old, to_squawk="1200",
                   reason="ifr_cancel")
        return converted

    def change_squawk(self, hexid):
        """Assign an available discrete code to an airborne IFR flight."""
        with self.lock:
            f = self._find_ifr(hexid)
            if f is None:
                return None, "no airborne IFR flight with that hex"
            return self._change_squawk_locked(f)

    def _allocate_available_squawk_locked(self):
        flights = self.ifr_flights + self._dep_queue + self.vfr_flights
        occupied = _assigned_squawks | {other.squawk for other in flights}
        occupied.update(other.normal_squawk for other in flights
                        if getattr(other, "normal_squawk", None))
        available = [f"{i:04o}" for i in range(0o10000)
                     if f"{i:04o}" not in RESERVED_SQUAWKS
                     and f"{i:04o}" not in occupied]
        if not available:
            raise SquawkAllocationError("no discrete squawk codes available")
        code = random.choice(available)
        _assigned_squawks.add(code)
        return code

    def _change_squawk_locked(self, f, reason=None):
        if f.phase == _LANDED:
            return None, "flight has landed"
        if f.emergency != "none" or f.squawk in {"7400", "7500", "7600", "7700"}:
            return None, "cannot change an emergency squawk"
        flights = self.ifr_flights + self._dep_queue + self.vfr_flights
        try:
            new = self._allocate_available_squawk_locked()
        except SquawkAllocationError as e:
            return None, str(e)
        old = f.squawk
        f.squawk = new
        if not any(other is not f and
                   (other.squawk == old or getattr(other, "normal_squawk", None) == old)
                   for other in flights):
            release_squawk(old)
        f._fp_cache = f._fp_cache_key = None
        fields = {"from_squawk": old, "to_squawk": new}
        if reason:
            fields["reason"] = reason
        _log_event("squawk_change", f, **fields)
        return {"hex": f.hex, "flight": f.flight.strip(), "from": old, "to": new}, None

    def _update_emergencies(self, dt):
        for f in self.ifr_flights:
            if not f.normal_squawk:
                continue
            f.emergency_left = max(0.0, f.emergency_left - dt)
            if f.emergency_left > 0:
                continue
            old, previous = f.squawk, f.normal_squawk
            try:
                new = self._allocate_available_squawk_locked()
            except SquawkAllocationError as e:
                new = previous
                print(f"[piaware-sim] {f.flight.strip()}: {e}; restoring previous squawk {new}",
                      flush=True)
            f.squawk, f.emergency, f.normal_squawk = new, "none", None
            if new != previous and not any(
                    other is not f and (other.squawk == previous or
                                        getattr(other, "normal_squawk", None) == previous)
                    for other in self.ifr_flights + self._dep_queue + self.vfr_flights):
                release_squawk(previous)
            f._fp_cache = f._fp_cache_key = None
            _log_event("squawk_change", f, from_squawk=old, to_squawk=new,
                       reason="emergency_end")

        self._emergency_acc = min(SIM_EMERGENCY_INTERVAL, self._emergency_acc + dt)
        if self._emergency_acc < SIM_EMERGENCY_INTERVAL:
            return
        candidates = [f for f in self.ifr_flights
                      if f.phase in (_CLIMB, _CRUISE) and f.emergency == "none"
                      and f.squawk not in RESERVED_SQUAWKS
                      and _distance_nm(f.lat, f.lon, f.dst_lat, f.dst_lon) > max(20.0, f.gs / 20.0)]
        if not candidates:
            now = _real_time.time()
            if now - getattr(self, "_last_emergency_wait_log", 0) >= 60:
                print("[piaware-sim] no eligible IFR flight for scheduled emergency", flush=True)
                self._last_emergency_wait_log = now
            return
        f = random.choice(candidates)
        old = f.squawk
        code = random.choice(tuple(SIM_EMERGENCY_CODES))
        f.normal_squawk, f.squawk = old, code
        f.emergency, f.emergency_left = SIM_EMERGENCY_CODES[code], SIM_EMERGENCY_DURATION
        f._fp_cache = f._fp_cache_key = None
        self._emergency_acc = 0.0
        _log_event("squawk_change", f, from_squawk=old, to_squawk=code,
                   reason="emergency_start")

    def _procedure_squawk_changes(self, f, previous_wpt_idx):
        crossed = f.waypoints[previous_wpt_idx:f.wpt_idx]
        if not crossed:
            return
        sid = _sid_waypoints_full(f.dep_name, f.sid, getattr(f, "sid_trans", None))
        star = _star_waypoints_full(f.dst_name, f.star, getattr(f, "star_trans", None),
                                    f.dst_lat, f.dst_lon)
        for flag, fixes, index, reason in (
                ("_sid_squawk_changed", sid, -1, "sid_exit"),
                ("_star_squawk_changed", star, 0, "star_entry")):
            if getattr(f, flag, False) or not fixes:
                continue
            boundary = fixes[index]
            if not any(abs(lat - boundary["lat"]) < 0.00001
                       and abs(lon - boundary["lon"]) < 0.00001 for lat, lon in crossed):
                continue
            if reason == "star_entry" and f._from_vfr and not f._vfr_cancel_decided:
                f._vfr_cancel_decided = True
                f._vfr_cancel_pending = random.random() < 0.05
            if reason == "star_entry" and f._vfr_cancel_pending:
                setattr(f, flag, True)
                continue
            if f.normal_squawk:
                setattr(f, flag, True)
                continue
            _, error = self._change_squawk_locked(f, reason)
            if error:
                print(f"[piaware-sim] squawk change failed for {f.flight.strip()} ({reason}): {error}",
                      flush=True)
            else:
                setattr(f, flag, True)

    def send_to_fix(self, hexid, spec):
        """Insert a named fix immediately before the remaining flight-plan route.
        Existing later fixes are retained in order."""
        if not isinstance(spec, dict):
            return None, "body must be an object"
        fix_name = str(spec.get("fix") or "").strip().upper()
        if not fix_name:
            return None, "fix is required"
        if len(fix_name) > 12:
            return None, "fix name is too long"
        lat = spec.get("lat")
        lon = spec.get("lon")
        fix_pos = None
        if lat is not None or lon is not None:
            try:
                lat = float(lat)
                lon = float(lon)
                if not (-90 <= lat <= 90 and -180 <= lon <= 180):
                    raise ValueError
                fix_pos = (lat, lon)
            except (TypeError, ValueError):
                return None, "lat/lon must be valid coordinates"
        if fix_pos is None:
            fix_pos = _nat_fix_table().get(fix_name)
            if fix_pos is None:
                fix_pos = next(((w["lat"], w["lon"]) for w in getattr(self._find_ifr(hexid), "waypoints", [])
                                if isinstance(w, tuple) and len(w) == 2), None)
            if fix_pos is None:
                return None, f"unknown fix {fix_name}"
        with self.lock:
            f = self._find_ifr(hexid)
            if f is None:
                return None, "no airborne IFR flight with that hex"
            if f.phase == _LANDED:
                return None, "flight has landed"
            idx = max(0, min(getattr(f, "wpt_idx", 0), len(f.waypoints)))
            remaining = list(f.waypoints[idx:])
            remaining = [w for w in remaining
                         if not (isinstance(w, (list, tuple)) and len(w) == 2
                                 and abs(float(w[0]) - fix_pos[0]) < 1e-6
                                 and abs(float(w[1]) - fix_pos[1]) < 1e-6)]
            sent_fix = (fix_pos[0], fix_pos[1])
            f.waypoints = list(f.waypoints[:idx]) + [sent_fix] + remaining
            f.wpt_idx = idx
            f.track = _bearing(f.lat, f.lon, fix_pos[0], fix_pos[1])
            f._fp_cache = None
            f._fp_cache_key = None
            f._send_to_fix = {
                "name": fix_name,
                "lat": fix_pos[0],
                "lon": fix_pos[1],
                "at": time.time(),
                "reason": spec.get("reason", "command")
            }
            dist = round(_distance_nm(f.lat, f.lon, fix_pos[0], fix_pos[1]), 1)
            print(f"[SEND-FIX {time.strftime('%H:%M:%S')}] {f.flight.strip()} -> {fix_name} "
                  f"{dist:.1f} nm; remaining fixes retained", flush=True)
            return {
                "hex": f.hex,
                "flight": f.flight.strip(),
                "fix": fix_name,
                "lat": fix_pos[0],
                "lon": fix_pos[1],
                "dist_nm": dist,
                "waypoints_retained": len(remaining)
            }, None

    @staticmethod
    def _divert_route(f, dst, dpos, mode):
        """Waypoints {id, lat, lon} still ahead of the aircraft for a route mode:
        'origin' = the filed airway route from the airport it took off from to
        dst, joined where it passes closer to dst than the aircraft is;
        'direct' = none. Returns (waypoints, None) or (None, why not)."""
        if mode == "direct":
            return [], None
        if mode != "origin":
            return None, "route must be 'origin' or 'direct'"
        r = IFR_ROUTES.get(f"{f.dep_name}:{dst}")
        if r and r.get("waypoints"):
            wpts = [w for w in r["waypoints"] if "lat" in w]
        elif _is_intl(f.dep_name, dst):
            # International: US airways around the ocean part (a North Atlantic Track)
            dep, dd = (f.dep_name, f.dep_lat, f.dep_lon), (dst, dpos[0], dpos[1])
            nat = _nat_ahead(dep, dd, f.lat, f.lon, f.hex)
            wpts, _ = _intl_plan(dep, dd, nat[1] if nat else None, nat[0]["id"] if nat else None)
        else:
            return None, f"no filed route from {f.dep_name} to {dst}"
        here = _distance_nm(f.lat, f.lon, dpos[0], dpos[1])
        to_dst = _bearing(f.lat, f.lon, dpos[0], dpos[1])
        # Join the route at its earliest fix that keeps the trip (direct to the fix,
        # then along the route) within DIVERT_JOIN_SLACK of the shortest join. Only
        # fixes closer to dst than we are and within 60° of the way to dst: no long
        # dogleg sideways, and no going back for an early fix.
        rest = [0.0] * (len(wpts) + 1)       # route length from fix i to dst
        for i in range(len(wpts) - 1, -1, -1):
            nxt = (wpts[i + 1]["lat"], wpts[i + 1]["lon"]) if i + 1 < len(wpts) else dpos
            rest[i] = rest[i + 1] + _distance_nm(wpts[i]["lat"], wpts[i]["lon"], nxt[0], nxt[1])
        cands = []
        for i, w in enumerate(wpts):
            if _distance_nm(w["lat"], w["lon"], dpos[0], dpos[1]) >= here - 5:
                continue
            off = abs((_bearing(f.lat, f.lon, w["lat"], w["lon"]) - to_dst + 540) % 360 - 180)
            if off > 60:
                continue
            cands.append((_distance_nm(f.lat, f.lon, w["lat"], w["lon"]) + rest[i], i))
        if not cands:
            return [], None      # past every fix, or none on the way: what is left is direct
        shortest = min(c[0] for c in cands)
        join = min(i for total, i in cands if total <= shortest * Simulation.DIVERT_JOIN_SLACK)
        return [{"id": x.get("id", "?"), "lat": x["lat"], "lon": x["lon"]} for x in wpts[join:]], None

    @staticmethod
    def _star_entries(icao, p):
        """[(transition or None, entry fix dict)] of a STAR."""
        out = [(tid, w[0]) for tid, w in (p.get("transition_routes") or {}).items() if w]
        if not out:
            out = [(tw["id"], tw) for tw in p.get("trans_waypoints", []) if "lat" in tw]
        if p.get("waypoints") and not _has_generated_procs(icao):
            out.append((None, p["waypoints"][0]))      # straight onto the common route
        return out

    def divert_options(self, hexid, dst=None):
        """What a divert of this flight to dst could look like: the route
        choices, every open STAR entry (with the one the sim would pick), and
        every runway end with its alignment to the wind. Without dst, just the
        flight. Returns (dict, None) or (None, error)."""
        with self.lock:
            f = self._find_ifr(hexid)
            if f is None:
                return None, "no airborne IFR flight with that hex"
            flightplan = f.flightplan_json()
            out = {"flight": {
                "hex": f.hex,
                "flight": f.flight.strip(),
                "dep": f.dep_name,
                "dst": f.dst_name,
                "phase": f.phase,
                "lat": round(f.lat, 5),
                "lon": round(f.lon, 5),
                "alt": round(f.alt),
                "gs": round(f.gs),
                "track": round(f.track),
                "star": f.star,
                "rwy": f.rwy["id"] if f.rwy else None,
                "divert": getattr(f, "divert", None),
                "next_fix": f.next_fix(),
                "flightplan": flightplan
            }}
            if not dst:
                return out, None
            dst = str(dst).upper()
            dpos = self._airport_pos(dst)
            if not dpos:
                return None, f"unknown airport {dst}"
            wind = _prevailing_wind(dpos[0], dpos[1])
            routes = []
            for mode, label in (("origin", f"Filed route from {f.dep_name}"), ("direct", "Direct from present position")):
                w, why = self._divert_route(f, dst, dpos, mode)
                dist = None
                if w is not None:
                    pts = [(f.lat, f.lon)] + [(x["lat"], x["lon"]) for x in w] + [dpos]
                    dist = round(sum(_distance_nm(a[0], a[1], b[0], b[1]) for a, b in zip(pts, pts[1:])))
                routes.append({"mode": mode, "label": label, "available": w is not None, "reason": why,
                               "waypoints": w or [], "dist_nm": dist})
            # STARs: entries, from where the chosen route would leave off
            r0 = next((r for r in routes if r["available"] and r["waypoints"]), None)
            frm = (r0["waypoints"][-1]["lat"], r0["waypoints"][-1]["lon"]) if r0 else (f.lat, f.lon)
            if _has_generated_procs(dst):
                rec = _pick_generated_star(dst, frm[0], frm[1])
            else:
                rec = _pick_star_by_direction(dst, dpos[0], dpos[1], frm[0], frm[1])
            landing = {r["id"] for r in _landing_runways(dst)} if RUNWAYS.get(dst) else set()
            stars = []
            for p in SIDS_STARS.get(dst, {}).get("stars", []):
                entries = []
                for tid, e in self._star_entries(dst, p):
                    entries.append({"transition": tid, "fix": e.get("id"), "lat": e["lat"], "lon": e["lon"],
                                    "dist_nm": round(_distance_nm(f.lat, f.lon, e["lat"], e["lon"])),
                                    "recommended": p["name"] == rec[0] and tid == rec[1]})
                entries.sort(key=lambda e: e["dist_nm"])
                stars.append({"name": p["name"], "open": _star_open(dst, p["name"]),
                              "runways": _star_runways(p), "generated": _has_generated_procs(dst),
                              "recommended": p["name"] == rec[0], "entries": entries})
            stars.sort(key=lambda s: (not s["recommended"], not s["open"],
                                      s["entries"][0]["dist_nm"] if s["entries"] else 1e9))
            rwys = []
            for r in RUNWAYS.get(dst, []):
                rc = _rwy_with_course(dst, r["id"])
                if not rc:
                    continue
                off = abs((rc["crs"] - wind + 540) % 360 - 180)
                rwys.append({"id": r["id"], "crs": round(rc["crs"]), "closed": _rwy_closed(dst, r["id"]),
                             "in_use": r["id"] in landing,
                             "wind_off_deg": round(off),
                             "headwind_pct": round(100 * math.cos(math.radians(off))),
                             "favorable": off <= self.DIVERT_FAVORABLE_DEG,
                             "lat": round(r["lat"], 6), "lon": round(r["lon"], 6)})
            rwys.sort(key=lambda r: (r["closed"], not r["favorable"], r["wind_off_deg"], r["id"]))
            out.update({"dst": {"icao": dst, "lat": dpos[0], "lon": dpos[1],
                                "elev": AIRPORT_ELEV.get(dst, 0), "wind_from": round(wind),
                                "landing_rwys": sorted(landing),
                                "dist_nm": round(_distance_nm(f.lat, f.lon, dpos[0], dpos[1]))},
                        "routes": routes, "stars": stars, "runways": rwys,
                        "recommended": {"star": rec[0], "transition": rec[1],
                                        "runway": next((r["id"] for r in rwys if not r["closed"]), None)}})
            return out, None

    def divert(self, hexid, spec):
        """Divert an airborne IFR flight. spec: {dst, route: origin|direct,
        star, transition, runway, reason}; star/transition/runway optional
        (the sim picks). Returns (status, None) or (None, error)."""
        if not isinstance(spec, dict):
            return None, "body must be an object"
        dst = str(spec.get("dst") or "").upper()
        mode = str(spec.get("route") or "direct").lower()
        star, trans = spec.get("star") or None, spec.get("transition") or None
        rid = spec.get("runway") or None
        reason = str(spec.get("reason") or "")[:120]
        with self.lock:
            f = self._find_ifr(hexid)
            if f is None:
                return None, "no airborne IFR flight with that hex"
            if f.phase == _LANDED:
                return None, "flight has landed"
            dpos = self._airport_pos(dst)
            if not dpos:
                return None, f"unknown airport {dst or '(none)'}"
            route, why = self._divert_route(f, dst, dpos, mode)
            if route is None:
                return None, why
            procs = {p["name"]: p for p in SIDS_STARS.get(dst, {}).get("stars", [])}
            if star:
                star = str(star).upper()
                if star not in procs:
                    return None, f"{dst} has no STAR {star}"
                if trans and trans not in {t for t, _ in self._star_entries(dst, procs[star])}:
                    return None, f"{star} has no transition {trans}"
            else:
                frm = (route[-1]["lat"], route[-1]["lon"]) if route else (f.lat, f.lon)
                star, trans = (_pick_generated_star(dst, *frm) if _has_generated_procs(dst)
                               else _pick_star_by_direction(dst, dpos[0], dpos[1], *frm))
            if rid:
                rid = _norm_rwy_id(dst, rid)
                if not any(r["id"] == rid for r in RUNWAYS.get(dst, [])):
                    return None, f"{dst} has no runway {spec.get('runway')}"
                if _rwy_closed(dst, rid):
                    return None, f"runway {rid} at {dst} is closed"
            old = f.dst_name
            sw = _star_waypoints_full(dst, star, trans, dpos[0], dpos[1]) if star else []
            f.dst_name, f.dst_lat, f.dst_lon = dst, dpos[0], dpos[1]
            f.star, f.star_trans = star, trans
            f._star_squawk_changed = False
            f.waypoints = [(w["lat"], w["lon"]) for w in route] + [(w["lat"], w["lon"]) for w in sw]
            f.wpt_idx = 0
            if sw:
                f.star_entry_lat, f.star_entry_lon = sw[0]["lat"], sw[0]["lon"]
            f.nat_track = f.nat_wpts = f.intl_wpts = f.intl_route = None
            f.divert_wpts = route
            f._divert_rwy = rid
            f.divert = {"from": old, "to": dst, "route": mode, "star": star, "transition": trans,
                        "runway": rid, "at": round(time.time()), "reason": reason or None}
            # Off the old arrival: no runway, hold, intercept or go-around state
            f.rwy = None
            for a, v in (("_ils_side", None), ("_fix_orbit", False), ("_holding", False), ("_released", False),
                         ("_in_zone", False), ("_ga_fix", None), ("_ga_from", None), ("_on_centerline", False),
                         ("gs_cap", None), ("_rwy_pin", None), ("_prev_desired", None)):
                setattr(f, a, v)
            far = _distance_nm(f.lat, f.lon, dpos[0], dpos[1])
            if f.phase in (_APPROACH, _GO_AROUND):
                f.phase = _DESCEND
            if far > IFR_TOD_NM and f.phase in (_DESCEND, _CRUISE, _CLIMB):
                f.target_alt = float(min(IFR_CRUISE_ALT[0] if far < 400 else 34000, IFR_ALT_CEILING))
                if mode == "origin" and not IFR_ROUTES.get(f"{f.dep_name}:{dst}"):
                    # On a North Atlantic Track: at the track level nearest where it is
                    nat = _nat_ahead((f.dep_name, f.dep_lat, f.dep_lon), (dst, dpos[0], dpos[1]), f.lat, f.lon, f.hex)
                    if nat:
                        f.nat_track = nat[0]["id"]
                        f.target_alt = float(min(nat[3], key=lambda lv: abs(lv - max(f.alt, 30000))))
                f.phase = _CLIMB if f.alt < f.target_alt else _CRUISE
            f._fp_cache = f._fp_cache_key = None
            dist = round(sum(_distance_nm(a[0], a[1], b[0], b[1]) for a, b in
                             zip([(f.lat, f.lon)] + f.waypoints + [dpos], f.waypoints + [dpos])))
            st = {"hex": f.hex, "flight": f.flight.strip(), "from": old, "dst": dst, "route": mode,
                  "star": star, "transition": trans, "runway": rid, "phase": f.phase,
                  "target_alt": round(f.target_alt), "dist_nm": dist,
                  "waypoints": [w["id"] for w in route] + [w.get("id") for w in sw]}
        print(f"[DIVERT {time.strftime('%H:%M:%S')}] {st['flight']} {f.dep_name}->{old} diverted to {dst}: "
              f"{'filed route' if mode == 'origin' else 'direct'}, {star or 'no STAR'}"
              f"{'.' + trans if trans else ''}, rwy {rid or 'as assigned'}, {dist} nm"
              + (f" ({reason})" if reason else ""), flush=True)
        _log_incident("divert", f, dst=dst, frm=old, route=mode, star=star, transition=trans,
                      rwy=rid, reason=reason or None)
        return st, None

    def _rebalance_arrivals(self, icao, added):
        """A landing runway was added: clear the runway of every arrival not
        yet on final so the next tick spreads them over all open approaches
        (least loaded first). Returns their callsigns. Caller holds the lock."""
        if not added:
            return []
        out = []
        for f in self.ifr_flights:
            if f.dst_name == icao and f.rwy is not None and f.phase in (_DESCEND, _CRUISE):
                f.rwy = None
                f._ils_side = None
                out.append(f.flight.strip())
        return out

    def _approach_command(self, icao, rid, action, reason=""):
        """Open/stop an arrival approach on a runway end, or reset to normal.
        Aircraft established on a stopped approach finish it; others vectored
        to it are moved to an open approach on the next tick."""
        icao = str(icao or "").upper()
        rid = _norm_rwy_id(icao, rid)
        reason = str(reason or "")[:120]
        with self.lock:
            before = [r["id"] for r in _landing_runways(icao)]
            try:
                after = set_approach(icao, rid, action)
            except ValueError as e:
                return None, str(e)
            removed = set(before) - set(after)
            moved = self._rebalance_arrivals(icao, set(after) - set(before))
            for f in self.ifr_flights:
                if (f.dst_name == icao and f.phase == _GO_AROUND and f.rwy is not None
                        and f.rwy["id"] in removed):
                    f._ga_fix = None              # re-pick an open approach's fix
                    moved.append(f.flight.strip())
                elif (f.dst_name == icao and f.phase in (_DESCEND, _CRUISE) and f.rwy is not None
                        and f.rwy["id"] in removed):
                    moved.append(f.flight.strip())
            moved = list(dict.fromkeys(moved))
            status = self.runways_status(icao)
        changed = before != after
        label = {"approach_on": f"approach {rid} OPENED", "approach_off": f"approach {rid} STOPPED",
                 "approach_reset": "approaches RESET to normal"}[action]
        if changed:
            print(f"[RUNWAY {time.strftime('%H:%M:%S')}] {icao} {label}; arrivals now "
                  f"{', '.join(after) or 'NONE'}" + (f" ({reason})" if reason else "")
                  + (f"; {len(moved)} re-routed" if moved else ""), flush=True)
            _log_incident("approach_change", None, dst=icao, rwy=rid or None, action=action,
                          reason=reason or None, landing_rwys=after, rerouted=moved)
        status.update({"changed": changed, "affected": moved})
        return status, None

    def airports_json(self):
        """Airports the sim knows, for pickers: IFR (airline) and GA fields,
        with landing runways where runway data exists."""
        out = []
        for kind, lst in (("ifr", IFR_AIRPORTS), ("ga", GA_AIRPORTS)):
            for a in lst:
                rw = [r["id"] for r in _landing_runways(a[0])] if a[0] in RUNWAYS else []
                procs = SIDS_STARS.get(a[0], {})
                out.append({"icao": a[0], "lat": round(float(a[1]), 4), "lon": round(float(a[2]), 4),
                            "kind": kind, "elev": AIRPORT_ELEV.get(a[0]), "landing_rwys": rw,
                            "sids": [p["name"] for p in procs.get("sids", [])],
                            "stars": [p["name"] for p in procs.get("stars", [])],
                            "sid_transitions": {p["name"]: p.get("transitions", []) for p in procs.get("sids", [])},
                            "star_transitions": {p["name"]: p.get("transitions", []) for p in procs.get("stars", [])}})
        return json.dumps({"airports": out})

    def airport_load_json(self, icao):
        """Current arrival load at one airport: inbound traffic by phase,
        ATC holds and speed caps, per-runway split, arrival-time buckets,
        recent landings against runway capacity, and recent incidents."""
        icao = icao.upper()
        if not self._airport_pos(icao):
            return None
        now = time.time()
        rwys = _landing_runways(icao) if icao in RUNWAYS else []
        per_rwy = {r["id"]: {"rwy": r["id"], "crs": round(float(r.get("crs", r["hdg"])), 1),
                             "inbound": 0, "approach": 0, "holding": 0, "landed_15m": 0, "landed_60m": 0}
                   for r in rwys}
        by_phase = collections.Counter()
        holding = slowed = 0
        buckets = {"15m": 0, "30m": 0, "60m": 0, "later": 0}
        nxt = []
        with self.lock:
            dep_queue = sum(1 for f in self._dep_queue if f.dep_name == icao)
            vfr_in = sum(1 for f in self.vfr_flights if f.dst_name == icao and f.phase != _LANDED)
            for f in self.ifr_flights:
                if f.dst_name != icao or f.phase == _LANDED:
                    continue
                by_phase[f.phase] += 1
                is_hold = getattr(f, "_holding", False)
                cap = getattr(f, "gs_cap", None)
                holding += is_hold
                slowed += (not is_hold and cap is not None and cap < f.gs - 1)
                if f.rwy is not None and f.rwy["id"] in per_rwy:
                    pr = per_rwy[f.rwy["id"]]
                    pr["inbound"] += 1
                    pr["approach"] += f.phase == _APPROACH
                    pr["holding"] += is_hold
                path = self._path_nm(f)
                gs = max(getattr(f, "_effective_gs", f.gs), 120.0)
                eta = path / gs * 3600.0
                if is_hold:
                    eta += getattr(f, "_hold_release_s", 0.0) or 0.0
                buckets["15m" if eta <= 900 else "30m" if eta <= 1800 else "60m" if eta <= 3600 else "later"] += 1
                nxt.append({"flight": f.flight.strip(), "hex": f.hex, "dep": f.dep_name, "phase": f.phase,
                            "rwy": f.rwy["id"] if f.rwy else None, "alt": round(f.alt),
                            "dist_nm": round(_distance_nm(f.lat, f.lon, f.dst_lat, f.dst_lon), 1),
                            "eta_s": round(eta), "holding": bool(is_hold)})
        landed_15 = landed_60 = 0
        by_rwy_ts = collections.defaultdict(list)
        for ts, dst, rw in list(_RECENT_LANDINGS):
            if dst != icao or ts < now - 3600:
                continue
            landed_60 += 1
            landed_15 += ts >= now - 900
            by_rwy_ts[rw].append(ts)
            if rw in per_rwy:
                per_rwy[rw]["landed_60m"] += 1
                per_rwy[rw]["landed_15m"] += ts >= now - 900
        # Average gap between consecutive landings on each runway, last hour
        gaps_60m = {}
        for rw, tss in by_rwy_ts.items():
            if rw is None or len(tss) < 2:
                continue
            tss.sort()
            g = [b - a for a, b in zip(tss, tss[1:])]
            gaps_60m[rw] = {"avg_s": round(sum(g) / len(g)), "min_s": round(min(g)),
                            "under_90": sum(x < _sep_s() for x in g),   # (name kept: under the spacing)
                            "under_sep": sum(x < _sep_s() for x in g), "n": len(g)}
        for rw, p in per_rwy.items():
            p["gap_60m"] = gaps_60m.get(rw)
        with _INCIDENTS_LOCK:
            inc = collections.Counter(r.get("type") for r in _INCIDENTS
                                      if r.get("ts", 0) >= now - 3600 and r.get("dst") == icao)
        nxt.sort(key=lambda x: x["eta_s"])
        n_rwy = max(1, len(rwys))
        cap_hr = round(3600.0 / _sep_s() * n_rwy) if rwys else None
        demand_hr = buckets["15m"] + buckets["30m"] + buckets["60m"]
        return json.dumps({
            "icao": icao, "now": round(now, 1),
            "elev": AIRPORT_ELEV.get(icao),
            "has_runway_data": bool(rwys),
            "inbound": sum(by_phase.values()), "vfr_inbound": vfr_in,
            "by_phase": dict(by_phase), "holding": holding, "slowed": slowed,
            "runways": list(per_rwy.values()),
            "arrivals_within": buckets,
            "capacity_per_hr": cap_hr,
            "spacing": spacing_status(),
            "demand_next_hr": demand_hr,
            "landed_15m": landed_15, "landed_60m": landed_60,
            "gaps_60m": gaps_60m,
            "departures_queued": dep_queue,
            "incidents_60m": dict(inc),
            "runway_status": self.runways_status(icao),
            "next_arrivals": nxt[:12],
        })

    ILS_DRAW_NM = 18.0      # length of the drawn localizer feather
    ILS_HALF_NM = 1.2       # feather half-width at its far end (about ±3.8°)

    def ils_json(self):
        """Active ILS approaches: every landing runway at an airport with IFR
        arrivals assigned to it, with feather geometry, intercept fixes and
        traffic counts, for drawing on a map."""
        with self.lock:
            per = {}
            for f in self.ifr_flights:
                if f.rwy is None or f.phase == _LANDED:
                    continue
                c = per.setdefault((f.dst_name, f.rwy["id"]), {"inbound": 0, "approach": 0, "holding": 0})
                c["inbound"] += 1
                if f.phase == _APPROACH:
                    c["approach"] += 1
                if getattr(f, "_holding", False):
                    c["holding"] += 1
        airports = sorted({k[0] for k in per})
        out = []
        for icao in airports:
            for r in _landing_runways(icao):
                crs = float(r.get("crs", r["hdg"]))
                far = _ils_point(r, self.ILS_DRAW_NM, 0.0)
                left = _ils_point(r, self.ILS_DRAW_NM, -self.ILS_HALF_NM)
                right = _ils_point(r, self.ILS_DRAW_NM, self.ILS_HALF_NM)
                sides = [r["side"]] if r.get("side") is not None else [1.0, -1.0]
                fixes = []
                for s in sides:
                    flat, flon = _ils_point(r, ILS_FIX_NM, s * ILS_FIX_OFFSET)
                    brg = (crs + 90.0 * s) % 360
                    compass = "NESW"[int(((brg + 45) % 360) // 90)]
                    fixes.append({"id": f"IF{r['id']}-{compass}", "lat": round(flat, 5), "lon": round(flon, 5)})
                counts = per.get((icao, r["id"]), {"inbound": 0, "approach": 0, "holding": 0})
                out.append({
                    "airport": icao, "rwy": r["id"], "crs": round(crs, 1),
                    "side": r.get("side"),      # parallels: +1 right / -1 left (outer side)
                    "threshold": [round(r["lat"], 5), round(r["lon"], 5)],
                    "far": [round(far[0], 5), round(far[1], 5)],
                    "feather": [[round(left[0], 5), round(left[1], 5)], [round(right[0], 5), round(right[1], 5)]],
                    "gs_ft_per_nm": round(ILS_GS_FT_PER_NM),
                    "fixes": fixes, **counts,
                })
        return json.dumps({"now": round(time.time(), 1), "ils": out})

    def flightplan_for_reg(self, reg):
        """Look up a flight plan by registration (tail number) or callsign."""
        needle = reg.upper().strip()
        with self.lock:
            for f in self.vfr_flights:
                if f.flight.strip().upper() == needle:
                    return json.dumps(f.flightplan_json())
            for f in self.ifr_flights:
                if f.flight.strip().upper() == needle:
                    return json.dumps(f.flightplan_json())
        return None

    def receiver_json(self):
        with self.lock:
            return json.dumps({
                "version": "8.2 (airsquawk-simulator)",
                "refresh": 1000,
                "history": len(self._history),
                "lat": round(self.lat, 4),
                "lon": round(self.lon, 4),
            })


def make_handler(sim, verbose):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            path = self.path.split("?")[0]
            if path == "/data/aircraft.json":
                body = sim.aircraft_json()
            elif path == "/data/receiver.json":
                body = sim.receiver_json()
            elif re.fullmatch(r"/data/history_(0|[1-9][0-9]{0,2})\.json", path):
                index = int(path[len("/data/history_"):-len(".json")])
                body = sim.history_json(index)
                if body is None:
                    self.send_error(404, "History snapshot not found")
                    return
            elif path == "/data/flightplans.json":
                body = sim.flightplans_json()
            elif path.startswith("/data/flightplan/reg/"):
                reg = path[len("/data/flightplan/reg/"):]
                body = sim.flightplan_for_reg(reg)
                if body is None:
                    self.send_error(404, "No active flight plan for that registration")
                    return
            elif path.startswith("/data/aircraft/"):
                hexid = path[len("/data/aircraft/"):].lower()
                ac = sim.aircraft_for_hex(hexid)
                if ac is None:
                    self.send_error(404, "Aircraft not found")
                    return
                body = json.dumps(ac)
            elif path.startswith("/data/flightplan/"):
                hexid = path[len("/data/flightplan/"):].lower()
                body = sim.flightplan_for_hex(hexid)
                if body is None:
                    landed = _landing_for_hex(hexid)
                    if landed is not None:
                        # Gone: it landed. Say where and when instead of a bare 404.
                        self._send_json(410, {"error": "Flight has landed", "status": "landed",
                                              "hex": hexid, "landing": landed})
                    else:
                        self._send_json(404, {"error": "No active flight plan for that hex", "hex": hexid})
                    return
            elif path == "/data/ils":
                body = sim.ils_json()
            elif path == "/data/airports":
                body = sim.airports_json()
            elif path == "/data/spacing":
                body = json.dumps(spacing_status())
            elif path == "/data/speeds":
                body = json.dumps(speeds_status())
            elif path.startswith("/data/runways/"):
                st = sim.runways_status(path[len("/data/runways/"):])
                if st is None:
                    self.send_error(404, "No runway data for that airport")
                    return
                body = json.dumps(st)
            elif path.startswith("/data/divert/"):
                # /data/divert/<hex>?dst=KMDW: route, STAR entry and runway choices
                from urllib.parse import urlparse, parse_qs
                q = {k: v[0] for k, v in parse_qs(urlparse(self.path).query).items()}
                st, err = sim.divert_options(path[len("/data/divert/"):], q.get("dst"))
                if err:
                    self._send_json(404 if "no airborne" in err else 400, {"error": err})
                    return
                body = json.dumps(st)
            elif path.startswith("/data/airport/") and path.endswith("/load"):
                body = sim.airport_load_json(path[len("/data/airport/"):-len("/load")])
                if body is None:
                    self.send_error(404, "Unknown airport")
                    return
            elif path == "/data/incidents":
                # ?since=<epoch>&type=conflict,go_around&airport=KORD&flight=UAL12&limit=200
                from urllib.parse import urlparse, parse_qs
                q = {k: v[0] for k, v in parse_qs(urlparse(self.path).query).items()}
                try:
                    since = float(q.get("since", 0))
                    limit = max(1, min(5000, int(q.get("limit", 200))))
                except ValueError:
                    self.send_error(400, "since and limit must be numbers")
                    return
                types = {t.strip() for t in q.get("type", "").split(",") if t.strip()}
                apt = q.get("airport", "").upper()
                flt = q.get("flight", "").upper()
                with _INCIDENTS_LOCK:
                    recs = list(_INCIDENTS)
                out, counts = [], collections.Counter()
                for r in reversed(recs):                     # newest first
                    if r.get("ts", 0) < since:
                        break
                    if types and r.get("type") not in types:
                        continue
                    if apt and apt not in (r.get("dst"), r.get("dep")):
                        continue
                    if flt and flt not in (r.get("flight", "").upper(), r.get("other_flight", "").upper()):
                        continue
                    counts[r.get("type")] += 1
                    if len(out) < limit:
                        out.append(r)
                body = json.dumps({"now": round(time.time(), 1), "total": sum(counts.values()),
                                   "counts": dict(counts), "incidents": out})
            elif path == "/data/events":
                from urllib.parse import urlparse, parse_qs
                q = {k: v[0] for k, v in parse_qs(urlparse(self.path).query).items()}
                try:
                    since = float(q.get("since", 0))
                    limit = max(1, min(50000, int(q.get("limit", 5000))))
                    resolution = max(1, int(q.get("resolution", 1))) * 60
                except ValueError:
                    self.send_error(400, "Invalid events query")
                    return
                types = {t.strip() for t in q.get("type", "").split(",") if t.strip()}
                with _EVENTS_LOCK:
                    recs = [r for r in reversed(list(_EVENTS))
                            if r.get("ts", 0) >= since
                            and (not types or r.get("type") in types)]
                out = recs[:limit]
                buckets = {}
                counts = collections.Counter()
                for r in out:
                    counts[r.get("type")] += 1
                    bucket_time = int(r["ts"] // resolution * resolution)
                    bucket = buckets.setdefault(str(bucket_time), {"timestamp": bucket_time, "counts": {}})
                    typ = r.get("type", "unknown")
                    bucket["counts"][typ] = bucket["counts"].get(typ, 0) + 1
                body = json.dumps({"now": round(time.time(), 1), "total": len(out),
                                   "counts": dict(counts),
                                   "series": [buckets[k] for k in sorted(buckets, key=int)]})
            elif path in ("/", "/status"):
                body = json.dumps({"simulator": "airsquawk-piaware-sim",
                                   "aircraft": len(sim.vfr_flights) + len(sim.ifr_flights)})
            elif path == "/tracker" or path == "/tracker.html":
                tracker_path = os.path.join(os.path.dirname(__file__), "aircraft-tracker.html")
                with open(tracker_path, "rb") as fh:
                    data = fh.read()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            elif path.startswith("/api/"):
                # Proxy API requests to the Node server on port 3002
                import urllib.request as _ur
                api_url = "http://localhost:3002" + path
                try:
                    with _ur.urlopen(api_url, timeout=10) as ar:
                        api_data = ar.read()
                        ct = ar.headers.get("Content-Type", "application/json")
                    self.send_response(200)
                    self.send_header("Content-Type", ct)
                    self.send_header("Content-Length", str(len(api_data)))
                    self.send_header("Access-Control-Allow-Origin", "*")
                    self.end_headers()
                    self.wfile.write(api_data)
                except (ConnectionAbortedError, BrokenPipeError):
                    pass
                except Exception:
                    try: self.send_error(502, "API proxy error")
                    except (ConnectionAbortedError, BrokenPipeError): pass
                return

            elif path.startswith("/tile/"):
                # Proxy tile requests to the local tile proxy on port 3004
                import urllib.request as _ur
                tile_url = "http://localhost:3004" + path
                try:
                    with _ur.urlopen(tile_url, timeout=10) as tr:
                        tile_data = tr.read()
                        ct = tr.headers.get("Content-Type", "image/png")
                    self.send_response(200)
                    self.send_header("Content-Type", ct)
                    self.send_header("Content-Length", str(len(tile_data)))
                    self.send_header("Access-Control-Allow-Origin", "*")
                    self.end_headers()
                    self.wfile.write(tile_data)
                except (ConnectionAbortedError, BrokenPipeError):
                    pass
                except Exception:
                    try: self.send_error(502, "Tile proxy error")
                    except (ConnectionAbortedError, BrokenPipeError): pass
                return
            else:
                if not path.startswith("/db/"):  # tar1090 aircraft DB probes from server.js getDbInfo — expected miss
                    print(f"[http 404] GET {self.path}")
                self.send_error(404, "Not found")
                return
            data = body.encode("utf-8")
            try:
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()
                self.wfile.write(data)
            except (ConnectionResetError, BrokenPipeError, OSError):
                pass

        def _send_json(self, code, obj):
            data = json.dumps(obj).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            try:
                self.wfile.write(data)
            except (ConnectionResetError, BrokenPipeError, OSError):
                pass

        def _read_json(self):
            try:
                n = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                n = -1
            if n <= 0 or n > 1_000_000:
                self._send_json(400, {"error": "JSON body required (at most 1 MB)"})
                return None
            try:
                return json.loads(self.rfile.read(n).decode("utf-8"))
            except (ValueError, UnicodeDecodeError) as e:
                self._send_json(400, {"error": f"invalid JSON: {e}"})
                return None

        def do_POST(self):
            path = self.path.split("?")[0]
            if path == "/data/speeds":
                # {"ils_min_kt": 150, "ils_max_kt": 180, "landing_kt": 140} (any subset)
                cmd = self._read_json()
                if cmd is None:
                    return
                if not isinstance(cmd, dict):
                    self._send_json(400, {"error": "body must be an object"})
                    return
                with sim.lock:
                    before = speeds_status()
                    try:
                        st = set_speeds(**cmd)
                    except (ValueError, TypeError) as e:
                        self._send_json(400, {"error": str(e)})
                        return
                    sp_after = spacing_status()
                fmt = lambda s: f"ILS {s['ils_min_kt']:g}-{s['ils_max_kt']:g} kt, landing {s['landing_kt']:g} kt"
                print(f"[SPEEDS {time.strftime('%H:%M:%S')}] {fmt(before)} -> {fmt(st)}", flush=True)
                _log_incident("speeds_change", None, **{k: st[k] for k in SPEED_LIMITS},
                              before={k: before[k] for k in SPEED_LIMITS})
                changed = any(before[k] != st[k] for k in SPEED_LIMITS)
                self._send_json(200, dict(st, changed=changed, spacing=sp_after))
                return
            if path == "/data/spacing":
                # {"seconds": 75} | {"nm": 3} | {"mode": "nm"|"seconds", "value": 3}
                cmd = self._read_json()
                if cmd is None:
                    return
                if not isinstance(cmd, dict):
                    self._send_json(400, {"error": "body must be an object"})
                    return
                if "seconds" in cmd:
                    mode, value = "seconds", cmd["seconds"]
                elif "nm" in cmd:
                    mode, value = "nm", cmd["nm"]
                else:
                    mode, value = cmd.get("mode"), cmd.get("value")
                with sim.lock:
                    before = spacing_status()
                    try:
                        st = set_spacing(mode, value)
                    except ValueError as e:
                        self._send_json(400, {"error": str(e)})
                        return
                print(f"[SPACING {time.strftime('%H:%M:%S')}] landing spacing {before['value']:g} {before['mode']} "
                      f"({before['sep_s']:.0f}s) -> {st['value']:g} {st['mode']} ({st['sep_s']:.0f}s, "
                      f"~{st['nm_equivalent']:g} nm, {st['landings_per_hr_per_runway']:g}/hr per runway)", flush=True)
                _log_incident("spacing_change", None, mode=st["mode"], value=st["value"], sep_s=st["sep_s"],
                              before={"mode": before["mode"], "value": before["value"], "sep_s": before["sep_s"]})
                self._send_json(200, dict(st, changed=(before["mode"], before["value"]) != (st["mode"], st["value"])))
                return
            if path == "/data/runways":
                # {"airport": "KORD", "runway": "27L", "action": "close"|"open", "reason": "..."}
                cmd = self._read_json()
                if cmd is None:
                    return
                if not isinstance(cmd, dict):
                    self._send_json(400, {"error": "body must be an object"})
                    return
                act = str(cmd.get("action", "")).lower()
                if act in ("star_open", "star_close"):
                    # {"airport": "KORD", "star": "ESSPO5", "action": "star_close"}
                    st, err = sim.star_command(cmd.get("airport"), cmd.get("star"), act, cmd.get("reason", ""))
                else:
                    st, err = sim.runway_command(cmd.get("airport"), cmd.get("runway"), act, cmd.get("reason", ""),
                                                 to=cmd.get("to"))
                self._send_json(400 if err else 200, {"error": err} if err else st)
                return
            if path.startswith("/data/send-to-fix/"):
                cmd = self._read_json()
                if cmd is None:
                    return
                st, err = sim.send_to_fix(path[len("/data/send-to-fix/"):], cmd)
                self._send_json((404 if "no airborne" in err else 400) if err else 200,
                                {"error": err} if err else st)
                return
            if path.startswith("/data/squawk/"):
                cmd = self._read_json()
                if cmd is None:
                    return
                if not isinstance(cmd, dict) or cmd:
                    self._send_json(400, {"error": "body must be an empty object"})
                    return
                st, err = sim.change_squawk(path[len("/data/squawk/"):])
                self._send_json((404 if "no airborne" in err else 400) if err else 200,
                                {"error": err} if err else st)
                return
            if path.startswith("/data/divert/"):
                # {"dst": "KMDW", "route": "origin"|"direct", "star": ..., "transition": ..., "runway": ...}
                cmd = self._read_json()
                if cmd is None:
                    return
                st, err = sim.divert(path[len("/data/divert/"):], cmd)
                self._send_json((404 if "no airborne" in err else 400) if err else 200,
                                {"error": err} if err else st)
                return
            if path == "/data/flights":
                # Insert flights: see Simulation.insert_flights for the body format
                try:
                    n = int(self.headers.get("Content-Length") or 0)
                except ValueError:
                    n = -1
                if n <= 0 or n > 1_000_000:
                    self._send_json(400, {"error": "JSON body required (at most 1 MB)"})
                    return
                try:
                    spec = json.loads(self.rfile.read(n).decode("utf-8"))
                except (ValueError, UnicodeDecodeError) as e:
                    self._send_json(400, {"error": f"invalid JSON: {e}"})
                    return
                inserted, errors = sim.insert_flights(spec)
                self._send_json(200 if inserted else 400,
                                {"inserted": len(inserted), "flights": inserted, "errors": errors})
                return
            if path == "/api/restart":
                sim.save_state()
                ts = time.strftime('%H:%M:%S')
                print(f"[piaware-sim] {ts} /api/restart — saving state and restarting", flush=True)
                data = b'{"ok":true}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()
                try:
                    self.wfile.write(data)
                except (ConnectionResetError, BrokenPipeError, OSError):
                    pass
                import os, sys
                os.execv(sys.executable, [sys.executable] + sys.argv)
            else:
                self.send_error(404, "Not found")

        def do_OPTIONS(self):
            self.send_response(204)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.end_headers()

        def log_message(self, fmt, *args):
            if verbose:
                super().log_message(fmt, *args)

        def handle(self):
            # Clients (Node proxy, browser) often hang up mid-response on timeout;
            # swallow the resulting socket errors instead of dumping tracebacks.
            try:
                super().handle()
            except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
                pass

    return Handler


def main():
    p = argparse.ArgumentParser(description="PiAware/dump1090-fa VFR airport-to-airport simulator.")
    p.add_argument("--port", type=int, default=8080, help="HTTP port (default: 8080)")
    p.add_argument("--vfr-per-minute", type=float, default=None,
                   help="VFR flights launched per minute (overrides --vfr-per-hour)")
    p.add_argument("--ifr-per-minute", type=float, default=None,
                   help="IFR flights launched per minute (overrides --ifr-per-hour)")
    p.add_argument("--vfr-per-hour", type=float, default=None,
                   help="VFR flights launched per hour (default: 3000/hr = 50/min)")
    p.add_argument("--ifr-per-hour", type=float, default=None,
                   help="IFR flights launched per hour (default: 600/hr = 10/min)")
    p.add_argument("--max-vfr", type=int, default=None,
                   help="Cap total airborne VFR flights (unlimited by default)")
    p.add_argument("--max-ifr", type=int, default=None,
                   help="Cap total airborne IFR flights (unlimited by default)")
    p.add_argument("--max-flights", type=int, default=None,
                   help="Cap airborne VFR + IFR flights combined (unlimited by default)")
    p.add_argument("--flush", action="store_true",
                   help="Discard saved state and start with empty skies")
    p.add_argument("--lat", type=float, default=41.57, help="receiver latitude (default: 41.57)")
    p.add_argument("--lon", type=float, default=-86.73, help="receiver longitude (default: -86.73)")
    p.add_argument("--interval", type=float, default=1.0, help="simulation step seconds (default: 1.0)")
    p.add_argument("--verbose", action="store_true", help="log every HTTP request")
    p.add_argument("--speed", type=float, default=1.0,
                   help="run the sim clock this many times faster than real time (default 1; "
                        "e.g. 10). Steps stay --interval sim-seconds long, there are just more per second")
    args = p.parse_args()
    time.set(speed=args.speed)
    if time.speed != 1.0:
        print(f"[piaware-sim] SPEED x{time.speed:g}: sim clock runs {time.speed:g}x real time", flush=True)
    _load_recent_incidents()
    _load_recent_landings()
    _load_recent_events()

    # Resolve per-minute rates (explicit > per-hour > default)
    vfr_pm = args.vfr_per_minute if args.vfr_per_minute is not None else \
             (args.vfr_per_hour / 60.0 if args.vfr_per_hour is not None else 50.0)
    ifr_pm = args.ifr_per_minute if args.ifr_per_minute is not None else \
             (args.ifr_per_hour / 60.0 if args.ifr_per_hour is not None else 10.0)

    if args.flush:
        import os as _os
        if _os.path.exists(STATE_PATH):
            _os.remove(STATE_PATH)
            print("[piaware-sim] --flush: cleared saved state, starting with empty skies")

    load_nat_tracks()          # today's North Atlantic Tracks (cache if offline)
    ga_fleet, airline_fleet = load_fleet()
    sim = Simulation(ga_fleet, airline_fleet, args.lat, args.lon,
                     vfr_per_minute=vfr_pm,
                     ifr_per_minute=ifr_pm,
                     max_vfr=args.max_vfr,
                     max_ifr=args.max_ifr,
                     max_flights=args.max_flights)
    if not args.flush:
        sim.load_state()

    def loop():
        last = time.time()
        last_save = _real_time.time()      # save once a real minute, whatever the speed
        while True:
            time.sleep(args.interval)
            now = time.time()
            try:
                t0 = _real_time.perf_counter()
                sim.step(now - last)
                proc_ms = (_real_time.perf_counter() - t0) * 1000
                ts = time.strftime('%H:%M:%S', time.localtime(now))
                n = len(sim.ifr_flights) + len(sim.vfr_flights)
                print(f"[tick {ts}] {n} flights ({len(sim.ifr_flights)} IFR)  {proc_ms:.0f}ms", flush=True)
            except Exception as e:
                import traceback
                print(f"[piaware-sim] ERROR in loop: {e}", flush=True)
                traceback.print_exc()
            last = now
            if _real_time.time() - last_save >= 60.0:
                sim.save_state()
                last_save = _real_time.time()

    history_stop = threading.Event()

    threading.Thread(target=loop, daemon=True).start()
    threading.Thread(target=sim._deconflict_loop, daemon=True).start()
    threading.Thread(target=sim.collect_history, args=(history_stop,), daemon=True).start()

    server = ThreadingHTTPServer(("0.0.0.0", args.port), make_handler(sim, args.verbose))
    print(f"[piaware-sim] serving http://localhost:{args.port}/data/aircraft.json")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        history_stop.set()
        sim.save_state()


if __name__ == "__main__":
    main()
