#!/bin/bash
# ============================================================
# session-warmer.sh
# Keeps each Claude account inside an active 5-hour session window
# without generating ideas or projects.
#
# Why: if a window starts at 4 AM it resets at 9 AM, so work that
# begins at 7 AM only waits until 9 for a fresh session. Starting
# at 7 AM would mean waiting until 12.
#
# Schedule (cron every 5 minutes; times from /opt/claude-ideas/warmer.conf,
# America/Tijuana):
#   - Between ANCHOR (default 04:00) and the minute before QUIET_START
#     (default 23:00), start a session on any idle account.
#   - Never start one between QUIET_START and ANCHOR, so the ANCHOR
#     start always lands.
#   - Skip an account whose weekly limit is at 100% (a ping cannot
#     open a session then) until that weekly window resets.
#   - Skip expired logins; alert-claude-limits.sh already pages those.
#
# Each run reads limits.json locally and only calls the CLI / usage
# API when it actually starts a session. Starts are guarded at most
# once per account per 4.5 hours.
#
#   */5 * * * * /opt/homelab/scripts/claude-ideas/session-warmer.sh
# ============================================================
export TZ="${TZ:-America/Tijuana}"
CLAUDE_HOME="${CLAUDE_HOME:-$HOME}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
exec python3 - "$CLAUDE_HOME" "$SCRIPT_DIR" "$@" <<'PYEOF'
import fcntl
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

HOME, SCRIPT_DIR = sys.argv[1], sys.argv[2]
sys.path.insert(0, SCRIPT_DIR)
import claude_creds as cc

TZ = ZoneInfo("America/Tijuana")
BASE = "/opt/claude-ideas"
LIMITS_FILE = os.path.join(BASE, "limits.json")
CONF_FILE = os.path.join(BASE, "warmer.conf")
STATE_FILE = os.path.join(BASE, "warmer-state.json")
LOG_FILE = os.path.join(BASE, "warmer.log")
GEN_LOG = os.path.join(BASE, "generator.log")  # dashboard health still reads this
LOCK_PATH = os.path.join(cc.LOCK_DIR, "warmer.lock")
FETCH_SCRIPT = os.path.join(SCRIPT_DIR, "fetch-claude-limits.sh")

MIN_START_GAP = 4.5 * 3600          # never start the same account twice inside 4.5h
WEEKLY_MAX = 99.5                   # treat 100% (float noise) as exhausted
HEARTBEAT_SEC = 30 * 60             # dashboard "Done" heartbeat
ESTIMATE = timedelta(hours=5)
LOG_MAX = 1_000_000
LOG_KEEP = 5


def now_local():
    return datetime.now(TZ)


def log(msg):
    line = f"[{now_local().strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    print(line)
    try:
        rotate_if_needed(LOG_FILE)
        with open(LOG_FILE, "a") as f:
            f.write(line + "\n")
    except Exception:
        pass


def rotate_if_needed(path):
    try:
        if not os.path.isfile(path) or os.path.getsize(path) < LOG_MAX:
            return
        for i in range(LOG_KEEP, 0, -1):
            src = path if i == 1 else f"{path}.{i-1}"
            dst = f"{path}.{i}"
            if os.path.isfile(src):
                os.replace(src, dst)
    except Exception:
        pass


def load_conf():
    conf = {"ANCHOR": "04:00", "QUIET_START": "23:00"}
    try:
        with open(CONF_FILE) as f:
            for raw in f:
                line = raw.split("#", 1)[0].strip()
                if not line or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                conf[k.strip()] = v.strip()
    except FileNotFoundError:
        pass
    return conf


def hm_minutes(value, default):
    try:
        h, m = value.split(":")
        return int(h) * 60 + int(m)
    except Exception:
        h, m = default.split(":")
        return int(h) * 60 + int(m)


def in_quiet(now, conf):
    t = now.hour * 60 + now.minute
    anchor = hm_minutes(conf.get("ANCHOR", "04:00"), "04:00")
    quiet = hm_minutes(conf.get("QUIET_START", "23:00"), "23:00")
    # [QUIET_START, ANCHOR) wrapping midnight
    if quiet == anchor:
        return False
    if quiet > anchor:
        return t >= quiet or t < anchor
    return quiet <= t < anchor


def parse_iso(s):
    if not s:
        return None
    try:
        t = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
        if t.tzinfo is None:
            t = t.replace(tzinfo=TZ)
        return t
    except Exception:
        return None


def load_json(path, default):
    try:
        with open(path) as f:
            d = json.load(f)
            return d if isinstance(d, type(default)) else default
    except Exception:
        return default


def save_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f)
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o664)
    except OSError:
        pass


def write_generator_log(acct, msg):
    """Lines the dashboard log-stats parser already understands.
    A message containing 'Done' marks health ok; 'ERROR' marks error."""
    rotate_if_needed(GEN_LOG)
    ts = now_local().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{ts}] Account {acct} - {msg}\n"
    try:
        with open(GEN_LOG, "a") as f:
            f.write(line)
        os.chmod(GEN_LOG, 0o664)
    except Exception as e:
        log(f"account {acct}: could not write generator.log: {type(e).__name__}")


def maybe_heartbeat(acct, st, msg):
    last = st.get("last_generator_log_at")
    last_t = parse_iso(last) if last else None
    now = now_local()
    if last_t and (now - last_t).total_seconds() < HEARTBEAT_SEC:
        return
    write_generator_log(acct, msg)
    st["last_generator_log_at"] = now.isoformat()


def session_active(entry, st, now):
    """True if a 5-hour window is still running, or we recently started one
    and are waiting on a fetch. Conservative: if utilization is mid-window
    but resets_at is missing, treat as active so we don't open a second one."""
    est = parse_iso(st.get("estimated_resets_at"))
    if est and est > now:
        return True, "estimated_resets_at still in the future"
    data = (entry or {}).get("data") if isinstance(entry, dict) else None
    five = (data or {}).get("five_hour") or {}
    resets = parse_iso(five.get("resets_at"))
    if resets and resets > now:
        return True, f"five_hour resets_at {resets.astimezone(TZ).strftime('%H:%M %Z')}"
    try:
        util = float(five.get("utilization") or 0)
    except Exception:
        util = 0.0
    if util > 0 and not resets:
        return True, f"five_hour utilization {util}% with no resets_at (conservative)"
    return False, "no active five_hour window"


def weekly_exhausted(entry, now):
    data = (entry or {}).get("data") if isinstance(entry, dict) else None
    seven = (data or {}).get("seven_day") or {}
    try:
        util = float(seven.get("utilization") if seven.get("utilization") is not None else -1)
    except Exception:
        util = -1
    if util < WEEKLY_MAX:
        return False, None
    resets = parse_iso(seven.get("resets_at"))
    if resets and resets <= now:
        return False, None  # reset already due; limits.json is stale
    when = resets.astimezone(TZ).strftime("%Y-%m-%d %H:%M %Z") if resets else "unknown"
    return True, f"weekly limit at {util:g}% (resets {when})"


def login_expired(entry, home, acct):
    err = " ".join(str((entry or {}).get(k) or "") for k in ("error", "last_error")).lower()
    if "login expired" in err or "sign in again" in err:
        return True, (entry or {}).get("error") or (entry or {}).get("last_error") or "login expired"
    path = cc.creds_path(home, acct)
    if not os.path.isfile(path):
        return True, "no credentials file"
    return False, None


def recently_started(st, now):
    last = parse_iso(st.get("last_start_at"))
    if not last:
        return False, None
    age = (now - last).total_seconds()
    if age < MIN_START_GAP:
        return True, f"last start {age/60:.0f}m ago (min gap 4.5h)"
    return False, None


def fetch_backoff_active(limits_state, acct, now):
    st = (limits_state or {}).get(acct) or {}
    nxt = st.get("next_allowed_at")
    if nxt and time.time() < float(nxt):
        return True, datetime.fromtimestamp(float(nxt), tz=TZ)
    return False, None


def run_fetch(acct):
    import subprocess
    env = os.environ.copy()
    env["ACCOUNTS"] = acct
    try:
        r = subprocess.run(
            [FETCH_SCRIPT], env=env, cwd="/tmp", stdin=subprocess.DEVNULL,
            capture_output=True, timeout=180,
        )
        out = (r.stdout or b"").decode(errors="replace") + (r.stderr or b"").decode(errors="replace")
        # never log anything that looks like a token
        brief = " ".join(out.split())[:200]
        return r.returncode == 0, brief
    except Exception as e:
        return False, f"{type(e).__name__}"


def start_session(acct, st, limits_state):
    """CLI ping + limits fetch. On fetch backoff, record estimated resets_at."""
    now = now_local()
    try:
        with cc.acct_lock(acct, timeout=30):
            ok, detail = cc.cli_prompt(HOME, acct, prompt="hi")
    except TimeoutError:
        return "skipped", "another CLI call is in progress"
    except Exception as e:
        return "error", f"unexpected: {type(e).__name__}"
    if not ok:
        low = (detail or "").lower()
        if "login expired" in low or "sign in again" in low or "authenticate" in low:
            return "login_expired", detail
        return "error", detail

    st["last_start_at"] = now.isoformat()
    estimate = (now + ESTIMATE).isoformat()
    # Provisional: the usage API can lag ~1 minute behind a successful ping.
    st["estimated_resets_at"] = estimate
    backed, until = fetch_backoff_active(limits_state, acct, now)
    if backed:
        return "started_estimate", f"CLI ok ({detail}); usage fetch in backoff until {until.strftime('%H:%M %Z')}, estimated resets_at {estimate}"

    def confirmed():
        entry = (load_json(LIMITS_FILE, {}) or {}).get(acct) or {}
        five = ((entry.get("data") or {}).get("five_hour") or {})
        resets = parse_iso(five.get("resets_at"))
        return resets if (resets and resets > now_local()) else None

    # Immediate fetch, then two short retries — observed lag was ~80s.
    waits = (0, 25, 35)
    elapsed = 0
    last_detail = ""
    for wait in waits:
        if wait:
            time.sleep(wait)
            elapsed += wait
        fok, last_detail = run_fetch(acct)
        resets = confirmed()
        if resets:
            st.pop("estimated_resets_at", None)
            st["last_seen_resets_at"] = resets.isoformat()
            lag = f" (usage API lagged {elapsed}s)" if elapsed else ""
            return "started", (
                f"CLI ok ({detail}); session resets "
                f"{resets.astimezone(TZ).strftime('%Y-%m-%d %H:%M %Z')}{lag}"
            )
    why = last_detail or "no future five_hour resets_at in limits.json"
    return "started_estimate", f"CLI ok ({detail}); {why}; estimated resets_at {estimate}"


def main():
    os.makedirs(cc.LOCK_DIR, exist_ok=True)
    lock_fh = open(LOCK_PATH, "a")
    try:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print(f"[{now_local().strftime('%Y-%m-%d %H:%M:%S')}] skipped: another warmer run holds the lock")
        return 0

    conf = load_conf()
    now = now_local()
    quiet = in_quiet(now, conf)
    limits = load_json(LIMITS_FILE, {})
    state = load_json(STATE_FILE, {})
    limits_state = cc.load_state()

    results = []
    for acct in ("1", "2", "3"):
        st = state.setdefault(acct, {})
        entry = limits.get(acct) if isinstance(limits.get(acct), dict) else {}
        email = (entry or {}).get("email") or cc.account_email(HOME, acct)
        label = f"account {acct} ({email})"

        expired, why = login_expired(entry, HOME, acct)
        if expired:
            log(f"{label}: skipped — {why}")
            write_generator_log(acct, f"ERROR: {why}")
            st["last_generator_log_at"] = now.isoformat()
            st["last_result"] = "skipped_login"
            results.append((acct, "skipped_login", why))
            continue

        if quiet:
            msg = f"quiet hours until {conf.get('ANCHOR', '04:00')}"
            log(f"{label}: skipped — {msg}")
            maybe_heartbeat(acct, st, "Done. Warmer holding for anchor hour.")
            st["last_result"] = "skipped_quiet"
            results.append((acct, "skipped_quiet", msg))
            continue

        active, why = session_active(entry, st, now)
        if active:
            log(f"{label}: skipped — session already active ({why})")
            maybe_heartbeat(acct, st, "Done. Session already active.")
            st["last_result"] = "skipped_active"
            results.append((acct, "skipped_active", why))
            continue

        exhausted, why = weekly_exhausted(entry, now)
        if exhausted:
            log(f"{label}: skipped — {why}")
            maybe_heartbeat(acct, st, "Done. Weekly limit exhausted; waiting for reset.")
            st["last_result"] = "skipped_weekly"
            results.append((acct, "skipped_weekly", why))
            continue

        recent, why = recently_started(st, now)
        if recent:
            log(f"{label}: skipped — {why}")
            maybe_heartbeat(acct, st, "Done. Start gap guard.")
            st["last_result"] = "skipped_gap"
            results.append((acct, "skipped_gap", why))
            continue

        # Data too broken to trust, and we have no prior start: skip rather than
        # firing a session we cannot attribute.
        if not entry and not os.path.isfile(LIMITS_FILE):
            log(f"{label}: skipped — limits.json missing (conservative)")
            st["last_result"] = "skipped_unknown"
            results.append((acct, "skipped_unknown", "limits.json missing"))
            continue

        log(f"{label}: starting a 5-hour session")
        kind, detail = start_session(acct, st, limits_state)
        log(f"{label}: {kind} — {detail}")
        st["last_result"] = kind
        if kind in ("started", "started_estimate"):
            write_generator_log(acct, f"Done. Session warmed. {detail}")
            st["last_generator_log_at"] = now_local().isoformat()
        else:
            write_generator_log(acct, f"ERROR: {detail}")
            st["last_generator_log_at"] = now_local().isoformat()
        results.append((acct, kind, detail))
        # Space CLI/usage calls if another account will start in this same run.
        time.sleep(5)

    try:
        save_json(STATE_FILE, state)
    except Exception as e:
        log(f"could not save warmer state: {type(e).__name__}")

    summary = " ".join(f"{a}:{k}" for a, k, _ in results)
    log(f"run complete ({summary})")
    return 0


try:
    sys.exit(main())
except Exception as e:
    log(f"fatal: {type(e).__name__}: {e}")
    sys.exit(1)
PYEOF
