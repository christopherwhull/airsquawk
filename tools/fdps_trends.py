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
import json
import os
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
AIRSQUAWK_URL = os.environ.get("AIRSQUAWK_URL", "http://localhost:3002").rstrip("/")

EMERGENCY_SQUAWKS = {"7500": "HIJACK (7500)", "7600": "NORDO / RADIO (7600)", "7700": "EMERGENCY (7700)"}
POLL_SECONDS = 3.0
MAX_EVENTS = 500
MAX_ALTITUDE_EVENTS = 500
HISTORY_WINDOW_SEC = 1800  # 30 min rolling window for surge stats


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
            "arr": arr or "",
            "centre": centre or "",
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
                if status in ("ACTIVE", "PROPOSED"):
                    if arr:
                        arrivals[arr] += 1
                    if dep:
                        departures[dep] += 1
                    if centre:
                        centres[centre] += 1
                    if operator:
                        operators[operator] += 1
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
                        {"oldArr": prev["arr"], "newArr": arr, "acType": ac_type, "route": route},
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

            total = len(next_flights)
            self.latest_stats = {
                "total": total,
                "statuses": dict(statuses),
                "topArrivals": [{"code": k, "count": v} for k, v in arrivals.most_common(12)],
                "topDepartures": [{"code": k, "count": v} for k, v in departures.most_common(12)],
                "topCentres": [{"code": k, "count": v} for k, v in centres.most_common(12)],
                "topOperators": [{"code": k, "count": v} for k, v in operators.most_common(10)],
                "amendmentRatePct": round((amended_count / total * 100.0), 1) if total else 0.0,
            }

            self.timeline.append({
                "t": self.generated_at,
                "active": statuses.get("ACTIVE", 0),
                "proposed": statuses.get("PROPOSED", 0),
                "cancelled": statuses.get("CANCELLED", 0),
                "reroutes": new_events_this_tick["reroute"],
                "diversions": new_events_this_tick["diversion"],
            })

    def _compute_surges(self, store, now_ts, limit=12):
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
            rows.append({
                "code": code,
                "recent5m": recent,
                "total30m": c30,
                "ratio": ratio,
                "reroutes": c5["reroute"],
                "diversions": c5["diversion"],
                "cancellations": c5["cancellation"],
                "filings": c5["filing"],
                "score": round(score, 1),
            })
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
                "airportSurges": self._compute_surges(self.airport_activity, now_ts, limit=12),
                "centreSurges": self._compute_surges(self.centre_activity, now_ts, limit=10),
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
