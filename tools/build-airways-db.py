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
RUNWAYS_PATH    = os.path.join(TOOLS_DIR, "runways.json")
AIRWAYS_PAIRS_PATH = os.path.join(TOOLS_DIR, "airways-pairs.json")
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
    sids_trans        = {}   # [icao][proc] = set of enroute transition entry fixes
    sids_common       = {}   # [icao][proc] = [(seq, fix_id), ...] common-route waypoints
    sids_trans_routes = {}   # [icao][proc][trans_id] = [(seq, fix_id), ...] transition waypoints
    stars_trans       = {}   # [icao][proc] = set of enroute transition entry fixes
    stars_common      = {}   # [icao][proc] = [(seq, fix_id), ...] common-route waypoints
    stars_trans_routes= {}   # [icao][proc][trans_id] = [(seq, fix_id), ...] transition waypoints
    stars_rwy_routes  = {}   # [icao][proc][rwy_id]   = [(seq, fix_id), ...] runway transition waypoints

    for line in lines:
        if len(line) < 34 or line[4] != 'P' or line[5] != ' ':
            continue
        sub = line[12]
        if sub not in ('D', 'E'):
            continue

        icao  = line[6:10].strip()
        proc  = line[13:19].strip()
        rtype = line[19]
        trans = line[20:25].strip()
        fix   = line[29:34].strip()
        seq_s = line[25:29].strip()

        if not icao or not proc:
            continue

        if sub == 'D':
            if rtype in ('3', '6') and trans:
                sids_trans.setdefault(icao, {}).setdefault(proc, set()).add(trans)
                if fix and seq_s:
                    try:
                        seq = int(seq_s)
                    except ValueError:
                        pass
                    else:
                        sids_trans_routes.setdefault(icao, {}).setdefault(proc, {}).setdefault(trans, []).append((seq, fix))
            elif rtype in ('2', '5') and fix and seq_s:   # common route segment
                try:
                    seq = int(seq_s)
                except ValueError:
                    continue
                sids_common.setdefault(icao, {}).setdefault(proc, []).append((seq, fix))
        elif sub == 'E':
            if rtype in ('1', '4') and trans:
                stars_trans.setdefault(icao, {}).setdefault(proc, set()).add(trans)
                if fix and seq_s:
                    try:
                        seq = int(seq_s)
                    except ValueError:
                        pass
                    else:
                        stars_trans_routes.setdefault(icao, {}).setdefault(proc, {}).setdefault(trans, []).append((seq, fix))
            elif rtype in ('3', '6') and trans and fix and seq_s:  # runway transition
                try:
                    seq = int(seq_s)
                except ValueError:
                    pass
                else:
                    stars_rwy_routes.setdefault(icao, {}).setdefault(proc, {}).setdefault(trans, []).append((seq, fix))
            elif rtype in ('2', '5') and fix and seq_s:   # common route segment
                try:
                    seq = int(seq_s)
                except ValueError:
                    continue
                stars_common.setdefault(icao, {}).setdefault(proc, []).append((seq, fix))

    result = {}
    all_airports = set(sids_trans) | set(sids_common) | set(stars_trans) | set(stars_common) | set(stars_rwy_routes)
    for icao in sorted(all_airports):
        entry = {"sids": [], "stars": []}
        def _build_trans_routes(trans_routes_dict, name, waypoints):
            """Build transition_routes: {trans_id: [{id,lat,lon},...]} for a procedure."""
            routes = {}
            for tid, pts in trans_routes_dict.get(name, {}).items():
                sorted_pts = sorted(pts, key=lambda x: x[0])
                wpts = []
                for _, fix_id in sorted_pts:
                    if fix_id in waypoints:
                        lat, lon = waypoints[fix_id]
                        wpts.append({"id": fix_id, "lat": round(lat, 5), "lon": round(lon, 5)})
                if wpts:
                    routes[tid] = wpts
            return routes

        for name, transitions in sorted(sids_trans.get(icao, {}).items()):
            valid = sorted(t for t in transitions if t in waypoints)
            if not valid:
                continue
            common_pts = sorted(sids_common.get(icao, {}).get(name, []), key=lambda x: x[0])
            wpts = []
            for _, fix_id in common_pts:
                if fix_id in waypoints:
                    lat, lon = waypoints[fix_id]
                    wpts.append({"id": fix_id, "lat": round(lat, 5), "lon": round(lon, 5)})
            trans_wpts = [{"id": t, "lat": round(waypoints[t][0], 5), "lon": round(waypoints[t][1], 5)}
                          for t in valid if t in waypoints]
            trans_routes = _build_trans_routes(sids_trans_routes.get(icao, {}), name, waypoints)
            rec = {"name": name, "transitions": valid}
            if trans_wpts:
                rec["trans_waypoints"] = trans_wpts
            if wpts:
                rec["waypoints"] = wpts
            if trans_routes:
                rec["transition_routes"] = trans_routes
            entry["sids"].append(rec)
        for name, transitions in sorted(stars_trans.get(icao, {}).items()):
            valid = sorted(t for t in transitions if t in waypoints)
            if not valid:
                continue
            common_pts = sorted(stars_common.get(icao, {}).get(name, []), key=lambda x: x[0])
            wpts = []
            for _, fix_id in common_pts:
                if fix_id in waypoints:
                    lat, lon = waypoints[fix_id]
                    wpts.append({"id": fix_id, "lat": round(lat, 5), "lon": round(lon, 5)})
            trans_wpts = [{"id": t, "lat": round(waypoints[t][0], 5), "lon": round(waypoints[t][1], 5)}
                          for t in valid if t in waypoints]
            trans_routes = _build_trans_routes(stars_trans_routes.get(icao, {}), name, waypoints)
            rec = {"name": name, "transitions": valid}
            if trans_wpts:
                rec["trans_waypoints"] = trans_wpts
            if wpts:
                rec["waypoints"] = wpts
            if trans_routes:
                rec["transition_routes"] = trans_routes
            rwy_routes = _build_trans_routes(stars_rwy_routes.get(icao, {}), name, waypoints)
            if rwy_routes:
                rec["runway_routes"] = rwy_routes
            entry["stars"].append(rec)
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
# RNAV direct routing  (great-circle sampling, no airway constraint)
# ---------------------------------------------------------------------------

def _slerp(lat1, lon1, lat2, lon2, t):
    """Spherical linear interpolation between two lat/lon points."""
    la1, la2 = math.radians(lat1), math.radians(lat2)
    lo1, lo2 = math.radians(lon1), math.radians(lon2)
    x1 = math.cos(la1) * math.cos(lo1); y1 = math.cos(la1) * math.sin(lo1); z1 = math.sin(la1)
    x2 = math.cos(la2) * math.cos(lo2); y2 = math.cos(la2) * math.sin(lo2); z2 = math.sin(la2)
    dot = max(-1.0, min(1.0, x1*x2 + y1*y2 + z1*z2))
    omega = math.acos(dot)
    if omega < 1e-10:
        return lat1, lon1
    s = math.sin(omega)
    sx = (math.sin((1-t)*omega)*x1 + math.sin(t*omega)*x2) / s
    sy = (math.sin((1-t)*omega)*y1 + math.sin(t*omega)*y2) / s
    sz = (math.sin((1-t)*omega)*z1 + math.sin(t*omega)*z2) / s
    return math.degrees(math.asin(sz)), math.degrees(math.atan2(sy, sx))


def build_spatial_index(waypoints: dict, cell_size: float = 4.0) -> dict:
    """Grid spatial index: (lat_cell, lon_cell) → [fix_id, ...]"""
    grid = {}
    for fix_id, (lat, lon) in waypoints.items():
        grid.setdefault((int(lat // cell_size), int(lon // cell_size)), []).append(fix_id)
    return grid


def _nearest_in_grid(slat, slon, waypoints, grid, exclude, cell_size=4.0, max_dev_nm=70):
    """Return (fix_id, dist_nm) of nearest waypoint not in exclude."""
    clat = int(slat // cell_size)
    clon = int(slon // cell_size)
    best_id, best_d = None, max_dev_nm + 1
    for dl in range(-2, 3):
        for do in range(-3, 4):
            for fix_id in grid.get((clat + dl, clon + do), []):
                if fix_id in exclude:
                    continue
                lat, lon = waypoints[fix_id]
                d = _distance_nm(slat, slon, lat, lon)
                if d < best_d:
                    best_d = d; best_id = fix_id
    return best_id, best_d


def build_rnav_route(dep_icao, dep_lat, dep_lon,
                     dst_icao, dst_lat, dst_lon,
                     waypoints, q_waypoints, all_grid, q_grid,
                     segment_nm=160, max_dev_nm=65):
    """
    RNAV direct routing: sample great circle every segment_nm, snap to nearest
    real CIFP waypoint.  Prefer Q-route fixes (modern RNAV); fall back to any fix.
    Returns (route_string, waypoints_list).
    """
    total = _distance_nm(dep_lat, dep_lon, dst_lat, dst_lon)
    n_segs = max(1, round(total / segment_nm))

    path = []
    seen = set()

    for i in range(1, n_segs):
        f = i / n_segs
        slat, slon = _slerp(dep_lat, dep_lon, dst_lat, dst_lon, f)

        # Try Q-route waypoints first (preferred modern RNAV fixes)
        fix_id, dist = _nearest_in_grid(slat, slon, q_waypoints, q_grid,
                                        seen, max_dev_nm=max_dev_nm)
        if fix_id is None:
            fix_id, dist = _nearest_in_grid(slat, slon, waypoints, all_grid,
                                             seen, max_dev_nm=max_dev_nm)
        if fix_id:
            seen.add(fix_id)
            path.append(fix_id)

    route_parts = [dep_icao] + path + [dst_icao]
    route_str = " ".join(route_parts)
    wpts = [{"id": n, "lat": round(waypoints[n][0], 5),
              "lon": round(waypoints[n][1], 5)}
            for n in path if n in waypoints]
    return route_str, wpts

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
# Runway parser  (P-section subsection G records)
# ---------------------------------------------------------------------------

def parse_runways(lines) -> dict:
    """
    Parse CIFP Section P, Subsection G (airport runway) records.
    Fields used (0-indexed):
      [6:10]  Airport ICAO identifier
      [12]    Subsection code 'G'
      [13:18] Runway identifier (e.g. 'RW04L')
      [32:41] Threshold latitude  (ARINC 424 NDDMMSSHH)
      [41:51] Threshold longitude (ARINC 424 EDDDMMSSHH)
    Heading is read from cols 51–55 (magnetic bearing, tenths of a degree).
    Falls back to runway-name derivation (RW04L → 040°) when that field is
    absent or non-numeric.
    Returns: { ICAO: [ {id, hdg, lat, lon}, ... ] }
    """
    result = {}
    for line in lines:
        if len(line) < 51:
            continue
        if line[4] != 'P' or line[5] != ' ' or line[12] != 'G':
            continue
        icao   = line[6:10].strip()
        rwy_id = line[13:18].strip()
        if not icao or not rwy_id or not rwy_id.startswith('RW'):
            continue
        coords = _arinc_latlon(line[32:41], line[41:51])
        if not coords:
            continue
        lat, lon = coords
        # Actual magnetic bearing from ARINC 424 cols 51-55 (tenths of degree)
        hdg = None
        if len(line) >= 55:
            raw_hdg = line[51:55].strip()
            try:
                hdg = round(int(raw_hdg) / 10.0, 1)
            except (ValueError, TypeError):
                pass
        if hdg is None:
            try:
                hdg = int(rwy_id[2:4]) * 10   # RW04L → 040°
            except (ValueError, IndexError):
                continue
        result.setdefault(icao, []).append({
            "id":  rwy_id[2:],            # "04L"
            "hdg": hdg,
            "lat": round(lat, 6),
            "lon": round(lon, 6),
        })
    return result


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

    # Build Q-route waypoint pool (modern RNAV high-altitude fixes)
    _, airways_data = build_graph(waypoints, airways_raw, hi_only=False)
    q_waypoints = {}
    for awy_id, pts in airways_data.items():
        if awy_id and awy_id[0] == 'Q':
            for _, fix_id, lat, lon in pts:
                q_waypoints[fix_id] = (lat, lon)
    print(f"[airways-db]   {len(q_waypoints)} Q-route waypoints (preferred RNAV pool)")

    # Build spatial indices
    all_grid = build_spatial_index(waypoints)
    q_grid   = build_spatial_index(q_waypoints)
    print(f"[airways-db]   spatial indices built")

    # --- load airports ---
    with open(AIRPORTS_J, encoding="utf-8") as fh:
        airport_data = json.load(fh)
    ifr_airports = [tuple(a) for a in airport_data["ifr"]]
    print(f"[airways-db]   {len(ifr_airports)} IFR airports to route")

    IFR_MIN_NM, IFR_MAX_NM = 300, 3000

    pairs = [
        (dep, dst)
        for i, dep in enumerate(ifr_airports)
        for dst in ifr_airports[i + 1:]
        if IFR_MIN_NM <= _distance_nm(dep[1], dep[2], dst[1], dst[2]) <= IFR_MAX_NM
    ]
    print(f"[airways-db]   {len(pairs)} IFR pairs to route …")

    routes = {}
    routed = 0
    for dep, dst in pairs:
        dep_icao, dep_lat, dep_lon = dep
        dst_icao, dst_lat, dst_lon = dst

        route_str, wpts = build_rnav_route(
            dep_icao, dep_lat, dep_lon,
            dst_icao, dst_lat, dst_lon,
            waypoints, q_waypoints, all_grid, q_grid
        )
        rev_str, rev_wpts = build_rnav_route(
            dst_icao, dst_lat, dst_lon,
            dep_icao, dep_lat, dep_lon,
            waypoints, q_waypoints, all_grid, q_grid
        )

        routes[f"{dep_icao}:{dst_icao}"] = {"route": route_str, "waypoints": wpts}
        routes[f"{dst_icao}:{dep_icao}"] = {"route": rev_str,   "waypoints": rev_wpts}
        routed += 1

        if routed % 500 == 0:
            print(f"  {routed}/{len(pairs)} pairs …")

    print(f"[airways-db]   routed {routed} pairs (RNAV direct)")

    with open(OUT_PATH, "w", encoding="utf-8") as fh:
        json.dump(routes, fh)
    print(f"[airways-db] Written {len(routes)} routes → {OUT_PATH}")

    # --- build airway fix-pair lookup (bidirectional) ---
    _, airways_data_full = build_graph(waypoints, airways_raw, hi_only=False)
    pairs_lookup = {}
    for awy_id, pts in airways_data_full.items():
        for i in range(len(pts) - 1):
            f1 = pts[i][1]
            f2 = pts[i + 1][1]
            pairs_lookup[f"{f1}:{f2}"] = awy_id
            pairs_lookup[f"{f2}:{f1}"] = awy_id
    with open(AIRWAYS_PAIRS_PATH, "w", encoding="utf-8") as fh:
        json.dump(pairs_lookup, fh)
    print(f"[airways-db] Written {len(pairs_lookup)} airway fix-pairs → {AIRWAYS_PAIRS_PATH}")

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

    # --- parse runway thresholds ---
    print("[airways-db] Parsing runway thresholds …")
    runways = parse_runways(lines)
    n_rwys = sum(len(v) for v in runways.values())
    print(f"[airways-db]   {len(runways)} airports, {n_rwys} runway thresholds")
    with open(RUNWAYS_PATH, "w", encoding="utf-8") as fh:
        json.dump(runways, fh)
    print(f"[airways-db] Written runway data → {RUNWAYS_PATH}")


if __name__ == "__main__":
    main()
