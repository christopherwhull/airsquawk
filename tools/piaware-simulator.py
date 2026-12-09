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

# Fallback GA fleet if OpenSky cache is unavailable.
FALLBACK_GA = [
    ("a1b2c3", "N12345"), ("a4d5e6", "N23456"), ("a7f8a9", "N34567"),
    ("ab1cd2", "N45678"), ("ae3f45", "N56789"), ("b12345", "N67890"),
    ("b4a5b6", "N78901"), ("b7c8d9", "N89012"), ("ba1bc2", "N90123"),
    ("bd3ef4", "N01234"),
]

AIRPORTS_JSON    = os.path.join(os.path.dirname(__file__), "airports.json")
IFR_ROUTES_JSON  = os.path.join(os.path.dirname(__file__), "ifr-routes.json")
SIDS_STARS_JSON  = os.path.join(os.path.dirname(__file__), "sids-stars.json")
RUNWAYS_JSON     = os.path.join(os.path.dirname(__file__), "runways.json")
MSA_GRID_JSON    = os.path.join(os.path.dirname(__file__), "msa-grid.json")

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
if RUNWAYS:
    n_rwys = sum(len(v) for v in RUNWAYS.values())
    print(f"[piaware-sim] runway data loaded: {len(RUNWAYS)} airports, {n_rwys} thresholds")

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
    """Pick the runway best aligned for landing into the prevailing wind.

    Aircraft land into the wind, so we want the runway whose heading is
    closest to the wind-FROM direction.  Falls back to inbound track if
    no runway data exists.
    """
    rwys = RUNWAYS.get(icao, [])
    if not rwys:
        return None
    wind_from = _prevailing_wind(dst_lat, dst_lon)
    def diff(r):
        d = abs(r["hdg"] - wind_from)
        return min(d, 360 - d)
    return min(rwys, key=diff)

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


def _pick_procedure(icao: str, fixes: list, kind: str) -> str:
    """Pick a SID based on transition-fix overlap with the route."""
    procs = SIDS_STARS.get(icao, {}).get(kind, [])
    if not procs:
        return None
    fix_set = set(fixes)
    for proc in procs:
        if fix_set & set(proc["transitions"]):
            return proc["name"]
    return None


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
    ("ryanair", "RYR"),
]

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

    def __init__(self, hexid, prefix, center_lat, center_lon):
        self.hex = hexid
        self.flight = f"{prefix}{random.randint(100, 4999)}"
        self.squawk = allocate_squawk()
        self.emergency = "none"
        self.normal_squawk = None
        self.emergency_left = 0.0
        self.category = random.choice(["A3", "A3", "A4", "A5"])
        self.messages = random.randint(50, 300)
        self.center_lat, self.center_lon = center_lat, center_lon

        dep, dst = random.choice(IFR_PAIRS)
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

        # Pick SID from route overlap; pick STAR by prevailing wind at destination.
        wpt_ids = [w["id"] for w in raw_wpts if "id" in w]
        self.sid  = _pick_procedure(self.dep_name, wpt_ids[:3], "sids")
        self.star = _pick_star_for_wind(self.dst_name, self.dst_lat, self.dst_lon)

        # Append STAR common-route waypoints so the aircraft actually flies the arrival.
        star_wpts = _star_waypoints(self.dst_name, self.star)
        if star_wpts:
            # Trim en-route waypoints that are closer to the destination than the
            # first STAR fix — they overshoot the entry and would force a U-turn.
            star_entry_dist = _distance_nm(star_wpts[0][0], star_wpts[0][1],
                                           self.dst_lat, self.dst_lon)
            self.waypoints = [
                w for w in self.waypoints
                if _distance_nm(w[0], w[1], self.dst_lat, self.dst_lon) > star_entry_dist
            ]
            self.waypoints.extend(star_wpts)

        # Remove waypoints that are behind the aircraft's departure position
        # (route goes backwards) — keep only those ahead toward destination.
        if self.waypoints:
            dep_to_dst = _distance_nm(self.dep_lat, self.dep_lon, self.dst_lat, self.dst_lon)
            self.waypoints = [
                w for w in self.waypoints
                if _distance_nm(w[0], w[1], self.dst_lat, self.dst_lon) < dep_to_dst
            ]

        # Initial track toward first waypoint (or destination directly).
        first = self.waypoints[0] if self.waypoints else (self.dst_lat, self.dst_lon)
        self.track = _bearing(self.lat, self.lon, first[0], first[1])
        self.rwy = None   # picked ILS runway (set when transitioning to _APPROACH)

    # ------------------------------------------------------------------
    # Steering target: current waypoint, advancing on capture, then dst.
    # ------------------------------------------------------------------
    def _current_target(self):
        while self.wpt_idx < len(self.waypoints):
            wlat, wlon = self.waypoints[self.wpt_idx]
            dist = _distance_nm(self.lat, self.lon, wlat, wlon)
            if dist < 10.0:               # 10 nm capture radius — advance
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
            self.baro_rate = -IFR_DESCENT_FPM
            self.alt = max(0.0, self.alt - IFR_DESCENT_FPM * dt / 60.0)
            # Transition to ILS approach when within 20nm and below 10,000 ft
            if dist_to_dst <= 20.0 and self.alt < 10000:
                rwy = _pick_runway(self.dst_name, self.lat, self.lon,
                                   self.dst_lat, self.dst_lon)
                if rwy:
                    self.rwy = rwy
                    self.phase = _APPROACH
            if self.alt <= 0.0:
                self.phase = _LANDED
                return

        elif self.phase == _APPROACH:
            rwy = self.rwy
            if rwy is None or dist_to_dst > 30.0 or self.alt > 15000:
                # Bad approach state — fall back to descent
                self.phase = _DESCEND
                self.rwy = None
            else:
                thr_lat, thr_lon = rwy["lat"], rwy["lon"]
                dist_thr = _distance_nm(self.lat, self.lon, thr_lat, thr_lon)
                if dist_thr < 0.15:   # ~900 ft from threshold → touchdown
                    self.phase = _LANDED
                    return
                # Fly runway heading and follow 3° glideslope
                self.track = float(rwy["hdg"])
                # Target altitude from glideslope: tan(3°) × dist_nm × 6076 ft/nm
                gs_alt = min(dist_thr * math.tan(math.radians(3.0)) * 6076.0, 15000.0)
                if self.alt > gs_alt + 100:
                    self.baro_rate = -IFR_DESCENT_FPM
                    self.alt = max(gs_alt, self.alt - IFR_DESCENT_FPM * dt / 60.0)
                else:
                    self.baro_rate = -int((self.alt - gs_alt) * 60.0 / max(dt, 0.1))
                    self.alt = gs_alt
                tgt_lat, tgt_lon = thr_lat, thr_lon

        MAX_TURN_RATE = 2.0   # degrees per second
        if self.phase == _APPROACH:
            pass  # approach locks track to runway heading (set above)
        else:
            desired = _bearing(self.lat, self.lon, tgt_lat, tgt_lon)
            diff = (desired - self.track + 540) % 360 - 180   # signed -180..180
            max_turn = MAX_TURN_RATE * dt
            self.track = (self.track + math.copysign(min(abs(diff), max_turn), diff)) % 360
        gs_target = self.gs * (0.6 + 0.4 * min(1.0, dist_to_dst / 30.0)) if self.phase == _DESCEND else self.gs
        if self.phase == _APPROACH:
            gs_target = min(160.0, gs_target)
        # Arrival spacing cap (set by Simulation.step spacing pre-pass)
        cap = getattr(self, "gs_cap", None)
        if cap is not None:
            gs_target = min(gs_target, cap)
        # FAA 91.117: 250 kt max below 10,000 ft
        if self.alt < 10000:
            gs_target = min(gs_target, 250.0)
        # Ramp current groundspeed toward target at 10 kt/s — no instant jumps
        RAMP_KTS = 10.0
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
            "sid": self.sid, "star": self.star,
            "rwy": self.rwy,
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
        obj.waypoints = [(w["lat"], w["lon"]) for w in rdata.get("waypoints", []) if "lat" in w]
        wpt_ids = [w["id"] for w in rdata.get("waypoints", []) if "id" in w]
        obj.sid  = d.get("sid")  or _pick_procedure(obj.dep_name, wpt_ids[:3],  "sids")
        obj.star = d.get("star") or _pick_procedure(obj.dst_name, wpt_ids[-3:], "stars")
        # Append STAR waypoints if they haven't already been baked in
        # (old state files have waypoints without STAR appended)
        star_wpts = _star_waypoints(obj.dst_name, obj.star)
        if star_wpts:
            obj.waypoints.extend(star_wpts)
        obj.rwy = d.get("rwy")
        return obj

    def flightplan_json(self):
        key = f"{self.dep_name}:{self.dst_name}"
        rdata = IFR_ROUTES.get(key, {})
        route = rdata.get("route", f"{self.dep_name} DCT {self.dst_name}")
        call = self.flight.strip()
        fl = int(self.target_alt / 100)
        alt_str = f"FL{fl}" if self.target_alt >= 18000 else f"{int(self.target_alt):,} feet"
        narrative = _route_narrative(route)
        sid_part  = f"{self.sid} departure, " if self.sid  else ""
        star_part = f", {self.star} arrival"  if self.star else ""
        clearance = (
            f"{call}, ATC clears you to {self.dst_name} via {sid_part}{narrative}{star_part}. "
            f"Climb and maintain 10,000, expect {alt_str} 10 minutes after departure. "
            f"Squawk {self.squawk}."
        )
        return {
            "hex": self.hex,
            "flight": call,
            "type": "IFR",
            "dep": self.dep_name,
            "dst": self.dst_name,
            "dep_lat": self.dep_lat,
            "dep_lon": self.dep_lon,
            "dst_lat": self.dst_lat,
            "dst_lon": self.dst_lon,
            "phase": self.phase,
            "target_alt": int(self.target_alt),
            "squawk": self.squawk,
            "route": route,
            "sid": self.sid,
            "sid_alt": _proc_alt(self.dep_name, self.sid, "sids"),
            "star": self.star,
            "star_alt": _proc_alt(self.dst_name, self.star, "stars"),
            "waypoints": rdata.get("waypoints", []),
            "next_wpt_idx": self.wpt_idx,
            "last_wpt_idx": self.wpt_idx - 1,
            "clearance": clearance,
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


class Simulation:
    def __init__(self, ga_fleet, airline_fleet, lat, lon,
                 vfr_per_minute=50, ifr_per_minute=10, max_vfr=None):
        self.ga_fleet = ga_fleet
        self.airline_fleet = airline_fleet
        self.lat, self.lon = lat, lon
        self.vfr_per_minute = vfr_per_minute
        self.ifr_per_minute = ifr_per_minute
        self.max_vfr = max_vfr  # None = unlimited
        self.lock = threading.Lock()
        self.total_messages = 0
        self.vfr_flights = []
        self.ifr_flights = []
        self._active_hexes = set()
        self._vfr_acc = 0.0
        self._ifr_acc = 0.0

        print(f"[piaware-sim] {len(AIRPORT_PAIRS)} VFR pairs ({VFR_MIN_NM}–{VFR_MAX_NM} nm), "
              f"{len(IFR_PAIRS)} IFR pairs ({IFR_MIN_NM}–{IFR_MAX_NM} nm)")
        print(f"[piaware-sim] {vfr_per_minute} VFR/min + {ifr_per_minute} IFR/min; skies start empty")

    def _spawn_vfr(self):
        if self.max_vfr is not None and len(self.vfr_flights) >= self.max_vfr:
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
        candidates = [(h, p, g) for h, p, g in self.airline_fleet if h not in self._active_hexes]
        if not candidates:
            return
        hexid, prefix, _ = random.choice(candidates)
        f = IFRFlight(hexid, prefix, self.lat, self.lon)
        self.ifr_flights.append(f)
        self._active_hexes.add(hexid)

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
                            print(f"[ATC-ARR {ts}] {f.flight.strip()} -> {dst}: "
                                  f"{verb} {new_cap:.0f}kt (gap={gap:.0f}s behind {leader_call}, dist={dist:.0f}nm, eta={eta_m}m{eta_s:02d}s)")
                        f.gs_cap = new_cap
                    else:
                        f.gs_cap = None   # outside zone

            # En-route conflict scan: 3nm horizontal + 1000 ft vertical at ≥10,000 ft.
            # Resolution: bump the lower aircraft 2000 ft above the upper (one-time climb).
            CONF_H  = 3.0    # nm
            CONF_V  = 1000   # ft vertical — within this = same level
            APPROX  = 0.08   # degrees — cheap pre-filter (~5nm)
            enroute = [f for f in self.ifr_flights
                       if f.alt >= 10000 and f.phase in (_CLIMB, _CRUISE)]
            for i in range(len(enroute)):
                f1 = enroute[i]
                for j in range(i + 1, len(enroute)):
                    f2 = enroute[j]
                    if abs(f1.lat - f2.lat) > APPROX:
                        continue
                    cos_lat = max(0.1, math.cos(math.radians(f1.lat)))
                    if abs(f1.lon - f2.lon) > APPROX / cos_lat:
                        continue
                    if abs(f1.alt - f2.alt) >= CONF_V:
                        continue
                    if _distance_nm(f1.lat, f1.lon, f2.lat, f2.lon) >= CONF_H:
                        continue
                    # Conflict — climb the lower aircraft 2000 ft above the upper
                    lower, upper = (f1, f2) if f1.alt <= f2.alt else (f2, f1)
                    new_alt = min(42000, round((upper.alt + 2000) / 1000) * 1000)
                    if lower.target_alt < new_alt:
                        sep_nm = _distance_nm(f1.lat, f1.lon, f2.lat, f2.lon)
                        alt_diff = abs(f1.alt - f2.alt)
                        ts = time.strftime("%H:%M:%S")
                        print(f"[ATC-CONF {ts}] CONFLICT {lower.flight.strip()} / {upper.flight.strip()}: "
                              f"sep={sep_nm:.1f}nm  dalt={alt_diff:.0f}ft  "
                              f"-> CLIMB {lower.flight.strip()} {lower.alt:.0f}ft -> {new_alt}ft")
                        lower.target_alt = float(new_alt)
                        lower.phase = _CLIMB

            for f in self.ifr_flights:
                f.step(dt)
                self.total_messages += 3
                if f.landed:
                    f.release()
                    landed.add(f.hex)
            self.ifr_flights = [f for f in self.ifr_flights if not f.landed]

            self._active_hexes -= landed

            self._vfr_acc += dt * (self.vfr_per_minute / 60.0)
            while self._vfr_acc >= 1.0:
                self._vfr_acc -= 1.0
                self._spawn_vfr()

            self._ifr_acc += dt * (self.ifr_per_minute / 60.0)
            while self._ifr_acc >= 1.0:
                self._ifr_acc -= 1.0
                self._spawn_ifr()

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
        try:
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(state, fh)
            print(f"[piaware-sim] state saved ({len(flights)} flights → {path})")
        except OSError as e:
            print(f"[piaware-sim] WARNING: could not save state: {e}")

    def load_state(self, path=STATE_PATH):
        try:
            with open(path, encoding="utf-8") as fh:
                state = json.load(fh)
        except (OSError, ValueError):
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
            else:
                self.send_error(404, "Not found")
                return
            data = body.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, fmt, *args):
            if verbose:
                super().log_message(fmt, *args)

    return Handler


def main():
    p = argparse.ArgumentParser(description="PiAware/dump1090-fa VFR airport-to-airport simulator.")
    p.add_argument("--port", type=int, default=8080, help="HTTP port (default: 8080)")
    p.add_argument("--vfr-per-minute", type=int, default=50,
                   help="VFR flights launched per minute (default: 50)")
    p.add_argument("--ifr-per-minute", type=int, default=10,
                   help="IFR flights launched per minute (default: 10)")
    p.add_argument("--max-vfr", type=int, default=None,
                   help="Cap total airborne VFR flights (trims restored state; unlimited by default)")
    p.add_argument("--lat", type=float, default=41.57, help="receiver latitude (default: 41.57)")
    p.add_argument("--lon", type=float, default=-86.73, help="receiver longitude (default: -86.73)")
    p.add_argument("--interval", type=float, default=1.0, help="simulation step seconds (default: 1.0)")
    p.add_argument("--verbose", action="store_true", help="log every HTTP request")
    args = p.parse_args()

    ga_fleet, airline_fleet = load_fleet()
    sim = Simulation(ga_fleet, airline_fleet, args.lat, args.lon,
                     vfr_per_minute=args.vfr_per_minute,
                     ifr_per_minute=args.ifr_per_minute,
                     max_vfr=args.max_vfr)
    sim.load_state()

    def loop():
        last = time.time()
        last_save = time.time()
        while True:
            time.sleep(args.interval)
            now = time.time()
            try:
                sim.step(now - last)
            except Exception as e:
                import traceback
                print(f"[piaware-sim] ERROR in loop: {e}", flush=True)
                traceback.print_exc()
            last = now
            if now - last_save >= 60.0:
                sim.save_state()
                last_save = now

    threading.Thread(target=loop, daemon=True).start()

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
