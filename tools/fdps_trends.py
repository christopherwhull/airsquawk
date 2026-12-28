"""Standalone Live FAA FDPS Surge & Anomaly Radar.

    python tools/fdps_trends.py          ->  http://localhost:8766

Polls runtime/fdps-flightplans.json, diffs every GUFI across snapshots, and
detects live anomalies and surges:
  - Diversions (arrival airport changed)
  - Reroutes / route amendments (route string changed)
  - Cancellations / drops (status -> CANCELLED or DROPPED)
  - Major altitude reassignments (>= 4,000 ft change)
  - Emergency squawks (7500 / 7600 / 7700)
  - Airport & ARTCC surges (burst of filings, amendments, or cancellations)
"""
import collections
import csv
import json
import os
import re
import sys
import threading
import time
from datetime import datetime, timezone
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RUNTIME_DIR = os.path.join(ROOT, "runtime")
FLIGHTPLANS_PATH = os.path.join(RUNTIME_DIR, "fdps-flightplans.json")
STATUS_PATH = os.path.join(RUNTIME_DIR, "fdps-status.json")
WEB_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fdps_trends")
PORT = int(os.environ.get("FDPS_TRENDS_PORT", 8766))
AIRPORT_CSV_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "world-airports.csv")
AIRPORT_NAMES_JSON_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "airport-names.json")
AIRLINE_DB_PATH = os.path.join(ROOT, "airline_database.json")
NAVDB_PATH = os.path.join(RUNTIME_DIR, "nas-navdb.json")
AIRSQUAWK_URL = os.environ.get("AIRSQUAWK_URL", "http://localhost:3002").rstrip("/")

EMERGENCY_SQUAWKS = {"7500": "HIJACK (7500)", "7600": "NORDO / RADIO (7600)", "7700": "EMERGENCY (7700)"}
POLL_SECONDS = 3.0
MAX_EVENTS = 500
MAX_ALTITUDE_EVENTS = 500
HISTORY_WINDOW_SEC = 1800  # 30 min rolling window for surge stats

# FAA ARTCCs (3-letter and 4-letter ICAO), oceanic/CERAP facilities, and Canadian ACCs
ARTCC_NAMES = {
    "ZAB": "Albuquerque Center", "KZAB": "Albuquerque Center",
    "ZAU": "Chicago Center", "KZAU": "Chicago Center",
    "ZBW": "Boston Center", "KZBW": "Boston Center",
    "ZDC": "Washington Center", "KZDC": "Washington Center",
    "ZDV": "Denver Center", "KZDV": "Denver Center",
    "ZFW": "Fort Worth Center", "KZFW": "Fort Worth Center",
    "ZHU": "Houston Center", "KZHU": "Houston Center",
    "ZID": "Indianapolis Center", "KZID": "Indianapolis Center",
    "ZJX": "Jacksonville Center", "KZJX": "Jacksonville Center",
    "ZKC": "Kansas City Center", "KZKC": "Kansas City Center",
    "ZLA": "Los Angeles Center", "KZLA": "Los Angeles Center",
    "ZLC": "Salt Lake City Center", "KZLC": "Salt Lake City Center",
    "ZMA": "Miami Center", "KZMA": "Miami Center",
    "ZME": "Memphis Center", "KZME": "Memphis Center",
    "ZMP": "Minneapolis Center", "KZMP": "Minneapolis Center",
    "ZNY": "New York Center", "KZNY": "New York Center",
    "ZOA": "Oakland Center", "KZOA": "Oakland Center",
    "ZOB": "Cleveland Center", "KZOB": "Cleveland Center",
    "ZSE": "Seattle Center", "KZSE": "Seattle Center",
    "ZTL": "Atlanta Center", "KZTL": "Atlanta Center",
    "ZAN": "Anchorage Center", "PAZA": "Anchorage Center",
    "ZHN": "Honolulu Control Facility", "PHZH": "Honolulu Control Facility",
    "ZSU": "San Juan CERAP", "TJZS": "San Juan CERAP",
    "ZUA": "Guam CERAP", "PGZU": "Guam CERAP",
    "ZAK": "Oakland Oceanic", "KZAK": "Oakland Oceanic",
    "ZWY": "New York Oceanic", "KZWY": "New York Oceanic",
    "ZHO": "Houston Oceanic", "KZHO": "Houston Oceanic",
    "ZMO": "Miami Oceanic", "KZMO": "Miami Oceanic",
    "CZEG": "Edmonton ACC",
    "CZQM": "Moncton ACC",
    "CZQX": "Gander ACC",
    "CZUL": "Montreal ACC",
    "CZVR": "Vancouver ACC",
    "CZWG": "Winnipeg ACC",
    "CZYZ": "Toronto ACC",
}

_AIRPORT_TYPE_RANK = {
    "large_airport": 50,
    "medium_airport": 40,
    "small_airport": 30,
    "seaplane_base": 20,
    "heliport": 10,
}

_AIRPORT_NAME_REPLACEMENTS = (
    (re.compile(r"\bInternational Airport\b", re.IGNORECASE), "Intl"),
    (re.compile(r"\bRegional Airport\b", re.IGNORECASE), "Rgnl"),
    (re.compile(r"\bMunicipal Airport\b", re.IGNORECASE), "Muni"),
    (re.compile(r"\bExecutive Airport\b", re.IGNORECASE), "Exec"),
    (re.compile(r"\bNational Airport\b", re.IGNORECASE), "Natl"),
    (re.compile(r"\bMetropolitan Airport\b", re.IGNORECASE), "Metro"),
    (re.compile(r"\bMemorial Airport\b", re.IGNORECASE), "Meml"),
    (re.compile(r"\s+Airport\s*$", re.IGNORECASE), ""),
)


def _shorten_airport_name(name):
    short = (name or "").strip()
    for pat, repl in _AIRPORT_NAME_REPLACEMENTS:
        short = pat.sub(repl, short)
    return re.sub(r"\s{2,}", " ", short).strip()


def load_airport_directory():
    """Build code -> (short_name, full_label) lookup from local airport files."""
    best = {}  # code -> (score, short_name, full_label)

    def put(code, score, short_name, full_label):
        code = (code or "").strip().upper()
        if not code or not short_name:
            return
        prev = best.get(code)
        if prev is None or score > prev[0]:
            best[code] = (score, short_name, full_label)

    if os.path.isfile(AIRPORT_CSV_PATH):
        try:
            with open(AIRPORT_CSV_PATH, "r", encoding="utf-8", newline="") as fh:
                for row in csv.DictReader(fh):
                    raw_name = (row.get("name") or "").strip()
                    if not raw_name:
                        continue
                    type_rank = _AIRPORT_TYPE_RANK.get((row.get("type") or "").strip(), 0)
                    short_name = _shorten_airport_name(raw_name)
                    muni = (row.get("municipality") or "").strip()
                    region = (row.get("iso_region") or "").strip()
                    loc = ", ".join(p for p in (muni, region) if p)
                    full_label = f"{raw_name} — {loc}" if loc else raw_name
                    for key, bonus in (
                        ("icao_code", 100),
                        ("ident", 80),
                        ("gps_code", 60),
                        ("iata_code", 40),
                        ("local_code", 20),
                    ):
                        put(row.get(key), type_rank + bonus, short_name, full_label)
        except OSError as exc:
            print(f"[fdps_trends] could not load {AIRPORT_CSV_PATH}: {exc}", file=sys.stderr)

    if os.path.isfile(AIRPORT_NAMES_JSON_PATH):
        try:
            with open(AIRPORT_NAMES_JSON_PATH, "r", encoding="utf-8") as fh:
                names = json.load(fh)
            for code, raw_name in names.items():
                up = (code or "").strip().upper()
                if up and up not in best and isinstance(raw_name, str) and raw_name.strip():
                    titled = raw_name.strip().title()
                    put(up, 1, titled, titled)
        except (OSError, json.JSONDecodeError) as exc:
            print(f"[fdps_trends] could not load {AIRPORT_NAMES_JSON_PATH}: {exc}", file=sys.stderr)

    return {code: (short_name, full_label) for code, (_, short_name, full_label) in best.items()}


AIRPORT_DIRECTORY = load_airport_directory()


def _lookup_airport_entry(code):
    up = (code or "").strip().upper()
    if not up:
        return None
    entry = AIRPORT_DIRECTORY.get(up)
    if entry is None and len(up) == 3 and up.isalpha():
        entry = AIRPORT_DIRECTORY.get("K" + up)
    return entry


def lookup_airport_name(code):
    entry = _lookup_airport_entry(code)
    return entry[0] if entry else ""


def lookup_airport_full(code):
    entry = _lookup_airport_entry(code)
    return entry[1] if entry else ""


def lookup_centre_name(code):
    return ARTCC_NAMES.get((code or "").strip().upper(), "")


_RE_CALLSIGN_OPERATOR = re.compile(r"^([A-Z]{3})\d")


def load_airline_directory():
    """Load ICAO operator -> airline name map from airline_database.json."""
    if not os.path.isfile(AIRLINE_DB_PATH):
        return {}
    try:
        with open(AIRLINE_DB_PATH, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
        if not isinstance(raw, dict):
            return {}
        return {
            str(k).strip().upper(): str(v).strip()
            for k, v in raw.items()
            if k and isinstance(v, str) and v.strip()
        }
    except (OSError, json.JSONDecodeError) as exc:
        print(f"[fdps_trends] could not load {AIRLINE_DB_PATH}: {exc}", file=sys.stderr)
        return {}


AIRLINE_NAMES = load_airline_directory()


def lookup_airline_name(code):
    return AIRLINE_NAMES.get((code or "").strip().upper(), "")


def resolve_operator(operator, callsign):
    op = (operator or "").strip().upper()
    if op:
        return op
    m = _RE_CALLSIGN_OPERATOR.match((callsign or "").strip().upper())
    return m.group(1) if m else ""


_FIX_KIND_LABELS = {
    "V": "VOR",
    "N": "NDB",
    "W": "Enroute",
    "T": "Terminal",
}

_RE_ROUTE_SPLIT = re.compile(r"[\.\s]+")
_RE_FRD = re.compile(r"^[A-Z]{2,5}\d{6}$")
_RE_COORD = re.compile(r"^\d{4,5}[NS]")
_RE_AIRWAY = re.compile(r"^(?:[JQVTULYRMBAG]|U[LMABGR])\d{1,3}$")
_RE_PROC = re.compile(r"^[A-Z]{3,5}\d[A-Z]?$")
_RE_FIX_CODE = re.compile(r"^[A-Z]{3,5}$")


def load_navdb():
    """Load FAA CIFP navdb (if present) for fix classification and coordinates."""
    fixes = {}
    airways = set()
    sids = set()
    stars = set()
    airports = set()

    if not os.path.isfile(NAVDB_PATH):
        return fixes, airways, sids, stars, airports

    try:
        with open(NAVDB_PATH, "r", encoding="utf-8") as fh:
            nd = json.load(fh)
        for code, entries in (nd.get("fixes") or {}).items():
            if not entries or not isinstance(entries, list):
                continue
            first = entries[0]
            if not isinstance(first, list) or len(first) < 2:
                continue
            kind_code = first[2] if len(first) > 2 else ""
            fixes[code.upper()] = {
                "kind": _FIX_KIND_LABELS.get(kind_code, "Fix"),
                "lat": first[0],
                "lon": first[1],
            }
        airways = {k.upper() for k in (nd.get("airways") or {}).keys()}
        sids = {k.upper() for k in (nd.get("sids") or {}).keys()}
        stars = {k.upper() for k in (nd.get("stars") or {}).keys()}
        airports = {k.upper() for k in (nd.get("airports") or {}).keys()}
    except (OSError, json.JSONDecodeError) as exc:
        print(f"[fdps_trends] could not load {NAVDB_PATH}: {exc}", file=sys.stderr)

    return fixes, airways, sids, stars, airports


NAV_FIXES, NAV_AIRWAYS, NAV_SIDS, NAV_STARS, NAV_AIRPORTS = load_navdb()


def extract_route_fixes(route, dep="", arr=""):
    """Return a deduplicated set of en-route/named fix codes from an FDPS route string."""
    dep_up = (dep or "").strip().upper()
    arr_up = (arr or "").strip().upper()
    found = set()
    for raw in _RE_ROUTE_SPLIT.split(route or ""):
        tok = raw.split("/", 1)[0].strip().upper()
        if not tok or tok in (dep_up, arr_up, "DCT", "DIRECT"):
            continue
        if _RE_FRD.match(tok) or _RE_COORD.match(tok):
            continue
        if tok in NAV_AIRWAYS or _RE_AIRWAY.match(tok):
            continue
        if tok in NAV_SIDS or tok in NAV_STARS or _RE_PROC.match(tok):
            continue
        if not _RE_FIX_CODE.match(tok):
            continue
        # Check NAV_FIXES before airport sets so 3-letter VORs (JHW, LEV, IRK...) are kept
        if tok in NAV_FIXES:
            found.add(tok)
        elif NAV_FIXES:
            if len(tok) == 5 and tok not in NAV_AIRPORTS:
                found.add(tok)
        else:
            if len(tok) in (3, 5) and tok not in AIRPORT_DIRECTORY:
                found.add(tok)
    return found


def utc_now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def clean_route(route):
    return " ".join((route or "").split())


class FdpsTrendEngine:
    def __init__(self):
        self.lock = threading.Lock()
        self.last_mtime = 0.0
        self.generated_at = None
        self.snapshot_count = 0
        self.started_at = utc_now_iso()

        # gufi -> simplified last-known dict
        self.prev_flights = {}
        # recent anomaly events (newest first)
        self.events = collections.deque(maxlen=MAX_EVENTS)
        # altitude changes kept separately so they don't crowd out anomalies
        self.altitude_events = collections.deque(maxlen=MAX_ALTITUDE_EVENTS)
        self.event_seq = 0
        self.totals = collections.Counter()

        # rolling event timestamps per airport / centre for surge detection
        # key -> deque of (ts, event_type)
        self.airport_activity = collections.defaultdict(collections.deque)
        self.centre_activity = collections.defaultdict(collections.deque)

        # session cancellation / drop transition counts by ICAO operator
        self.airline_session_cancelled = collections.Counter()
        self.airline_session_dropped = collections.Counter()

        # rolling snapshot summaries (ts, active, proposed, cancelled, total)
        self.timeline = collections.deque(maxlen=120)

        # latest aggregated snapshot stats
        self.latest_stats = {
            "total": 0,
            "statuses": {},
            "topArrivals": [],
            "topDepartures": [],
            "topCentres": [],
            "topOperators": [],
            "amendmentRatePct": 0.0,
            "routedFlights": 0,
            "mostCommonFix": None,
            "topFixes": [],
            "cancellationsByAirline": [],
        }

    def _add_event(self, ev_type, severity, callsign, gufi, dep, arr, centre, operator, summary, detail=None, hex_code=""):
        now_ts = time.time()
        self.event_seq += 1
        ev = {
            "id": self.event_seq,
            "time": utc_now_iso(),
            "ts": now_ts,
            "type": ev_type,
            "severity": severity,  # critical | high | medium | info
            "callsign": callsign or gufi[:8],
            "gufi": gufi,
            "hex": (hex_code or "").strip(),
            "dep": dep or "",
            "depName": lookup_airport_name(dep),
            "arr": arr or "",
            "arrName": lookup_airport_name(arr),
            "centre": centre or "",
            "centreName": lookup_centre_name(centre),
            "operator": operator or "",
            "summary": summary,
            "detail": detail or {},
        }
        if ev_type == "altitude":
            self.altitude_events.appendleft(ev)
        else:
            self.events.appendleft(ev)
        self.totals[ev_type] += 1

        for ap in (dep, arr):
            if ap:
                self.airport_activity[ap].append((now_ts, ev_type))
        if centre:
            self.centre_activity[centre].append((now_ts, ev_type))

    def _prune_activity(self, now_ts):
        cutoff = now_ts - HISTORY_WINDOW_SEC
        for store in (self.airport_activity, self.centre_activity):
            empty = []
            for key, dq in store.items():
                while dq and dq[0][0] < cutoff:
                    dq.popleft()
                if not dq:
                    empty.append(key)
            for key in empty:
                del store[key]

    def poll_once(self):
        if not os.path.isfile(FLIGHTPLANS_PATH):
            return
        try:
            mtime = os.path.getmtime(FLIGHTPLANS_PATH)
        except OSError:
            return
        if mtime == self.last_mtime:
            return

        try:
            with open(FLIGHTPLANS_PATH, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, json.JSONDecodeError):
            return

        raw_flights = data.get("flights") or {}
        items = raw_flights.values() if isinstance(raw_flights, dict) else raw_flights
        now_ts = time.time()
        is_first = self.snapshot_count == 0

        statuses = collections.Counter()
        arrivals = collections.Counter()
        departures = collections.Counter()
        centres = collections.Counter()
        operators = collections.Counter()
        airline_total = collections.Counter()
        airline_cancelled = collections.Counter()
        airline_dropped = collections.Counter()
        fix_counts = collections.Counter()
        fix_centres = collections.defaultdict(collections.Counter)
        routed_flights = 0
        amended_count = 0

        next_flights = {}
        new_events_this_tick = collections.Counter()

        with self.lock:
            for f in items:
                gufi = f.get("gufi") or f.get("key")
                if not gufi:
                    continue

                callsign = f.get("callsign") or ""
                dep = f.get("departure") or ""
                arr = f.get("arrival") or ""
                centre = f.get("centre") or f.get("controllingUnit") or ""
                operator = f.get("operator") or ""
                status = f.get("status") or "UNKNOWN"
                route = clean_route(f.get("route"))
                alt = f.get("assignedAltitudeFt")
                beacon = str(f.get("beaconCode") or "")
                ac_type = f.get("aircraftType") or ""
                hex_code = (f.get("aircraftAddress") or "").strip()
                msg_types = f.get("messageTypes") or []

                statuses[status] += 1
                op = resolve_operator(operator, callsign)
                if op:
                    airline_total[op] += 1
                    if status == "CANCELLED":
                        airline_cancelled[op] += 1
                    elif status == "DROPPED":
                        airline_dropped[op] += 1
                if status in ("ACTIVE", "PROPOSED"):
                    if arr:
                        arrivals[arr] += 1
                    if dep:
                        departures[dep] += 1
                    if centre:
                        centres[centre] += 1
                    if op:
                        operators[op] += 1
                    if route:
                        routed_flights += 1
                        for fix in extract_route_fixes(route, dep, arr):
                            fix_counts[fix] += 1
                            if centre:
                                fix_centres[fix][centre] += 1
                if "AH" in msg_types or f.get("planSource") == "AH":
                    amended_count += 1

                cur = {
                    "callsign": callsign,
                    "dep": dep,
                    "arr": arr,
                    "centre": centre,
                    "operator": operator,
                    "status": status,
                    "route": route,
                    "alt": alt,
                    "beacon": beacon,
                    "acType": ac_type,
                }
                next_flights[gufi] = cur

                prev = self.prev_flights.get(gufi)

                # Always check emergency squawks even on first load
                if beacon in EMERGENCY_SQUAWKS and (not prev or prev["beacon"] != beacon):
                    self._add_event(
                        "squawk", "critical", callsign, gufi, dep, arr, centre, operator,
                        f"{EMERGENCY_SQUAWKS[beacon]} ({dep or '?'} → {arr or '?'})",
                        {"beacon": beacon, "acType": ac_type},
                        hex_code=hex_code,
                    )
                    new_events_this_tick["squawk"] += 1

                if is_first:
                    continue

                if prev is None:
                    # Newly appeared flight plan
                    if status in ("ACTIVE", "PROPOSED"):
                        for ap in (dep, arr):
                            if ap:
                                self.airport_activity[ap].append((now_ts, "filing"))
                        if centre:
                            self.centre_activity[centre].append((now_ts, "filing"))
                    continue

                # 1. Diversion: arrival airport changed
                if prev["arr"] and arr and prev["arr"] != arr:
                    self._add_event(
                        "diversion", "critical", callsign, gufi, dep, arr, centre, operator,
                        f"Diverted: {prev['arr']} → {arr} (from {dep or '?'})",
                        {
                            "oldArr": prev["arr"],
                            "oldArrName": lookup_airport_name(prev["arr"]),
                            "newArr": arr,
                            "newArrName": lookup_airport_name(arr),
                            "acType": ac_type,
                            "route": route,
                        },
                        hex_code=hex_code,
                    )
                    new_events_this_tick["diversion"] += 1

                # 2. Route amendment / reroute
                elif prev["route"] and route and prev["route"] != route:
                    self._add_event(
                        "reroute", "high", callsign, gufi, dep, arr, centre, operator,
                        f"Rerouted ({dep or '?'} → {arr or '?'})",
                        {"oldRoute": prev["route"], "newRoute": route, "acType": ac_type},
                        hex_code=hex_code,
                    )
                    new_events_this_tick["reroute"] += 1

                # 3. Cancellation or drop
                if prev["status"] != status and status in ("CANCELLED", "DROPPED"):
                    if op:
                        if status == "CANCELLED":
                            self.airline_session_cancelled[op] += 1
                        else:
                            self.airline_session_dropped[op] += 1
                    self._add_event(
                        "cancellation", "medium", callsign, gufi, dep, arr, centre, operator,
                        f"Flight {status.lower()} ({dep or '?'} → {arr or '?'})",
                        {"oldStatus": prev["status"], "newStatus": status, "acType": ac_type},
                        hex_code=hex_code,
                    )
                    new_events_this_tick["cancellation"] += 1

                # 4. Major altitude reassignment (>= 4000 ft)
                if (
                    isinstance(prev["alt"], (int, float))
                    and isinstance(alt, (int, float))
                    and abs(alt - prev["alt"]) >= 4000
                ):
                    direction = "↑" if alt > prev["alt"] else "↓"
                    self._add_event(
                        "altitude", "info", callsign, gufi, dep, arr, centre, operator,
                        f"Altitude {direction} FL{int(prev['alt']//100):03d} → FL{int(alt//100):03d}",
                        {"oldAlt": prev["alt"], "newAlt": alt, "deltaAlt": alt - prev["alt"], "acType": ac_type},
                        hex_code=hex_code,
                    )
                    new_events_this_tick["altitude"] += 1

            self._prune_activity(now_ts)
            self.prev_flights = next_flights
            self.last_mtime = mtime
            self.generated_at = data.get("generatedAt") or utc_now_iso()
            self.snapshot_count += 1

            top_fixes = []
            for code, count in fix_counts.most_common(15):
                meta = NAV_FIXES.get(code) or {}
                top_ctr_pair = fix_centres[code].most_common(1)
                top_ctr = top_ctr_pair[0][0] if top_ctr_pair else ""
                top_fixes.append({
                    "code": code,
                    "count": count,
                    "pct": round(count / routed_flights * 100.0, 1) if routed_flights else 0.0,
                    "kind": meta.get("kind") or "Fix",
                    "lat": round(meta["lat"], 2) if "lat" in meta else None,
                    "lon": round(meta["lon"], 2) if "lon" in meta else None,
                    "centre": top_ctr,
                    "centreName": lookup_centre_name(top_ctr),
                })

            cancellations_by_airline = []
            seen_ops = (
                set(airline_cancelled.keys())
                | set(airline_dropped.keys())
                | set(self.airline_session_cancelled.keys())
                | set(self.airline_session_dropped.keys())
            )
            for op_code in seen_ops:
                snap_canc = airline_cancelled[op_code]
                snap_drop = airline_dropped[op_code]
                combined = snap_canc + snap_drop
                sess_canc = self.airline_session_cancelled[op_code]
                sess_drop = self.airline_session_dropped[op_code]
                sess_tot = sess_canc + sess_drop
                tot_fl = airline_total[op_code]
                rate_pct = round(combined / tot_fl * 100.0, 1) if tot_fl else 0.0
                cancellations_by_airline.append({
                    "code": op_code,
                    "name": lookup_airline_name(op_code),
                    "cancelled": snap_canc,
                    "dropped": snap_drop,
                    "combined": combined,
                    "sessionCancelled": sess_canc,
                    "sessionDropped": sess_drop,
                    "sessionTotal": sess_tot,
                    "totalFlights": tot_fl,
                    "cancelRatePct": rate_pct,
                })
            cancellations_by_airline.sort(
                key=lambda r: (r["combined"], r["cancelled"], r["sessionTotal"], r["cancelRatePct"]),
                reverse=True,
            )
            cancellations_by_airline = cancellations_by_airline[:25]

            total = len(next_flights)
            self.latest_stats = {
                "total": total,
                "statuses": dict(statuses),
                "topArrivals": [
                    {
                        "code": k,
                        "name": lookup_airport_name(k),
                        "fullName": lookup_airport_full(k),
                        "count": v,
                    }
                    for k, v in arrivals.most_common(12)
                ],
                "topDepartures": [
                    {
                        "code": k,
                        "name": lookup_airport_name(k),
                        "fullName": lookup_airport_full(k),
                        "count": v,
                    }
                    for k, v in departures.most_common(12)
                ],
                "topCentres": [
                    {"code": k, "name": lookup_centre_name(k), "count": v}
                    for k, v in centres.most_common(12)
                ],
                "topOperators": [
                    {"code": k, "name": lookup_airline_name(k), "count": v}
                    for k, v in operators.most_common(10)
                ],
                "amendmentRatePct": round((amended_count / total * 100.0), 1) if total else 0.0,
                "routedFlights": routed_flights,
                "mostCommonFix": top_fixes[0] if top_fixes else None,
                "topFixes": top_fixes,
                "cancellationsByAirline": cancellations_by_airline,
            }

            self.timeline.append({
                "t": self.generated_at,
                "active": statuses.get("ACTIVE", 0),
                "proposed": statuses.get("PROPOSED", 0),
                "cancelled": statuses.get("CANCELLED", 0),
                "reroutes": new_events_this_tick["reroute"],
                "diversions": new_events_this_tick["diversion"],
            })

    def _compute_surges(self, store, now_ts, kind, limit=12):
        """Rank airports/centres by recent 5-min anomaly/filing velocity vs 30-min baseline."""
        win5 = now_ts - 300
        rows = []
        for code, dq in store.items():
            c5 = collections.Counter()
            c30 = 0
            for ts, etype in dq:
                c30 += 1
                if ts >= win5:
                    c5[etype] += 1
            recent = sum(c5.values())
            if recent == 0:
                continue
            # Baseline per 5-min bucket across 30 min (6 buckets)
            baseline = max(c30 / 6.0, 0.5)
            ratio = round(recent / baseline, 2)
            anomalies = c5["diversion"] + c5["reroute"] + c5["cancellation"] + c5["squawk"]
            score = anomalies * 3 + c5["filing"] + (ratio * 2 if recent >= 3 else 0)
            row = {
                "code": code,
                "recent5m": recent,
                "total30m": c30,
                "ratio": ratio,
                "reroutes": c5["reroute"],
                "diversions": c5["diversion"],
                "cancellations": c5["cancellation"],
                "filings": c5["filing"],
                "score": round(score, 1),
            }
            if kind == "airport":
                row["name"] = lookup_airport_name(code)
                row["fullName"] = lookup_airport_full(code)
            elif kind == "centre":
                row["name"] = lookup_centre_name(code)
            rows.append(row)
        rows.sort(key=lambda r: (r["score"], r["recent5m"]), reverse=True)
        return rows[:limit]

    def get_state(self):
        now_ts = time.time()
        with self.lock:
            self._prune_activity(now_ts)
            return {
                "airsquawkUrl": AIRSQUAWK_URL,
                "startedAt": self.started_at,
                "generatedAt": self.generated_at,
                "snapshotCount": self.snapshot_count,
                "totals": dict(self.totals),
                "stats": self.latest_stats,
                "airportSurges": self._compute_surges(self.airport_activity, now_ts, kind="airport", limit=12),
                "centreSurges": self._compute_surges(self.centre_activity, now_ts, kind="centre", limit=10),
                "events": list(self.events)[:150],
                "altitudeEvents": list(self.altitude_events)[:150],
                "timeline": list(self.timeline)[-60:],
            }


engine = FdpsTrendEngine()


def poll_loop():
    while True:
        try:
            engine.poll_once()
        except Exception as exc:
            print(f"[fdps_trends] poll error: {exc}", file=sys.stderr)
        time.sleep(POLL_SECONDS)


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=WEB_DIR, **kwargs)

    def log_message(self, format, *args):
        pass  # keep console clean

    def do_GET(self):
        if self.path.startswith("/api/trends"):
            payload = json.dumps(engine.get_state()).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return
        super().do_GET()


def main():
    os.makedirs(WEB_DIR, exist_ok=True)
    engine.poll_once()
    t = threading.Thread(target=poll_loop, daemon=True)
    t.start()
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print(f"FDPS Live Surge & Anomaly Radar listening on http://localhost:{PORT}")
    print(f"Watching: {FLIGHTPLANS_PATH}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down.")


if __name__ == "__main__":
    main()
