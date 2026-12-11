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
import io
import json
import math
import os
import random
import re
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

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


def _pick_star_for_wind(icao: str, dst_lat: float, dst_lon: float) -> str:
    """Pick the STAR whose final-segment inbound heading best matches the
    prevailing wind at the destination (aircraft land into the wind)."""
    procs = SIDS_STARS.get(icao, {}).get("stars", [])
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

VFR_CRUISE_KT   = 110.0
VFR_MIN_NM      = 70
VFR_MAX_NM      = 160
VFR_CRUISE_ALT  = [2500, 3500, 4500, 5500]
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
]

def _load_airline_networks() -> dict:
    try:
        with open(AIRLINE_NETWORKS_JSON, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}

_AIRLINE_NETWORKS_RAW = _load_airline_networks()

RESERVED_SQUAWKS = {"0000", "1200", "1202", "1255", "1277", "4000",
                    "7400", "7500", "7600", "7700", "7777"}
_assigned_squawks = set()

def allocate_squawk():
    while True:
        code = "".join(random.choice("01234567") for _ in range(4))
        if code not in RESERVED_SQUAWKS and code not in _assigned_squawks:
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


# Precompute eligible airport pairs (within 1-hour VFR flying distance).
AIRPORT_PAIRS = [
    (dep, dst)
    for i, dep in enumerate(GA_AIRPORTS)
    for dst in GA_AIRPORTS[i + 1:]
    if VFR_MIN_NM <= _distance_nm(dep[1], dep[2], dst[1], dst[2]) <= VFR_MAX_NM
]
AIRPORT_PAIRS += [(b, a) for a, b in AIRPORT_PAIRS]

IFR_PAIRS = [
    (dep, dst)
    for i, dep in enumerate(IFR_AIRPORTS)
    for dst in IFR_AIRPORTS[i + 1:]
    if IFR_MIN_NM <= _distance_nm(dep[1], dep[2], dst[1], dst[2]) <= IFR_MAX_NM
]
IFR_PAIRS += [(b, a) for a, b in IFR_PAIRS]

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
        prefix = next((p for frag, p in AIRLINE_PREFIXES if frag in operator), None)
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
        self.target_alt = max(base_alt, msa_for(self.dep_lat, self.dep_lon),
                              msa_for(self.dst_lat, self.dst_lon))
        self.gs = random.uniform(95.0, 125.0)
        self.track = _bearing(self.dep_lat, self.dep_lon, self.dst_lat, self.dst_lon)
        self.baro_rate = VFR_CLIMB_FPM
        self.phase = _CLIMB

    def step(self, dt):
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
                self.target_alt = local_msa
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
        obj.target_alt = d["target_alt"]; obj.gs = d["gs"]
        obj.track = d["track"]; obj.baro_rate = d["baro_rate"]; obj.phase = d["phase"]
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
            "route": f"{self.dep_name} DCT {self.dst_name}",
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
        self.target_alt = float(random.choice(IFR_CRUISE_ALT))
        self.gs = random.uniform(420.0, 490.0)
        self.baro_rate = IFR_CLIMB_FPM
        self.phase = _CLIMB

        # Load airway waypoints for this pair; fall back to direct if none.
        rdata = IFR_ROUTES.get(f"{self.dep_name}:{self.dst_name}", {})
        raw_wpts = rdata.get("waypoints", [])
        self.waypoints = [(w["lat"], w["lon"]) for w in raw_wpts if "lat" in w]
        self.wpt_idx = 0   # index into self.waypoints

        # Pick SID from route overlap; fall back to nearest transition from first enroute fix.
        # Pick STAR by prevailing wind at destination.
        wpt_ids = [w["id"] for w in raw_wpts if "id" in w]
        first_wpt = next((w for w in raw_wpts if "lat" in w), None)
        ref_lat = first_wpt["lat"] if first_wpt else self.dst_lat
        ref_lon = first_wpt["lon"] if first_wpt else self.dst_lon
        self.sid, self.sid_trans = _pick_procedure(self.dep_name, wpt_ids[:3], "sids",
                                                    ref_lat=ref_lat, ref_lon=ref_lon)
        self.star = _pick_star_for_wind(self.dst_name, self.dst_lat, self.dst_lon)
        # Derive star_trans: first enroute wpt that is a STAR transition
        star_trans_list = _proc_transitions(self.dst_name, self.star, "stars") if self.star else []
        self.star_trans = next((f for f in wpt_ids if f in star_trans_list), None)

        # Append full STAR (transition + common + runway transition) waypoints.
        full_star_wpts = _star_waypoints_full(self.dst_name, self.star,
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
        sid_full = _sid_waypoints_full(self.dep_name, self.sid,
                                       getattr(self, 'sid_trans', None))
        if sid_full:
            self.waypoints = [(w['lat'], w['lon']) for w in sid_full] + self.waypoints

        self.dep_time = time.time()   # Unix timestamp when flight departed

        # Initial track toward first waypoint (or destination directly).
        first = self.waypoints[0] if self.waypoints else (self.dst_lat, self.dst_lon)
        self.track = _bearing(self.lat, self.lon, first[0], first[1])
        self.rwy = None   # picked ILS runway (set when transitioning to _APPROACH)
        self._on_centerline = False
        self._prev_desired = None
        self._fp_cache = None
        self._fp_cache_key = None

    def repair_flightplan(self):
        """Re-apply STAR and waypoint sanity fixes to a flight loaded from state."""
        # Re-assign STAR by wind if not already set or if no STAR waypoints follow
        new_star = _pick_star_for_wind(self.dst_name, self.dst_lat, self.dst_lon)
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

        elif self.phase == _CRUISE:
            self.baro_rate = 0
            # Recover aircraft that were pushed above the ceiling by old ATC code
            if self.alt > IFR_ALT_CEILING:
                self.target_alt = float(IFR_ALT_CEILING)
                self.phase = _DESCEND
            elif dist_to_dst <= IFR_TOD_NM:
                self.phase = _DESCEND

        elif self.phase == _DESCEND:
            dst_elev_descend = AIRPORT_ELEV.get(self.dst_name, 0)
            # 3000 ft AGL floor until within 12 nm; always at least airport elevation
            if dist_to_dst > 12.0:
                min_alt = dst_elev_descend + 3000.0
            else:
                min_alt = dst_elev_descend  # still never go underground
            # Recovery: too far from STAR entry to be descending — go back to cruise
            _selat = getattr(self, 'star_entry_lat', None)
            _selon = getattr(self, 'star_entry_lon', None)
            if _selat is not None and _distance_nm(self.lat, self.lon, _selat, _selon) > 200.0:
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
            # Overhead airport but too high — descend aggressively and redirect outbound
            if dist_to_dst < 3.0 and (self.alt - dst_elev_descend) > 2000:
                self.baro_rate = -3000
                self.alt = max(dst_elev_descend, self.alt - 3000 * dt / 60.0)
                if not getattr(self, '_go_around_until', 0):
                    outbound_brg = _bearing(self.dst_lat, self.dst_lon, self.lat, self.lon)
                    out_lat = self.lat + (15.0 / 60.0) * math.cos(math.radians(outbound_brg))
                    out_lon = self.lon + (15.0 / 60.0) * math.sin(math.radians(outbound_brg)) / max(0.2, math.cos(math.radians(self.lat)))
                    tgt_lat, tgt_lon = out_lat, out_lon
                    self._go_around_until = 15.0
            elif self.alt > min_alt:
                self.baro_rate = -IFR_DESCENT_FPM
                self.alt = max(min_alt, self.alt - IFR_DESCENT_FPM * dt / 60.0)
            else:
                self.baro_rate = 0
            # Clear go-around suppression once we've gotten back to 15 nm out
            if getattr(self, '_go_around_until', 0) and dist_to_dst >= self._go_around_until:
                self._go_around_until = 0
            # Intercept ILS between 3-12 nm and below 6000 ft AGL;
            # inside 5 nm commit regardless of heading (too close to go around)
            if 3.0 <= dist_to_dst <= 12.0 and (self.alt - dst_elev_descend) <= 6000 and not getattr(self, '_go_around_until', 0):
                bearing_to_dst = _bearing(self.lat, self.lon, self.dst_lat, self.dst_lon)
                hdg_to_dst = abs((bearing_to_dst - self.track + 540) % 360 - 180)
                if hdg_to_dst <= 90 or dist_to_dst < 5.0:
                    rwy = _pick_runway(self.dst_name, self.lat, self.lon,
                                       self.dst_lat, self.dst_lon)
                    if rwy:
                        self.rwy = rwy
                        self.phase = _APPROACH
                    else:
                        self.phase = _APPROACH
                        self.rwy = None
            if self.alt <= dst_elev_descend:  # touched down (AGL ≤ 0)
                self.phase = _LANDED
                if dist_to_dst > 2.0:
                    ts = time.strftime('%H:%M:%S')
                    print(f"[INCIDENT {ts}] {self.flight.strip()} {self.dep_name}->{self.dst_name} "
                          f"landed {dist_to_dst:.1f}nm from airport alt={self.alt:.0f}ft")
                return

        elif self.phase == _APPROACH:
            rwy = self.rwy
            dst_elev_agl = AIRPORT_ELEV.get(self.dst_name, 0)
            # Also fall back if threshold is behind us (overflew the runway)
            _thr_behind = False
            if rwy is not None:
                _brg_to_thr = _bearing(self.lat, self.lon, rwy["lat"], rwy["lon"])
                _thr_behind = abs((_brg_to_thr - self.track + 540) % 360 - 180) > 100
            if rwy is None or dist_to_dst > 15.0 or (self.alt - dst_elev_agl) > 6000 or _thr_behind:
                # Bad approach state — fall back to descent
                self.phase = _DESCEND
                self.rwy = None
                if _thr_behind:
                    # Overflew runway — extend 15 nm outbound to set up new approach
                    out_lat = self.lat + (15.0 / 60.0) * math.cos(math.radians(self.track))
                    out_lon = self.lon + (15.0 / 60.0) * math.sin(math.radians(self.track)) / max(0.2, math.cos(math.radians(self.lat)))
                    tgt_lat, tgt_lon = out_lat, out_lon
                    self._go_around_until = 15.0  # suppress ILS intercept until back at 15 nm
                else:
                    tgt_lat, tgt_lon = self.dst_lat, self.dst_lon
            else:
                thr_lat, thr_lon = rwy["lat"], rwy["lon"]
                dist_thr = _distance_nm(self.lat, self.lon, thr_lat, thr_lon)
                if dist_thr < 0.5:   # within 0.5 nm of threshold → touchdown
                    self.phase = _LANDED
                    ts = time.strftime('%H:%M:%S')
                    dur = int(time.time() - getattr(self, 'dep_time', time.time()))
                    h, m, s = dur // 3600, (dur % 3600) // 60, dur % 60
                    print(f"[LAND {ts}] {self.flight.strip()} {self.dep_name}->{self.dst_name} "
                          f"rwy={rwy['id']} hdg={rwy['hdg']}° dur={h}h{m:02d}m{s:02d}s")
                    return
                rwy_hdg = float(rwy["hdg"])
                # Always steer toward the threshold — turn rate applies, no instant snap.
                # Once heading difference from runway heading drops below 15°, we're on
                # final and can track the glideslope.
                tgt_lat, tgt_lon = thr_lat, thr_lon
                hdg_diff = abs((self.track - rwy_hdg + 540) % 360 - 180)
                self._on_centerline = hdg_diff <= 15.0
                gs_alt = min(dist_thr * math.tan(math.radians(3.0)) * 6076.0, 15000.0)
                if self._on_centerline:
                    # On final: follow glideslope
                    if self.alt > gs_alt + 100:
                        self.baro_rate = -IFR_DESCENT_FPM
                        self.alt = max(gs_alt, self.alt - IFR_DESCENT_FPM * dt / 60.0)
                    else:
                        self.baro_rate = -int((self.alt - gs_alt) * 60.0 / max(dt, 0.1))
                        self.alt = gs_alt
                else:
                    # Intercepting: descend gently toward glideslope intercept altitude
                    if self.alt > gs_alt + 100:
                        self.baro_rate = -IFR_DESCENT_FPM
                        self.alt = max(gs_alt, self.alt - IFR_DESCENT_FPM * dt / 60.0)

        # Below 2000 ft AGL: 7°/s for quick maneuvering; above: 7°/s intercept, 3°/s final
        dst_elev = AIRPORT_ELEV.get(self.dst_name, 0)
        agl = self.alt - dst_elev
        intercepting = (self.phase == _APPROACH and not getattr(self, '_on_centerline', False))
        low_alt = (self.phase == _APPROACH and agl < 2000)
        MAX_TURN_RATE = 7.0 if (intercepting or low_alt) else 3.0
        # During approach steer to runway heading (stable constant, no oscillation).
        # Exception: when close to threshold and already pointed at it, steer direct
        # to threshold so we don't turn away from the airport on short final.
        if self.phase == _APPROACH and self.rwy is not None:
            rwy_hdg_f = float(self.rwy["hdg"])
            thr_lat_f, thr_lon_f = self.rwy["lat"], self.rwy["lon"]
            dist_thr_f = _distance_nm(self.lat, self.lon, thr_lat_f, thr_lon_f)
            brg_to_thr = _bearing(self.lat, self.lon, thr_lat_f, thr_lon_f)
            thr_angle = abs((brg_to_thr - self.track + 540) % 360 - 180)
            if dist_thr_f < 5.0 and thr_angle < 30.0:
                desired = brg_to_thr  # close + pointed at airport — fly direct
            else:
                desired = rwy_hdg_f   # intercepting — align with runway heading
        else:
            desired = _bearing(self.lat, self.lon, tgt_lat, tgt_lon)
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
            print(f"[DES {ts}] {self.flight.strip()} {self.dep_name}->{self.dst_name} "
                  f"ph={self.phase} trk={self.track:.1f} des={prev_desired:.1f}->{desired:.1f} "
                  f"({desired_change:.1f}°) apt={brg_to_apt:.1f} rwy={rwy_id}/{rwy_hdg_log} "
                  f"cl={on_cl} agl={agl:.0f} dist_dst={dist_to_dst:.1f}nm "
                  f"tgt=({tgt_lat:.4f},{tgt_lon:.4f})")
        self._prev_desired = desired
        self.track = (self.track + math.copysign(min(abs(diff), max_turn), diff)) % 360
        gs_target = self.gs * (0.6 + 0.4 * min(1.0, dist_to_dst / 30.0)) if self.phase == _DESCEND else self.gs
        if self.phase == _APPROACH:
            # Below 2000 ft AGL: 160 kt; above: 180 kt intercepting, 160 kt on final
            if agl < 2000 or getattr(self, '_on_centerline', False):
                gs_target = min(160.0, gs_target)
            else:
                gs_target = min(180.0, gs_target)
        # Arrival spacing cap (set by Simulation.step spacing pre-pass)
        cap = getattr(self, "gs_cap", None)
        if cap is not None:
            gs_target = min(gs_target, cap)
        # FAA 91.117: 250 kt max below 10,000 ft
        if self.alt < 10000:
            gs_target = min(gs_target, 250.0)
        # Slow to 180 kt below 400 ft (short final / flare)
        if self.alt < 400:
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
            "category": self.category, "messages": self.messages,
            "center_lat": self.center_lat, "center_lon": self.center_lon,
            "dep_name": self.dep_name, "dst_name": self.dst_name,
            "dep_lat": self.dep_lat, "dep_lon": self.dep_lon,
            "dst_lat": self.dst_lat, "dst_lon": self.dst_lon,
            "lat": self.lat, "lon": self.lon, "alt": self.alt,
            "target_alt": self.target_alt, "gs": self.gs,
            "track": self.track, "baro_rate": self.baro_rate,
            "phase": self.phase, "wpt_idx": self.wpt_idx,
            "sid": self.sid, "sid_trans": getattr(self, "sid_trans", None),
            "star": self.star, "star_trans": getattr(self, "star_trans", None),
            "rwy": self.rwy,
            "dep_time": getattr(self, "dep_time", None),
        }

    @classmethod
    def from_state(cls, d):
        obj = object.__new__(cls)
        obj.hex = d["hex"]; obj.flight = d["flight"]
        obj.squawk = d["squawk"]; obj.emergency = d.get("emergency", "none")
        obj.normal_squawk = None; obj.emergency_left = 0.0
        obj.category = d.get("category", "A3"); obj.messages = d["messages"]
        obj.center_lat = d["center_lat"]; obj.center_lon = d["center_lon"]
        obj.dep_name = d["dep_name"]; obj.dst_name = d["dst_name"]
        obj.dep_lat = d["dep_lat"]; obj.dep_lon = d["dep_lon"]
        obj.dst_lat = d["dst_lat"]; obj.dst_lon = d["dst_lon"]
        obj.lat = d["lat"]; obj.lon = d["lon"]; obj.alt = d["alt"]
        obj.target_alt = d["target_alt"]; obj.gs = d["gs"]
        obj.track = d["track"]; obj.baro_rate = d["baro_rate"]
        obj.phase = d["phase"]; obj.wpt_idx = d.get("wpt_idx", 0)
        rdata = IFR_ROUTES.get(f"{obj.dep_name}:{obj.dst_name}", {})
        raw_wpts = rdata.get("waypoints", [])
        obj.waypoints = [(w["lat"], w["lon"]) for w in raw_wpts if "lat" in w]
        wpt_ids = [w["id"] for w in raw_wpts if "id" in w]
        first_wpt = next((w for w in raw_wpts if "lat" in w), None)
        ref_lat = first_wpt["lat"] if first_wpt else obj.dst_lat
        ref_lon = first_wpt["lon"] if first_wpt else obj.dst_lon
        _sid, _sid_trans = _pick_procedure(obj.dep_name, wpt_ids[:3], "sids",
                                            ref_lat=ref_lat, ref_lon=ref_lon)
        obj.sid       = d.get("sid")  or _sid
        obj.sid_trans = d.get("sid_trans") or _sid_trans
        obj.star      = d.get("star") or _pick_star_for_wind(obj.dst_name, obj.dst_lat, obj.dst_lon)
        obj.star_trans= d.get("star_trans")
        # Append STAR waypoints if they haven't already been baked in
        # (old state files have waypoints without STAR appended)
        star_wpts = _star_waypoints(obj.dst_name, obj.star)
        if star_wpts:
            obj.waypoints.extend(star_wpts)
        obj.rwy = d.get("rwy")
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
            "clearance": c["_clearance_tmpl"].format(alt_str=alt_str),
        })
        return result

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
                'sid_waypoints':  [{'id': w['id'], 'lat': w['lat'], 'lon': w['lon']}
                                   for w in _sid_waypoints_full(f.dep_name, getattr(f, 'sid', None), getattr(f, 'sid_trans', None))],
                'star_waypoints': [{'id': w['id'], 'lat': w['lat'], 'lon': w['lon']}
                                   for w in _star_waypoints_full(f.dst_name, getattr(f, 'star', None), getattr(f, 'star_trans', None), f.dst_lat, f.dst_lon)],
                'waypoints':      [{'id': w['id'], 'lat': w['lat'], 'lon': w['lon']}
                                   for w in IFR_ROUTES.get(f.dep_name + ':' + f.dst_name, {}).get('waypoints', []) if 'id' in w],
            }
            fh.write(json.dumps(rec) + '\n')
            ts = time.strftime('%H:%M:%S')
            print(f'[LANDED {ts}] {rec["flight"]} {rec["dep"]}->{rec["dst"]}'
                  + (f' rwy={rec["rwy"]}' if rec['rwy'] else '')
                  + (f' {rec["duration_s"]}s' if rec['duration_s'] else ''))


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
        self._active_hexes = set()
        self._vfr_acc = 0.0
        self._ifr_acc = 0.0

        restricted = {k: len(v) for k, v in AIRLINE_PAIR_POOLS.items() if len(v) < len(IFR_PAIRS)}
        print(f"[piaware-sim] {len(AIRPORT_PAIRS)} VFR pairs ({VFR_MIN_NM}–{VFR_MAX_NM} nm), "
              f"{len(IFR_PAIRS)} IFR pairs ({IFR_MIN_NM}–{IFR_MAX_NM} nm); "
              f"airline network pools: { {k: v for k, v in restricted.items()} }")
        vfr_hr = round(vfr_per_minute * 60)
        ifr_hr = round(ifr_per_minute * 60)
        print(f"[piaware-sim] {vfr_hr} VFR/hr + {ifr_hr} IFR/hr spawn rate; skies start empty")
        if max_flights is not None:
            print(f"[piaware-sim] total flight cap: {max_flights}")

    def _at_total_cap(self):
        return (self.max_flights is not None and
                len(self.vfr_flights) + len(self.ifr_flights) >= self.max_flights)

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

    def _spawn_ifr(self):
        if not IFR_PAIRS:
            return
        if self.max_ifr is not None and len(self.ifr_flights) >= self.max_ifr:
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
            candidate_f = IFRFlight(hexid, prefix, self.lat, self.lon, pair_pool=pool)
            if not need_pub or (candidate_f.sid and candidate_f.star):
                f = candidate_f
                break
        if f is None:
            # Couldn't find a pub-proc pair in 5 tries; take the last attempt anyway
            f = candidate_f
        self._ifr_spawned += 1
        if f.sid and f.star:
            self._ifr_pub_proc += 1
        self.ifr_flights.append(f)
        self._active_hexes.add(f.hex)

    def step(self, dt):
        with self.lock:
            landed = set()

            for f in self.vfr_flights:
                f.step(dt)
                self.total_messages += 2
                if f.landed:
                    landed.add(f.hex)
            self.vfr_flights = [f for f in self.vfr_flights if not f.landed]

            # Arrival spacing: prevent two aircraft landing within 90 seconds.
            # Group inbound IFR by destination, sort by ETA, cap speed of trailers.
            SEP_S   = 90.0   # minimum separation in seconds
            SEP_NM  = 30.0   # start applying speed control within this range
            by_dst = {}
            for f in self.ifr_flights:
                if f.phase in (_CRUISE, _DESCEND):
                    dist = _distance_nm(f.lat, f.lon, f.dst_lat, f.dst_lon)
                    eta  = dist / max(f.gs, 1.0) * 3600.0  # seconds
                    by_dst.setdefault(f.dst_name, []).append((eta, dist, f))
            for dst, group in by_dst.items():
                group.sort(key=lambda x: x[0])   # ascending ETA = leader first
                for i in range(1, len(group)):
                    eta_leader, _, _ = group[i - 1]
                    eta_self, dist, f = group[i]
                    gap = eta_self - eta_leader
                    if dist <= SEP_NM:
                        leader_f = group[i - 1][2]
                        if gap < SEP_S:
                            # Too close — slow down to open the gap
                            target_eta = eta_leader + SEP_S
                            required_gs = dist / target_eta * 3600.0
                            new_cap = max(160.0, min(f.gs, required_gs))
                            verb = "slow"
                        else:
                            # Gap at or beyond target — match leader speed to hold spacing
                            new_cap = max(160.0, min(f.gs, getattr(leader_f, "_effective_gs", leader_f.gs)))
                            verb = "hold"
                        if getattr(f, "gs_cap", None) != new_cap:
                            leader_call = leader_f.flight.strip()
                            ts = time.strftime("%H:%M:%S")
                            eta_m, eta_s = divmod(int(eta_self), 60)
                            pass  # [ATC-ARR] spacing log inhibited
                        f.gs_cap = new_cap
                    else:
                        f.gs_cap = None   # outside zone

            ifr_just_landed = []
            for f in self.ifr_flights:
                f.step(dt)
                self.total_messages += 3
                if f.landed:
                    ifr_just_landed.append(f)
                    f.release()
                    landed.add(f.hex)
            self.ifr_flights = [f for f in self.ifr_flights if not f.landed]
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
            resolutions = []  # list of (flight_obj, new_alt, log_str)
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
                    sep_nm = _distance_nm(lat1, lon1, lat2, lon2)
                    kind = 'IFR/VFR' if (f1_ifr != f2_ifr) else 'IFR/IFR'
                    log = (f'[ATC-CONF {ts}] {kind} CONFLICT {lower_f.flight.strip()} / {t2[0].flight.strip() if lower_t is t1 else t1[0].flight.strip()}: '
                           f'sep={sep_nm:.1f}nm  dalt={abs(alt1-alt2):.0f}ft  '
                           f'-> CLIMB {lower_f.flight.strip()} {lower_alt:.0f}ft -> {new_alt}ft')
                    resolutions.append((lower_f, new_alt, log))
            # Apply resolutions under lock
            if resolutions:
                with self.lock:
                    for lower_f, new_alt, log in resolutions:
                        if lower_f.target_alt < new_alt:
                            print(log)
                            lower_f.target_alt = float(new_alt)
                            lower_f.phase = _CLIMB

    def aircraft_json(self):
        with self.lock:
            all_ac = [f.to_json() for f in self.vfr_flights] + \
                     [f.to_json() for f in self.ifr_flights]
            return json.dumps({
                "now": round(time.time(), 1),
                "messages": self.total_messages,
                "aircraft": all_ac,
            })

    def aircraft_for_hex(self, hexid):
        with self.lock:
            for f in list(self.vfr_flights) + list(self.ifr_flights):
                if f.hex == hexid:
                    return f.to_json()
        return None

    def flightplans_json(self):
        with self.lock:
            plans = [f.flightplan_json() for f in self.vfr_flights] + \
                    [f.flightplan_json() for f in self.ifr_flights]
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
        state = {
            "saved_at": time.time(),
            "total_messages": self.total_messages,
            "vfr_acc": self._vfr_acc,
            "ifr_acc": self._ifr_acc,
            "flights": flights,
        }
        # Write to a temp file and atomically swap it in, so a kill mid-write
        # can never leave a truncated/partial sim_state.json behind.
        tmp = path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(state, fh)
            os.replace(tmp, path)
            print(f"[piaware-sim] state saved ({len(flights)} flights → {path})")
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
                        f.repair_flightplan()
                    _assigned_squawks.add(f.squawk)
                    self.ifr_flights.append(f)
                    self._active_hexes.add(f.hex)
                    loaded += 1
            except (KeyError, TypeError):
                pass
        self._vfr_acc = state.get("vfr_acc", 0.0)
        self._ifr_acc = state.get("ifr_acc", 0.0)
        self.total_messages = state.get("total_messages", 0)
        if loaded:
            print(f"[piaware-sim] restored {loaded} flights from {path}")
        if self.max_vfr is not None and len(self.vfr_flights) > self.max_vfr:
            excess = self.vfr_flights[self.max_vfr:]
            self.vfr_flights = self.vfr_flights[:self.max_vfr]
            for f in excess:
                self._active_hexes.discard(f.hex)
            print(f"[piaware-sim] trimmed VFR to {self.max_vfr} (removed {len(excess)})")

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
        return json.dumps({
            "version": "8.2 (airsquawk-simulator)",
            "refresh": 1000,
            "history": 0,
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
                    self.send_error(404, "No active flight plan for that hex")
                    return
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

        def do_POST(self):
            path = self.path.split("?")[0]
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
    args = p.parse_args()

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
        last_save = time.time()
        while True:
            time.sleep(args.interval)
            now = time.time()
            try:
                t0 = time.time()
                sim.step(now - last)
                proc_ms = (time.time() - t0) * 1000
                ts = time.strftime('%H:%M:%S', time.localtime(now))
                n = len(sim.ifr_flights) + len(sim.vfr_flights)
                print(f"[tick {ts}] {n} flights ({len(sim.ifr_flights)} IFR)  {proc_ms:.0f}ms", flush=True)
            except Exception as e:
                import traceback
                print(f"[piaware-sim] ERROR in loop: {e}", flush=True)
                traceback.print_exc()
            last = now
            if now - last_save >= 60.0:
                sim.save_state()
                last_save = now

    threading.Thread(target=loop, daemon=True).start()
    threading.Thread(target=sim._deconflict_loop, daemon=True).start()

    server = ThreadingHTTPServer(("0.0.0.0", args.port), make_handler(sim, args.verbose))
    print(f"[piaware-sim] serving http://localhost:{args.port}/data/aircraft.json")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        sim.save_state()


if __name__ == "__main__":
    main()
