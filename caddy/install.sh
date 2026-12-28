#!/usr/bin/env bash
# Puts Homepage, the dashboard and devrules behind Caddy, and sets a new password.
#
#   sudo /opt/homelab/caddy/install.sh 100.x.y.z 100.x.y.z
#
# The addresses are the Tailscale IPs of the machines that may use devrules: the ones
# that run Claude Code. This server is always allowed. If a check at the end fails,
# the previous setup comes back.
set -euo pipefail

ip=100.87.156.88
user=luis
repo=$(cd "$(dirname "$0")/.." && pwd)
live=/etc/caddy/Caddyfile
private=/etc/caddy/homelab.private # login hash and device list, never in git

die() { echo "Stopped: $*" >&2; exit 1; }

[ "$(id -u)" = 0 ] || die "run this with sudo."
[ $# -gt 0 ] || die "add the Tailscale IPs of the machines that may use devrules."
for device in "$@"; do
  [[ $device =~ ^100(\.[0-9]{1,3}){3}$ ]] || die "$device is not a Tailscale IP."
done

# A site that exists only on this server would be lost, so look for one first.
while read -r site; do
  grep -qwF -- "$site" "$repo/caddy/Caddyfile" ||
    die "$live also serves $site. Add it to caddy/Caddyfile, or delete it there."
done < <(grep -E '^[^[:space:]#({].*\{' "$live" | tr ',{' '\n\n' | grep '[^[:space:]]')

read -rsp "New password for $user (12 characters or more): " password; echo
read -rsp "The same password again: " again; echo
[ "$password" = "$again" ] || die "the two passwords differ."
[ ${#password} -ge 12 ] || die "that password is too short."
login="Authorization: Basic $(printf %s "$user:$password" | base64 -w0)"

status() { # status URL [login]: prints the HTTP status, 000 if nothing answers
  if [ "${2:-}" = login ]; then
    printf '%s\n' "$login" | curl -s -o /dev/null -m 10 -w '%{http_code}' -H @- "$1" || true
  else
    curl -s -o /dev/null -m 10 -w '%{http_code}' "$1" || true
  fi
}
[ "$(status "http://$ip:8088/" login)" != 200 ] || die "that is the current password. Choose a new one."
hash=$(printf '%s\n' "$password" | caddy hash-password)

publish() { # publish ADDRESS: where Docker opens the two ports
  (cd "$repo/homelab-dashboard" && PUBLISH_ON=$1 docker compose up -d dashboard-api)
  (cd "$repo/devrules" && PUBLISH_ON=$1 docker compose up -d devrules)
}
docker compose version >/dev/null
before=$(docker port dashboard-api 8787)
case $before in 127.0.0.1:*) before=127.0.0.1 ;; *) before=0.0.0.0 ;; esac

undo() {
  set +e
  echo "That did not work, so the previous setup is coming back." >&2
  mv "$live.old" "$live"
  [ ! -e "$private.old" ] || mv "$private.old" "$private"
  systemctl restart caddy
  publish "$before"
}
cp -a "$live" "$live.old"
[ ! -e "$private" ] || cp -a "$private" "$private.old"
trap undo EXIT

install -m 640 -g caddy /dev/stdin "$private" <<EOF
# Made by caddy/install.sh. Keep it out of git.
(login) {
	basicauth {
		$user $hash
	}
}
(devices) {
	@stranger not remote_ip $ip $*
	respond @stranger "This device is not on the devrules list." 403
}
EOF
install -m 644 "$repo/caddy/Caddyfile" "$live"
install -m 644 "$repo/systemd/sysctl.d/91-caddy.conf" /etc/sysctl.d/
sysctl -q -p /etc/sysctl.d/91-caddy.conf
report=$(caddy validate --config "$live" --adapter caddyfile 2>&1) || die "Caddy refuses the new setup: $report"
publish 127.0.0.1
systemctl restart caddy

check() { # check WANTED URL [login]
  local got
  for _ in {1..40}; do
    got=$(status "$2" "${3:-}")
    [ "$got" != "$1" ] || { echo "  ok    $got  $2 ${3:+with the new password}"; return; }
    sleep 1
  done
  die "$2 ${3:+with the new password }gave $got instead of $1."
}
echo "Checking:"
check 401 "http://$ip:8088/"
check 200 "http://$ip:8088/" login
check 401 "http://$ip:8787/"
check 200 "http://$ip:8787/" login
check 200 "http://$ip:8799/health"
! ss -Htln | grep -E '(0\.0\.0\.0|\*|\[::\]):(8787|8799)[[:space:]]' || die "a port is still open on every network."

trap - EXIT
rm -f "$live.old" "$private.old"
echo "Done. Homepage and the dashboard ask for $user and the new password."
echo "devrules answers this server and: $*"
