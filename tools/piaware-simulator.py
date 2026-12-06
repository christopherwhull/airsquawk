#!/usr/bin/env python3
"""
PiAware / dump1090-fa Simulator for AirSquawk
=============================================

Serves a dump1090-fa-compatible API with simulated ADS-B traffic so the
dashboard can be developed and demoed without a real PiAware receiver:

    GET /data/aircraft.json   - live aircraft list (updated every second)
    GET /data/receiver.json   - receiver location / metadata

Simulation details:
  - Aircraft use REAL ICAO24 hex codes sampled from opensky_aircraft_cache.json
    (when present), so the dashboard's OpenSky enrichment resolves real
    registrations, types, and operators. Falls back to a built-in fleet.
  - Aircraft fly dead-reckoned tracks with gentle turns, climbs and descents,
    enter at the edge of the coverage ring, and are replaced when they leave.
  - RSSI degrades with slant range; squawk codes occasionally change to
    exercise the squawk-transition tracking.

Usage:
    python tools/piaware-simulator.py                 # port 8080, 60 aircraft
    python tools/piaware-simulator.py --port 8080 --aircraft 40
    python tools/piaware-simulator.py --straight-frac 0.5
    python tools/piaware-simulator.py --lat 41.57 --lon -86.73
    npm run start:piaware-sim

Point the dashboard at it with:
    PIAWARE_URL=http://localhost:8080/data/aircraft.json
    (or dataSource.piAwareUrl in config.json)
"""

import argparse
import json
import math
import os
import random
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

CACHE_PATH = os.path.join(os.path.dirname(__file__), "..", "opensky_aircraft_cache.json")

# Operator name fragment -> ICAO callsign prefix, used to build realistic
# callsigns for hexes sampled from the OpenSky cache.
AIRLINE_PREFIXES = [
    ("american airlines", "AAL"),
    ("delta air lines", "DAL"),
    ("united airlines", "UAL"),
    ("southwest airlines", "SWA"),
    ("jetblue", "JBU"),
    ("alaska airlines", "ASA"),
    ("spirit airlines", "NKS"),
    ("frontier airlines", "FFT"),
    ("skywest", "SKW"),
    ("republic airways", "RPA"),
    ("envoy air", "ENY"),
    ("fedex", "FDX"),
    ("united parcel", "UPS"),
    ("air canada", "ACA"),
    ("ryanair", "RYR"),
]

# Fallback fleet if the OpenSky cache is unavailable: (hex, callsign prefix).
FALLBACK_FLEET = [
    ("ac96b8", "AAL"), ("a12d75", "DAL"), ("a47be2", "UAL"), ("abf2d1", "SWA"),
    ("a61d29", "JBU"), ("a93f10", "ASA"), ("a0f1bb", "NKS"), ("aa56c3", "FFT"),
    ("a3d402", "SKW"), ("a88b9e", "FDX"), ("a7c511", "UPS"), ("c05abc", "ACA"),
]

# Codes never handed out as a discrete assignment: VFR, emergencies and other
# special-purpose codes.
RESERVED_SQUAWKS = {"0000", "1200", "1202", "1255", "1277", "4000", "7400",
                    "7500", "7600", "7700", "7777"}

# (squawk, dump1090 "emergency" value, relative weight)
EMERGENCIES = [("7700", "general", 7), ("7600", "nordo", 2), ("7500", "unlawful", 1)]

_assigned_squawks = set()


def allocate_squawk():
    """A discrete code (4 octal digits) not held by any other simulated aircraft."""
    while True:
        code = "".join(random.choice("01234567") for _ in range(4))
        if code not in RESERVED_SQUAWKS and code not in _assigned_squawks:
            _assigned_squawks.add(code)
            return code


def release_squawk(code):
    _assigned_squawks.discard(code)


def random_squawk(is_ga, current=None):
    """Pick a squawk code: GA aircraft fly VFR (1200) most of the time,
    airliners always get a unique discrete IFR code. Never repeats `current`."""
    if is_ga and current != "1200" and random.random() < 0.6:
        return "1200"
    return allocate_squawk()


VFR_EAST = [3500, 5500, 7500, 9500]          # magnetic course 0-179: odd thousands + 500
VFR_WEST = [2500, 4500, 6500, 8500]          # magnetic course 180-359: even thousands + 500
IFR_EAST = [3000, 5000, 7000, 9000]
IFR_WEST = [4000, 6000, 8000, 10000]
VFR_LOW_MAX = 2500                            # local VFR traffic below the cruising levels


def is_eastbound(track):
    return (track % 360) < 180


def ga_altitude_ok(alt, track, squawk):
    """True if a GA altitude matches its squawk and direction of flight."""
    if squawk == "1200" and alt <= VFR_LOW_MAX:
        return True
    if squawk == "1200":
        levels = VFR_EAST if is_eastbound(track) else VFR_WEST
    else:
        levels = IFR_EAST if is_eastbound(track) else IFR_WEST
    return any(abs(alt - lvl) <= 100 for lvl in levels)


def pick_ga_altitude(track, squawk, current=None):
    """Choose a GA altitude: VFR (1200) flies low (500-2500 ft) or at the
    hemispheric VFR cruising levels; IFR flies whole thousands by direction."""
    if squawk == "1200":
        if random.random() < 0.35:
            return random.randrange(500, VFR_LOW_MAX + 1, 100)
        levels = VFR_EAST if is_eastbound(track) else VFR_WEST
    else:
        levels = IFR_EAST if is_eastbound(track) else IFR_WEST
    if current is not None:
        # Prefer a nearby level so direction changes give a modest climb/descent.
        levels = sorted(levels, key=lambda lvl: abs(lvl - current))[:2]
    return random.choice(levels)


def load_fleet(max_size=400):
    """Sample (hex, callsign_prefix, is_ga) tuples from the OpenSky cache."""
    try:
        with open(CACHE_PATH, encoding="utf-8") as fh:
            data = json.load(fh)["aircraft"]
    except (OSError, ValueError, KeyError):
        print(f"[piaware-sim] OpenSky cache not found at {CACHE_PATH}; using built-in fleet")
        return [(h, p, False) for h, p in FALLBACK_FLEET]

    airline_pool, ga_pool = [], []
    items = list(data.items())
    random.shuffle(items)
    for icao24, ac in items:
        operator = (ac.get("operator") or "").lower()
        registration = ac.get("registration") or ""
        typecode = ac.get("typecode") or ""
        prefix = next((pfx for frag, pfx in AIRLINE_PREFIXES if frag in operator), None)
        if prefix and typecode and len(airline_pool) < max_size:
            airline_pool.append((icao24, prefix, False))
        elif (registration.startswith("N") and typecode.startswith("C1")
              and len(ga_pool) < max_size // 4):
            ga_pool.append((icao24, registration, True))  # GA flies its tail number
        if len(airline_pool) >= max_size and len(ga_pool) >= max_size // 4:
            break
    fleet = airline_pool + ga_pool
    print(f"[piaware-sim] fleet loaded from OpenSky cache: "
          f"{len(airline_pool)} airline + {len(ga_pool)} GA aircraft")
    return fleet or [(h, p, False) for h, p in FALLBACK_FLEET]


class SimAircraft:
    def __init__(self, hexid, prefix, is_ga, center_lat, center_lon, at_edge, straight=False,
                 radius_nm=100.0):
        self.hex = hexid
        self.is_ga = is_ga
        # Straight-line overflights keep a constant track/altitude/speed and
        # simply transit the coverage area until they are replaced at the edge.
        self.straight = straight
        self.flight = prefix if is_ga else f"{prefix}{random.randint(100, 4999)}"
        self.squawk = random_squawk(is_ga)
        self.emergency = "none"
        self.normal_squawk = None
        self.emergency_left = 0.0
        self.category = "A1" if is_ga else random.choice(["A2", "A3", "A3", "A4", "A5"])
        self.messages = random.randint(50, 500)
        self.center_lat, self.center_lon = center_lat, center_lon

        bearing = random.uniform(0, 360)
        # Interior spawns use sqrt so traffic is spread evenly by area, not bunched at the centre.
        dist = (random.uniform(0.86, 1.0) * radius_nm if at_edge
                else max(5.0, 0.82 * radius_nm * math.sqrt(random.random())))
        self.lat = center_lat + (dist / 60.0) * math.cos(math.radians(bearing))
        self.lon = center_lon + (dist / 60.0) * math.sin(math.radians(bearing)) / max(
            0.2, math.cos(math.radians(center_lat)))
        # Head roughly back across the coverage area when spawning at the edge.
        self.track = (bearing + 180 + random.uniform(-40, 40)) % 360 if at_edge \
            else random.uniform(0, 360)

        if is_ga:
            self.gs = random.uniform(90, 160)
            self.alt = pick_ga_altitude(self.track, self.squawk)
        else:
            self.gs = random.uniform(380, 480)
            self.alt = random.choice([24000, 28000, 30000, 32000, 34000, 36000, 38000])
        self.target_alt = self.alt
        self.baro_rate = 0
        self.turn_rate = 0.0
        self.turn_remaining = 0.0

    def step(self, dt):
        if not self.straight:
            # Occasional turn onto a new heading 10-90 degrees away, then straight again.
            if self.turn_remaining <= 0 and random.random() < 0.003:
                self.turn_remaining = random.uniform(10, 90)
                self.turn_rate = random.choice([-1, 1]) * random.uniform(1.0, 3.0)  # deg/s
            # GA holds a cruising altitude for ~30 min on average; airliners ~4 min.
            if random.random() < (0.0005 if self.is_ga else 0.004):
                if self.is_ga:
                    self.target_alt = pick_ga_altitude(self.track, self.squawk)
                else:
                    delta = random.choice([-8000, -4000, -2000, 2000, 4000, 6000])
                    self.target_alt = max(1500, min(40000, self.alt + delta))

        if self.turn_remaining > 0:
            step = min(abs(self.turn_rate) * dt, self.turn_remaining)
            self.track = (self.track + step * (1 if self.turn_rate > 0 else -1)) % 360
            self.turn_remaining -= step
        if self.alt != self.target_alt:
            if self.is_ga:
                self.baro_rate = 700 if self.target_alt > self.alt else -500
            else:
                self.baro_rate = 1800 if self.target_alt > self.alt else -1500
            change = self.baro_rate * dt / 60.0
            if abs(self.target_alt - self.alt) <= abs(change):
                self.alt = self.target_alt
            else:
                self.alt += change
        else:
            self.baro_rate = 0 if self.straight else random.choice([-64, 0, 0, 0, 64])

        nm = self.gs * dt / 3600.0
        self.lat += (nm / 60.0) * math.cos(math.radians(self.track))
        self.lon += (nm / 60.0) * math.sin(math.radians(self.track)) / max(
            0.2, math.cos(math.radians(self.lat)))
        self.messages += random.randint(1, 4)

        if self.emergency != "none":
            self.emergency_left -= dt
            if self.emergency_left <= 0:
                self.end_emergency()
            return
        # Rare squawk change to exercise transition tracking.
        if random.random() < 0.0015:
            new = random_squawk(self.is_ga, current=self.squawk)
            release_squawk(self.squawk)
            self.squawk = new

        # GA re-levels after turning into the other hemisphere or changing
        # between VFR and IFR, once any climb/descent in progress is done.
        if (self.is_ga and self.alt == self.target_alt
                and not ga_altitude_ok(self.target_alt, self.track, self.squawk)):
            self.target_alt = pick_ga_altitude(self.track, self.squawk, current=self.alt)

    def start_emergency(self, max_duration):
        # Random length up to the maximum; at least 20 s so the dashboard's poll sees it.
        duration = random.uniform(min(20.0, max_duration), max_duration)
        code, kind, _ = random.choices(EMERGENCIES, weights=[w for _, _, w in EMERGENCIES])[0]
        self.normal_squawk = self.squawk  # stays reserved so it can be resumed
        self.squawk, self.emergency, self.emergency_left = code, kind, duration
        return code, kind

    def end_emergency(self):
        self.squawk, self.emergency = self.normal_squawk, "none"
        self.normal_squawk = None

    def release(self):
        release_squawk(self.normal_squawk or self.squawk)

    def distance_nm(self):
        dlat = (self.lat - self.center_lat) * 60.0
        dlon = (self.lon - self.center_lon) * 60.0 * math.cos(math.radians(self.center_lat))
        return math.hypot(dlat, dlon)

    def to_json(self):
        dist = max(1.0, self.distance_nm())
        slant = math.hypot(dist, self.alt / 6076.0)
        rssi = max(-34.5, min(-2.5, -3.0 - 22.0 * math.log10(max(1.0, slant) / 1.0)
                              + random.uniform(-1.5, 1.5)))
        return {
            "hex": self.hex,
            "flight": f"{self.flight:<8}",
            "alt_baro": int(round(self.alt / 25.0) * 25),
            "alt_geom": int(round(self.alt / 25.0) * 25) + 75,
            "gs": round(self.gs + random.uniform(-3, 3), 1),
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


class Simulation:
    def __init__(self, fleet, count, lat, lon, straight_frac=0.3, radius_nm=100.0,
                 emergency_every=60.0, emergency_duration=240.0):
        self.fleet = fleet
        self.emergency_every = emergency_every
        self.emergency_duration = emergency_duration
        self.until_emergency = emergency_every
        self.radius_nm = radius_nm
        self.count = count
        self.lat, self.lon = lat, lon
        self.straight_frac = straight_frac
        self.lock = threading.Lock()
        self.total_messages = 0
        self.aircraft = []
        used = random.sample(self.fleet, min(count, len(self.fleet)))
        for i, (hexid, prefix, is_ga) in enumerate(used):
            # Deterministic fraction at startup (every Nth aircraft is straight)
            straight = (i < round(len(used) * self.straight_frac))
            self.aircraft.append(SimAircraft(hexid, prefix, is_ga, lat, lon,
                                             at_edge=False, straight=straight,
                                             radius_nm=radius_nm))

    def spawn(self):
        active = {a.hex for a in self.aircraft}
        candidates = [f for f in self.fleet if f[0] not in active]
        if not candidates:
            return None
        hexid, prefix, is_ga = random.choice(candidates)
        return SimAircraft(hexid, prefix, is_ga, self.lat, self.lon, at_edge=True,
                           straight=(random.random() < self.straight_frac),
                           radius_nm=self.radius_nm)

    def step(self, dt):
        with self.lock:
            for ac in self.aircraft:
                ac.step(dt)
                self.total_messages += 3
            # Replace aircraft that left coverage with fresh inbound traffic.
            kept = []
            for a in self.aircraft:
                if a.distance_nm() < self.radius_nm * 1.045:
                    kept.append(a)
                else:
                    a.release()
            while len(kept) < self.count:
                fresh = self.spawn()
                if not fresh:
                    break
                kept.append(fresh)
            self.aircraft = kept

            if self.emergency_every > 0:
                self.until_emergency -= dt
                if self.until_emergency <= 0:
                    self.until_emergency += self.emergency_every
                    normal = [a for a in self.aircraft if a.emergency == "none"]
                    if normal:
                        ac = random.choice(normal)
                        code, kind = ac.start_emergency(self.emergency_duration)
                        print(f"[piaware-sim] {ac.flight.strip()} ({ac.hex}) squawking {code} ({kind})",
                              flush=True)

    def aircraft_json(self):
        with self.lock:
            return json.dumps({
                "now": round(time.time(), 1),
                "messages": self.total_messages,
                "aircraft": [a.to_json() for a in self.aircraft],
            })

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
            elif path in ("/", "/status"):
                body = json.dumps({"simulator": "airsquawk-piaware-sim",
                                   "aircraft": len(sim.aircraft)})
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
    p = argparse.ArgumentParser(description="PiAware/dump1090-fa simulator for AirSquawk.")
    p.add_argument("--port", type=int, default=8080, help="HTTP port (default: 8080)")
    p.add_argument("--aircraft", type=int, default=500, help="number of concurrent aircraft (default: 500)")
    p.add_argument("--radius-mi", type=float, default=500.0,
                   help="coverage radius in statute miles (default: 500)")
    p.add_argument("--straight-frac", type=float, default=0.3,
                   help="fraction of aircraft flying straight-line overflights that transit "
                        "the coverage area and get replaced at the edge (default: 0.3)")
    p.add_argument("--emergency-every", type=float, default=60.0,
                   help="seconds between new emergencies, 0 to disable (default: 60)")
    p.add_argument("--emergency-duration", type=float, default=240.0,
                   help="maximum seconds an emergency lasts; each one clears after a random "
                        "time up to this (default: 240)")
    p.add_argument("--lat", type=float, default=41.57, help="receiver latitude (default: 41.57)")
    p.add_argument("--lon", type=float, default=-86.73, help="receiver longitude (default: -86.73)")
    p.add_argument("--interval", type=float, default=1.0, help="simulation step seconds (default: 1.0)")
    p.add_argument("--verbose", action="store_true", help="log every HTTP request")
    args = p.parse_args()

    radius_nm = args.radius_mi / 1.15078
    fleet = load_fleet(max_size=max(400, args.aircraft * 2))
    sim = Simulation(fleet, args.aircraft, args.lat, args.lon, straight_frac=args.straight_frac,
                     radius_nm=radius_nm, emergency_every=args.emergency_every,
                     emergency_duration=args.emergency_duration)

    def loop():
        while True:
            time.sleep(args.interval)
            sim.step(args.interval)

    threading.Thread(target=loop, daemon=True).start()

    server = ThreadingHTTPServer(("0.0.0.0", args.port), make_handler(sim, args.verbose))
    print(f"[piaware-sim] serving http://localhost:{args.port}/data/aircraft.json "
          f"({args.aircraft} aircraft within {args.radius_mi:g} mi of {args.lat},{args.lon})")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
