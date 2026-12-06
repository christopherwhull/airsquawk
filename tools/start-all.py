#!/usr/bin/env python3
"""Start the full AirSquawk stack and stop it again on Ctrl+C.

Starts, in order, waiting for each to accept connections before the next:
  1. SeaweedFS S3 server       (port 9000)  - the dashboard's storage
  2. PiAware simulator         (port 8080)  - unless --no-sim (use a real receiver)
  3. Tile proxy server         (port 3004)
  4. GeoTIFF tile server       (port 3003)
  5. Dashboard server          (port 3002)

A service whose port is already open is treated as already running and is left
alone (and is not stopped on exit). Each started service logs to
runtime/logs/<name>.log.

Usage:
  python tools/start-all.py                 # everything, with the simulator
  python tools/start-all.py --no-sim        # use the PiAware URL from config
  python tools/start-all.py --sim-args "--aircraft 100 --radius-mi 200"
"""

import argparse
import os
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import time
import webbrowser

IS_WINDOWS = os.name == "nt"
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LOG_DIR = os.path.join(ROOT, "runtime", "logs")


def seaweedfs_paths():
    """(install_dir, data_dir), matching tools/install-s3-server.py defaults."""
    if IS_WINDOWS:
        base = os.environ.get("SEAWEEDFS_HOME", r"C:\seaweedfs")
        return base, os.path.join(base, "data")
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        return "/usr/local/bin", "/data/seaweedfs"
    home = os.path.expanduser("~")
    return os.path.join(home, ".local", "bin"), os.path.join(home, "seaweedfs-data")


def seaweedfs_command():
    """The `weed server` command line, preferring the installer's launcher."""
    install_dir, data_dir = seaweedfs_paths()
    launcher = os.path.join(install_dir, "start-s3-server.cmd" if IS_WINDOWS else "start-s3-server.sh")
    if os.path.isfile(launcher):
        # Run the weed line from the launcher directly (not via cmd/sh) so that
        # stopping the process stops SeaweedFS itself.
        with open(launcher, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if "weed" in line and " server" in line:
                    return shlex.split(line, posix=not IS_WINDOWS)
    weed = os.path.join(install_dir, "weed.exe" if IS_WINDOWS else "weed")
    if not os.path.isfile(weed):
        weed = shutil.which("weed")
    if not weed:
        return None
    return [weed, "server", f"-dir={data_dir}", "-master.port=9333", "-volume.port=9334",
            "-volume.max=0", "-filer", "-filer.port=9335", "-s3", "-s3.port=9000",
            f"-s3.config={os.path.join(install_dir, 's3-config.json')}"]


def port_open(port, host="127.0.0.1"):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.5)
        return s.connect_ex((host, port)) == 0


def stop_process(proc):
    if proc.poll() is not None:
        return
    if IS_WINDOWS:
        # Kill the whole tree: node/python children don't get console signals here.
        subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    else:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            return
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()


def main():
    p = argparse.ArgumentParser(description="Start the full AirSquawk stack.")
    p.add_argument("--no-sim", action="store_true",
                   help="don't start the PiAware simulator; use the receiver URL from config")
    p.add_argument("--sim-args", default="",
                   help='extra simulator options, e.g. "--aircraft 100 --radius-mi 200"')
    p.add_argument("--no-geotiff", action="store_true", help="don't start the GeoTIFF tile server")
    p.add_argument("--no-browser", action="store_true", help="don't open the dashboard in a browser")
    p.add_argument("--timeout", type=float, default=90,
                   help="seconds to wait for each service to come up (default: 90)")
    args = p.parse_args()

    os.makedirs(LOG_DIR, exist_ok=True)
    node = shutil.which("node")
    if not node:
        sys.exit("node was not found on PATH; install Node.js first (python tools/install-nodejs.py)")

    env = os.environ.copy()
    services = []
    weed_cmd = seaweedfs_command()
    services.append(("seaweedfs", 9000, weed_cmd,
                     "SeaweedFS not found; install it with: npm run install:s3"))
    if not args.no_sim:
        sim_cmd = [sys.executable, "-X", "utf8", os.path.join("tools", "piaware-simulator.py")]
        sim_cmd += shlex.split(args.sim_args, posix=not IS_WINDOWS)
        services.append(("piaware-sim", 8080, sim_cmd, None))
        env["PIAWARE_URL"] = "http://localhost:8080/data/aircraft.json"
    services.append(("tile-proxy", 3004, [node, "tile-proxy-server.js"], None))
    if not args.no_geotiff:
        services.append(("geotiff", 3003, [node, "geotiff-server.js"], None))
    services.append(("dashboard", 3002, [node, "server.js"], None))

    started = []  # (name, proc, log handle)

    def shutdown(code=0):
        if started:
            print("\nStopping services started by this script...")
        for name, proc, log in reversed(started):
            stop_process(proc)
            log.close()
            print(f"  stopped {name}")
        sys.exit(code)

    signal.signal(signal.SIGINT, lambda *_: shutdown(0))
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, lambda *_: shutdown(0))

    for name, port, cmd, missing_msg in services:
        if port_open(port):
            print(f"  {name:<12} already running on port {port}, leaving it alone")
            continue
        if cmd is None:
            print(f"  {name:<12} ERROR: {missing_msg}")
            shutdown(1)
        log_path = os.path.join(LOG_DIR, f"{name}.log")
        log = open(log_path, "a", encoding="utf-8")
        log.write(f"\n===== started {time.strftime('%Y-%m-%d %H:%M:%S')} =====\n")
        log.flush()
        kwargs = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if IS_WINDOWS \
            else {"start_new_session": True}
        proc = subprocess.Popen(cmd, cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT,
                                stdin=subprocess.DEVNULL, **kwargs)
        started.append((name, proc, log))
        print(f"  {name:<12} starting on port {port} (log: {os.path.relpath(log_path, ROOT)})",
              end="", flush=True)

        deadline = time.time() + args.timeout
        while not port_open(port):
            if proc.poll() is not None:
                print(f"\n  {name:<12} ERROR: exited with code {proc.returncode}; see {log_path}")
                shutdown(1)
            if time.time() > deadline:
                print(f"\n  {name:<12} ERROR: not listening after {args.timeout:g}s; see {log_path}")
                shutdown(1)
            time.sleep(0.5)
            print(".", end="", flush=True)
        print(" up")

    print("\nAirSquawk is running:")
    print("  Dashboard:     http://localhost:3002")
    print("  Heatmap:       http://localhost:3002/heatmap-leaflet.html")
    print("  SeaweedFS UI:  http://localhost:9333")
    if not args.no_sim:
        print("  Simulator:     http://localhost:8080/data/aircraft.json")
    if not args.no_browser:
        webbrowser.open("http://localhost:3002")
    if not started:
        print("\nEverything was already running; nothing to stop.")
        return
    print("\nPress Ctrl+C to stop the services this script started.")

    # Report any service that dies, then keep the rest running.
    while True:
        time.sleep(2)
        for name, proc, log in started:
            if proc.poll() is not None and not getattr(proc, "_reported", False):
                proc._reported = True
                print(f"  WARNING: {name} exited with code {proc.returncode}; "
                      f"see runtime/logs/{name}.log")


if __name__ == "__main__":
    main()
