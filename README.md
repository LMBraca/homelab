# bracas homelab

Personal homelab on Ubuntu 22.04 (`bracas`, Tailscale `100.87.156.88` /
`bracas.tailb8843e.ts.net`). Checked out on the server at `/opt/homelab`.

> Last synced with the deployed server state on **Dec 3, 2026**
> (branch `sync/server-state-2026-12-03`).

## Stack

| Service | Location | Port | Description |
|---|---|---|---|
| Home Assistant | `digitaltwin/` | 8123 | IoT hub (host network). Only HA remains in this folder; the folder name is kept so the compose project does not change |
| Dashboard API | `homelab-dashboard/api/` | 8787 (localhost-only) | Flask dashboard — backup, glances, tailscale, HA. Reach it via Caddy on the same port |
| Homepage | `homelab-dashboard/` | 3000 (localhost-only) | Internal service dashboard — reach it via Caddy :8088 |
| Glances | `homelab-dashboard/` | 61208 (localhost-only) | Server monitoring agent |
| Caddy | `caddy/` (host package) | 8088, 8787, 8799 | Serves Homepage, the dashboard and devrules on the Tailscale address |
| devrules | `devrules/` | 8799 (localhost-only) | Shared Claude project-context store (MCP server). Reach it via Caddy on the same port |
| GroupVoyage DB | `groupvoyage/` | 5432, 6379 (localhost-only) | PostGIS 16 + Redis 7 for the GroupVoyage app |
| Nextcloud | snap `nextcloud` | 80 | File storage (not in this repo; see below) |

Removed on Dec 4, 2026 (cleanup): **Digital Twin** (API, 3D viewer, and its placeholder
Home Assistant helpers), **Zigbee2MQTT**, **Mosquitto**, **Daytrader**, **Solsniper**,
**Netdata** (purged on both servers), the ffmpeg and LXD snaps, VS Code server, open-vm-tools
and the Pi-hole archive. The Daytrader and Solsniper source is still in git history before
the cleanup commit.

Removed earlier: **Pi-hole** (Dec 3, 2026). The tailnet no longer uses it for DNS
(it broke phones on cellular when Tailscale had no cellular access). The host's
`systemd-resolved` still has `DNSStubListener=no` (left over from Pi-hole);
`/etc/resolv.conf` is managed by Tailscale (100.100.100.100 → 1.1.1.1 / router).

Backup server (`bracasbck`, separate laptop): port 8081 — see below.

---

## Caddy (`caddy/`)

Homepage, the dashboard and devrules listen on localhost only. Caddy serves them on the
server's Tailscale address. Homepage and the dashboard ask for a login. devrules answers
only listed devices, because programs use it. The login hash and the device list are in
`/etc/caddy/homelab.private` on the server, never in git.

- **First setup or a new password:** `sudo /opt/homelab/caddy/install.sh <device IP> <device IP>`,
  with the Tailscale IPs of the machines that run Claude Code. It checks the result and puts
  the previous setup back if something fails.
- **New device for devrules:** add its IP to the `devices` list in that file, then
  `sudo systemctl reload caddy`.
- **Changed `Caddyfile`:** `sudo cp /opt/homelab/caddy/Caddyfile /etc/caddy/ && sudo systemctl reload caddy`.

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
| `/api/projects/status` | GET | Daily project check: results, routine and morning reports |
| `/api/projects/summary` | GET | Flat summary of the same check for the Homepage widget |

The `/api/pihole/summary` endpoint is still in the code but unused since
Pi-hole was removed.

The **projects** tab (`:8787/#projects`) shows the daily check of the Vercel projects.
The check is `scripts/project-status/daily.py`, run by `luis`'s crontab at 8:10 AM
(`10 8 * * *`). It only reads: Vercel, GitHub, domains, databases and the app stores.
Claude (accounts 1 and 3) reads the site errors and writes the report; without
Claude a plain report is written. Results are in `/home/luis/project-status`
(mounted read-only) and keys in `/home/luis/.config/project-status`. Neither is in
git because the repo is public. Add or replace keys with `scripts/project-status/add-keys.sh`.

Homepage's `services.yaml` is generated every minute by
`homelab-build-services.timer` → `homelab-dashboard/build_services.sh`
(`services.static.yaml` + a generated Tailscale device list).

## Home Assistant (`digitaltwin/`)

`digitaltwin/docker-compose.yml` now runs only Home Assistant (`ha-config/`). Its
`configuration.yaml` is the stock default config; the simulated Digital Twin
helpers were removed Dec 4, 2026. The previous compose file is kept as
`docker-compose.yml.bak-20261204-cleanup`.

## GroupVoyage data services (`groupvoyage/`)

The original compose directory (`/home/luis/claude-builds/groupvoyage`) was
deleted, leaving the containers orphaned. `groupvoyage/docker-compose.yml` was
reconstructed from `docker inspect` on Dec 3, 2026. It uses the existing named
volumes `groupvoyage_postgres_data` / `groupvoyage_redis_data` (declared
`external`), and binds both ports to `127.0.0.1` only (Redis has no password).
Credentials go in `groupvoyage/.env` (see `.env.example`).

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

## Nextcloud (not managed here)

- **Nextcloud** is the `nextcloud` snap (data in `/var/snap/nextcloud/common`).
  `nextcloud/config/autoconfig.php` is the only config kept here. Never commit
  `config.php` (it holds secrets).
- Netdata was purged on Dec 4, 2026 (both servers).

## systemd units, timers, cron (`systemd/`, `scripts/`)

| Unit | Purpose |
|---|---|
| `systemd/nextcloud-backup.{service,timer}` + `nextcloud-backup.service.d/override.conf` | Nightly restic backup |
| `systemd/homelab-build-services.{service,timer}` | Rebuild Homepage `services.yaml` every minute |
| `scripts/claude-ideas/claude-limits-refresh.{path,service}` + `.service.d/override.conf` | Dashboard "Refresh now" for Claude limits |
| `systemd/sysctl.d/90-homelab.conf` | `vm.overcommit_memory=1` (Redis), `vm.swappiness=20` |
| `systemd/sysctl.d/91-caddy.conf` | Lets Caddy start before Tailscale has its address (installed by `caddy/install.sh`) |

Install: `sudo cp` into `/etc/systemd/system/` (drop-in dirs included), then
`sudo systemctl daemon-reload && sudo systemctl enable --now <timer|path>`.
`fetch-backup-live.{service,timer}` (called a missing
`/home/luis/unified-dashboard/fetch-backup-live.sh` every 2 s) is disabled and
not kept. The legacy host `dashboard-api.service` was retired (the container
replaced it).

Scheduling is split: the nightly restic backup and the Homepage `services.yaml`
rebuild run as **systemd timers** (not cron). The user crontab
(`scripts/claude-ideas/crontab-entries.txt`) holds only the Claude jobs: hourly
limits fetch, daily keep-alive, hourly alert check and the 5-minute session warmer.
The old idea-generator cron and `claude-idea-generator.sh` were removed. The
dashboard's build feature is still live (`build-watcher.sh` as a user systemd
service plus `run-build.sh`).

## Secrets (NOT in this repo)

- `homelab-dashboard/api/dashboard-api.env` — `HA_TOKEN`, `NEXTCLOUD_DATA_DIR`, ...
- `groupvoyage/.env` — Postgres credentials
- `/root/.restic_nextcloud_pass`, Claude account dirs, `oauth-tokens.env`
- `/etc/caddy/homelab.private` — login hash and devrules device list, made by `caddy/install.sh`

## Restore on a new server

```bash
git clone git@github.com:LMBraca/homelab.git /opt/homelab

# Secrets (from your secret store)
cp ~/secrets/dashboard-api.env    /opt/homelab/homelab-dashboard/api/dashboard-api.env
cp ~/secrets/groupvoyage.env      /opt/homelab/groupvoyage/.env

# Start services
cd /opt/homelab/digitaltwin        && docker compose up -d
cd /opt/homelab/homelab-dashboard  && docker compose up -d --build
cd /opt/homelab/groupvoyage        && docker compose up -d
cd /opt/homelab/devrules           && docker compose up -d --build

# Caddy (asks for a new password; the IPs are the machines that run Claude Code)
sudo /opt/homelab/caddy/install.sh <device IP> <device IP>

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
