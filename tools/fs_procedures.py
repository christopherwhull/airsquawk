"""Arrivals (STARs) and approaches from the Little Navmap MSFS database, and a .PLN builder so the
FS Live Map can load "this plan + a new arrival" into the sim with SimConnect_FlightPlanLoad.

Little Navmap stores each procedure once per runway variant (approach.arinc_name 'RW24R', 'RW24B' for
both 24s, or 'ALL'); suffix 'A' marks a STAR, 'D' a SID, anything else is an approach. Enroute
transitions hang off a variant in the transition table. Legs may lack coordinates, so fixes are
looked up by ident + region in waypoint / vor / ndb."""
import os
import sqlite3

DB_PATH = os.environ.get("LNM_NAVDB") or os.path.expandvars(
    r"%APPDATA%\ABarthel\little_navmap_db\little_navmap_msfs.sqlite")
OUT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "runtime", "fs-plans")


def _db():
    if not os.path.exists(DB_PATH):
        raise FileNotFoundError(f"Little Navmap database not found: {DB_PATH}")
    c = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
    c.row_factory = sqlite3.Row
    return c


def _rwy(arinc):  # 'RW24R' -> '24R', 'RW24B' -> '24B', 'ALL' -> None
    return arinc[2:] if arinc and arinc.startswith("RW") else None


def _appr_name(r):
    t = {"ILS": "ILS", "LOC": "LOC", "RNAV": "RNAV", "GPS": "RNAV", "VOR": "VOR", "VORDME": "VOR",
         "NDB": "NDB", "LDA": "LDA", "SDF": "SDF", "TCN": "TACAN"}.get(r["type"], r["type"] or "")
    suffix = r["suffix"] if r["suffix"] and r["suffix"] not in ("A", "D") else ""
    return f"{t} {r['runway_name'] or ''}{(' ' + suffix) if suffix else ''}".strip()


def list_procedures(icao):
    """STARs with their transitions and runways, and approaches with runways, for one airport."""
    icao = icao.upper()
    with _db() as c:
        stars = {}
        for r in c.execute("select approach_id, fix_ident, arinc_name from approach "
                           "where airport_ident=? and suffix='A' order by fix_ident", (icao,)):
            s = stars.setdefault(r["fix_ident"], {"name": r["fix_ident"], "runways": [], "transitions": set()})
            rw = _rwy(r["arinc_name"])
            if rw:
                s["runways"].append(rw)
            for t in c.execute("select fix_ident from transition where approach_id=?", (r["approach_id"],)):
                s["transitions"].add(t["fix_ident"])
        appr = []
        for r in c.execute("select approach_id, type, suffix, runway_name, fix_ident from approach "
                           "where airport_ident=? and (suffix is null or suffix not in ('A','D')) "
                           "order by runway_name, type", (icao,)):
            appr.append({"id": r["approach_id"], "name": _appr_name(r), "runway": r["runway_name"], "type": r["type"],
                         "transitions": [t["fix_ident"] for t in c.execute(
                             "select fix_ident from transition where approach_id=?", (r["approach_id"],))]})
        ap = c.execute("select ident, name from airport where ident=?", (icao,)).fetchone()
    return {"airport": icao, "name": ap["name"] if ap else None,
            "stars": [dict(s, transitions=sorted(s["transitions"]), runways=sorted(set(s["runways"])))
                      for s in stars.values()],
            "approaches": appr}


def _fix(c, ident, region, lat=None, lon=None, near=None):
    if lat is not None and lon is not None:
        return lat, lon
    rows = []
    for t in ("waypoint", "vor", "ndb"):
        q = f"select laty, lonx from {t} where ident=?" + (" and region=?" if region else "")
        rows += c.execute(q, (ident, region) if region else (ident,)).fetchall()
    if not rows:
        return None
    if near:  # several fixes share an ident: take the one nearest the airport
        rows.sort(key=lambda r: (r["laty"] - near[0]) ** 2 + (r["lonx"] - near[1]) ** 2)
    return rows[0]["laty"], rows[0]["lonx"]


def _legs(c, table, key, id_, near):
    out = []
    for l in c.execute(f"select fix_ident, fix_region, fix_type, fix_laty, fix_lonx, alt_descriptor, altitude1 "
                       f"from {table} where {key}=?" + (" and is_missed=0" if table == "approach_leg" else "") +
                       f" order by {table}_id", (id_,)):
        if not l["fix_ident"] or l["fix_type"] in ("R",):  # vectors / course legs, runway: no waypoint
            continue
        pos = _fix(c, l["fix_ident"], l["fix_region"], l["fix_laty"], l["fix_lonx"], near)
        if pos:
            out.append({"id": l["fix_ident"], "region": l["fix_region"], "lat": pos[0], "lon": pos[1],
                        "alt": l["altitude1"] or 0})
    return out


def _variant(c, icao, star, runway):
    """The STAR row for this runway: exact ('RW24R'), both ('RW24B'), then 'ALL', then any."""
    rows = c.execute("select approach_id, arinc_name from approach where airport_ident=? and suffix='A' "
                     "and fix_ident=?", (icao, star)).fetchall()
    if not rows:
        raise ValueError(f"No arrival {star} at {icao}")
    want = [f"RW{runway}", f"RW{runway[:2]}B", "ALL"] if runway else ["ALL"]
    for w in want:
        for r in rows:
            if r["arinc_name"] == w:
                return r, rows
    return rows[0], rows


def arrival_legs(icao, star=None, transition=None, approach_id=None, appr_transition=None):
    """Waypoints of [enroute transition +] STAR [+ approach transition] + approach, deduplicated."""
    icao = icao.upper()
    with _db() as c:
        ap = c.execute("select laty, lonx, name, altitude from airport where ident=?", (icao,)).fetchone()
        if not ap:
            raise ValueError(f"Unknown airport {icao}")
        near = (ap["laty"], ap["lonx"])
        appr = c.execute("select * from approach where approach_id=? and airport_ident=?",
                         (approach_id, icao)).fetchone() if approach_id else None
        legs = []
        if star:
            row, rows = _variant(c, icao, star, appr["runway_name"] if appr else None)
            if transition:
                t = None
                for r in [row] + [r for r in rows if r is not row]:
                    t = c.execute("select transition_id from transition where approach_id=? and fix_ident=?",
                                  (r["approach_id"], transition)).fetchone()
                    if t:
                        break
                if not t:
                    raise ValueError(f"No transition {transition} on {star}")
                legs += [dict(w, via=star) for w in _legs(c, "transition_leg", "transition_id", t["transition_id"], near)]
            legs += [dict(w, via=star) for w in _legs(c, "approach_leg", "approach_id", row["approach_id"], near)]
        if appr:
            name = _appr_name(appr)
            if appr_transition:
                t = c.execute("select transition_id from transition where approach_id=? and fix_ident=?",
                              (appr["approach_id"], appr_transition)).fetchone()
                if t:
                    legs += [dict(w, via=name, appr=appr) for w in _legs(c, "transition_leg", "transition_id", t["transition_id"], near)]
            legs += [dict(w, via=name, appr=appr) for w in _legs(c, "approach_leg", "approach_id", appr["approach_id"], near)]
        out = []
        for w in legs:  # a STAR ends where the approach starts: keep one copy
            if out and out[-1]["id"] == w["id"]:
                out[-1].update({k: v for k, v in w.items() if k in ("appr", "via") and v})
                continue
            out.append(w)
        return {"airport": {"ident": icao, "name": ap["name"], "lat": ap["laty"], "lon": ap["lonx"],
                            "alt": ap["altitude"]}, "legs": out,
                "approach": dict(appr) if appr else None}


def airport_pos(icao):
    with _db() as c:
        r = c.execute("select laty, lonx, name, altitude from airport where ident=?", (icao.upper(),)).fetchone()
    return {"ident": icao.upper(), "name": r["name"], "lat": r["laty"], "lon": r["lonx"], "alt": r["altitude"]} if r else None


def _dms(v, pos, neg):
    h = pos if v >= 0 else neg
    v = abs(v)
    d = int(v)
    m = int((v - d) * 60)
    s = (v - d - m / 60) * 3600
    return f"{h}{d}° {m}' {s:.2f}\""


def _wpos(lat, lon, alt=0):
    return f"{_dms(lat, 'N', 'S')},{_dms(lon, 'E', 'W')},{'+' if alt >= 0 else '-'}{abs(alt):09.2f}"


def _esc(s):
    return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


_RWY_DESIG = {"L": "LEFT", "R": "RIGHT", "C": "CENTER"}
_APPR_TYPE = {"ILS": "ILS", "LOC": "LOCALIZER", "RNAV": "RNAV", "GPS": "GPS", "VOR": "VOR", "VORDME": "VORDME",
              "NDB": "NDB", "LDA": "LDA", "SDF": "SDF"}


def enroute_from_pln(path):
    """The route of a saved .PLN without its departure/destination airports and without any old
    arrival or approach waypoints, as raw <ATCWaypoint> XML (SID, airway and region tags kept)."""
    import xml.etree.ElementTree as ET
    fp = ET.parse(path).getroot().find("FlightPlan.FlightPlan")
    wps = fp.findall("ATCWaypoint")
    keep = []
    for i, w in enumerate(wps):
        if (i == 0 or i == len(wps) - 1) and (w.findtext("ATCWaypointType") or "") == "Airport":
            continue
        if w.find("ArrivalFP") is not None or w.find("ApproachTypeFP") is not None:
            continue
        keep.append("    " + ET.tostring(w, encoding="unicode").strip())
    t = lambda tag: (fp.findtext(tag) or "").strip()
    return {"dep": t("DepartureID"), "dest": t("DestinationID"), "xml": keep,
            "cruise": float(t("CruisingAlt") or 0) or None,
            "ids": [w.findtext("ICAO/ICAOIdent") or w.get("id") for w in wps]}


def build_pln(dep, enroute, arr, cruise_ft=None, title=None, enroute_xml=None):
    """A MSFS .PLN: departure airport, the enroute waypoints kept from the current plan, the arrival
    and approach legs (tagged ArrivalFP / ApproachTypeFP so the sim knows them as procedures), and
    the destination airport. dep is airport_pos(); arr is arrival_legs()."""
    dst = arr["airport"]
    cruise = cruise_ft or 10000
    wps = []

    def wp(id_, typ, lat, lon, alt=0, region=None, extra=""):
        icao = (f"<ICAORegion>{_esc(region)}</ICAORegion>" if region else "") + f"<ICAOIdent>{_esc(id_)}</ICAOIdent>"
        wps.append(f'    <ATCWaypoint id="{_esc(id_)}">\n      <ATCWaypointType>{typ}</ATCWaypointType>\n'
                   f"      <WorldPosition>{_wpos(lat, lon, alt)}</WorldPosition>\n{extra}"
                   f"      <ICAO>{icao}</ICAO>\n    </ATCWaypoint>")

    wp(dep["ident"], "Airport", dep["lat"], dep["lon"], dep.get("alt") or 0)
    wps.extend(enroute_xml or [])
    for w in enroute:
        wp(w["id"], "Intersection", w["lat"], w["lon"], w.get("alt") or cruise, w.get("region"))
    for w in arr["legs"]:
        a = w.get("appr")
        if a:
            rn = a["runway_name"] or ""
            num, des = rn.rstrip("LRC"), _RWY_DESIG.get(rn[-1:], "NONE") if rn else "NONE"
            extra = (f"      <ApproachTypeFP>{_APPR_TYPE.get(a['type'], a['type'])}</ApproachTypeFP>\n"
                     f"      <RunwayNumberFP>{num}</RunwayNumberFP>\n"
                     f"      <RunwayDesignatorFP>{des}</RunwayDesignatorFP>\n")
        else:
            extra = f"      <ArrivalFP>{_esc(w['via'])}</ArrivalFP>\n"
        wp(w["id"], "Intersection", w["lat"], w["lon"], w.get("alt") or 0, w.get("region"), extra)
    wp(dst["ident"], "Airport", dst["lat"], dst["lon"], dst.get("alt") or 0)

    t = title or f"{dep['ident']} to {dst['ident']}"
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<SimBase.Document Type="AceXML" version="1,0">
  <Descr>AceXML Document</Descr>
  <FlightPlan.FlightPlan>
    <Title>{_esc(t)}</Title>
    <FPType>IFR</FPType>
    <RouteType>HighAlt</RouteType>
    <CruisingAlt>{cruise:.0f}</CruisingAlt>
    <DepartureID>{dep['ident']}</DepartureID>
    <DepartureLLA>{_wpos(dep['lat'], dep['lon'], dep.get('alt') or 0)}</DepartureLLA>
    <DestinationID>{dst['ident']}</DestinationID>
    <DestinationLLA>{_wpos(dst['lat'], dst['lon'], dst.get('alt') or 0)}</DestinationLLA>
    <Descr>{_esc(t)}</Descr>
    <DepartureName>{_esc(dep.get('name') or '')}</DepartureName>
    <DestinationName>{_esc(dst.get('name') or '')}</DestinationName>
    <AppVersion>
      <AppVersionMajor>11</AppVersionMajor>
      <AppVersionBuild>282174</AppVersionBuild>
    </AppVersion>
{chr(10).join(wps)}
  </FlightPlan.FlightPlan>
</SimBase.Document>
"""


def write_pln(text, name="FSLIVEMAP_ARRIVAL"):
    os.makedirs(OUT_DIR, exist_ok=True)
    path = os.path.abspath(os.path.join(OUT_DIR, name + ".PLN"))
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    return path
