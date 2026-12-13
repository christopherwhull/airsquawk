# SeaweedFS S3 Storage - Installation & Setup Guide

SeaweedFS is one S3-compatible object storage option for AirSquawk data persistence. An existing MinIO server can also be used; see [MINIO_SETUP.md](MINIO_SETUP.md) for distribution and licensing notes. The automated installer in this guide installs SeaweedFS.

## Automated Install (Recommended)

A cross-platform Python installer handles everything — binary download, data directory, credentials, auto-start service, bucket creation, and a health check:

```bash
npm run install:s3
# or directly:
python tools/install-s3-server.py
```

The installer:

- Downloads the latest `weed` binary for your OS/arch from GitHub releases
- Runs the S3 gateway on **port 9000** (the same port MinIO used), so no dashboard config changes are needed
- Prompts for credentials or generates a strong random secret key (no hardcoded `minioadmin` defaults)
- Stores the S3 identity config in `<install-dir>/s3-config.json`
- Creates all six AirSquawk buckets
- Prints the exact `S3_ENDPOINT` / `S3_ACCESS_KEY` / `S3_SECRET_KEY` values to configure the dashboard

Re-running it is safe and idempotent: it reuses the existing binary and credentials, and will not start a second server if one is already responding.

### Options

| Option | Purpose |
|--------|---------|
| `--access-key KEY --secret-key SECRET` | Set credentials (otherwise prompted / auto-generated) |
| `--install-dir DIR` / `--data-dir DIR` | Override locations (defaults: `C:\seaweedfs` on Windows; `~/.local/bin` + `~/seaweedfs-data` on Linux/macOS; `/usr/local/bin` + `/data/seaweedfs` as root) |
| `--port 9000` | S3 API port |
| `--master-port 9333` / `--volume-port 9334` / `--filer-port 9335` | Internal SeaweedFS ports |
| `--volume-size-mb MB` | Maximum size per volume (default: 1024 MB); not disk space reserved in advance |
| `--release TAG` | Pin a specific SeaweedFS release (default: latest from GitHub) |
| `--upgrade` | Re-download the binary |
| `--no-service` / `--no-buckets` / `--no-start` | Skip individual steps |
| `--non-interactive` | Never prompt; generate credentials automatically |
| `--status` | Health check only (`npm run install:s3:status`) |

### Platform notes

- **Windows**: registering the auto-start Scheduled Task requires an elevated (Administrator) shell. Without it, the installer falls back to starting the server directly and prints the path of the generated launcher (`start-s3-server.cmd`) for manual/startup use.
- **Linux (root)**: installs a system-wide systemd unit (`/etc/systemd/system/seaweedfs.service`).
- **Linux (non-root)**: installs a per-user systemd unit; run `loginctl enable-linger $USER` so it survives logout.
- **macOS**: installs a LaunchAgent (`~/Library/LaunchAgents/com.seaweedfs.weed.plist`).

## Architecture

The installer runs everything in a single process: `weed server` starts the master, volume server, filer, and S3 gateway together.

| Service | Default port | Purpose |
|---------|--------------|---------|
| S3 gateway | 9000 | What the dashboard talks to (AWS SDK) |
| Master | 9333 | Cluster coordination + web UI |
| Volume | 9334 | Blob storage |
| Filer | 9335 | File/directory metadata + web UI |

## Buckets

The installer creates these automatically (the Node server and aircraft tracker also auto-create their own on startup):

| Bucket Name | Purpose |
|------------|---------|
| `aircraft-data` | Historical position data (read bucket) |
| `aircraft-data-new` | Current/live position data (write bucket) |
| `output-kmls` | KML files for Google Earth |
| `flighturls` | FlightAware URLs |
| `piaware-reception-data` | Reception records |
| `icao-hex-cache` | Aircraft type database |

Create additional buckets with `weed shell`:

```bash
weed shell -master=localhost:9333
> s3.bucket.create -name my-bucket
> s3.bucket.list
> exit
```

## Integration with Aircraft Dashboard

Copy the endpoint and credentials printed by the installer into `config.json`:

```json5
s3: {
  endpoint: 'http://localhost:9000',
  region: 'us-east-1',
  credentials: {
    accessKeyId: '<your access key>',
    secretAccessKey: '<your secret key>',
  },
  forcePathStyle: true,
},
```

`forcePathStyle: true` (already the dashboard default) is required, just as it was for MinIO.

Verify:

```bash
npm run validate-config
curl http://localhost:3002/api/config
```

## Migrating Data from MinIO

Both servers speak the S3 API, so the existing backup tooling works for migration:

1. With MinIO still running: `npm run backup-buckets`
2. Install SeaweedFS (`npm run install:s3`) — on a different machine, or after stopping MinIO to free port 9000
3. Point `config.json` at SeaweedFS and restore: `npm run restore-buckets`

## Service Management

**Windows (Scheduled Task):**
```powershell
schtasks /Run /TN SeaweedFS
schtasks /End /TN SeaweedFS
schtasks /Query /TN SeaweedFS
```

**Linux (systemd):**
```bash
sudo systemctl status seaweedfs     # or: systemctl --user status seaweedfs
sudo journalctl -u seaweedfs -f
```

**macOS (LaunchAgent):**
```bash
launchctl list | grep seaweedfs
tail -f /tmp/seaweedfs.log
```

When started directly (no service), logs go to `<install-dir>/seaweedfs.log`.

## Troubleshooting

**Server won't start — port in use:**
```powershell
# Windows
netstat -ano | findstr :9000
```
```bash
# Linux
sudo ss -tlnp | grep :9000
```

**Check health:**
```bash
npm run install:s3:status
curl http://localhost:9333/cluster/healthz
```

**Credentials rejected:** the active identities live in `<install-dir>/s3-config.json`. Edit it and restart the server, or re-run the installer with `--access-key`/`--secret-key`.

**Disk usage:** the master UI at `http://localhost:9333` shows volume statistics. Data lives under the data directory (default `C:\seaweedfs\data` / `~/seaweedfs-data`).

## Optional aircraft log retention

Minute-by-minute aircraft logs grow over time. To preview logs older than 31 days,
select the configured live (`write`) or historical (`read`) bucket explicitly:

```bash
npm run retention:aircraft-logs -- --bucket write
npm run retention:aircraft-logs -- --bucket read
```

The preview lists eligible keys and their logical S3 size; it does not delete
anything. After reviewing the output and making a backup, add `--apply` to run
the cleanup for that bucket. Run the command manually or schedule it explicitly;
it is never run by the application automatically. It only targets minute logs
whose UTC filename timestamp **and** last modification time are older than 31
days. Hourly rollups, flight files and other objects are not deleted. Deletion
uses ETag conditions and stops on an error; prior deletions are not rolled back.
Avoid running it while importing or rewriting historical logs. Conditional
deletes require a compatible S3 server; SeaweedFS 4.57 supports them.

Removing minute logs limits detailed historical views and prevents rebuilding
rollups from those logs. S3 logical bytes are not the same as disk savings:
SeaweedFS reclaims deleted volume data during compaction, and versioned buckets
may retain older object versions.

## Additional Resources

- SeaweedFS wiki: https://github.com/seaweedfs/seaweedfs/wiki
- S3 API compatibility: https://github.com/seaweedfs/seaweedfs/wiki/Amazon-S3-API
- `weed shell` reference: https://github.com/seaweedfs/seaweedfs/wiki/weed-shell
