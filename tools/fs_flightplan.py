"""FS Flight Plan viewer.

Reads the flight plan MSFS saves when you set one in the World Map
(%APPDATA%\\Microsoft Flight Simulator\\MISSIONS\\Custom\\CustomFlight\\CUSTOMFLIGHT.PLN)
and shows it as a table with leg distance/course. Auto-reloads when the file changes.

Usage:  python tools/fs_flightplan.py [path\\to\\plan.pln]
"""
import math
import os
import re
import sys
import tkinter as tk
import xml.etree.ElementTree as ET
from tkinter import filedialog, ttk

from fs_traffic import Traffic

CANDIDATES = [
    os.path.expandvars(r"%APPDATA%\Microsoft Flight Simulator\MISSIONS\Custom\CustomFlight\CUSTOMFLIGHT.PLN"),
    os.path.expandvars(r"%LOCALAPPDATA%\Packages\Microsoft.FlightSimulator_8wekyb3d8bbwe\LocalCache"
                       r"\MISSIONS\Custom\CustomFlight\CUSTOMFLIGHT.PLN"),
    os.path.expandvars(r"%APPDATA%\Microsoft Flight Simulator 2024\MISSIONS\Custom\CustomFlight\CUSTOMFLIGHT.PLN"),
]

_DMS = re.compile(r"([NSEW])\s*(\d+)°\s*(\d+)'\s*([\d.]+)\"")


def parse_lla(s):
    parts = _DMS.findall(s or "")
    if len(parts) < 2:
        return None
    vals = []
    for hemi, d, m, sec in parts[:2]:
        v = int(d) + int(m) / 60 + float(sec) / 3600
        vals.append(-v if hemi in "SW" else v)
    alt = None
    tail = (s or "").rsplit(",", 1)[-1].strip()
    try:
        alt = float(tail)
    except ValueError:
        pass
    return vals[0], vals[1], alt


def dist_brg(a, b):
    lat1, lon1, lat2, lon2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    dlon = lon2 - lon1
    h = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
    nm = 2 * 3440.065 * math.asin(math.sqrt(h))
    y = math.sin(dlon) * math.cos(lat2)
    x = math.cos(lat1) * math.sin(lat2) - math.sin(lat1) * math.cos(lat2) * math.cos(dlon)
    return nm, (math.degrees(math.atan2(y, x)) + 360) % 360


def load_plan(path):
    fp = ET.parse(path).getroot().find("FlightPlan.FlightPlan")
    t = lambda tag: (fp.findtext(tag) or "").strip()
    info = {k: t(k) for k in ("Title", "FPType", "RouteType", "CruisingAlt", "DepartureID",
                               "DestinationID", "DeparturePosition", "DestinationName", "DepartureName")}
    wps = []
    for w in fp.findall("ATCWaypoint"):
        ident = w.findtext("ICAO/ICAOIdent") or w.get("id")
        note = w.findtext("DepartureFP") or w.findtext("ArrivalFP") or w.findtext("ApproachTypeFP") or w.findtext("ATCAirway") or ""
        restr = ""
        if w.findtext("Alt1FP"):
            restr = f"{w.findtext('AltDescFP') or ''} {w.findtext('Alt1FP')}".strip()
        wps.append({"id": ident, "type": w.findtext("ATCWaypointType") or "",
                    "pos": parse_lla(w.findtext("WorldPosition")), "via": note, "restr": restr})
    return info, wps


class App(tk.Tk):
    def __init__(self, path):
        super().__init__()
        self.title("FS Flight Plan")
        self.geometry("760x520")
        self.path, self.mtime = path, None
        top = ttk.Frame(self, padding=6)
        top.pack(fill="x")
        self.hdr = ttk.Label(top, font=("Segoe UI", 12, "bold"))
        self.hdr.pack(anchor="w")
        self.sub = ttk.Label(top)
        self.sub.pack(anchor="w")
        bar = ttk.Frame(top)
        bar.pack(fill="x", pady=(4, 0))
        ttk.Button(bar, text="Open .PLN…", command=self.pick).pack(side="left")
        ttk.Button(bar, text="Reload", command=lambda: self.refresh(force=True)).pack(side="left", padx=4)
        self.status = ttk.Label(bar, foreground="gray")
        self.status.pack(side="left", padx=8)

        cols = ("#", "ident", "type", "via", "alt", "restr", "crs", "leg", "total")
        heads = ("#", "Waypoint", "Type", "Via", "Alt ft", "Restriction", "Crs°T", "Leg nm", "Total nm")
        widths = (35, 90, 90, 90, 70, 130, 55, 65, 70)
        nb = ttk.Notebook(self)
        nb.pack(fill="both", expand=True, padx=6, pady=(0, 6))
        plan_tab = ttk.Frame(nb)
        nb.add(plan_tab, text="Flight plan")
        self.tree = ttk.Treeview(plan_tab, columns=cols, show="headings")
        for c, h, w in zip(cols, heads, widths):
            self.tree.heading(c, text=h)
            self.tree.column(c, width=w, anchor="e" if c in ("alt", "crs", "leg", "total", "#") else "w")
        sb = ttk.Scrollbar(plan_tab, command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        self.tree.pack(fill="both", expand=True)

        # --- live traffic tab ---
        self.wps = []
        self.traffic = Traffic()
        tr_tab = ttk.Frame(nb)
        nb.add(tr_tab, text="Traffic (live)")
        self.tr_status = ttk.Label(tr_tab, foreground="gray")
        self.tr_status.pack(anchor="w")
        pane = ttk.PanedWindow(tr_tab, orient="vertical")
        pane.pack(fill="both", expand=True)
        self.map = tk.Canvas(pane, bg="#101820", height=280, highlightthickness=0)
        pane.add(self.map, weight=3)
        tcols = ("call", "type", "tail", "lat", "lon", "alt", "hdg", "gs", "vs", "dist", "brg")
        theads = ("Callsign", "Type", "Tail", "Lat", "Lon", "Alt ft", "Hdg°T", "GS kt", "VS fpm", "Dist nm", "Brg°")
        tw = (100, 70, 70, 75, 80, 65, 50, 50, 60, 60, 45)
        tf = ttk.Frame(pane)
        pane.add(tf, weight=2)
        self.ttree = ttk.Treeview(tf, columns=tcols, show="headings")
        for c, h, w in zip(tcols, theads, tw):
            self.ttree.heading(c, text=h, command=lambda c=c: self.sort_by(c))
            self.ttree.column(c, width=w, anchor="w" if c in ("call", "type", "tail") else "e")
        self.ttree.tag_configure("user", background="#fff3c4")
        tsb = ttk.Scrollbar(tf, command=self.ttree.yview)
        self.ttree.configure(yscrollcommand=tsb.set)
        tsb.pack(side="right", fill="y")
        self.ttree.pack(fill="both", expand=True)
        self.sort_col = "dist"
        self.map.bind("<MouseWheel>", self.zoom)
        self.range_nm = 40.0
        self.geometry("900x680")

        self.refresh(force=True)
        self.after(2000, self.poll)
        self.after(500, self.poll_traffic)

    def sort_by(self, c):
        self.sort_col = c

    def zoom(self, e):
        self.range_nm = max(2.0, min(400.0, self.range_nm * (0.8 if e.delta > 0 else 1.25)))

    def poll_traffic(self):
        planes = self.traffic.poll()
        self.draw_traffic(planes)
        self.after(1000, self.poll_traffic)

    def draw_traffic(self, planes):
        me = planes.get(1)
        if not planes:
            self.tr_status.config(text=f"Waiting for sim… ({self.traffic.error or 'connecting'})")
        else:
            self.tr_status.config(text=f"{len(planes)} aircraft within 108 nm · map range {self.range_nm:.0f} nm "
                                       f"(mouse wheel to zoom) · click a column header to sort")
        rows = []
        for d in planes.values():
            dist = brg = None
            if me and d is not me:
                dist, brg = dist_brg((me["lat"], me["lon"]), (d["lat"], d["lon"]))
            rows.append((d, dist, brg))
        key = {"dist": lambda r: (r[1] is not None, r[1] or 0), "brg": lambda r: r[2] or 0}.get(
            self.sort_col, lambda r: (r[0].get(self.sort_col) if self.sort_col in r[0] else "") or "")
        rows.sort(key=key, reverse=self.sort_col in ("alt", "gs"))
        self.ttree.delete(*self.ttree.get_children())
        for d, dist, brg in rows:
            self.ttree.insert("", "end", tags=("user",) if d["user"] else (), values=(
                d["call"] + (" (you)" if d["user"] else ""), d["type"], d["tail"], f"{d['lat']:.4f}",
                f"{d['lon']:.4f}", "GND" if d["gnd"] else f"{d['alt']:,.0f}", f"{d['hdg']:03.0f}",
                f"{d['gs']:.0f}", f"{d['vs']:+.0f}", "" if dist is None else f"{dist:.1f}",
                "" if brg is None else f"{brg:03.0f}"))

        # map: north-up, centred on the user aircraft
        c = self.map
        c.delete("all")
        W, H = c.winfo_width(), c.winfo_height()
        if not me or W < 10:
            return
        scale = min(W, H) / 2 / self.range_nm
        coslat = math.cos(math.radians(me["lat"]))

        def xy(lat, lon):
            return W / 2 + (lon - me["lon"]) * 60 * coslat * scale, H / 2 - (lat - me["lat"]) * 60 * scale

        for frac in (0.5, 1.0):
            r = self.range_nm * frac * scale
            c.create_oval(W / 2 - r, H / 2 - r, W / 2 + r, H / 2 + r, outline="#2a3a48")
            c.create_text(W / 2 + 4, H / 2 - r + 8, text=f"{self.range_nm * frac:.0f}", fill="#4a6070", anchor="w")
        pts = [xy(w["pos"][0], w["pos"][1]) for w in self.wps if w["pos"]]
        if len(pts) > 1:
            c.create_line(*[v for p in pts for v in p], fill="#d060d0", width=2)
        for w in self.wps:
            if w["pos"]:
                x, y = xy(w["pos"][0], w["pos"][1])
                c.create_text(x + 5, y - 5, text=w["id"], fill="#b050b0", anchor="sw", font=("Segoe UI", 7))
        for d, dist, brg in rows:
            x, y = xy(d["lat"], d["lon"])
            col = "#ffd040" if d["user"] else ("#808890" if d["gnd"] else "#40e070")
            h = math.radians(d["hdg"])
            L = 14 if d["user"] else 10
            c.create_line(x, y, x + math.sin(h) * L, y - math.cos(h) * L, fill=col, width=2)
            c.create_oval(x - 3, y - 3, x + 3, y + 3, fill=col, outline="")
            if not d["user"]:
                alt = "GND" if d["gnd"] else f"{d['alt'] / 100:03.0f}"
                c.create_text(x + 6, y + 2, text=f"{d['call']}\n{alt} {d['gs']:.0f}", fill=col,
                              anchor="nw", font=("Consolas", 7))

    def pick(self):
        p = filedialog.askopenfilename(filetypes=[("Flight plans", "*.pln *.PLN"), ("All", "*.*")])
        if p:
            self.path = p
            self.refresh(force=True)

    def poll(self):
        self.refresh()
        self.after(2000, self.poll)

    def refresh(self, force=False):
        if not self.path or not os.path.exists(self.path):
            self.hdr.config(text="No flight plan found")
            self.status.config(text="Set a plan in the MSFS World Map, or Open a .PLN")
            return
        m = os.path.getmtime(self.path)
        if not force and m == self.mtime:
            return
        try:
            info, wps = load_plan(self.path)
        except Exception as e:  # file may be mid-write
            self.status.config(text=f"Read error: {e}")
            return
        self.mtime = m
        self.wps = wps
        self.hdr.config(text=f"{info['DepartureID']} → {info['DestinationID']}   {info['Title']}")
        try:
            cruise = f"{float(info['CruisingAlt']):,.0f} ft"
        except ValueError:
            cruise = info["CruisingAlt"]
        self.tree.delete(*self.tree.get_children())
        total, prev = 0.0, None
        for i, w in enumerate(wps):
            crs = leg = ""
            if prev and w["pos"]:
                d, b = dist_brg(prev, w["pos"])
                total += d
                crs, leg = f"{b:03.0f}", f"{d:.1f}"
            alt = f"{w['pos'][2]:,.0f}" if w["pos"] and w["pos"][2] is not None else ""
            self.tree.insert("", "end", values=(i, w["id"], w["type"], w["via"], alt, w["restr"],
                                                crs, leg, f"{total:.1f}" if i else ""))
            prev = w["pos"] or prev
        self.sub.config(text=f"{info['FPType']} {info['RouteType']} · cruise {cruise} · "
                             f"rwy {info['DeparturePosition'] or '-'} · {len(wps)} waypoints · {total:.0f} nm")
        import time
        self.status.config(text=f"{os.path.basename(self.path)} · saved {time.strftime('%m/%d %H:%M', time.localtime(m))}")


if __name__ == "__main__":
    path = sys.argv[1] if len(sys.argv) > 1 else next((p for p in CANDIDATES if os.path.exists(p)), None)
    App(path).mainloop()
