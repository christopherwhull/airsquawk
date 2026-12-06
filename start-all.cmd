@echo off
rem ============================================================
rem  AirSquawk full-stack launcher (double-click friendly).
rem  Runs tools\start-all.py, which starts, in order:
rem    - SeaweedFS S3 server   (port 9000)
rem    - PiAware simulator     (port 8080)
rem    - Tile proxy server     (port 3004)
rem    - GeoTIFF tile server   (port 3003)
rem    - Dashboard server      (port 3002)
rem  Services already running are left alone. Close this window or
rem  press Ctrl+C to stop the services it started.
rem  Extra options are passed through, e.g.:  start-all.cmd --no-sim
rem ============================================================
title AirSquawk
cd /d "%~dp0"
python -X utf8 tools\start-all.py %*
pause
