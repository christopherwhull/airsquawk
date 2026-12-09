#!/usr/bin/env python3
"""
SeaweedFS S3 Server Installer for AirSquawk
===========================================

Cross-platform (Windows / Linux / macOS) installer for the S3-compatible
object store used by the Aircraft Dashboard. Uses only the Python stdlib.

Why SeaweedFS? MinIO discontinued all community binary downloads in late 2025
(even archived releases were republished as Enterprise builds that refuse to
start without a paid license). SeaweedFS is Apache-2.0 licensed, actively
maintained, ships a single ~50 MB `weed` binary, and exposes the same S3 API,
so the dashboard's AWS SDK code works unchanged.

What it does:
  1. Downloads the latest `weed` binary for this OS/arch from GitHub releases
  2. Creates the data directory
  3. Generates (or accepts) S3 credentials and writes the S3 identity config
  4. Installs an auto-start service:
       - Windows: Scheduled Task (requires elevated shell)
       - Linux:   systemd unit (system-wide if root, per-user otherwise)
       - macOS:   LaunchAgent
  5. Starts the server (S3 API on port 9000, same as MinIO was) and waits
     for it to become healthy
  6. Creates all required AirSquawk buckets
  7. Prints the dashboard config / environment-variable snippet

Usage:
    python tools/install-s3-server.py                 # full install
    python tools/install-s3-server.py --access-key admin --secret-key "s3cret!"
    python tools/install-s3-server.py --no-service    # just binary + data dir
    python tools/install-s3-server.py --upgrade       # re-download binary
    python tools/install-s3-server.py --status        # health check only

    npm run install:s3
"""

import argparse
import getpass
import glob
import io
import json
import os
import platform
import secrets
import shutil
import stat
import string
import subprocess
import sys
import tarfile
import time
import urllib.error
import urllib.request
import zipfile

GITHUB_REPO = "seaweedfs/seaweedfs"
# Pinned fallback used when the GitHub "latest release" lookup fails.
FALLBACK_RELEASE = "4.56"

# Buckets required by the Node dashboard and the Python aircraft tracker.
BUCKETS = [
    "aircraft-data",            # Historical position data (read bucket)
    "aircraft-data-new",        # Current/live position data (write bucket)
    "output-kmls",              # KML files for Google Earth
    "flighturls",               # FlightAware URLs
    "piaware-reception-data",   # Reception records
    "icao-hex-cache",           # Aircraft type database
]

IS_WINDOWS = platform.system() == "Windows"
IS_MACOS = platform.system() == "Darwin"
IS_LINUX = platform.system() == "Linux"

GREEN, YELLOW, RED, CYAN, RESET = "\033[92m", "\033[93m", "\033[91m", "\033[96m", "\033[0m"


def info(msg):
    print(f"{CYAN}[s3-install]{RESET} {msg}")


def ok(msg):
    print(f"{GREEN}  OK{RESET} {msg}")


def warn(msg):
    print(f"{YELLOW}  WARN{RESET} {msg}")


def fail(msg):
    print(f"{RED}  FAIL{RESET} {msg}")


def platform_asset():
    """Map (OS, machine) to the SeaweedFS release asset name."""
    machine = platform.machine().lower()
    if machine in ("x86_64", "amd64"):
        arch = "amd64"
    elif machine in ("aarch64", "arm64"):
        arch = "arm64"
    elif machine.startswith("armv7") or machine == "armv6l":
        arch = "arm"
    else:
        sys.exit(f"Unsupported architecture: {machine}")

    if IS_WINDOWS:
        if arch != "amd64":
            sys.exit("SeaweedFS publishes only windows_amd64 binaries.")
        return "windows_amd64.zip"
    if IS_MACOS:
        return f"darwin_{arch}.tar.gz"
    if IS_LINUX:
        return f"linux_{arch}.tar.gz"
    sys.exit(f"Unsupported OS: {platform.system()}")


def default_paths():
    """Return (install_dir, data_dir) defaults for this platform."""
    if IS_WINDOWS:
        base = os.environ.get("SEAWEEDFS_HOME", r"C:\seaweedfs")
        return base, os.path.join(base, "data")
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        return "/usr/local/bin", "/data/seaweedfs"
    home = os.path.expanduser("~")
    return os.path.join(home, ".local", "bin"), os.path.join(home, "seaweedfs-data")


def http_get(url, timeout=30):
    req = urllib.request.Request(url, headers={"User-Agent": "airsquawk-installer"})
    return urllib.request.urlopen(req, timeout=timeout)


def resolve_release(args):
    if args.release:
        return args.release
    try:
        with http_get(f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest") as resp:
            tag = json.load(resp).get("tag_name")
        if tag:
            info(f"Latest SeaweedFS release: {tag}")
            return tag
    except (urllib.error.URLError, OSError, ValueError) as e:
        warn(f"Could not query GitHub for the latest release ({e}).")
    warn(f"Falling back to pinned release {FALLBACK_RELEASE}.")
    return FALLBACK_RELEASE


def download(url, dest, attempts=3):
    info(f"Downloading {url}")
    tmp = dest + ".part"
    last_err = None
    for attempt in range(1, attempts + 1):
        try:
            with http_get(url, timeout=120) as resp, open(tmp, "wb") as fh:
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
            return
        except (urllib.error.URLError, OSError) as e:
            last_err = e
            if os.path.exists(tmp):
                os.remove(tmp)
            if attempt < attempts:
                warn(f"Attempt {attempt}/{attempts} failed ({e}); retrying...")
                time.sleep(2)
    sys.exit(f"Download failed after {attempts} attempts: {last_err}")


def extract_weed(archive_path, install_dir):
    """Extract the single `weed` binary from the release archive."""
    exe = "weed.exe" if IS_WINDOWS else "weed"
    dest = os.path.join(install_dir, exe)
    if archive_path.endswith(".zip"):
        with zipfile.ZipFile(archive_path) as zf:
            member = next(n for n in zf.namelist() if os.path.basename(n) in ("weed", "weed.exe"))
            with zf.open(member) as src, open(dest, "wb") as out:
                shutil.copyfileobj(src, out)
    else:
        with tarfile.open(archive_path, "r:gz") as tf:
            member = next(m for m in tf.getmembers() if os.path.basename(m.name) in ("weed", "weed.exe"))
            with tf.extractfile(member) as src, open(dest, "wb") as out:
                shutil.copyfileobj(src, out)
    if not IS_WINDOWS:
        os.chmod(dest, os.stat(dest).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    os.remove(archive_path)
    ok(f"Installed {dest} ({os.path.getsize(dest) // (1024 * 1024)} MB)")
    return dest


def install_binary(args, release):
    os.makedirs(args.install_dir, exist_ok=True)
    exe = "weed.exe" if IS_WINDOWS else "weed"
    weed_path = os.path.join(args.install_dir, exe)
    if os.path.exists(weed_path) and not args.upgrade:
        ok(f"weed binary already present: {weed_path} (use --upgrade to refresh)")
        return weed_path
    asset = platform_asset()
    url = f"https://github.com/{GITHUB_REPO}/releases/download/{release}/{asset}"
    archive_path = os.path.join(args.install_dir, asset)
    download(url, archive_path)
    return extract_weed(archive_path, args.install_dir)


def resolve_credentials(args):
    access_key = args.access_key or os.environ.get("S3_ACCESS_KEY")
    secret_key = args.secret_key or os.environ.get("S3_SECRET_KEY")

    if not access_key or not secret_key:
        if sys.stdin.isatty() and not args.non_interactive:
            access_key = access_key or (input("S3 access key [airsquawk-admin]: ").strip() or "airsquawk-admin")
            secret_key = secret_key or getpass.getpass("S3 secret key (empty = auto-generate): ")
        access_key = access_key or "airsquawk-admin"

    if not secret_key:
        alphabet = string.ascii_letters + string.digits
        secret_key = "".join(secrets.choice(alphabet) for _ in range(32))
        info("Generated a random secret key (shown in the summary below).")
    return access_key, secret_key


def write_s3_config(args, access_key, secret_key):
    """SeaweedFS S3 identity file -- grants the dashboard full access."""
    cfg_path = os.path.join(args.install_dir, "s3-config.json")
    cfg = {
        "identities": [
            {
                "name": "airsquawk",
                "credentials": [{"accessKey": access_key, "secretKey": secret_key}],
                "actions": ["Admin", "Read", "Write", "List", "Tagging"],
            }
        ]
    }
    with open(cfg_path, "w", encoding="utf-8") as fh:
        json.dump(cfg, fh, indent=2)
    if not IS_WINDOWS:
        os.chmod(cfg_path, 0o600)
    ok(f"S3 identity config written: {cfg_path}" + ("" if IS_WINDOWS else " (mode 600)"))
    return cfg_path


def read_s3_config(install_dir):
    """Return (access_key, secret_key) from an existing config, if any."""
    cfg_path = os.path.join(install_dir, "s3-config.json")
    try:
        with open(cfg_path, encoding="utf-8") as fh:
            cred = json.load(fh)["identities"][0]["credentials"][0]
        return cred["accessKey"], cred["secretKey"]
    except (OSError, KeyError, IndexError, ValueError):
        return None, None


def server_args(args, cfg_path):
    """`weed server` arguments: master + volume + filer + S3 gateway.

    Internal services use the 93xx range to avoid clashing with the dashboard
    (3002), PiAware tooling, and anything on the common 8080/8888 ports.
    """
    return [
        "server",
        f"-dir={args.data_dir}",
        f"-master.port={args.master_port}",
        # Smaller volume files (default 30GB) so auto-sizing yields enough
        # writable volume slots for every bucket collection on modest disks.
        f"-master.volumeSizeLimitMB={args.volume_size_mb}",
        f"-volume.port={args.volume_port}",
        "-volume.max=0",  # size volumes automatically based on free disk
        "-filer",
        f"-filer.port={args.filer_port}",
        "-s3",
        f"-s3.port={args.port}",
        f"-s3.config={cfg_path}",
    ]


# ---------------------------------------------------------------- services

def install_service_windows(args, weed_path, cfg_path):
    launcher = os.path.join(args.install_dir, "start-s3-server.cmd")
    cmdline = subprocess.list2cmdline([weed_path] + server_args(args, cfg_path))
    with open(launcher, "w", encoding="utf-8") as fh:
        fh.write("@echo off\r\n" + cmdline + "\r\n")
    ok(f"Launcher written: {launcher}")

    cmd = [
        "schtasks", "/Create", "/F", "/TN", "SeaweedFS",
        "/SC", "ONSTART", "/RL", "HIGHEST", "/RU", "SYSTEM",
        "/TR", f'cmd.exe /c ""{launcher}""',
    ]
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        warn("Could not register the Scheduled Task (needs an elevated shell).")
        warn(f"  {result.stderr.strip()}")
        warn(f"  Re-run this script as Administrator, or start manually: {launcher}")
        return False
    ok("Scheduled Task 'SeaweedFS' registered (runs at boot as SYSTEM).")
    run = subprocess.run(["schtasks", "/Run", "/TN", "SeaweedFS"], capture_output=True, text=True)
    if run.returncode == 0:
        ok("SeaweedFS task started.")
        return True
    warn(f"Task registered but failed to start: {run.stderr.strip()}")
    return False


def install_service_linux(args, weed_path, cfg_path):
    system_wide = os.geteuid() == 0
    exec_start = subprocess.list2cmdline([weed_path] + server_args(args, cfg_path))
    unit = (
        "[Unit]\n"
        "Description=SeaweedFS S3 Object Storage (AirSquawk)\n"
        "Documentation=https://github.com/seaweedfs/seaweedfs/wiki\n"
        "After=network-online.target\nWants=network-online.target\n\n"
        "[Service]\nType=simple\n"
        f"ExecStart={exec_start}\n"
        "Restart=on-failure\nRestartSec=10\n\n"
        "[Install]\n"
        f"WantedBy={'multi-user.target' if system_wide else 'default.target'}\n"
    )
    if system_wide:
        unit_path = "/etc/systemd/system/seaweedfs.service"
        ctl = ["systemctl"]
    else:
        unit_dir = os.path.expanduser("~/.config/systemd/user")
        os.makedirs(unit_dir, exist_ok=True)
        unit_path = os.path.join(unit_dir, "seaweedfs.service")
        ctl = ["systemctl", "--user"]

    with open(unit_path, "w", encoding="utf-8") as fh:
        fh.write(unit)
    ok(f"systemd unit written: {unit_path}")

    for step in (ctl + ["daemon-reload"], ctl + ["enable", "--now", "seaweedfs"]):
        result = subprocess.run(step, capture_output=True, text=True)
        if result.returncode != 0:
            warn(f"'{' '.join(step)}' failed: {result.stderr.strip()}")
            return False
    ok("SeaweedFS service enabled and started.")
    if not system_wide:
        warn("Per-user service: run 'loginctl enable-linger $USER' so it survives logout.")
    return True


def install_service_macos(args, weed_path, cfg_path):
    plist_dir = os.path.expanduser("~/Library/LaunchAgents")
    os.makedirs(plist_dir, exist_ok=True)
    plist_path = os.path.join(plist_dir, "com.seaweedfs.weed.plist")
    prog_args = "\n".join(
        f"        <string>{a}</string>" for a in [weed_path] + server_args(args, cfg_path)
    )
    with open(plist_path, "w", encoding="utf-8") as fh:
        fh.write(f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key><string>com.seaweedfs.weed</string>
    <key>ProgramArguments</key>
    <array>
{prog_args}
    </array>
    <key>RunAtLoad</key><true/>
    <key>KeepAlive</key><true/>
    <key>StandardOutPath</key><string>/tmp/seaweedfs.log</string>
    <key>StandardErrorPath</key><string>/tmp/seaweedfs.err</string>
</dict>
</plist>
""")
    os.chmod(plist_path, 0o600)
    subprocess.run(["launchctl", "unload", plist_path], capture_output=True)
    result = subprocess.run(["launchctl", "load", plist_path], capture_output=True, text=True)
    if result.returncode != 0:
        warn(f"launchctl load failed: {result.stderr.strip()}")
        return False
    ok(f"LaunchAgent installed and loaded: {plist_path}")
    return True


def s3_responding(args, timeout=2):
    try:
        with http_get(f"http://localhost:{args.port}/", timeout=timeout):
            return True
    except urllib.error.HTTPError:
        return True
    except (urllib.error.URLError, OSError):
        return False


def start_direct(args, weed_path, cfg_path):
    """Start SeaweedFS as a detached background process (no service)."""
    log_path = os.path.join(args.install_dir, "seaweedfs.log")
    log = open(log_path, "ab")
    cmd = [weed_path] + server_args(args, cfg_path)
    kwargs = {"stdout": log, "stderr": log}
    if IS_WINDOWS:
        kwargs["creationflags"] = 0x00000008 | 0x00000200  # DETACHED | NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True
    subprocess.Popen(cmd, **kwargs)
    ok(f"SeaweedFS started in the background (log: {log_path}).")


# ---------------------------------------------------------------- verify / buckets

def wait_for_health(args, timeout=60):
    """The S3 gateway answers every request (even unauthenticated ones get an
    XML error), so any HTTP response on the S3 port means the stack is up."""
    url = f"http://localhost:{args.port}/"
    info(f"Waiting for the S3 endpoint ({url})...")
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with http_get(url, timeout=3):
                ok("S3 endpoint is responding.")
                return True
        except urllib.error.HTTPError:
            ok("S3 endpoint is responding.")
            return True
        except (urllib.error.URLError, OSError):
            pass
        time.sleep(1.5)
    fail(f"S3 endpoint did not respond within {timeout}s.")
    return False


def create_buckets(args, weed_path):
    """Create buckets through `weed shell`, then verify by listing them."""
    master = f"-master=localhost:{args.master_port}"
    script = "\n".join(f"s3.bucket.create -name {b}" for b in BUCKETS) + "\nexit\n"
    subprocess.run([weed_path, "shell", master],
                   input=script, capture_output=True, text=True, timeout=60)
    listing = subprocess.run([weed_path, "shell", master],
                             input="s3.bucket.list\nexit\n",
                             capture_output=True, text=True, timeout=60)
    output = (listing.stdout or "") + (listing.stderr or "")
    all_ok = True
    for bucket in BUCKETS:
        if bucket in output:
            ok(f"bucket: {bucket}")
        else:
            fail(f"bucket missing after create: {bucket}")
            all_ok = False
    if not all_ok:
        print(output)
    return all_ok


def build_airways_db(args):
    """Build the IFR airway routes database from FAA NASR data.

    Returns True on success, False on failure.
    """
    script = os.path.join(os.path.dirname(__file__), "build-airways-db.py")
    routes_out = os.path.join(os.path.dirname(__file__), "ifr-routes.json")

    if not os.path.exists(script):
        warn("build-airways-db.py not found; skipping airway route generation.")
        return False

    if os.path.exists(routes_out) and not args.rebuild_airways:
        ok(f"ifr-routes.json already exists (use --rebuild-airways to regenerate)")
        return True

    info("Building IFR airway routes database from FAA NASR data (~80 MB download)...")
    result = subprocess.run(
        [sys.executable, script],
        capture_output=False,   # let output stream live so user sees progress
    )
    if result.returncode == 0 and os.path.exists(routes_out):
        size_kb = os.path.getsize(routes_out) // 1024
        ok(f"Airways DB built: ifr-routes.json ({size_kb} KB)")
        return True
    warn("Airways DB build failed; simulator will use DCT (direct) routes.")
    warn("Re-run manually: python tools/build-airways-db.py")
    return False


def print_summary(args, access_key, secret_key, cfg_path, media_pack_ok=None,
                  airways_ok=None):
    if media_pack_ok is True:
        media_line = f"  {GREEN}✓{RESET} Airline logos uploaded to S3"
    elif media_pack_ok is False:
        media_line = f"  {YELLOW}⚠{RESET} Airline logos NOT uploaded (run: node tools/upload-media-pack.js)"
    else:
        media_line = f"  {YELLOW}⚠{RESET} Airline logos skipped (--no-start or --no-buckets)"

    if airways_ok is True:
        airways_line = f"  {GREEN}✓{RESET} IFR airway routes database built"
    elif airways_ok is False:
        airways_line = f"  {YELLOW}⚠{RESET} IFR routes NOT built (run: npm run build:airways)"
    else:
        airways_line = f"  {YELLOW}⚠{RESET} IFR routes skipped (use --airways to build)"

    print(f"""
{GREEN}============================================================
 SeaweedFS S3 server install complete
============================================================{RESET}
  S3 endpoint:    http://localhost:{args.port}
  Master UI:      http://localhost:{args.master_port}
  Filer UI:       http://localhost:{args.filer_port}
  Data dir:       {args.data_dir}
  Credentials:    {access_key} / {secret_key}
  Identity file:  {cfg_path}
{media_line}
{airways_line}

{CYAN}Connect the dashboard{RESET} -- set these environment variables
(or the matching values in config.json):

  S3_ENDPOINT=http://localhost:{args.port}
  S3_ACCESS_KEY={access_key}
  S3_SECRET_KEY={secret_key}

Then verify with:
  npm run validate-config
  curl http://localhost:3002/api/config

{CYAN}Recommended next steps:{RESET}
  npm run download:opensky   # download aircraft registration database (~90 MB)
  npm run build:airways      # build IFR airway routes from FAA NASR data
  npm start                  # start the AirSquawk dashboard
""")


# ---------------------------------------------------------------- media pack

def upload_media_pack(args):
    """Upload airline logos and reference data from the local media pack to S3.

    Returns True on success, False if the pack was missing or the upload failed.
    """
    packs = sorted(glob.glob(os.path.join(os.path.dirname(__file__), '..', 'media-packs', '*.zip')))
    if not packs:
        warn("No media pack found in media-packs/; skipping logo upload.")
        warn("To add logos later: node tools/upload-media-pack.js")
        return False

    info(f"Uploading media pack to S3 (bucket: aircraft-data)...")
    env = os.environ.copy()
    env['AWS_ACCESS_KEY_ID'] = args.access_key
    env['AWS_SECRET_ACCESS_KEY'] = args.secret_key
    env['S3_ENDPOINT'] = f'http://localhost:{args.port}'

    script = os.path.join(os.path.dirname(__file__), 'upload-media-pack.js')
    result = subprocess.run(['node', script], env=env, capture_output=True, text=True)
    output = (result.stdout or '').strip() + '\n' + (result.stderr or '').strip()
    output = output.strip()
    if result.returncode == 0:
        ok("Media pack uploaded successfully.")
        return True
    warn("Media pack upload failed; logos may be missing.")
    if output:
        for line in output.splitlines():
            warn(f"  {line}")
    return False


# ---------------------------------------------------------------- main

def main():
    p = argparse.ArgumentParser(description="Install the SeaweedFS S3 server for AirSquawk.")
    d_install, d_data = default_paths()
    p.add_argument("--install-dir", default=d_install, help=f"binary location (default: {d_install})")
    p.add_argument("--data-dir", default=d_data, help=f"data directory (default: {d_data})")
    p.add_argument("--access-key", help="S3 access key (default: prompt or 'airsquawk-admin')")
    p.add_argument("--secret-key", help="S3 secret key (default: prompt or auto-generate)")
    p.add_argument("--port", type=int, default=9000, help="S3 API port (default: 9000, same as MinIO used)")
    p.add_argument("--master-port", type=int, default=9333, help="SeaweedFS master port (default: 9333)")
    p.add_argument("--volume-port", type=int, default=9334, help="SeaweedFS volume port (default: 9334)")
    p.add_argument("--filer-port", type=int, default=9335, help="SeaweedFS filer port (default: 9335)")
    p.add_argument("--volume-size-mb", type=int, default=1024,
                   help="max size per volume file in MB (default: 1024; smaller sizes allow "
                        "more volume slots per disk, one set per bucket collection)")
    p.add_argument("--release", help="SeaweedFS release tag to install (default: latest from GitHub)")
    p.add_argument("--upgrade", action="store_true", help="re-download the binary even if present")
    p.add_argument("--no-service", action="store_true", help="skip auto-start service installation")
    p.add_argument("--no-buckets", action="store_true", help="skip bucket creation and media pack upload")
    p.add_argument("--no-start", action="store_true", help="install only; do not start the server")
    p.add_argument("--non-interactive", action="store_true", help="never prompt; use defaults/generated values")
    p.add_argument("--status", action="store_true", help="only check whether the S3 server responds, then exit")
    p.add_argument("--airways", action="store_true",
                   help="build IFR airway routes DB from FAA NASR data after install")
    p.add_argument("--rebuild-airways", action="store_true",
                   help="force-rebuild ifr-routes.json even if it already exists (implies --airways)")
    args = p.parse_args()
    if args.rebuild_airways:
        args.airways = True

    if IS_WINDOWS:
        os.system("")  # enable ANSI colors in legacy consoles

    if args.status:
        sys.exit(0 if wait_for_health(args, timeout=5) else 1)

    info(f"Platform: {platform.system()} {platform.machine()}")
    info(f"Install dir: {args.install_dir}")
    info(f"Data dir:    {args.data_dir}")

    release = resolve_release(args)
    weed_path = install_binary(args, release)
    os.makedirs(args.data_dir, exist_ok=True)
    ok(f"Data directory ready: {args.data_dir}")

    # Reuse previously-stored credentials on re-runs unless overridden.
    if not args.access_key:
        stored_key, stored_secret = read_s3_config(args.install_dir)
        if stored_key:
            args.access_key = stored_key
            args.secret_key = args.secret_key or stored_secret
            info("Reusing credentials from existing s3-config.json")

    access_key, secret_key = resolve_credentials(args)
    cfg_path = write_s3_config(args, access_key, secret_key)

    started = False
    if not args.no_service:
        info("Installing auto-start service...")
        if IS_WINDOWS:
            started = install_service_windows(args, weed_path, cfg_path)
        elif IS_LINUX:
            started = install_service_linux(args, weed_path, cfg_path)
        elif IS_MACOS:
            started = install_service_macos(args, weed_path, cfg_path)

    if not started and not args.no_start:
        if s3_responding(args):
            ok(f"An S3 server is already responding on port {args.port}; not starting another.")
        else:
            start_direct(args, weed_path, cfg_path)
        started = True

    media_pack_ok = None  # None = not attempted
    if started:
        healthy = wait_for_health(args)
        if healthy and not args.no_buckets:
            info("Creating AirSquawk buckets...")
            create_buckets(args, weed_path)
            media_pack_ok = upload_media_pack(args)
    else:
        warn("Server not started (--no-start); skipping health check and bucket creation.")

    airways_ok = None  # None = not attempted
    if args.airways:
        airways_ok = build_airways_db(args)

    print_summary(args, access_key, secret_key, cfg_path, media_pack_ok, airways_ok)


if __name__ == "__main__":
    main()
