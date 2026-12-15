"""Minimal SimConnect client: everything around the user (aircraft, helicopters, boats, ground
vehicles) plus the user's GPS/flight-plan progress. Pure ctypes, using the SimConnect.dll bundled
with the `SimConnect` pip package."""
import ctypes
import os
import struct
import time
from ctypes import wintypes

INT32, FLOAT64, STRING32, STRING64, STRING256 = 1, 4, 6, 7, 9
_TYPE_FMT = {INT32: "i", FLOAT64: "d", STRING32: "32s", STRING64: "64s", STRING256: "256s"}
RECV_EXCEPTION, RECV_QUIT, RECV_BYTYPE = 1, 3, 9
RADIUS_M = 200_000  # SimConnect maximum

# object kinds: SimConnect SIMOBJECT_TYPE -> request id
KINDS = {"aircraft": 2, "helicopter": 3, "boat": 4, "ground": 5}

# (key, simvar, units, type)
OBJ_FIELDS = [
    ("lat", "PLANE LATITUDE", "degrees", FLOAT64),
    ("lon", "PLANE LONGITUDE", "degrees", FLOAT64),
    ("alt", "PLANE ALTITUDE", "feet", FLOAT64),
    ("agl", "PLANE ALT ABOVE GROUND", "feet", FLOAT64),
    ("palt", "PRESSURE ALTITUDE", "feet", FLOAT64),
    ("hdg", "PLANE HEADING DEGREES TRUE", "degrees", FLOAT64),
    ("hdgm", "PLANE HEADING DEGREES MAGNETIC", "degrees", FLOAT64),
    ("pitch", "PLANE PITCH DEGREES", "degrees", FLOAT64),
    ("bank", "PLANE BANK DEGREES", "degrees", FLOAT64),
    ("gs", "GROUND VELOCITY", "knots", FLOAT64),
    ("ias", "AIRSPEED INDICATED", "knots", FLOAT64),
    ("tas", "AIRSPEED TRUE", "knots", FLOAT64),
    ("mach", "AIRSPEED MACH", "mach", FLOAT64),
    ("vs", "VERTICAL SPEED", "feet per minute", FLOAT64),
    ("gnd", "SIM ON GROUND", "bool", FLOAT64),
    ("wdir", "AMBIENT WIND DIRECTION", "degrees", FLOAT64),
    ("wspd", "AMBIENT WIND VELOCITY", "knots", FLOAT64),
    ("heavy", "ATC HEAVY", "bool", FLOAT64),
    ("squawk", "TRANSPONDER CODE:1", "number", FLOAT64),
    ("gear", "GEAR HANDLE POSITION", "bool", FLOAT64),
    ("flaps", "FLAPS HANDLE PERCENT", "percent", FLOAT64),
    ("spoilers", "SPOILERS HANDLE POSITION", "percent", FLOAT64),
    ("engines", "NUMBER OF ENGINES", "number", FLOAT64),
    ("eng_run", "GENERAL ENG COMBUSTION:1", "bool", FLOAT64),
    ("throttle", "GENERAL ENG THROTTLE LEVER POSITION:1", "percent", FLOAT64),
    ("l_beacon", "LIGHT BEACON", "bool", FLOAT64),
    ("l_strobe", "LIGHT STROBE", "bool", FLOAT64),
    ("l_landing", "LIGHT LANDING", "bool", FLOAT64),
    ("l_taxi", "LIGHT TAXI", "bool", FLOAT64),
    ("l_nav", "LIGHT NAV", "bool", FLOAT64),
    ("tail", "ATC ID", None, STRING32),
    ("airline", "ATC AIRLINE", None, STRING64),
    ("fltno", "ATC FLIGHT NUMBER", None, STRING32),
    ("atctype", "ATC TYPE", None, STRING32),
    ("model", "ATC MODEL", None, STRING32),
    ("title", "TITLE", None, STRING256),
    ("from", "AI TRAFFIC FROMAIRPORT", None, STRING32),
    ("to", "AI TRAFFIC TOAIRPORT", None, STRING32),
    ("ai_state", "AI TRAFFIC STATE", None, STRING32),
    ("ai_rwy", "AI TRAFFIC ASSIGNED RUNWAY", None, STRING32),
    ("ai_parking", "AI TRAFFIC ASSIGNED PARKING", None, STRING32),
]

GPS_FIELDS = [
    ("wp_dist_m", "GPS WP DISTANCE", "meters", FLOAT64),
    ("wp_ete_s", "GPS WP ETE", "seconds", FLOAT64),
    ("wp_brg", "GPS WP BEARING", "degrees", FLOAT64),
    ("xtk_m", "GPS WP CROSS TRK", "meters", FLOAT64),
    ("wp_index", "GPS FLIGHT PLAN WP INDEX", "number", FLOAT64),
    ("wp_count", "GPS FLIGHT PLAN WP COUNT", "number", FLOAT64),
    ("ete_s", "GPS ETE", "seconds", FLOAT64),
    ("active", "GPS IS ACTIVE FLIGHT PLAN", "bool", FLOAT64),
    # The live (flight computer) plan's current leg; MSFS doesn't expose the rest of the plan.
    ("next_lat", "GPS WP NEXT LAT", "degrees", FLOAT64),
    ("next_lon", "GPS WP NEXT LON", "degrees", FLOAT64),
    ("next_alt", "GPS WP NEXT ALT", "feet", FLOAT64),
    ("prev_lat", "GPS WP PREV LAT", "degrees", FLOAT64),
    ("prev_lon", "GPS WP PREV LON", "degrees", FLOAT64),
    ("prev_valid", "GPS WP PREV VALID", "bool", FLOAT64),
    # Autopilot (user aircraft only; add-ons with their own AP, e.g. Fenix/PMDG, may not fill these)
    ("ap_master", "AUTOPILOT MASTER", "bool", FLOAT64),
    ("ap_fd", "AUTOPILOT FLIGHT DIRECTOR ACTIVE", "bool", FLOAT64),
    ("ap_yd", "AUTOPILOT YAW DAMPER", "bool", FLOAT64),
    ("ap_at", "AUTOPILOT THROTTLE ARM", "bool", FLOAT64),
    ("ap_athr", "AUTOTHROTTLE ACTIVE", "bool", FLOAT64),
    ("ap_hdg", "AUTOPILOT HEADING LOCK", "bool", FLOAT64),
    ("ap_nav", "AUTOPILOT NAV1 LOCK", "bool", FLOAT64),
    ("ap_apr", "AUTOPILOT APPROACH HOLD", "bool", FLOAT64),
    ("ap_loc", "AUTOPILOT BACKCOURSE HOLD", "bool", FLOAT64),
    ("ap_wlv", "AUTOPILOT WING LEVELER", "bool", FLOAT64),
    ("ap_alt", "AUTOPILOT ALTITUDE LOCK", "bool", FLOAT64),
    ("ap_vs", "AUTOPILOT VERTICAL HOLD", "bool", FLOAT64),
    ("ap_flc", "AUTOPILOT FLIGHT LEVEL CHANGE", "bool", FLOAT64),
    ("ap_spd", "AUTOPILOT AIRSPEED HOLD", "bool", FLOAT64),
    ("ap_mach", "AUTOPILOT MACH HOLD", "bool", FLOAT64),
    ("ap_gs", "AUTOPILOT GLIDESLOPE HOLD", "bool", FLOAT64),
    ("ap_hdg_set", "AUTOPILOT HEADING LOCK DIR", "degrees", FLOAT64),
    ("ap_alt_set", "AUTOPILOT ALTITUDE LOCK VAR", "feet", FLOAT64),
    ("ap_vs_set", "AUTOPILOT VERTICAL HOLD VAR", "feet per minute", FLOAT64),
    ("ap_spd_set", "AUTOPILOT AIRSPEED HOLD VAR", "knots", FLOAT64),
    ("ap_mach_set", "AUTOPILOT MACH HOLD VAR", "number", FLOAT64),
    ("ap_gps_drives", "GPS DRIVES NAV1", "bool", FLOAT64),
    ("next", "GPS WP NEXT ID", None, STRING32),
    ("prev", "GPS WP PREV ID", None, STRING32),
]

DEF_OBJ, DEF_GPS, REQ_GPS = 1, 2, 10
_FMT = {DEF_OBJ: "<" + "".join(_TYPE_FMT[f[3]] for f in OBJ_FIELDS),
        DEF_GPS: "<" + "".join(_TYPE_FMT[f[3]] for f in GPS_FIELDS)}
_KEYS = {DEF_OBJ: OBJ_FIELDS, DEF_GPS: GPS_FIELDS}
_KIND_BY_REQ = {v: k for k, v in KINDS.items()}


def _dll_path():
    import SimConnect
    return os.path.join(os.path.dirname(SimConnect.__file__), "SimConnect.dll")


def _unpack(def_id, raw):
    vals = struct.unpack_from(_FMT[def_id], raw, 40)
    out = {}
    for (key, _, _, typ), v in zip(_KEYS[def_id], vals):
        out[key] = v.split(b"\0", 1)[0].decode("latin-1").strip() if isinstance(v, bytes) else v
    return out


class Traffic:
    def __init__(self, kinds=("aircraft",)):
        self.kinds = kinds
        self.h = None
        self.dll = None
        self.planes = {}  # object id -> dict
        self.gps = {}
        self.error = ""
        self.exceptions = []

    @property
    def connected(self):
        return self.h is not None

    def _bind(self):
        d = ctypes.WinDLL(_dll_path())
        H, DW = wintypes.HANDLE, wintypes.DWORD
        d.SimConnect_Open.argtypes = [ctypes.POINTER(H), ctypes.c_char_p, wintypes.HWND, DW, H, DW]
        d.SimConnect_AddToDataDefinition.argtypes = [H, DW, ctypes.c_char_p, ctypes.c_char_p, DW, ctypes.c_float, DW]
        d.SimConnect_RequestDataOnSimObjectType.argtypes = [H, DW, DW, DW, DW]
        d.SimConnect_GetNextDispatch.argtypes = [H, ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(DW)]
        d.SimConnect_Close.argtypes = [H]
        d.SimConnect_FlightPlanLoad.argtypes = [H, ctypes.c_char_p]
        self.dll = d

    def connect(self):
        try:
            if self.dll is None:
                self._bind()
            h = wintypes.HANDLE()
            if self.dll.SimConnect_Open(ctypes.byref(h), b"FS Flight Plan", None, 0, None, 0) != 0:
                self.error = "Sim not running"
                return False
            for def_id, fields in _KEYS.items():
                for _, name, units, typ in fields:
                    self.dll.SimConnect_AddToDataDefinition(h, def_id, name.encode(),
                                                            units.encode() if units else None, typ, 0.0, 0xFFFFFFFF)
            self.h = h
            self.error = ""
            return True
        except OSError as e:
            self.error = str(e)
            return False

    def load_flight_plan(self, path):
        """Replace the sim's active flight plan with a .PLN file (path given without the extension,
        as SimConnect expects). Returns True if SimConnect accepted the request; a bad file shows
        up afterwards as a SimConnect exception in self.exceptions."""
        if not self.h:
            return False
        base = path[:-4] if path.lower().endswith(".pln") else path
        return self.dll.SimConnect_FlightPlanLoad(self.h, base.encode("mbcs")) == 0

    def close(self):
        if self.h:
            self.dll.SimConnect_Close(self.h)
        self.h = None

    def poll(self):
        """Ask for a fresh snapshot and drain whatever has arrived. Returns current objects."""
        if not self.h and not self.connect():
            return {}
        req = self.dll.SimConnect_RequestDataOnSimObjectType
        ok = req(self.h, REQ_GPS, DEF_GPS, 0, 0) == 0  # radius 0 + type USER = just us
        for k in self.kinds:
            ok = ok and req(self.h, KINDS[k], DEF_OBJ, RADIUS_M, KINDS[k]) == 0
        if not ok:
            self.close()
            self.error = "Lost connection"
            return {}
        p, n = ctypes.c_void_p(), wintypes.DWORD()
        now = time.time()
        while self.dll.SimConnect_GetNextDispatch(self.h, ctypes.byref(p), ctypes.byref(n)) == 0:
            raw = ctypes.string_at(p, n.value)
            rid = struct.unpack_from("<I", raw, 8)[0]
            if rid == RECV_QUIT:
                self.close()
                self.error = "Sim closed"
                return {}
            if rid == RECV_EXCEPTION:
                exc, send_id, idx = struct.unpack_from("<III", raw, 12)
                self.exceptions = (self.exceptions + [(exc, idx)])[-20:]
                continue
            if rid != RECV_BYTYPE:
                continue
            req_id, obj, def_id = struct.unpack_from("<III", raw, 12)
            if def_id not in _FMT or len(raw) < 40 + struct.calcsize(_FMT[def_id]):
                continue
            d = _unpack(def_id, raw)
            if def_id == DEF_GPS:
                d["wp_dist_nm"] = d.pop("wp_dist_m") / 1852
                d["xtk_nm"] = d.pop("xtk_m") / 1852
                d["active"] = d["active"] > 0.5
                for k in list(d):
                    if k.startswith("ap_") and not k.endswith("_set"):
                        d[k] = d[k] > 0.5
                self.gps = d
                continue
            for k, v in d.items():
                if k in ("gnd", "heavy", "gear", "eng_run") or k.startswith("l_"):
                    d[k] = v > 0.5
            d["hdg"] %= 360
            d["hdgm"] %= 360
            d["squawk"] = f"{int(d['squawk']):04d}" if d["squawk"] else ""
            d["engines"] = int(d["engines"])
            d.update(obj=obj, kind=_KIND_BY_REQ.get(req_id, "aircraft"), user=obj == 1, seen=now,
                     call=f"{d['airline']} {d['fltno']}".strip() or d["tail"] or d["title"],
                     type=d["model"] or d["atctype"])
            self.planes[obj] = d
        for k in [k for k, d in self.planes.items() if now - d["seen"] > 5]:
            del self.planes[k]
        return self.planes


if __name__ == "__main__":  # quick console check
    t = Traffic(kinds=tuple(KINDS))
    for _ in range(3):
        t.poll()
        time.sleep(1)
    print(t.error or f"{len(t.planes)} objects", "exceptions:", t.exceptions)
    print("gps:", t.gps)
    for d in sorted(t.planes.values(), key=lambda d: d["obj"])[:15]:
        print(f"{d['obj']:>6} {d['kind']:<10} {d['call']:<16} {d['type']:<8} {d['lat']:9.4f} {d['lon']:10.4f} "
              f"{d['alt']:7.0f}ft {d['gs']:4.0f}kt sq{d['squawk']} {d['from']}->{d['to']} {d['ai_state']} {d['title'][:30]}")
