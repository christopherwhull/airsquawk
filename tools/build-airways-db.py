#!/usr/bin/env python3
"""
build-airways-db.py
===================
Downloads the current FAA CIFP (Coded Instrument Flight Procedures) ZIP,
parses the FAACIFP18 ARINC-424 file for enroute waypoints (EA), VHF navaids
(DB), and enroute airways (ER), builds a routing graph, then generates a
real IFR route string for every airport pair in tools/airports.json
(IFR section only).

Output: tools/ifr-routes.json
  {
    "KDFW:KORD": {
      "route": "KDFW TXO J42 OKC KOKC",
      "waypoints": [{"id":"TXO","lat":33.1,"lon":-97.0}, ...]
    },
    ...
  }

Usage:
    python tools/build-airways-db.py
    python tools/build-airways-db.py --cifp-zip /path/to/CIFP_261126.zip
    python tools/build-airways-db.py --no-download   # use cached ZIP
"""

import argparse
import heapq
import json
import math
import os
import re
import sys
import urllib.request
import zipfile

TOOLS_DIR       = os.path.dirname(os.path.abspath(__file__))
OUT_PATH        = os.path.join(TOOLS_DIR, "ifr-routes.json")
SIDS_STARS_PATH = os.path.join(TOOLS_DIR, "sids-stars.json")
ZIP_CACHE       = os.path.join(TOOLS_DIR, "cifp_current.zip")
AIRPORTS_J      = os.path.join(TOOLS_DIR, "airports.json")

CIFP_INDEX_URL = "https://aeronav.faa.gov/Upload_313-d/cifp/"

# ---------------------------------------------------------------------------
# CIFP URL resolver
# ---------------------------------------------------------------------------

def _resolve_cifp_url() -> str:
    """Scrape the FAA CIFP directory for the most recent CIFP ZIP URL."""
    try:
        req = urllib.request.Request(CIFP_INDEX_URL,
                                     headers={"User-Agent": "airsquawk-build/1.0"})
        with urllib.request.urlopen(req, timeout=15) as resp:
            html = resp.read().decode("utf-8", errors="replace")
        matches = re.findall(r'href="(/Upload_313-d/cifp/CIFP_(\d{6})\.zip)"', html)
        if not matches:
            return None
        matches.sort(key=lambda x: x[1], reverse=True)
        return "https://aeronav.faa.gov" + matches[0][0]
    except Exception as exc:
        print(f"[airways-db] Could not resolve CIFP URL: {exc}")
        return None

# ---------------------------------------------------------------------------
# Download helper
# ---------------------------------------------------------------------------

def download_cifp(url: str, dest: str):
    print(f"[airways-db] Downloading CIFP from:\n  {url}")
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "airsquawk-build/1.0"})
        with urllib.request.urlopen(req, timeout=300) as resp, open(dest, "wb") as fh:
            total = int(resp.headers.get("Content-Length", 0))
            downloaded = 0
            while True:
                chunk = resp.read(1 << 16)
                if not chunk:
                    break
                fh.write(chunk)
                downloaded += len(chunk)
                if total:
                    pct = downloaded * 100 // total
                    print(f"\r  {pct}% ({downloaded // (1024*1024)} MB / {total // (1024*1024)} MB)    ",
                          end="", flush=True)
        print()
        print(f"[airways-db] Saved to {dest}")
    except Exception as exc:
        print(f"[airways-db] Download failed: {exc}")
        sys.exit(1)

# ---------------------------------------------------------------------------
# ARINC 424 parsers
# ---------------------------------------------------------------------------
# All records are 132+ chars, 1-indexed fields (0-indexed in Python):
#
#   Col  1    : Record type (S = Standard)
#   Col  2-4  : Customer/Area code (USA, CAN, etc.)
#   Col  5-6  : Section + Subsection code
#     EA = Enroute Waypoint/Intersection
#     ER = Enroute Airway
#     DB = VHF Navaid
#
# EA / DB records:
#   Col 14-18 (idx 13:18) : Fix / Navaid identifier (5 chars)
#   Col 33-41 (idx 32:41) : Latitude  NDDMMSSHH  (N/S + 2deg + 2min + 4 = sec*100)
#   Col 42-51 (idx 41:51) : Longitude EDDDMMSSHH (E/W + 3deg + 2min + 4 = sec*100)
#
# ER records:
#   Col 14-18 (idx 13:18) : Route identifier (airway name, e.g. "J42  ", "Q13  ")
#   Col 26-29 (idx 25:29) : Sequence number (4 digits)
#   Col 30-34 (idx 29:34) : Fix identifier (5 chars)
# ---------------------------------------------------------------------------

def _arinc_latlon(lat_str: str, lon_str: str):
    """
    Parse ARINC 424 lat/lon strings.
    lat_str: "NDDMMSSHH" (9 chars)  — N/S + 2deg + 2min + 4(sec*100)
    lon_str: "EDDDMMSSHH" (10 chars) — E/W + 3deg + 2min + 4(sec*100)
    Returns (lat, lon) as signed floats, or None on failure.
    """
    try:
        lat_str = lat_str.strip()
        lon_str = lon_str.strip()
        if len(lat_str) < 9 or len(lon_str) < 10:
            return None
        lat_hem = lat_str[0]
        lat_d   = int(lat_str[1:3])
        lat_m   = int(lat_str[3:5])
        lat_s   = int(lat_str[5:9]) / 100.0
        lat = lat_d + lat_m / 60.0 + lat_s / 3600.0
        if lat_hem == "S":
            lat = -lat

        lon_hem = lon_str[0]
        lon_d   = int(lon_str[1:4])
        lon_m   = int(lon_str[4:6])
        lon_s   = int(lon_str[6:10]) / 100.0
        lon = lon_d + lon_m / 60.0 + lon_s / 3600.0
        if lon_hem == "W":
            lon = -lon

        return lat, lon
    except (ValueError, IndexError):
        return None


def parse_arinc424(lines) -> tuple:
    """
    Single pass over FAACIFP18 lines.
    Returns:
      waypoints: { fix_id: (lat, lon) }
      airways:   { airway_id: [(seq, fix_id)] }
    """
    waypoints = {}
    # airways_raw: { airway_id: [(seq, fix_id)] }
    airways_raw = {}

    for line in lines:
        if len(line) < 6:
            continue
        section = line[4:6]

        if section in ("EA", "DB"):
            fix_id = line[13:18].strip()
            if not fix_id:
                continue
            coords = _arinc_latlon(line[32:41], line[41:51])
            if coords and abs(coords[0]) > 0.01:
                waypoints[fix_id] = coords

        elif section == "ER":
            route_id = line[13:18].strip()
            seq_str  = line[25:29].strip()
            fix_id   = line[29:34].strip()
            if not route_id or not fix_id or not seq_str:
                continue
            # Skip continuation records (seq field may be non-numeric)
            try:
                seq = int(seq_str)
            except ValueError:
                continue
            airways_raw.setdefault(route_id, []).append((seq, fix_id))

    return waypoints, airways_raw


def parse_procedures(lines, waypoints: dict) -> dict:
    """
    Parse SID (D) and STAR (E) records from P-section ARINC 424 data.

    P-section airport records (section code 'P' at [4], space at [5]):
      [6:10]  Airport ICAO identifier
      [10:12] ICAO region (e.g. K4 for continental US)
      [12]    Subsection: D=SID, E=STAR, F=Approach, G=Runway, A=Ref point, C=Terminal wpt
      [13:19] Procedure identifier (SID/STAR name, 6 chars)
      [19]    Route type:
                SID: 2=common, 3=enroute-transition, 4=runway-transition,
                     5=RNAV-common, 6=RNAV-enroute-transition
                STAR: 1=enroute-transition, 4=RNAV-enroute-transition,
                      5=common, 6=runway-transition
      [20:25] Transition identifier (5 chars) — for enroute transitions this IS
              the fix name that connects to/from the en-route airway structure.

    Returns: { icao: { "sids": [{name, transitions:[fix,...]}],
                        "stars": [{name, transitions:[fix,...]}] } }
    """
    # sids_raw[icao][proc_name] = set of enroute transition fix IDs
    sids_raw  = {}
    stars_raw = {}

    for line in lines:
        if len(line) < 25 or line[4] != 'P' or line[5] != ' ':
            continue
        sub = line[12]
        if sub not in ('D', 'E'):
            continue

        icao  = line[6:10].strip()
        proc  = line[13:19].strip()
        rtype = line[19]
        trans = line[20:25].strip()

        if not icao or not proc or not trans:
            continue

        if sub == 'D' and rtype in ('3', '6'):   # SID enroute transition
            sids_raw.setdefault(icao, {}).setdefault(proc, set()).add(trans)
        elif sub == 'E' and rtype in ('1', '4'): # STAR enroute transition
            stars_raw.setdefault(icao, {}).setdefault(proc, set()).add(trans)

    result = {}
    all_airports = set(sids_raw) | set(stars_raw)
    for icao in sorted(all_airports):
        entry = {"sids": [], "stars": []}
        for name, transitions in sorted(sids_raw.get(icao, {}).items()):
            valid = sorted(t for t in transitions if t in waypoints)
            if valid:
                entry["sids"].append({"name": name, "transitions": valid})
        for name, transitions in sorted(stars_raw.get(icao, {}).items()):
            valid = sorted(t for t in transitions if t in waypoints)
            if valid:
                entry["stars"].append({"name": name, "transitions": valid})
        if entry["sids"] or entry["stars"]:
            result[icao] = entry

    return result


def build_graph(waypoints: dict, airways_raw: dict, hi_only: bool) -> tuple:
    """
    Convert airways_raw to adjacency graph.
    Returns (graph, airways_data) where:
      graph: { fix: { neighbour: (airway_id, dist_nm) } }
      airways_data: { airway_id: [(seq, fix_id, lat, lon)] }
    """
    # Sort each airway by sequence and resolve fix coords
    airways_data = {}
    for awy_id, pts in airways_raw.items():
        pts.sort(key=lambda x: x[0])
        resolved = []
        for seq, fix_id in pts:
            if fix_id in waypoints:
                lat, lon = waypoints[fix_id]
                resolved.append((seq, fix_id, lat, lon))
        if len(resolved) >= 2:
            airways_data[awy_id] = resolved

    # Filter to high-altitude only (J and Q routes)
    if hi_only:
        airways_data = {k: v for k, v in airways_data.items() if k and k[0] in ("J", "Q")}

    # Build adjacency graph
    graph = {}
    for awy_id, pts in airways_data.items():
        for i in range(len(pts) - 1):
            _, n1, la1, lo1 = pts[i]
            _, n2, la2, lo2 = pts[i + 1]
            dist = _distance_nm(la1, lo1, la2, lo2)
            graph.setdefault(n1, {})[n2] = (awy_id, dist)
            graph.setdefault(n2, {})[n1] = (awy_id, dist)

    return graph, airways_data

# ---------------------------------------------------------------------------
# Geometry
# ---------------------------------------------------------------------------

def _distance_nm(lat1, lon1, lat2, lon2) -> float:
    R = 3440.065
    la1, la2 = math.radians(lat1), math.radians(lat2)
    dlat = la2 - la1
    dlon = math.radians(lon2 - lon1)
    a = math.sin(dlat / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin(dlon / 2) ** 2
    return R * 2 * math.asin(math.sqrt(max(0.0, a)))

# ---------------------------------------------------------------------------
# Routing  (Dijkstra through airways graph)
# ---------------------------------------------------------------------------

def nearest_fix(lat, lon, waypoints: dict, k: int = 5) -> list:
    scored = [(_distance_nm(lat, lon, wlat, wlon), name)
              for name, (wlat, wlon) in waypoints.items()]
    scored.sort()
    return [name for _, name in scored[:k]]


def dijkstra(graph, start_fixes, end_fixes):
    end_set = set(end_fixes)
    dist_map = {}
    prev = {}
    heap = []
    for sf in start_fixes:
        if sf in graph:
            dist_map[sf] = 0.0
            heapq.heappush(heap, (0.0, sf))

    while heap:
        d, node = heapq.heappop(heap)
        if d > dist_map.get(node, float("inf")):
            continue
        if node in end_set:
            path = []
            cur = node
            while cur is not None:
                path.append(cur)
                cur = prev.get(cur)
            path.reverse()
            return d, path
        for nbr, (awy_id, seg_dist) in graph.get(node, {}).items():
            nd = d + seg_dist
            if nd < dist_map.get(nbr, float("inf")):
                dist_map[nbr] = nd
                prev[nbr] = node
                heapq.heappush(heap, (nd, nbr))
    return None


def build_route_string(dep_icao, dst_icao, path, graph):
    if not path:
        return f"{dep_icao} DCT {dst_icao}"
    parts = [dep_icao]
    i = 0
    while i < len(path) - 1:
        cur = path[i]
        nxt = path[i + 1]
        awy_id = graph.get(cur, {}).get(nxt, (None, None))[0]
        if awy_id:
            j = i + 1
            while j < len(path) - 1:
                a2 = graph.get(path[j], {}).get(path[j + 1], (None, None))[0]
                if a2 != awy_id:
                    break
                j += 1
            parts.append(cur)
            parts.append(awy_id)
            parts.append(path[j])
            i = j
        else:
            parts.append(cur)
            i += 1
    parts.append(dst_icao)
    out = []
    for p in parts:
        if not out or p != out[-1]:
            out.append(p)
    return " ".join(out)

# ---------------------------------------------------------------------------
# ZIP loader
# ---------------------------------------------------------------------------

def load_zip(path):
    """Extract the FAACIFP18 file from the CIFP ZIP and return its lines."""
    with zipfile.ZipFile(path) as zf:
        # The main file is called "FAACIFP18" (no extension)
        for name in zf.namelist():
            if os.path.basename(name) == "FAACIFP18":
                with zf.open(name) as fh:
                    return fh.read().decode("latin-1", errors="replace").splitlines()
    print("[airways-db] ERROR: FAACIFP18 not found in ZIP")
    sys.exit(1)

# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    ap = argparse.ArgumentParser(description="Build airways routing DB from FAA CIFP data.")
    ap.add_argument("--cifp-zip", "--nasr-zip",
                    help="Path to a local CIFP ZIP (skips download)")
    ap.add_argument("--no-download", action="store_true",
                    help="Use cached cifp_current.zip without re-downloading")
    ap.add_argument("--hi-only", action="store_true", default=True,
                    help="Only use high-altitude (J/Q) airways for IFR (default on)")
    ap.add_argument("--all-airways", action="store_true",
                    help="Include Victor and low-altitude airways too")
    args = ap.parse_args()

    hi_only = not args.all_airways

    # --- obtain ZIP ---
    if args.cifp_zip:
        zip_path = args.cifp_zip
    elif args.no_download and os.path.exists(ZIP_CACHE):
        zip_path = ZIP_CACHE
        print(f"[airways-db] Using cached {zip_path}")
    else:
        # Check if the downloaded CIFP already exists in TOOLS_DIR
        existing = [f for f in os.listdir(TOOLS_DIR) if f.startswith("CIFP_") and f.endswith(".zip")]
        if existing and args.no_download:
            zip_path = os.path.join(TOOLS_DIR, sorted(existing)[-1])
            print(f"[airways-db] Using existing {zip_path}")
        else:
            if existing and not args.cifp_zip:
                # Use the already-downloaded file without re-downloading
                zip_path = os.path.join(TOOLS_DIR, sorted(existing)[-1])
                print(f"[airways-db] Using existing {zip_path}")
            else:
                print("[airways-db] Resolving current FAA CIFP download URL …")
                url = _resolve_cifp_url()
                if not url:
                    print("""
[airways-db] ERROR: Could not find the FAA CIFP download URL automatically.

Please download the CIFP ZIP manually:
  1. Go to: https://aeronav.faa.gov/Upload_313-d/cifp/
  2. Download the most recent CIFP_YYMMDD.zip
  3. Re-run with:
       python tools/build-airways-db.py --cifp-zip /path/to/CIFP_261126.zip
""")
                    sys.exit(1)
                print(f"[airways-db] Found: {url}")
                download_cifp(url, ZIP_CACHE)
                zip_path = ZIP_CACHE

    # --- parse ---
    print("[airways-db] Parsing ARINC 424 CIFP data …")
    lines = load_zip(zip_path)
    print(f"[airways-db]   {len(lines)} records in FAACIFP18")

    waypoints, airways_raw = parse_arinc424(lines)
    print(f"[airways-db]   {len(waypoints)} waypoints (EA + DB fixes/navaids)")
    print(f"[airways-db]   {len(airways_raw)} airways before filtering")

    graph, airways_data = build_graph(waypoints, airways_raw, hi_only=hi_only)
    label = "high-altitude (J/Q)" if hi_only else "all"
    print(f"[airways-db]   {len(airways_data)} {label} airways, {len(graph)} graph nodes")

    # --- load airports ---
    with open(AIRPORTS_J, encoding="utf-8") as fh:
        airport_data = json.load(fh)
    ifr_airports = [tuple(a) for a in airport_data["ifr"]]
    print(f"[airways-db]   {len(ifr_airports)} IFR airports to route")

    # Precompute nearest graph fixes for each airport
    graph_waypoints = {k: v for k, v in waypoints.items() if k in graph}
    airport_fixes = {}
    for icao, lat, lon in ifr_airports:
        airport_fixes[icao] = nearest_fix(lat, lon, graph_waypoints, k=8)

    IFR_MIN_NM, IFR_MAX_NM = 300, 1800

    pairs = [
        (dep, dst)
        for i, dep in enumerate(ifr_airports)
        for dst in ifr_airports[i + 1:]
        if IFR_MIN_NM <= _distance_nm(dep[1], dep[2], dst[1], dst[2]) <= IFR_MAX_NM
    ]
    print(f"[airways-db]   {len(pairs)} IFR pairs to route …")

    routes = {}
    routed = failed = 0
    for dep, dst in pairs:
        dep_icao, dep_lat, dep_lon = dep
        dst_icao, dst_lat, dst_lon = dst

        result = dijkstra(graph, airport_fixes[dep_icao], airport_fixes[dst_icao])
        key_fwd = f"{dep_icao}:{dst_icao}"
        key_rev = f"{dst_icao}:{dep_icao}"

        if result:
            dist, path = result
            route_str = build_route_string(dep_icao, dst_icao, path, graph)
            wpts = [{"id": n, "lat": round(waypoints[n][0], 5),
                     "lon": round(waypoints[n][1], 5)}
                    for n in path if n in waypoints]
            routes[key_fwd] = {"route": route_str, "waypoints": wpts}
            rev_path = list(reversed(path))
            route_rev = build_route_string(dst_icao, dep_icao, rev_path, graph)
            routes[key_rev] = {"route": route_rev,
                                "waypoints": list(reversed(wpts))}
            routed += 1
        else:
            routes[key_fwd] = {"route": f"{dep_icao} DCT {dst_icao}", "waypoints": []}
            routes[key_rev] = {"route": f"{dst_icao} DCT {dep_icao}", "waypoints": []}
            failed += 1

        if (routed + failed) % 500 == 0:
            print(f"  {routed + failed}/{len(pairs)} pairs …")

    print(f"[airways-db]   routed {routed}, DCT fallback {failed}")

    with open(OUT_PATH, "w", encoding="utf-8") as fh:
        json.dump(routes, fh)
    print(f"[airways-db] Written {len(routes)} routes → {OUT_PATH}")

    # --- parse SIDs / STARs ---
    print("[airways-db] Parsing SID/STAR procedures …")
    sids_stars = parse_procedures(lines, waypoints)
    total_sids  = sum(len(v["sids"])  for v in sids_stars.values())
    total_stars = sum(len(v["stars"]) for v in sids_stars.values())
    print(f"[airways-db]   {len(sids_stars)} airports with procedures: "
          f"{total_sids} SIDs, {total_stars} STARs")
    with open(SIDS_STARS_PATH, "w", encoding="utf-8") as fh:
        json.dump(sids_stars, fh)
    print(f"[airways-db] Written SID/STAR data → {SIDS_STARS_PATH}")


if __name__ == "__main__":
    main()
