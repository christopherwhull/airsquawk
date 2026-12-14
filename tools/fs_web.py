"""Local web server for the FS flight plan + live traffic page.

    python tools/fs_web.py          ->  http://localhost:8765

Serves tools/fs_web/index.html and a JSON feed at /api/state (sim objects, user GPS progress,
and the World Map flight plan). Polls the sim once a second in a background thread."""
import json
import math
import urllib.parse
import os
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from fs_flightplan import CANDIDATES, load_plan  # noqa: E402
from fs_traffic import KINDS, Traffic  # noqa: E402

PORT = int(os.environ.get("FS_WEB_PORT", 8765))
TILE_PROXY = os.environ.get("TILE_PROXY", "http://localhost:3004")  # node tile-proxy-server.js
AIRSQUAWK = os.environ.get("AIRSQUAWK_URL", "http://localhost:3002")  # main server: FAA FDPS flight plans
WEB_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fs_web")
PLAN_PATH = sys.argv[1] if len(sys.argv) > 1 else next((p for p in CANDIDATES if os.path.exists(p)), None)

AIRPORTS_CSV = os.path.join(os.path.dirname(os.path.abspath(__file__)), "world-airports.csv")
_airports = None


def airport(code):
    """Look up an airport by ICAO/ident/GPS/IATA code in OurAirports' world-airports.csv."""
    global _airports
    if _airports is None:
        import csv
        _airports = {}
        with open(AIRPORTS_CSV, encoding="utf-8") as f:
            for r in csv.DictReader(f):
                rec = {"id": r["ident"], "name": r["name"], "lat": float(r["latitude_deg"]),
                       "lon": float(r["longitude_deg"]), "elev": r["elevation_ft"], "city": r["municipality"]}
                for k in ("iata_code", "local_code", "gps_code", "icao_code", "ident"):  # later = higher priority
                    if r[k]:
                        _airports[r[k].upper()] = rec
    return _airports.get((code or "").strip().upper())


RUNWAYS_JSON = os.path.join(os.path.dirname(os.path.abspath(__file__)), "runways.json")
_runways = None


def runways(code):
    """Runway ends (threshold lat/lon) for an airport from tools/runways.json."""
    global _runways
    if _runways is None:
        with open(RUNWAYS_JSON, encoding="utf-8") as f:
            _runways = json.load(f)
    code = (code or "").strip().upper()
    if code not in _runways:  # e.g. FAA "MDW" vs ICAO "KMDW"
        ap = airport(code)
        code = ap["id"] if ap else code
    return _runways.get(code, [])


METAR_URL = "https://aviationweather.gov/api/data/metar?bbox={s},{w},{n},{e}&format=json"
METAR_TTL = 300  # seconds; METARs update roughly hourly
_metar_cache = {}


def metars(s, w, n, e):
    """Real-world METARs in a lat/lon box (aviationweather.gov), cached per 1° box for 5 minutes."""
    s, w, n, e = math.floor(s), math.floor(w), math.ceil(n), math.ceil(e)
    if (n - s) * (e - w) > 400:
        raise ValueError("area too large; zoom in")
    key = (s, w, n, e)
    hit = _metar_cache.get(key)
    if hit and time.time() - hit[0] < METAR_TTL:
        return hit[1]
    req = urllib.request.Request(METAR_URL.format(s=s, w=w, n=n, e=e), headers={"User-Agent": "fs-live-map"})
    with urllib.request.urlopen(req, timeout=20) as r:
        raw = r.read()
    data = [{k: m.get(k) for k in ("icaoId", "name", "lat", "lon", "wdir", "wspd", "wgst", "fltCat",
                                   "rawOb", "obsTime", "temp", "dewp", "visib", "altim", "wxString", "clouds", "metarType")}
            for m in (json.loads(raw) if raw.strip() else [])]
    _metar_cache[key] = (time.time(), data)
    return data


state = {"connected": False, "error": "starting", "objects": [], "gps": {}, "plan": None, "t": 0}
lock = threading.Lock()


def sim_loop():
    tr = Traffic(kinds=tuple(KINDS))
    plan, plan_mtime = None, None
    while True:
        objs = tr.poll()
        if PLAN_PATH and os.path.exists(PLAN_PATH):
            m = os.path.getmtime(PLAN_PATH)
            if m != plan_mtime:
                try:
                    info, wps = load_plan(PLAN_PATH)
                    plan = {"info": info, "file": PLAN_PATH, "saved": m,
                            "wps": [{"id": w["id"], "type": w["type"], "via": w["via"], "restr": w["restr"],
                                     "lat": w["pos"][0] if w["pos"] else None,
                                     "lon": w["pos"][1] if w["pos"] else None,
                                     "alt": w["pos"][2] if w["pos"] else None} for w in wps]}
                    plan_mtime = m
                except Exception:
                    pass  # mid-write; retry next tick
        with lock:
            state.update(connected=tr.connected, error=tr.error, gps=tr.gps if tr.connected else {},
                         objects=[{k: v for k, v in d.items() if k != "seen"} for d in objs.values()],
                         plan=plan, t=time.time())
        time.sleep(1)


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *a, **kw):
        super().__init__(*a, directory=WEB_DIR, **kw)

    def do_GET(self):
        if self.path.startswith("/tile/"):  # same-origin pass-through to the AirSquawk tile proxy
            try:
                with urllib.request.urlopen(TILE_PROXY + self.path, timeout=15) as r:
                    body, ctype = r.read(), r.headers.get("Content-Type", "image/png")
                    status = r.status
            except urllib.error.HTTPError as e:
                body, ctype, status = e.read(), e.headers.get("Content-Type", "text/plain"), e.code
            except Exception as e:
                body, ctype, status = str(e).encode(), "text/plain", 502
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "max-age=86400")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path.startswith("/api/metar"):
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            try:
                s, w, n, e = (float(x) for x in q["bbox"][0].split(","))
                status, body = 200, json.dumps(metars(s, w, n, e)).encode()
            except Exception as ex:
                status, body = 502, json.dumps({"error": str(ex)}).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path.startswith("/api/faa/"):  # FAA FDPS plan by callsign, route expanded (main server)
            ident = urllib.parse.quote(self.path.split("/")[-1].split("?")[0])
            try:
                with urllib.request.urlopen(f"{AIRSQUAWK}/api/flightplan/{ident}", timeout=10) as r:
                    status, body = r.status, r.read()
            except urllib.error.HTTPError as e:
                status, body = e.code, e.read()
            except Exception as e:
                status, body = 502, json.dumps({"error": str(e)}).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path.startswith("/api/runways/"):
            body = json.dumps(runways(self.path.split("/")[-1])).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path.startswith("/api/airport/"):
            body = json.dumps(airport(self.path.split("/")[-1])).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path.startswith("/api/state"):
            with lock:
                body = json.dumps(state).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            super().do_GET()

    def log_message(self, *a):
        pass


if __name__ == "__main__":
    threading.Thread(target=sim_loop, daemon=True).start()
    print(f"FS live map: http://localhost:{PORT}  (Ctrl+C to stop)")
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
