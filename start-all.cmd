@echo off
rem ============================================================
rem  AirSquawk full-stack launcher
rem  Starts every local service in its own window:
rem    - SeaweedFS S3 server   (ports 9000/9333/9334/9335)
rem    - PiAware simulator     (port 8080)
rem    - Tile proxy server     (port 3004)
rem    - Dashboard server      (port 3002)
rem  Usage: double-click, or run `start-all.cmd` from a terminal.
rem ============================================================
title AirSquawk Launcher
cd /d "%~dp0"

echo.
echo === AirSquawk stack launcher ===
echo.

if exist "C:\seaweedfs\start-s3-server.cmd" (
    echo Starting SeaweedFS S3 server...
    start "SeaweedFS S3 (9000)" "C:\seaweedfs\start-s3-server.cmd"
) else (
    echo [WARN] C:\seaweedfs\start-s3-server.cmd not found.
    echo        Run: python tools\install-s3-server.py
)

echo Starting PiAware simulator...
start "PiAware Simulator (8080)" cmd /k python tools\piaware-simulator.py

echo Starting tile proxy server...
start "Tile Proxy (3004)" cmd /k node tile-proxy-server.js

echo Starting dashboard server...
start "AirSquawk Dashboard (3002)" cmd /k "set PIAWARE_URL=http://localhost:8080/data/aircraft.json&& node server.js"

echo.
echo All services launching in their own windows.
echo Dashboard:      http://localhost:3002
echo Heatmap:        http://localhost:3002/heatmap-leaflet.html
echo SeaweedFS UI:   http://localhost:9333
echo.
pause
