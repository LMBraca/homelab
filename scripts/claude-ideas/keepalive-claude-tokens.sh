#!/bin/bash
# ============================================================
# Daily keep-alive for the three Claude accounts.
#
# The Claude Code CLI owns ~/.claude-account-N/.credentials.json and
# rotates the refresh token itself. This script no longer talks to the
# OAuth endpoint: it just makes sure each account's access token is
# valid, asking the CLI to refresh (one tiny headless request) when it
# is expired or about to be. That keeps the refresh token in regular use
# so it does not lapse from idleness, without any second writer.
#
# It cannot extend Claude's hard sign-in lifetime; when that ends, the
# log says "login expired" and the account must be signed in again
# (see relogin-account.sh).
#
#   17 3 * * * /opt/homelab/scripts/claude-ideas/keepalive-claude-tokens.sh
# ============================================================

LOG="/opt/claude-ideas/keepalive.log"
mkdir -p /opt/claude-ideas
CLAUDE_HOME="${CLAUDE_HOME:-$HOME}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

python3 - "$CLAUDE_HOME" "$LOG" "$SCRIPT_DIR" <<'PYEOF'
import os
import sys
from datetime import datetime, timezone

HOME, LOG = sys.argv[1], sys.argv[2]
sys.path.insert(0, sys.argv[3])
import claude_creds as cc

KEEP_HOURS = 6      # refresh if the access token has less than this left


def log(msg):
    line = f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    print(line)
    try:
        with open(LOG, "a") as f:
            f.write(line + "\n")
    except Exception:
        pass


for acct in ("1", "2", "3"):
    path = cc.creds_path(HOME, acct)
    if not os.path.isfile(path):
        log(f"account {acct}: no credentials file - skipping")
        continue
    oauth = cc.read_oauth(path)
    if cc.token_valid(oauth, lead_ms=KEEP_HOURS * 3600 * 1000):
        left_h = ((oauth.get("expiresAt") or 0) - cc.now_ms()) / 3600000
        log(f"account {acct}: ok (access token valid {left_h:.1f}h more)")
        continue
    try:
        with cc.acct_lock(acct):
            oauth = cc.read_oauth(path)
            if cc.token_valid(oauth, lead_ms=KEEP_HOURS * 3600 * 1000):
                log(f"account {acct}: ok (refreshed by someone else)")
                continue
            ok, detail = cc.cli_refresh(HOME, acct)
    except TimeoutError:
        log(f"account {acct}: skipped (another refresh in progress)")
        continue
    except Exception as e:
        log(f"account {acct}: unexpected error: {type(e).__name__}")
        continue
    log(f"account {acct}: {'ok' if ok else 'FAILED'} ({detail})")
PYEOF
