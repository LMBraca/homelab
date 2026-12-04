#!/usr/bin/env python3
"""idea-job.py ACCT - background job session-warmer.sh launches instead of a plain "hi".

Runs generate-idea.py (which sends real requests to Claude, so the 5-hour window opens
just like a ping would), with a hard 10-minute cap. Responsibilities:
  * stagger: account N waits (N-1)*60s so three accounts don't launch three Claudes at once
  * fall back to the plain "hi" ping if the generator failed before Claude got a request
    (exit 10 = script error, 11 = login/auth error)
  * refresh limits.json for this account (usage API lags ~80s, so ~100s in, and again at the end)
  * write the generator.log lines the dashboard health check reads
  * on total failure (no request reached Claude at all) clear the warmer's start stamp so
    the next cron run can retry, after a 30-minute pause
Never prints tokens.
"""
import fcntl, json, os, subprocess, sys, time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import claude_creds as cc

HOME = os.environ.get("CLAUDE_HOME") or os.environ.get("HOME", "/home/luis")
TZ = ZoneInfo("America/Tijuana")
BASE = "/opt/claude-ideas"
GEN_LOG = os.path.join(BASE, "generator.log")
JOB_LOG = os.path.join(BASE, "idea-jobs.log")
STATE_FILE = os.path.join(BASE, "warmer-state.json")
WARMER_LOCK = os.path.join(cc.LOCK_DIR, "warmer.lock")
GENERATOR = os.environ.get("IDEA_GENERATOR") or os.path.join(HERE, "generate-idea.py")  # env override is for tests
FETCH = os.path.join(HERE, "fetch-claude-limits.sh")
CAP = 600           # generator wall-clock cap (seconds); job kills at CAP+60
FIRST_FETCH = 100   # usage API lags ~80s behind the first request


def now():
    return datetime.now(TZ)


def rotate(path, max_bytes=1_000_000, keep=3):
    try:
        if os.path.getsize(path) > max_bytes:
            for i in range(keep - 1, 0, -1):
                if os.path.exists(f"{path}.{i}"):
                    os.replace(f"{path}.{i}", f"{path}.{i+1}")
            os.replace(path, f"{path}.1")
    except OSError:
        pass


def log(acct, msg):
    line = f"[{now().strftime('%Y-%m-%d %H:%M:%S')}] account {acct}: {msg}"
    try:
        rotate(JOB_LOG)
        with open(JOB_LOG, "a") as f:
            f.write(line + "\n")
        os.chmod(JOB_LOG, 0o664)
    except Exception:
        pass


def gen_log(acct, msg):
    try:
        rotate(GEN_LOG)
        with open(GEN_LOG, "a") as f:
            f.write(f"[{now().strftime('%Y-%m-%d %H:%M:%S')}] Account {acct} - {msg}\n")
        os.chmod(GEN_LOG, 0o664)
    except Exception:
        pass


def fetch(acct):
    env = os.environ.copy()
    env["ACCOUNTS"] = acct
    try:
        subprocess.run([FETCH], env=env, cwd="/tmp", stdin=subprocess.DEVNULL, capture_output=True, timeout=180)
    except Exception:
        pass


def update_warmer_state(acct, mutator):
    """Edit warmer-state.json under the warmer's own lock so a cron run can't clobber it."""
    os.makedirs(cc.LOCK_DIR, exist_ok=True)
    with open(WARMER_LOCK, "a") as lf:
        deadline = time.time() + 60
        while True:
            try:
                fcntl.flock(lf, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.time() > deadline:
                    return
                time.sleep(1)
        try:
            st = json.load(open(STATE_FILE))
        except Exception:
            st = {}
        mutator(st.setdefault(acct, {}))
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(st, f)
        os.replace(tmp, STATE_FILE)
        try:
            os.chmod(STATE_FILE, 0o664)
        except OSError:
            pass


def main():
    acct = sys.argv[1]
    delay = int(sys.argv[sys.argv.index("--delay") + 1]) if "--delay" in sys.argv else (int(acct) - 1) * 60
    if delay:
        time.sleep(delay)
    log(acct, "idea run starting")
    t0 = time.time()
    proc = subprocess.Popen([sys.executable, GENERATOR, "--account", acct, "--track", "auto", "--timeout", str(CAP)],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL, cwd="/tmp")
    fetched_mid = False
    killed = False
    while proc.poll() is None:
        el = time.time() - t0
        if el > CAP + 60:
            proc.kill()
            killed = True
            break
        if el >= FIRST_FETCH and not fetched_mid:
            fetched_mid = True
            fetch(acct)
        time.sleep(2)
    out, err = proc.communicate()
    rc = proc.returncode
    out_s = (out or b"").decode(errors="replace").strip().splitlines()
    err_s = " ".join((err or b"").decode(errors="replace").split())[:200]
    last = {}
    for line in reversed(out_s):
        try:
            last = json.loads(line)
            break
        except Exception:
            continue
    secs = round(time.time() - t0)
    log(acct, f"generator exit {rc} after {secs}s{' (killed at cap)' if killed else ''}; {err_s}")

    if rc == 12:
        gen_log(acct, "Done. Skipped: a previous idea run is still in progress.")
        return 0

    window_open = rc in (0, 1, 3)
    if rc in (10, 11):
        log(acct, f"no request reached Claude (exit {rc}); sending plain 'hi' so the session still starts")
        try:
            with cc.acct_lock(acct, timeout=30):
                ok, detail = cc.cli_prompt(HOME, acct, prompt="hi")
        except Exception as e:
            ok, detail = False, f"{type(e).__name__}"
        log(acct, f"fallback ping: {'ok' if ok else 'FAILED'} ({detail})")
        window_open = ok
        if ok:
            gen_log(acct, "Done. Session warmed with a plain ping (idea generator could not start).")
        else:
            gen_log(acct, f"ERROR: {detail}")
            retry = (now() + timedelta(minutes=30)).isoformat()

            def clear(s):
                s.pop("estimated_resets_at", None)
                s.pop("last_start_at", None)
                s["retry_not_before"] = retry
                s["last_result"] = "idea_failed"
            update_warmer_state(acct, clear)
    elif rc == 0:
        gen_log(acct, f"Done. New idea: {last.get('name')} ({last.get('track')}, score {last.get('score')}) in {secs}s.")
    elif rc == 3:
        gen_log(acct, f"Done. Idea run finished, nothing accepted ({str(last.get('reason'))[:120]}); session started.")
    else:
        gen_log(acct, f"Done. Idea run ended early ({'killed at cap' if killed else err_s[:100] or 'see idea-jobs.log'}); session started.")

    if window_open:
        fetch(acct)
        try:
            entry = (json.load(open(os.path.join(BASE, "limits.json"))) or {}).get(acct) or {}
            resets = ((entry.get("data") or {}).get("five_hour") or {}).get("resets_at")
            if resets and datetime.fromisoformat(resets) > datetime.now(TZ):
                def confirm(s):
                    s.pop("estimated_resets_at", None)
                    s["last_seen_resets_at"] = resets
                update_warmer_state(acct, confirm)
        except Exception:
            pass
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:
        log(sys.argv[1] if len(sys.argv) > 1 else "?", f"job crashed: {type(e).__name__}: {e}")
        gen_log(sys.argv[1] if len(sys.argv) > 1 else "?", f"ERROR: idea job crashed ({type(e).__name__})")
        sys.exit(1)
