#!/bin/bash
# ============================================================
# relogin-account.sh - sign a Claude account back in from the server.
#
# `claude auth login` has NO prompt for pasting the authorization code
# (it waits for a localhost callback that only a browser on this machine
# can complete), so use the interactive /login flow inside tmux instead.
#
#   relogin-account.sh start  N          # prints the sign-in URL for account N
#   (open the URL in any browser, approve, copy the code shown: code#state)
#   relogin-account.sh paste  N 'CODE'   # completes the login
#   relogin-account.sh status [N]        # token state per account (no secrets)
#   relogin-account.sh cancel N
#
# Codes are single-use and expire within minutes. Start -> open -> paste
# promptly. Never prints tokens.
# ============================================================
set -u
CMD="${1:-}"; N="${2:-}"
CLAUDE_HOME="${CLAUDE_HOME:-$HOME}"
SESS="cl-login-${N}"

die() { echo "ERROR: $*" >&2; exit 1; }
valid_n() { [[ "$N" =~ ^[123]$ ]] || die "account must be 1, 2 or 3"; }
cdir() { echo "$CLAUDE_HOME/.claude-account-$N"; }
pane() { tmux capture-pane -p -J -S -200 -t "$SESS" 2>/dev/null; }
wait_for() {   # wait_for REGEX SECONDS
    local i; for ((i=0; i<$2*2; i++)); do pane | grep -Eq "$1" && return 0; sleep 0.5; done; return 1
}

status() {
python3 - "$CLAUDE_HOME" "${1:-}" <<'PYEOF'
import json, os, sys, time
home, only = sys.argv[1], sys.argv[2]
for a in ("1", "2", "3"):
    if only and a != only: continue
    d = f"{home}/.claude-account-{a}"
    try:
        o = json.load(open(f"{d}/.credentials.json")).get("claudeAiOauth") or {}
        m = os.path.getmtime(f"{d}/.credentials.json")
    except Exception:
        print(f"account {a}: no credentials"); continue
    try:
        email = json.load(open(f"{d}/.claude.json")).get("oauthAccount", {}).get("emailAddress", "?")
    except Exception:
        email = "?"
    left = ((o.get("expiresAt") or 0) / 1000 - time.time()) / 3600
    age = (time.time() - m) / 3600
    print(f"account {a} ({email}): access token {'valid ' + format(left, '.1f') + 'h more' if left > 0 else 'EXPIRED ' + format(-left, '.1f') + 'h ago'}; credentials file written {age:.1f}h ago")
PYEOF
}

case "$CMD" in
status) N="${N:-}"; status "$N"; exit 0 ;;
cancel) valid_n; tmux kill-session -t "$SESS" 2>/dev/null; echo "cancelled"; exit 0 ;;
start)
    valid_n
    D="$(cdir)"; [ -d "$D" ] || die "no config dir $D"
    [ -f "$D/.claude.json" ] && [ ! -f "$D/.claude.json.bak-login" ] && cp -p "$D/.claude.json" "$D/.claude.json.bak-login"
    tmux kill-session -t "$SESS" 2>/dev/null
    tmux new-session -d -s "$SESS" -x 300 -y 60 -c "$CLAUDE_HOME" \
        "env -u CLAUDE_CODE_OAUTH_TOKEN -u ANTHROPIC_API_KEY -u ANTHROPIC_AUTH_TOKEN CLAUDE_CONFIG_DIR=$D BROWSER=true claude" \
        || die "could not start tmux"
    sent_login=0; sent_method=0
    for ((i=0; i<90; i++)); do
        P="$(pane)"
        if grep -q "Paste code here" <<<"$P"; then break; fi
        if grep -Eq "trust this folder|Do you trust" <<<"$P"; then tmux send-keys -t "$SESS" Enter
        elif [ $sent_method -eq 0 ] && grep -Eq "Select login method|Claude account with subscription" <<<"$P"; then
            sent_method=1; tmux send-keys -t "$SESS" Enter
        elif [ $sent_login -eq 0 ] && grep -Eq "\? for shortcuts|Try \"" <<<"$P"; then
            sent_login=1; tmux send-keys -t "$SESS" -l "/login"; sleep 1; tmux send-keys -t "$SESS" Enter
        fi
        sleep 0.7
    done
    grep -q "Paste code here" <<<"$(pane)" || { pane | tail -15; die "did not reach the paste prompt"; }
    # Re-assemble the URL the TUI wrapped over several lines.
    URL="$(pane | awk '/https:\/\/claude\.(com|ai)\/.*oauth\/authorize/{f=1} f&&/Paste code here/{exit} f{gsub(/^[ \t]+|[ \t]+$/,""); printf "%s",$0}')"
    [ -n "$URL" ] || die "could not read the URL"
    echo "OPEN THIS URL (account $N), approve, then copy the code (looks like abc...#xyz...):"
    echo "$URL"
    echo "Then: $0 paste $N '<code>'"
    ;;
paste)
    valid_n
    CODE="${3:-}"
    [[ "$CODE" =~ ^[A-Za-z0-9_#.~-]+$ ]] || die "code has unexpected characters (expect code#state)"
    tmux has-session -t "$SESS" 2>/dev/null || die "no login session; run: $0 start $N"
    CF="$(cdir)/.credentials.json"
    BEFORE="$(stat -c %Y "$CF" 2>/dev/null || echo 0)"
    tmux send-keys -t "$SESS" -l "$CODE"; sleep 0.6; tmux send-keys -t "$SESS" Enter
    OK=0
    for ((i=0; i<60; i++)); do
        AFTER="$(stat -c %Y "$CF" 2>/dev/null || echo 0)"
        [ "$AFTER" != "$BEFORE" ] && { OK=1; break; }
        pane | grep -Eqi "invalid|failed|error|expired" && break
        sleep 0.5
    done
    sleep 2
    if [ $OK -eq 1 ]; then
        tmux send-keys -t "$SESS" Enter; sleep 1
        tmux kill-session -t "$SESS" 2>/dev/null
        echo "LOGIN OK for account $N"; status "$N"
    else
        pane | tail -12
        tmux kill-session -t "$SESS" 2>/dev/null
        die "login did not complete (code wrong/expired?). Run start again for a fresh URL."
    fi
    ;;
*) sed -n 2,18p "$0"; exit 2 ;;
esac
