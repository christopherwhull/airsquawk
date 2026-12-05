#!/usr/bin/env python3
"""
Node.js Runtime Installer for AirSquawk
=======================================

Cross-platform (Windows / Linux / macOS) installer for the Node.js runtime
required by the Aircraft Dashboard. Uses only the Python standard library
and official nodejs.org distribution archives -- no admin rights needed.

What it does:
  1. Resolves the latest LTS version from nodejs.org (or a pinned --node-version)
  2. Downloads the official binary archive for this OS/arch
  3. Extracts it to a per-user location:
       - Windows: %LOCALAPPDATA%\\Programs\\nodejs  (+ adds it to the user PATH)
       - Linux/macOS non-root: ~/.local/node        (+ symlinks into ~/.local/bin)
       - Linux/macOS root:     /usr/local/node      (+ symlinks into /usr/local/bin)
  4. Verifies `node --version` and `npm --version` from the install

Usage:
    python tools/install-nodejs.py                  # latest LTS
    python tools/install-nodejs.py --node-version v24.11.0
    python tools/install-nodejs.py --upgrade        # replace existing install
    python tools/install-nodejs.py --status         # report installed version only
"""

import argparse
import json
import os
import platform
import shutil
import subprocess
import sys
import tarfile
import time
import urllib.error
import urllib.request
import zipfile

DIST_BASE = "https://nodejs.org/dist"
# Pinned fallback used when the nodejs.org index lookup fails.
FALLBACK_VERSION = "v24.11.0"

IS_WINDOWS = platform.system() == "Windows"
IS_MACOS = platform.system() == "Darwin"
IS_LINUX = platform.system() == "Linux"

GREEN, YELLOW, RED, CYAN, RESET = "\033[92m", "\033[93m", "\033[91m", "\033[96m", "\033[0m"


def info(msg):
    print(f"{CYAN}[node-install]{RESET} {msg}")


def ok(msg):
    print(f"{GREEN}  OK{RESET} {msg}")


def warn(msg):
    print(f"{YELLOW}  WARN{RESET} {msg}")


def fail(msg):
    print(f"{RED}  FAIL{RESET} {msg}")


def platform_slug():
    """Map (OS, machine) to the nodejs.org archive slug."""
    machine = platform.machine().lower()
    if machine in ("x86_64", "amd64"):
        arch = "x64"
    elif machine in ("aarch64", "arm64"):
        arch = "arm64"
    elif machine.startswith("armv7"):
        arch = "armv7l"
    else:
        sys.exit(f"Unsupported architecture: {machine}")

    if IS_WINDOWS:
        if arch not in ("x64", "arm64"):
            sys.exit("Node.js for Windows is only published for x64/arm64.")
        return f"win-{arch}", "zip"
    if IS_MACOS:
        return f"darwin-{arch}", "tar.gz"
    if IS_LINUX:
        return f"linux-{arch}", "tar.gz"
    sys.exit(f"Unsupported OS: {platform.system()}")


def default_paths():
    """Return (install_dir, bin_link_dir) defaults for this platform."""
    if IS_WINDOWS:
        base = os.environ.get("LOCALAPPDATA", os.path.expanduser("~"))
        return os.path.join(base, "Programs", "nodejs"), None
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        return "/usr/local/node", "/usr/local/bin"
    home = os.path.expanduser("~")
    return os.path.join(home, ".local", "node"), os.path.join(home, ".local", "bin")


def http_get(url, timeout=30):
    req = urllib.request.Request(url, headers={"User-Agent": "airsquawk-installer"})
    return urllib.request.urlopen(req, timeout=timeout)


def resolve_version(args):
    if args.node_version:
        v = args.node_version
        return v if v.startswith("v") else f"v{v}"
    try:
        with http_get(f"{DIST_BASE}/index.json") as resp:
            index = json.load(resp)
        for entry in index:  # newest first; "lts" is false or a codename string
            if entry.get("lts"):
                info(f"Latest Node.js LTS: {entry['version']} ({entry['lts']})")
                return entry["version"]
    except (urllib.error.URLError, OSError, ValueError, KeyError) as e:
        warn(f"Could not query nodejs.org for the latest LTS ({e}).")
    warn(f"Falling back to pinned version {FALLBACK_VERSION}.")
    return FALLBACK_VERSION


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


def extract_archive(archive_path, install_dir):
    """Extract the archive and flatten its single top-level directory."""
    staging = install_dir + ".staging"
    shutil.rmtree(staging, ignore_errors=True)
    os.makedirs(staging)
    if archive_path.endswith(".zip"):
        with zipfile.ZipFile(archive_path) as zf:
            zf.extractall(staging)
    else:
        with tarfile.open(archive_path, "r:gz") as tf:
            tf.extractall(staging)
    entries = os.listdir(staging)
    if len(entries) != 1:
        sys.exit(f"Unexpected archive layout: {entries}")
    extracted_root = os.path.join(staging, entries[0])
    shutil.rmtree(install_dir, ignore_errors=True)
    os.makedirs(os.path.dirname(install_dir), exist_ok=True)
    os.replace(extracted_root, install_dir)
    shutil.rmtree(staging, ignore_errors=True)
    os.remove(archive_path)
    ok(f"Extracted to {install_dir}")


def node_paths(install_dir):
    """Return (node, npm) executable paths inside the install dir."""
    if IS_WINDOWS:
        return os.path.join(install_dir, "node.exe"), os.path.join(install_dir, "npm.cmd")
    return os.path.join(install_dir, "bin", "node"), os.path.join(install_dir, "bin", "npm")


def add_to_user_path_windows(install_dir):
    """Append install_dir to the per-user PATH (registry) if missing."""
    import ctypes
    import winreg

    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment", 0,
                        winreg.KEY_READ | winreg.KEY_WRITE) as key:
        try:
            path_val, kind = winreg.QueryValueEx(key, "Path")
        except FileNotFoundError:
            path_val, kind = "", winreg.REG_EXPAND_SZ
        parts = [p for p in path_val.split(";") if p]
        if any(p.rstrip("\\").lower() == install_dir.rstrip("\\").lower() for p in parts):
            ok("Install dir already on the user PATH.")
            return
        winreg.SetValueEx(key, "Path", 0, kind, ";".join(parts + [install_dir]))
    # Tell running shells/Explorer that the environment changed.
    ctypes.windll.user32.SendMessageTimeoutW(0xFFFF, 0x001A, 0, "Environment", 2, 5000, None)
    ok(f"Added to user PATH: {install_dir} (new terminals will pick it up)")


def link_binaries_unix(install_dir, bin_dir):
    os.makedirs(bin_dir, exist_ok=True)
    for name in ("node", "npm", "npx", "corepack"):
        src = os.path.join(install_dir, "bin", name)
        if not os.path.exists(src):
            continue
        link = os.path.join(bin_dir, name)
        if os.path.islink(link) or os.path.exists(link):
            os.remove(link)
        os.symlink(src, link)
    ok(f"Symlinked node/npm/npx into {bin_dir}")
    if bin_dir not in os.environ.get("PATH", "").split(os.pathsep):
        warn(f"{bin_dir} is not on your PATH; add it to your shell profile.")


def check_ps_policy(args):
    """npm ships an npm.ps1 shim that PowerShell refuses to run under the
    default Restricted execution policy. Detect that and (optionally) fix it."""
    try:
        result = subprocess.run(
            ["powershell", "-NoProfile", "-Command", "Get-ExecutionPolicy"],
            capture_output=True, text=True, timeout=30)
        policy = (result.stdout or "").strip()
    except (OSError, subprocess.TimeoutExpired):
        return
    if policy not in ("Restricted", "AllSigned", "Undefined"):
        return
    if args.set_ps_policy:
        result = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             "Set-ExecutionPolicy -Scope CurrentUser RemoteSigned -Force"],
            capture_output=True, text=True, timeout=30)
        if result.returncode == 0:
            ok("PowerShell execution policy set to RemoteSigned (CurrentUser).")
        else:
            warn(f"Could not set execution policy: {(result.stderr or '').strip()}")
    else:
        warn(f"PowerShell execution policy is '{policy}': 'npm' will fail in PowerShell")
        warn("  (npm.cmd still works). Fix with one of:")
        warn("    Set-ExecutionPolicy -Scope CurrentUser RemoteSigned")
        warn("    python tools/install-nodejs.py --set-ps-policy")


def run_version(exe):
    try:
        result = subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=60)
        if result.returncode == 0:
            return result.stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        pass
    return None


def verify(install_dir):
    node, npm = node_paths(install_dir)
    node_v = run_version(node)
    npm_v = run_version(npm)
    if node_v:
        ok(f"node {node_v}")
    else:
        fail(f"node not runnable at {node}")
    if npm_v:
        ok(f"npm {npm_v}")
    else:
        fail(f"npm not runnable at {npm}")
    return bool(node_v and npm_v)


def status(install_dir):
    node, _ = node_paths(install_dir)
    installed = run_version(node)
    on_path = shutil.which("node")
    if installed:
        ok(f"Node.js {installed} installed at {install_dir}")
    else:
        fail(f"Node.js not found at {install_dir}")
    if on_path:
        ok(f"'node' resolves on PATH: {on_path} ({run_version(on_path)})")
    else:
        warn("'node' is not on PATH in this shell (new terminals pick up PATH changes).")
    return bool(installed or on_path)


def main():
    p = argparse.ArgumentParser(description="Install the Node.js runtime for AirSquawk.")
    d_install, d_bin = default_paths()
    p.add_argument("--install-dir", default=d_install, help=f"install location (default: {d_install})")
    p.add_argument("--node-version", help="exact version to install, e.g. v24.11.0 (default: latest LTS)")
    p.add_argument("--upgrade", action="store_true", help="replace an existing install")
    p.add_argument("--no-path", action="store_true", help="skip PATH/symlink setup")
    p.add_argument("--set-ps-policy", action="store_true",
                   help="Windows: set PowerShell execution policy to RemoteSigned (CurrentUser) so 'npm' works in PowerShell")
    p.add_argument("--status", action="store_true", help="report the installed version, then exit")
    args = p.parse_args()

    if IS_WINDOWS:
        os.system("")  # enable ANSI colors in legacy consoles

    if args.status:
        sys.exit(0 if status(args.install_dir) else 1)

    node, _ = node_paths(args.install_dir)
    existing = run_version(node)
    if existing and not args.upgrade:
        ok(f"Node.js {existing} already installed at {args.install_dir} (use --upgrade to replace)")
        if not args.no_path:
            if IS_WINDOWS:
                add_to_user_path_windows(args.install_dir)
            else:
                link_binaries_unix(args.install_dir, d_bin)
        result = verify(args.install_dir)
        if IS_WINDOWS:
            check_ps_policy(args)
        sys.exit(0 if result else 1)

    slug, ext = platform_slug()
    version = resolve_version(args)
    info(f"Platform: {slug}")
    info(f"Install dir: {args.install_dir}")

    archive_name = f"node-{version}-{slug}.{ext}"
    archive_path = os.path.join(os.path.dirname(args.install_dir) or ".", archive_name)
    os.makedirs(os.path.dirname(args.install_dir) or ".", exist_ok=True)
    download(f"{DIST_BASE}/{version}/{archive_name}", archive_path)
    extract_archive(archive_path, args.install_dir)

    if not args.no_path:
        if IS_WINDOWS:
            add_to_user_path_windows(args.install_dir)
        else:
            link_binaries_unix(args.install_dir, d_bin)

    if not verify(args.install_dir):
        sys.exit(1)
    if IS_WINDOWS:
        check_ps_policy(args)

    node_exe, npm_exe = node_paths(args.install_dir)
    print(f"""
{GREEN}============================================================
 Node.js install complete
============================================================{RESET}
  node:  {node_exe}
  npm:   {npm_exe}

Open a new terminal (so PATH changes apply), then set up the dashboard:
  cd {os.path.dirname(os.path.dirname(os.path.abspath(__file__)))}
  npm install
  npm start
""")


if __name__ == "__main__":
    main()
