#!/usr/bin/env python3
"""
OpenSky Aircraft Database Downloader for AirSquawk
==================================================

Downloads the OpenSky Network aircraft metadata database (~90 MB CSV,
~500,000 aircraft) and converts it into the JSON cache consumed by
lib/aircraft-database.js for ICAO24 -> registration/type/operator lookups.

Cache format:
    {
      "metadata": { "source", "url", "downloaded", "aircraft_count" },
      "aircraft": {
        "<icao24 lowercase>": {
          "registration": "N910AN",
          "typecode":     "B738",
          "model":        "737-823",
          "operator":     "American Airlines",
          "owner":        "American Airlines Inc"
        }, ...
      }
    }

Usage:
    python tools/download_opensky_db.py
    python tools/download_opensky_db.py --output opensky_aircraft_cache.json
    python tools/download_opensky_db.py --keep-csv     # keep the raw CSV
    npm run download:opensky

Data source: OpenSky Network, https://opensky-network.org
  Matthias Schafer, Martin Strohmeier, Vincent Lenders, Ivan Martinovic and
  Matthias Wilhelm. "Bringing Up OpenSky: A Large-scale ADS-B Sensor Network
  for Research". IPSN 2014.
"""

import argparse
import csv
import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

DB_URL = "https://opensky-network.org/datasets/metadata/aircraftDatabase.csv"
DEFAULT_OUTPUT = os.path.join(os.path.dirname(__file__), "..", "opensky_aircraft_cache.json")

GREEN, YELLOW, RED, CYAN, RESET = "\033[92m", "\033[93m", "\033[91m", "\033[96m", "\033[0m"


def info(msg):
    print(f"{CYAN}[opensky-db]{RESET} {msg}")


def ok(msg):
    print(f"{GREEN}  OK{RESET} {msg}")


def warn(msg):
    print(f"{YELLOW}  WARN{RESET} {msg}")


def download(url, dest, attempts=3):
    info(f"Downloading {url}")
    tmp = dest + ".part"
    last_err = None
    for attempt in range(1, attempts + 1):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "airsquawk-opensky-downloader"})
            with urllib.request.urlopen(req, timeout=180) as resp, open(tmp, "wb") as fh:
                total = int(resp.headers.get("Content-Length") or 0)
                read = 0
                while True:
                    chunk = resp.read(1024 * 256)
                    if not chunk:
                        break
                    fh.write(chunk)
                    read += len(chunk)
                    if total:
                        pct = read * 100 // total
                        print(f"\r    {read // (1024 * 1024)} MB / {total // (1024 * 1024)} MB ({pct}%)", end="")
            print()
            # Guard against silently truncated downloads (closed connections).
            if total and os.path.getsize(tmp) != total:
                raise OSError(f"truncated download: got {os.path.getsize(tmp)} of {total} bytes")
            os.replace(tmp, dest)
            ok(f"Saved {dest} ({os.path.getsize(dest) // (1024 * 1024)} MB)")
            return
        except (urllib.error.URLError, OSError) as e:
            last_err = e
            if os.path.exists(tmp):
                os.remove(tmp)
            if attempt < attempts:
                warn(f"Attempt {attempt}/{attempts} failed ({e}); retrying...")
                time.sleep(3)
    sys.exit(f"Download failed after {attempts} attempts: {last_err}")


def clean(value):
    """Normalize a CSV field: strip whitespace and stray surrounding quotes."""
    if value is None:
        return None
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        value = value[1:-1].strip()
    return value or None


def parse_csv(csv_path):
    info(f"Parsing {csv_path} ...")
    aircraft = {}
    rows = 0
    # Increase the field limit: some 'notes' fields are very long.
    csv.field_size_limit(10 * 1024 * 1024)
    with open(csv_path, encoding="utf-8", errors="replace", newline="") as fh:
        reader = csv.DictReader(fh)
        field_map = {name.strip().strip("'\"").lower(): name for name in (reader.fieldnames or [])}
        required = ["icao24"]
        for col in required:
            if col not in field_map:
                sys.exit(f"Unexpected CSV header, missing '{col}' column: {reader.fieldnames}")

        def get(row, col):
            name = field_map.get(col)
            return clean(row.get(name)) if name else None

        for row in reader:
            rows += 1
            icao24 = get(row, "icao24")
            if not icao24:
                continue
            icao24 = icao24.lower()
            entry = {
                "registration": get(row, "registration"),
                "typecode": get(row, "typecode"),
                "model": get(row, "model"),
                "operator": get(row, "operator") or get(row, "operatorcallsign"),
                "owner": get(row, "owner"),
            }
            # Skip rows that carry no useful lookup data at all.
            if any(entry.values()):
                aircraft[icao24] = entry
            if rows % 100000 == 0:
                print(f"\r    {rows:,} rows processed, {len(aircraft):,} aircraft kept", end="")
    print()
    ok(f"Parsed {rows:,} rows -> {len(aircraft):,} aircraft with usable data")
    return aircraft


def main():
    p = argparse.ArgumentParser(description="Download the OpenSky aircraft database cache for AirSquawk.")
    p.add_argument("--output", default=os.path.normpath(DEFAULT_OUTPUT),
                   help=f"cache file to write (default: {os.path.normpath(DEFAULT_OUTPUT)})")
    p.add_argument("--url", default=DB_URL, help="database CSV URL")
    p.add_argument("--keep-csv", action="store_true", help="keep the downloaded raw CSV next to the cache")
    args = p.parse_args()

    if os.name == "nt":
        os.system("")  # enable ANSI colors in legacy consoles

    csv_path = args.output + ".csv"
    download(args.url, csv_path)
    aircraft = parse_csv(csv_path)

    cache = {
        "metadata": {
            "source": "OpenSky Network",
            "url": args.url,
            "downloaded": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "aircraft_count": len(aircraft),
        },
        "aircraft": aircraft,
    }

    info(f"Writing cache to {args.output} ...")
    tmp = args.output + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(cache, fh, separators=(",", ":"))
    os.replace(tmp, args.output)
    ok(f"Cache written: {args.output} ({os.path.getsize(args.output) // (1024 * 1024)} MB)")

    if not args.keep_csv:
        os.remove(csv_path)

    # Show a couple of sample lookups as a sanity check.
    for sample in ("ac96b8", "4ca7b5", "a00001"):
        if sample in aircraft:
            a = aircraft[sample]
            info(f"sample {sample}: {a.get('registration')} {a.get('typecode')} {a.get('operator') or ''}")

    print(f"""
{GREEN}Done.{RESET} The dashboard picks the cache up automatically (lazy load);
check with:  curl http://localhost:3002/api/aircraft-database/status
""")


if __name__ == "__main__":
    main()
