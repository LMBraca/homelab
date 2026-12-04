# bracas homelab

Personal homelab on Ubuntu 22.04 (`bracas`, Tailscale `100.87.156.88` /
`bracas.tailb8843e.ts.net`). Checked out on the server at `/opt/homelab`.

> Last synced with the deployed server state on **Dec 3, 2026**
> (branch `sync/server-state-2026-12-03`).

## Stack

| Service | Location | Port | Description |
|---|---|---|---|
| Home Assistant | `digitaltwin/` | 8123 | IoT hub + digital twin entities (host network) |
| Mosquitto MQTT | `digitaltwin/` | 1883, 9001 | IoT message broker (9001 = websockets) |
| Zigbee2MQTT | `digitaltwin/` | 8080 | Zigbee bridge (enabled; USB dongle installed, `restart: unless-stopped`) |
| Digital Twin API | `digitaltwin/api/` | 8000 | REST API for 3D house model |
| Digital Twin Frontend | `digitaltwin/frontend/` | 8090 | Three.js 3D viewer (nginx static + API proxy) |
| Dashboard API | `homelab-dashboard/api/` | 8787 | Flask dashboard — backup, glances, tailscale, HA |
| Homepage | `homelab-dashboard/` | 3000 (localhost-only) | Internal service dashboard — reach it via Caddy :8088 |
| Glances | `homelab-dashboard/` | 61208 (localhost-only) | Server monitoring agent |
| Caddy | `caddy/` (host package) | 8088 | Reverse proxy (HTTP basic auth) → Homepage :3000 |
| Daytrader | `daytrader/` | 8800 | Strategy-race paper trader (mock accounts, real data) + dashboard |
| Solsniper | `solsniper/` | 8801 | Solana memecoin bot, **paper mode only** + dashboard |
| devrules | `devrules/` | 8799 | Shared Claude project-context store (MCP server) |
| GroupVoyage DB | `groupvoyage/` | 5432, 6379 (localhost-only) | PostGIS 16 + Redis 7 for the GroupVoyage app |
| Nextcloud | snap `nextcloud` | 80 | File storage (not in this repo; see below) |
| Netdata | host package | 19999 | Metrics (not in this repo; unit is masked, see below) |

Removed: **Pi-hole** (Dec 3, 2026). The tailnet no longer uses it for DNS
(it broke phones on cellular when Tailscale had no cellular access). Its
config was archived on the server at
`/opt/homelab/backups/pihole-etc-pihole-20261203.tar.gz`. The host's
`systemd-resolved` still has `DNSStubListener=no` (left over from Pi-hole);
`/etc/resolv.conf` is managed by Tailscale (100.100.100.100 → 1.1.1.1 / router).

Backup server (`bracasbck`, separate laptop): port 8081 — see below.

---

## Dashboard API (`homelab-dashboard/api/`)

Flask app at `:8787`. `dashboard.html` is baked into the image via `COPY` in the
Dockerfile — changes require `up -d --build dashboard-api`.

The container mounts `/var/run/tailscale` (the directory, read-only) rather than
the `tailscaled.sock` file. A file bind-mount goes stale whenever tailscaled
restarts, which broke `/api/tailscale/peers`.

| Endpoint | Method | Description |
|---|---|---|
| `GET /` | GET | Serves `dashboard.html` |
| `/api/glances/<server>` | GET | Glances stats for `main` or `backup` |
| `/api/tailscale/peers` | GET | Tailscale peer list with online status |
| `/api/backup/status` | GET | Last result of the bracasbck rsync backup (`backup-last.json`) |
| `/api/backup/live` | GET | Live backup progress (`backup-live.json`) |
| `/api/backup/trigger` | POST | Triggers a manual backup on the backup server |
| `/api/ha/devices` | GET | All Home Assistant entity states |
| `/api/ha/control` | POST | Toggle/control a HA entity |
| `/api/nextcloud-disk-fields` | GET | Nextcloud data directory disk usage |
| `/api/backup-disk-fields` | GET | Backup server root disk usage (via Glances) |

The `/api/pihole/summary` endpoint is still in the code but unused since
Pi-hole was removed.

Homepage's `services.yaml` is generated every minute by
`homelab-build-services.timer` → `homelab-dashboard/build_services.sh`
(`services.static.yaml` + a generated Tailscale device list).

## Digital Twin (`digitaltwin/`)

Three.js 3D home viewer integrated into the main dashboard as a tab.

- **Frontend** at `:8090` — nginx serving static files from `frontend/` (volume-mounted)
- **API** at `:8000` — Flask with SQLite for device registry and 3D positions

The frontend proxies `/api/` and `/health` to the API container via nginx.

## GroupVoyage data services (`groupvoyage/`)

The original compose directory (`/home/luis/claude-builds/groupvoyage`) was
deleted, leaving the containers orphaned. `groupvoyage/docker-compose.yml` was
reconstructed from `docker inspect` on Dec 3, 2026. It uses the existing named
volumes `groupvoyage_postgres_data` / `groupvoyage_redis_data` (declared
`external`), and binds both ports to `127.0.0.1` only (Redis has no password).
Credentials go in `groupvoyage/.env` (see `.env.example`).

## Daytrader / Solsniper

Paper-trading bots, built from their folders (`docker compose up -d --build`).
Runtime state is **not** in git: `data/` (SQLite), `logs/`, `*.pkl` caches and
`.env` (solsniper RPC endpoints / wallet secret, see `solsniper/.env.example`).

## Backups

Two independent jobs copy Nextcloud to `bracasbck` (`100.90.102.52`, Tailscale):

1. **restic (nightly, 12:00 AM PT)** — `nextcloud-backup.timer` →
   `scripts/backup/nextcloud_restic_backup.sh` (installed as
   `/usr/local/bin/nextcloud_restic_backup.sh`). Puts Nextcloud in maintenance
   mode, runs `restic backup` over SFTP to
   `bracasbck:/srv/backups/restic-nextcloud`, then `forget --prune`
   (14 daily / 8 weekly / 12 monthly). A `trap` always turns maintenance mode
   off, even when the backup fails. It never auto-inits a repo. The password
   lives in `/root/.restic_nextcloud_pass` (not in git). Status goes to
   `/var/lib/nextcloud-backup-status/status.json`. The drop-in sets `HOME=/root` for the
   restic cache.
2. **rsync + DB export (daily, 10:50 AM PT, runs on bracasbck)** —
   `bracasbck:/home/luis/backup-nextcloud.sh` rsyncs the data/config and runs
   `nextcloud.export -abc` on bracas over SSH. Status is served on
   `bracasbck:8081` (Flask, `backup-live-http.service`, files in
   `/home/luis/backup-dashboard/`). Not in this repo.

`bracasbck` has a single old 1 TB laptop HDD holding both copies.

| Endpoint | Port | Description |
|---|---|---|
| `/run-backup` | 8081 | POST — triggers `backup-nextcloud.sh` |
| `/backup-status` | 8081 | GET — `{"running": true/false}` |
| `/backup-live.json` | 8081 | GET — written by script while running |
| `/backup-last.json` | 8081 | GET — written by script on completion |

## Reliability / crash protection (added Dec 4, 2026)

**What happened:** on Dec 3, 2026 at 11:13 PM the server stopped responding. It is a
laptop (HP 14-dk1xxx) and its AC power was lost around 8:15 PM; the battery
drained from 94% to 2% (UPower history), then UPower's default
`CriticalPowerAction=HybridSleep` put it to sleep, which looks like a freeze.
There were no OOM kills, I/O errors or hung-task messages.

Protections in this repo (`systemd/`, `etc/`):

| File | Effect |
|---|---|
| `etc/UPower/UPower.conf` | Low battery: clean **PowerOff** at 10% (was hybrid-sleep). |
| `systemd` masks (`sleep/suspend/hibernate/hybrid-sleep.target`) | The server can never go to sleep. |
| `systemd/journald.conf.d/10-persistent.conf` | Persistent journal (max 1 GB) so the next incident is diagnosable. |
| `systemd/system.conf.d/10-watchdog.conf` + `systemd/sp5100-tco-watchdog.service` | Hardware watchdog (AMD `sp5100_tco`; Ubuntu blacklists it, so a unit loads it and re-execs PID 1). A hung PID 1 reboots the box after 60 s. |
| `systemd/sysctl.d/90-homelab.conf` | `kernel.panic=10`, `panic_on_oops=1`, `vm.swappiness=60`, `vm.overcommit_memory=1`. |
| `etc/default/earlyoom` + `zram-config` package | earlyoom kills runaway processes before the box thrashes; 1.6 GB compressed zram swap in front of the HDD swap file. |

Install: `sudo apt install earlyoom zram-config`, copy the files to the same paths
under `/`, then `sudo systemctl daemon-reload && sudo systemctl enable --now sp5100-tco-watchdog earlyoom upower`
and `sudo systemctl mask sleep.target suspend.target hibernate.target hybrid-sleep.target`.

Not automatable (needs hands on the machine): BIOS "restore on AC power loss = power on"
(HP laptops often lack it), a small UPS, moving root/Docker to the unused 250 GB NVMe,
more RAM (3.2 GB is tight).

Note: the `nextcloud` snap auto-refreshed from 34.0.2 to 35.0.3 on Dec 3 (a major
jump). Consider `sudo snap refresh --hold nextcloud` and refreshing on purpose
(restic snapshot first).

## Nextcloud / Netdata (not managed here)

- **Nextcloud** is the `nextcloud` snap (data in `/var/snap/nextcloud/common`).
  `nextcloud/config/autoconfig.php` is the only config kept here. Never commit
  `config.php` (it holds secrets).
- **Netdata** is installed from the host package (`/usr/sbin/netdata`, port 19999).
  `netdata.service` and `netdata-updater.timer` are **masked**, so it does not
  start after a reboot. Unmask it if you want it back.

## systemd units, timers, cron (`systemd/`, `scripts/`)

| Unit | Purpose |
|---|---|
| `systemd/nextcloud-backup.{service,timer}` + `nextcloud-backup.service.d/override.conf` | Nightly restic backup |
| `systemd/homelab-build-services.{service,timer}` | Rebuild Homepage `services.yaml` every minute |
| `scripts/claude-ideas/claude-limits-refresh.{path,service}` + `.service.d/override.conf` | Dashboard "Refresh now" for Claude limits |
| `systemd/sysctl.d/90-homelab.conf` | `vm.overcommit_memory=1` (Redis), `vm.swappiness=20` |

Install: `sudo cp` into `/etc/systemd/system/` (drop-in dirs included), then
`sudo systemctl daemon-reload && sudo systemctl enable --now <timer|path>`.
`fetch-backup-live.{service,timer}` (called a missing
`/home/luis/unified-dashboard/fetch-backup-live.sh` every 2 s) is disabled and
not kept. The legacy host `dashboard-api.service` was retired (the container
replaced it).

User crontab: `scripts/claude-ideas/crontab-entries.txt`. On the server the
`claude-idea-generator.sh` lines are currently **commented out (paused)**.

## Secrets (NOT in this repo)

- `digitaltwin/api/.env` — `HA_TOKEN`, `HA_URL`
- `homelab-dashboard/api/dashboard-api.env` — `HA_TOKEN`, `NEXTCLOUD_DATA_DIR`, ...
- `groupvoyage/.env` — Postgres credentials
- `solsniper/.env` — RPC endpoints / wallet secret
- `/root/.restic_nextcloud_pass`, Claude account dirs, `oauth-tokens.env`

## Restore on a new server

```bash
git clone git@github.com:LMBraca/homelab.git /opt/homelab

# Secrets (from your secret store)
cp ~/secrets/digitaltwin.env      /opt/homelab/digitaltwin/api/.env
cp ~/secrets/dashboard-api.env    /opt/homelab/homelab-dashboard/api/dashboard-api.env
cp ~/secrets/groupvoyage.env      /opt/homelab/groupvoyage/.env
cp ~/secrets/solsniper.env        /opt/homelab/solsniper/.env

# Start services
cd /opt/homelab/digitaltwin        && docker compose up -d
cd /opt/homelab/homelab-dashboard  && docker compose up -d --build
cd /opt/homelab/groupvoyage        && docker compose up -d
cd /opt/homelab/daytrader          && docker compose up -d --build
cd /opt/homelab/solsniper          && docker compose up -d --build
cd /opt/homelab/devrules           && docker compose up -d --build

# Caddy
sudo cp /opt/homelab/caddy/Caddyfile /etc/caddy/Caddyfile
sudo systemctl reload caddy

# systemd units + sysctl
sudo cp -r /opt/homelab/systemd/*.service /opt/homelab/systemd/*.timer /opt/homelab/systemd/*.d /etc/systemd/system/
sudo cp /opt/homelab/systemd/sysctl.d/90-homelab.conf /etc/sysctl.d/ && sudo sysctl --system
sudo install -m 755 /opt/homelab/scripts/backup/nextcloud_restic_backup.sh /usr/local/bin/
sudo systemctl daemon-reload
sudo systemctl enable --now nextcloud-backup.timer homelab-build-services.timer
```

Line endings: the repo is LF (`.gitattributes`). A Windows-side sync on Jun 16,
2026 had turned every file into CRLF, which broke every shell script
(`/usr/bin/env: 'bash\r'`), including the claude-ideas crons and the Homepage
generator, until Dec 3, 2026.
