#!/usr/bin/env bash
set -euo pipefail

# ===== Settings =====
BACKUP_HOST="100.90.102.52"
BACKUP_USER="restic"
RESTIC_REPO="sftp:${BACKUP_USER}@${BACKUP_HOST}:/srv/backups/restic-nextcloud"
RESTIC_PASSWORD_FILE="/root/.restic_nextcloud_pass"

STATUS_DIR="/var/lib/nextcloud-backup-status"
STATUS_JSON="${STATUS_DIR}/status.json"
LOG_FILE="${STATUS_DIR}/last-run.log"

# What to back up (Nextcloud SNAP)
PATHS_TO_BACKUP=(
  "/var/snap/nextcloud/current"
  "/var/snap/nextcloud/common"
)

# Retention policy (keeps deleted files via snapshots)
KEEP_DAILY=14
KEEP_WEEKLY=8
KEEP_MONTHLY=12
# ====================

timestamp() { date -u +"%Y-%m-%dT%H:%M:%SZ"; }

STATUS_WRITTEN=0
write_status () {
  local status="$1"
  local msg="$2"
  STATUS_WRITTEN=1
  mkdir -p "$STATUS_DIR"
  cat >"$STATUS_JSON" <<JSON
{"time_utc":"$(timestamp)","status":"$status","message":$(python3 -c 'import json,sys; print(json.dumps(sys.argv[1]))' "$msg")}
JSON
}

# Always leave Nextcloud out of maintenance mode when the script exits (success or failure)
on_exit() {
  local rc=$?
  trap - EXIT
  set +e
  echo "Exit handler: ensuring Nextcloud maintenance mode is OFF (exit code $rc)..." | tee -a "$LOG_FILE"
  sudo nextcloud.occ maintenance:mode --off 2>&1 | tee -a "$LOG_FILE"
  if [[ $rc -ne 0 && $STATUS_WRITTEN -eq 0 ]]; then
    write_status "error" "Backup failed (exit code $rc); see $LOG_FILE"
  fi
  echo "=== Backup exit: $(timestamp) code=$rc ===" | tee -a "$LOG_FILE"
  exit $rc
}
trap on_exit EXIT
trap 'exit 143' TERM
trap 'exit 130' INT

mkdir -p "$STATUS_DIR"
echo "=== Backup start: $(timestamp) ===" | tee "$LOG_FILE"

if [[ ! -f "$RESTIC_PASSWORD_FILE" ]]; then
  write_status "error" "Missing restic password file: $RESTIC_PASSWORD_FILE"
  exit 1
fi

# Maintenance mode ON (prevents user writes during backup)
echo "Enabling Nextcloud maintenance mode..." | tee -a "$LOG_FILE"
sudo nextcloud.occ maintenance:mode --on | tee -a "$LOG_FILE"

# Verify the repo is readable. Never auto-init: fail closed instead.
echo "Checking restic repo..." | tee -a "$LOG_FILE"
if ! RESTIC_PASSWORD_FILE="$RESTIC_PASSWORD_FILE" restic -r "$RESTIC_REPO" snapshots >/dev/null 2>>"$LOG_FILE"; then
  echo "ERROR: cannot read restic repo $RESTIC_REPO. Not initializing a new repo; aborting." | tee -a "$LOG_FILE"
  write_status "error" "Cannot read restic repo at $RESTIC_REPO (auto-init disabled)"
  exit 1
fi

# Backup
echo "Running restic backup..." | tee -a "$LOG_FILE"
RESTIC_PASSWORD_FILE="$RESTIC_PASSWORD_FILE" \
restic -r "$RESTIC_REPO" backup \
  "${PATHS_TO_BACKUP[@]}" \
  --tag nextcloud-snap \
  | tee -a "$LOG_FILE"

# Retention (set SKIP_RETENTION=1 to skip; default behavior unchanged)
if [[ "${SKIP_RETENTION:-0}" == "1" ]]; then
  echo "Skipping retention policy (SKIP_RETENTION=1)" | tee -a "$LOG_FILE"
else
  echo "Applying retention policy..." | tee -a "$LOG_FILE"
  RESTIC_PASSWORD_FILE="$RESTIC_PASSWORD_FILE" \
  restic -r "$RESTIC_REPO" forget --prune \
    --keep-daily "$KEEP_DAILY" \
    --keep-weekly "$KEEP_WEEKLY" \
    --keep-monthly "$KEEP_MONTHLY" \
    | tee -a "$LOG_FILE"
fi

# Maintenance mode OFF
echo "Disabling Nextcloud maintenance mode..." | tee -a "$LOG_FILE"
sudo nextcloud.occ maintenance:mode --off | tee -a "$LOG_FILE"

write_status "success" "Backup completed"
echo "=== Backup success: $(timestamp) ===" | tee -a "$LOG_FILE"
