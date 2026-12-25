#!/bin/bash
# Asks for the keys of the daily project check and saves them for this user only.
# Nothing is shown while you type or paste, and nothing is printed or logged. Enter skips a key and keeps the old one.
set -u; umask 077
D="$HOME/.config/project-status"; F="$D/keys.env"; mkdir -p "$D"; touch "$F"; chmod 700 "$D"; chmod 600 "$F"
put(){ [ -n "$2" ] || return 0; grep -v "^$1=" "$F" > "$F.new" || true; printf '%s=%s\n' "$1" "$2" >> "$F.new"; mv "$F.new" "$F"; }
ask(){ local v; printf '\n%s\n> ' "$2"; IFS= read -rs v; echo; v="$(printf '%s' "$v" | tr -d '[:space:]')"; put "$1" "$v"; [ -n "$v" ] && echo "saved" || echo "skipped"; }
has(){ sed -n "s/^$1=//p" "$F"; }
try(){ curl -s -o /dev/null -m 15 -w '%{http_code}' -H @<(printf 'Authorization: Bearer %s\n' "$(has "$1")") "$2"; }
case "${1:-all}" in
  all|tokens)
    ask VERCEL_TOKEN "1 of 2. Paste the VERCEL token and press Enter (nothing shows)."
    ask GITHUB_TOKEN "2 of 2. Paste the GITHUB token and press Enter (nothing shows)."
    echo; [ "$(try VERCEL_TOKEN "https://api.vercel.com/v9/projects?limit=1&teamId=$(jq -r .team "$HOME/project-status/projects.json")")" = 200 ] && echo "Vercel: works" || echo "Vercel: does NOT work yet"
    [ "$(try GITHUB_TOKEN "https://api.github.com/repos/$(jq -r .keyTestRepo "$HOME/project-status/projects.json")")" = 200 ] && echo "GitHub: works" || echo "GitHub: does NOT work yet" ;;&
  apple) ask APPLE_ISSUER_ID "Paste the Apple ISSUER ID and press Enter (nothing shows)." ;;
esac
