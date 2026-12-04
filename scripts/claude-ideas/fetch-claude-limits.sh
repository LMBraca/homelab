#!/bin/bash
# ============================================================
# Fetches session + weekly usage limits for each Claude account
# and writes them to /opt/claude-ideas/limits.json.
#
# Auth model (changed 2026-12-04): the Claude Code CLI owns
# ~/.claude-account-N/.credentials.json. This script only READS it.
# If the access token is expired it asks the CLI to refresh (a tiny
# headless `claude -p` call, see claude_creds.py) and re-reads the file.
# It never writes credentials and never calls the OAuth token endpoint,
# so it cannot break the CLI's refresh-token rotation.
#
# Rate limits: api.anthropic.com/api/oauth/usage returns HTTP 429 with a
# Retry-After header (~15 min) PER ACCOUNT TOKEN (a missing/garbage token
# gets 401, not 429). Polling every 3 minutes with a dead token kept the
# limit alive. We now record per-account backoff in
# /opt/claude-ideas/limits-state.json and honour Retry-After.
#
# A failure never wipes good data: previous values are kept and marked
# stale with the current error.
#
# Run from the host as luis (cron hourly + the "Refresh now" path unit).
#   0 * * * * /opt/homelab/scripts/claude-ideas/fetch-claude-limits.sh
# ============================================================

OUTPUT="/opt/claude-ideas/limits.json"
mkdir -p /opt/claude-ideas

CLAUDE_HOME="${CLAUDE_HOME:-$HOME}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

python3 - "$CLAUDE_HOME" "$OUTPUT" "$SCRIPT_DIR" <<'PYEOF'
import json
import os
import sys
import time
import urllib.request
import urllib.error
from datetime import datetime, timezone

HOME = sys.argv[1]
OUTPUT = sys.argv[2]
sys.path.insert(0, sys.argv[3])
import claude_creds as cc

USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
COMMON_HEADERS = {
    "Content-Type": "application/json",
    "User-Agent": "claude-code",
    "anthropic-beta": "oauth-2025-04-20",
}
MIN_429_WAIT = 900          # seconds; matches the observed Retry-After
MAX_WAIT = 6 * 3600


def log(msg):
    print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}", file=sys.stderr)


def backoff(state_entry, seconds, reason):
    fails = int(state_entry.get("fails", 0)) + 1
    wait = min(seconds * (2 ** min(fails - 1, 3)), MAX_WAIT)
    state_entry.update({
        "fails": fails,
        "next_allowed_at": time.time() + wait,
        "reason": reason,
    })


def fetch_one(acct, st):
    path = cc.creds_path(HOME, acct)
    if not os.path.isfile(path):
        return {"error": "no credentials"}

    # New login / refresh by the CLI changes the file's mtime: forget any
    # backoff that was caused by the old credentials.
    mt = cc.creds_mtime(path)
    if st.get("creds_mtime") != mt:
        st.clear()
        st["creds_mtime"] = mt

    if time.time() < st.get("next_allowed_at", 0):
        return {"skipped": True,
                "retry_after_at": datetime.fromtimestamp(st["next_allowed_at"]).isoformat(),
                "reason": st.get("reason", "backoff")}

    oauth = cc.read_oauth(path)
    if not cc.token_valid(oauth):
        try:
            with cc.acct_lock(acct):
                oauth = cc.read_oauth(path)          # someone else may have refreshed
                if not cc.token_valid(oauth):
                    ok, detail = cc.cli_refresh(HOME, acct)
                    log(f"account {acct}: CLI refresh: {detail}")
                    oauth = cc.read_oauth(path)
                    if not ok:
                        backoff(st, 1800, detail)
                        st["creds_mtime"] = cc.creds_mtime(path)
                        return {"error": detail,
                                "last_refresh_age_seconds": cc.creds_age_seconds(HOME, acct)}
        except TimeoutError:
            return {"skipped": True, "reason": "another refresh in progress"}
        st["creds_mtime"] = cc.creds_mtime(path)

    token = (oauth or {}).get("accessToken") or ""
    if not token:
        return {"error": "no token"}

    headers = dict(COMMON_HEADERS)
    headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(USAGE_URL, headers=headers)
    try:
        raw = urllib.request.urlopen(req, timeout=15).read()
    except urllib.error.HTTPError as e:
        age = cc.creds_age_seconds(HOME, acct)
        if e.code == 429:
            try:
                ra = int(e.headers.get("Retry-After", MIN_429_WAIT))
            except Exception:
                ra = MIN_429_WAIT
            backoff(st, max(ra, MIN_429_WAIT), "rate limited (HTTP 429)")
            return {"error": f"HTTP Error 429: Too Many Requests (retry after ~{max(ra, MIN_429_WAIT)//60} min)",
                    "last_refresh_age_seconds": age}
        if e.code == 401:
            backoff(st, 3600, "token rejected (HTTP 401) - sign in again")
            return {"error": "HTTP Error 401: token rejected - sign in again",
                    "last_refresh_age_seconds": age}
        backoff(st, 300, f"HTTP {e.code}")
        return {"error": f"HTTP Error {e.code}: {e.reason}", "last_refresh_age_seconds": age}
    except Exception as e:
        backoff(st, 300, "network error")
        return {"error": str(e), "last_refresh_age_seconds": cc.creds_age_seconds(HOME, acct)}

    try:
        payload = json.loads(raw)
    except Exception as e:
        return {"error": f"bad json: {e}", "raw": raw.decode(errors="replace")[:300]}

    st.pop("fails", None)
    st.pop("next_allowed_at", None)
    st.pop("reason", None)
    return {
        "data": payload,
        "fetched_at": datetime.now().isoformat(),
        "last_refresh_age_seconds": cc.creds_age_seconds(HOME, acct),
    }


prev = {}
if os.path.isfile(OUTPUT):
    try:
        with open(OUTPUT) as f:
            prev = json.load(f)
    except Exception:
        prev = {}
if not isinstance(prev, dict):
    prev = {}

state = cc.load_state()
wanted = [a.strip() for a in os.environ.get("ACCOUNTS", "1,2,3").split(",")]
accts = [a for a in wanted if a in ("1", "2", "3")] or ["1", "2", "3"]
result = {a: prev[a] for a in ("1", "2", "3") if a in prev}
for acct in accts:
    st = state.setdefault(acct, {})
    try:
        fresh = fetch_one(acct, st)
    except Exception as e:                       # never let one account kill the run
        fresh = {"error": f"unexpected: {type(e).__name__}: {e}"}
    prev_entry = prev.get(acct)

    if fresh.get("skipped"):
        # Keep whatever we had; just annotate when we'll try again.
        if isinstance(prev_entry, dict):
            entry = dict(prev_entry)
            entry["retry_after_at"] = fresh.get("retry_after_at")
            entry["skip_reason"] = fresh.get("reason")
            result[acct] = entry
        else:
            result[acct] = {"error": fresh.get("reason", "skipped")}
    elif "error" in fresh:
        if isinstance(prev_entry, dict) and "data" in prev_entry:
            result[acct] = {
                **prev_entry,
                "stale": True,
                "stale_since": prev_entry.get("stale_since") or prev_entry.get("fetched_at"),
                "last_error": fresh["error"],
                "error_at": datetime.now().isoformat(),
                "error": fresh["error"],
                "last_refresh_age_seconds": fresh.get("last_refresh_age_seconds"),
            }
        else:
            result[acct] = fresh
        if st.get("next_allowed_at"):
            result[acct]["retry_after_at"] = datetime.fromtimestamp(st["next_allowed_at"]).isoformat()
    else:
        result[acct] = fresh
    result[acct]["email"] = cc.account_email(HOME, acct)

try:
    cc.save_state(state)
except Exception as e:
    log(f"could not save state: {e}")

tmp_out = OUTPUT + ".tmp"
with open(tmp_out, "w") as f:
    json.dump(result, f)
os.replace(tmp_out, OUTPUT)
try:
    os.chmod(OUTPUT, 0o666)
except Exception:
    pass

# Keep email on untouched accounts too.
for a in ("1", "2", "3"):
    result.setdefault(a, {"error": "no data"})
    if "email" not in result[a]:
        result[a]["email"] = cc.account_email(HOME, a)

summary = []
for a in accts:
    e = result[a]
    summary.append(f"{a}:" + ("ok" if "error" not in e else "ERR"))
print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] Limits written to {OUTPUT} ({' '.join(summary)})")
PYEOF
