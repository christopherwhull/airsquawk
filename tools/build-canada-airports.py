#!/usr/bin/env python3
"""Build the simulator's extra-airport files from OurAirports data.

The sim's runway data (tools/runways.json) comes from FAA CIFP, which covers
only the US. This script adds airports outside it from OurAirports
(public domain): https://davidmegginson.github.io/ourairports-data/

    python tools/build-canada-airports.py <dir with airports.csv and runways.csv> [canada|intl]

  canada (default)  Canada's major airports      -> tools/airports-canada.json
  intl              international destinations   -> tools/airports-intl.json

The output holds, for each airport: position, elevation, name, and runway
thresholds in the same form as runways.json ({id, hdg, lat, lon}, hdg = true
course from that threshold toward the other end). The simulator merges it
into its airport, runway, elevation and name tables at startup.
"""
import csv
import json
import math
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))

# airports, parallel runways arrivals land on together (usual west-flow setup;
# airports not listed land on one runway picked from the prevailing wind),
# output file
SETS = {
    "canada": {
        "airports": ["CYYZ", "CYVR", "CYYC", "CYUL", "CYEG", "CYWG", "CYOW", "CYQB", "CYXU", "CYHZ"],
        "parallel": {"CYYZ": ["24R", "23"], "CYVR": ["26L", "26R"], "CYUL": ["24L", "24R"]},
        "out": "airports-canada.json",
    },
    "intl": {
        # Dublin, London Heathrow, Munich, Paris CDG, Dubai, Tokyo Haneda, Singapore
        "airports": ["EIDW", "EGLL", "EDDM", "LFPG", "OMDB", "RJTT", "WSSS"],
        "parallel": {"EDDM": ["26L", "26R"], "LFPG": ["26L", "27R"], "OMDB": ["30L", "30R"],
                     "RJTT": ["34L", "34R"], "WSSS": ["02L", "02C"]},
        "out": "airports-intl.json",
    },
}
AIRPORTS, PARALLEL_LANDING, OUT = [], {}, None


def bearing(lat1, lon1, lat2, lon2):
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dl = math.radians(lon2 - lon1)
    x = math.sin(dl) * math.cos(p2)
    y = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    return (math.degrees(math.atan2(x, y)) + 360) % 360


def main():
    global AIRPORTS, PARALLEL_LANDING, OUT
    if len(sys.argv) not in (2, 3) or (len(sys.argv) == 3 and sys.argv[2] not in SETS):
        print(__doc__)
        return 2
    src = sys.argv[1]
    which = sys.argv[2] if len(sys.argv) == 3 else "canada"
    AIRPORTS = SETS[which]["airports"]
    PARALLEL_LANDING = SETS[which]["parallel"]
    OUT = os.path.join(HERE, SETS[which]["out"])
    apts = {}
    with open(os.path.join(src, "airports.csv"), encoding="utf-8") as fh:
        for r in csv.DictReader(fh):
            if r["ident"] in AIRPORTS:
                apts[r["ident"]] = {
                    "name": r["name"].upper(),
                    "lat": round(float(r["latitude_deg"]), 5),
                    "lon": round(float(r["longitude_deg"]), 5),
                    "elev": int(float(r["elevation_ft"] or 0)),
                    "runways": [],
                }
    missing = [a for a in AIRPORTS if a not in apts]
    if missing:
        print("airports not found in airports.csv:", missing)
        return 1
    with open(os.path.join(src, "runways.csv"), encoding="utf-8") as fh:
        for r in csv.DictReader(fh):
            a = apts.get(r["airport_ident"])
            if a is None or r["closed"] == "1":
                continue
            if r["le_ident"].endswith("H") or r["he_ident"].endswith("H"):
                continue   # helipad strip, not a runway
            try:
                le = (float(r["le_latitude_deg"]), float(r["le_longitude_deg"]))
                he = (float(r["he_latitude_deg"]), float(r["he_longitude_deg"]))
            except ValueError:
                print(f"  {r['airport_ident']} {r['le_ident']}/{r['he_ident']}: no threshold coordinates, skipped")
                continue
            a["runways"].append({"id": r["le_ident"], "hdg": round(bearing(*le, *he)),
                                 "lat": round(le[0], 6), "lon": round(le[1], 6)})
            a["runways"].append({"id": r["he_ident"], "hdg": round(bearing(*he, *le)),
                                 "lat": round(he[0], 6), "lon": round(he[1], 6)})
    for icao, pair in PARALLEL_LANDING.items():
        ids = {r["id"] for r in apts[icao]["runways"]}
        bad = [p for p in pair if p not in ids]
        if bad:
            print(f"{icao}: parallel landing runways {bad} not in data")
            return 1
        apts[icao]["parallel_landing"] = pair
    out = {"_source": f"OurAirports (public domain), built by tools/build-canada-airports.py ({which})",
           "airports": apts}
    with open(OUT, "w", encoding="utf-8") as fh:
        json.dump(out, fh, indent=1)
    print(f"wrote {OUT}: {len(apts)} airports, {sum(len(a['runways']) for a in apts.values())} thresholds")
    return 0


if __name__ == "__main__":
    sys.exit(main())
