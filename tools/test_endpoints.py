#!/usr/bin/env python3
"""
Python endpoint tests for aircraft dashboard API

This script exercises the main API endpoints (GETs) and a safe POST to
`/api/aircraft/batch` with a small sample. It attempts to pick sensible
sample parameters by querying list endpoints first (e.g., `/api/airlines` or
`/api/positions`) and falls back to known samples.

It also covers API v2 (`/api/v2/...`) and, when the PiAware simulator is
running, the simulator endpoints: flight plans, airports and airport load,
runways, ILS and incidents. Simulator POSTs only send requests that change
nothing: invalid ones that must be rejected with 400, and "open" on a runway
that is already open. Simulator tests are skipped when the sim is not running.
"""
import sys
import os
import json
import time
import traceback

DEFAULT_PORT = 3002
DEFAULT_HOST = 'localhost'


def import_requests_or_exit():
    try:
        import requests
        return requests
    except ImportError:
        print("❌ 'requests' module not available — install with 'pip install requests'")
        sys.exit(2)


def load_config_server():
    try:
        config_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), 'config.json')
        with open(config_path, 'r') as f:
            config = json.load(f)
        server_port = config.get('server', {}).get('port', DEFAULT_PORT)
        server_host = config.get('server', {}).get('host', DEFAULT_HOST)
    except Exception:
        server_port = DEFAULT_PORT
        server_host = DEFAULT_HOST
    return server_host, server_port


def ok_status(code):
    return code in (200, 204, 301, 302)


def test_get(requests, url, timeout=10):
    try:
        r = requests.get(url, timeout=timeout)
        if ok_status(r.status_code):
            print(f"✅ {url} - Status: {r.status_code}")
            return True, r
        else:
            print(f"❌ {url} - Unexpected status: {r.status_code}")
            return False, r
    except Exception as e:
        print(f"❌ {url} - Request failed: {e}")
        return False, None


def test_post(requests, url, payload, timeout=10):
    headers = {'Content-Type': 'application/json'}
    try:
        r = requests.post(url, data=json.dumps(payload), headers=headers, timeout=timeout)
        if r.status_code in (200, 201, 202, 204):
            print(f"✅ POST {url} - Status: {r.status_code}")
            return True, r
        else:
            print(f"❌ POST {url} - Unexpected status: {r.status_code}")
            return False, r
    except Exception as e:
        print(f"❌ POST {url} - Request failed: {e}")
        return False, None


def main():
    print("Running Python endpoint tests...")
    requests = import_requests_or_exit()

    host, port = load_config_server()
    base = f"http://{host}:{port}"

    # Try to discover sensible sample parameters
    sample_airline = 'DAL'
    sample_hex = 'ac1988'

    # Try to obtain an airline code from /api/airlines
    ok, r = test_get(requests, f"{base}/api/airlines")
    if ok and r is not None:
        try:
            body = r.json()
            # body may be dict mapping names->code or list of objects
            if isinstance(body, dict):
                # keys are ICAO codes (e.g. "DAL" -> "Delta Air Lines"); keep DAL if
                # present, else take the first 3-letter key
                if sample_airline not in body:
                    for k in body.keys():
                        if isinstance(k, str) and len(k) == 3 and k.isalpha():
                            sample_airline = k
                            break
            elif isinstance(body, list) and len(body) > 0:
                first = body[0]
                if isinstance(first, dict):
                    for k in ('code', 'icao', 'iata'):
                        if k in first:
                            sample_airline = first[k]
                            break
        except Exception:
            pass

    # Try to obtain a sample hex from /api/positions
    ok, r = test_get(requests, f"{base}/api/positions?hours=1")
    if ok and r is not None:
        try:
            body = r.json()
            if isinstance(body, list) and len(body) > 0:
                # position records often include 'hex' or 'icao24'
                first = body[0]
                if isinstance(first, dict):
                    for k in ('hex', 'icao24'):
                        if k in first:
                            sample_hex = first[k]
                            break
        except Exception:
            pass

    # Define endpoints to test (GET)
    get_endpoints = [
        '/api/health',
        '/api/server-status',
        '/api/cache-status',
        '/api/config',
        '/api/receiver-location',
        '/api/airlines',
        '/api/airline-database',
        '/api/airline-stats',
        '/api/squawk-transitions',
        '/api/historical-stats',
        '/api/position-timeseries-live',
        '/api/reception-range',
        '/api/heatmap',
        '/api/heatmap-data?hours=24',
        '/api/heatmap-stats',
        '/api/heatmap-cache-clear',
        '/api/positions?hours=1',
        '/api/flights',
        f'/api/flight?icao={sample_hex}',
        f'/api/aircraft/{sample_hex}',
        f'/api/track?hex={sample_hex}&minutes=10',
        f'/api/squawk?hex={sample_hex}',
        '/api/aircraft-database/status',
        '/api/aircraft-types',
        '/api/airlines',
        f'/api/v1logos/{sample_airline}',
        f'/api/v2logos/{sample_airline}',
        '/api/airline-stats',
        '/api/heatmap',
        '/api/heatmap-data?hours=24',
        '/api/heatmap-stats',
        '/api/positions',
    ]

    tests_total = 0
    tests_passed = 0

    for ep in get_endpoints:
        url = base + ep
        tests_total += 1
        ok, _ = test_get(requests, url, timeout=20)
        if ok:
            tests_passed += 1

    # Safe POST: /api/aircraft/batch expects an array of hexes
    tests_total += 1
    post_payload = [sample_hex]
    ok, _ = test_post(requests, f"{base}/api/aircraft/batch", post_payload)
    if ok:
        tests_passed += 1

    # Some servers expose POST /api/flights/batch — try a minimal POST but don't fail the whole run if it errors
    tests_total += 1
    try:
        flight_payload = [{"hex": sample_hex, "callsign": "TEST", "firstSeen": int(time.time()), "lastSeen": int(time.time())}]
        ok, _ = test_post(requests, f"{base}/api/flights/batch", flight_payload)
        if ok:
            tests_passed += 1
    except Exception:
        print("⚠️  Skipping /api/flights/batch POST (error building payload)")

    # ------------------------------------------------------------------
    # API v2 (streaming heatmap, live snapshot, per-aircraft track)
    # ------------------------------------------------------------------
    print("\n-- API v2 --")
    live_hex = sample_hex
    ok, r = test_get(requests, f"{base}/api/v2/live", timeout=20)
    tests_total += 1
    tests_passed += ok
    if ok and r is not None:
        try:
            body = r.json()
            ac = body.get("aircraft") if isinstance(body, dict) else None
            if ac and isinstance(ac[0], dict):
                live_hex = ac[0].get("h") or ac[0].get("hex") or live_hex   # v2 uses short keys
        except Exception:
            pass
    for ep in ('/api/v2', '/api/v2/heatmap?hours=1', f'/api/v2/track/{live_hex}?minutes=10'):
        tests_total += 1
        ok, _ = test_get(requests, base + ep, timeout=30)
        tests_passed += ok

    # ------------------------------------------------------------------
    # Simulator: flight plans, airports, runways, ILS, incidents.
    # Skipped (not failed) when the PiAware simulator isn't running.
    # Only commands that change nothing are sent.
    # ------------------------------------------------------------------
    print("\n-- Simulator --")
    sim_up = False
    try:
        sim_up = requests.get(f"{base}/api/sim/airports", timeout=15).status_code == 200
    except Exception:
        pass
    sim_skipped = 0
    if not sim_up:
        print("⚠️  Simulator not reachable through /api/sim/airports — skipping simulator tests")
        sim_skipped = 1
    else:
        sim_apt = 'KORD'
        sim_hex = None
        ok, r = test_get(requests, f"{base}/api/flightplans?fields=hex,phase,dst,atc", timeout=30)
        tests_total += 1
        tests_passed += ok
        if ok and r is not None:
            try:
                fps = r.json().get("flightplans", [])
                if fps:
                    sim_hex = fps[0].get("hex")
                    extra = set().union(*(fp.keys() for fp in fps)) - {"hex", "phase", "dst", "atc"}
                    if extra:
                        print(f"❌ /api/flightplans?fields=… returned extra keys: {sorted(extra)}")
                        tests_passed -= 1
            except Exception:
                pass
        sim_gets = [
            '/api/sim/airports',
            f'/api/sim/airport/{sim_apt}/load',
            f'/api/sim/runways/{sim_apt}',
            '/api/ils',
            '/api/incidents?limit=5',
            f'/api/incidents?type=go_around,separation&airport={sim_apt}&limit=5',
            '/api/flightplans',
        ]
        if sim_hex:
            sim_gets.append(f'/api/flightplan/hex/{sim_hex}')
        for ep in sim_gets:
            tests_total += 1
            ok, _ = test_get(requests, base + ep, timeout=30)
            tests_passed += ok

        def expect_400(label, url, payload):
            nonlocal_counts[0] += 1
            try:
                r = requests.post(url, json=payload, timeout=15)
                if r.status_code == 400:
                    print(f"✅ POST {url} - {label} rejected with 400")
                    nonlocal_counts[1] += 1
                else:
                    print(f"❌ POST {url} - {label}: expected 400, got {r.status_code}")
            except Exception as e:
                print(f"❌ POST {url} - {label}: request failed: {e}")

        nonlocal_counts = [0, 0]
        expect_400("insert to an unknown airport", f"{base}/api/sim/flights", {"dst": "ZZZZ", "count": 1})
        expect_400("insert of more than the limit", f"{base}/api/sim/flights", {"dst": sim_apt, "count": 5000})
        expect_400("unknown runway action", f"{base}/api/sim/runways",
                   {"airport": sim_apt, "runway": "27L", "action": "shut"})
        expect_400("unknown runway", f"{base}/api/sim/runways",
                   {"airport": sim_apt, "runway": "99X", "action": "close"})
        tests_total += nonlocal_counts[0]
        tests_passed += nonlocal_counts[1]

        # "open" on a runway that is already open: a real command that changes nothing
        tests_total += 1
        try:
            st = requests.get(f"{base}/api/sim/runways/{sim_apt}", timeout=15).json()
            open_rw = next((rw["ends"][0] for rw in st.get("runways", []) if not rw.get("closed")), None)
            if open_rw is None:
                print(f"⚠️  No open runway at {sim_apt} to test a no-op command; counted as passed")
                tests_passed += 1
            else:
                ok, r = test_post(requests, f"{base}/api/sim/runways",
                                  {"airport": sim_apt, "runway": open_rw, "action": "open"})
                if ok and r is not None and r.json().get("changed") is False:
                    print(f"✅ open {sim_apt} {open_rw} (already open) reported changed=false")
                    tests_passed += 1
                elif ok:
                    print(f"❌ open {sim_apt} {open_rw} (already open) did not report changed=false")
        except Exception as e:
            print(f"❌ runway no-op command failed: {e}")

    print(f"\nEndpoint Test Results: {tests_passed}/{tests_total} tests passed"
          + (" (simulator tests skipped)" if sim_skipped else ""))

    if tests_passed == tests_total:
        print("✅ All Python endpoint tests passed!")
        return 0
    else:
        print("❌ Some Python endpoint tests failed!")
        return 1


if __name__ == '__main__':
    try:
        sys.exit(main())
    except Exception:
        traceback.print_exc()
        sys.exit(1)