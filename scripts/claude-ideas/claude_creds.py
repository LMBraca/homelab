"""Shared helpers for the Claude limits fetcher and keepalive.

Design (2026-12-04): the Claude Code CLI OWNS .credentials.json. These
scripts only READ it. When the access token is expired they ask the CLI to
refresh it (a tiny headless `claude -p` call), then re-read the file. They
never call the OAuth token endpoint themselves and never write credentials,
so there is no refresh-token rotation race with the CLI.

Nothing in here ever prints token values.
"""
import contextlib
import fcntl
import json
import os
import subprocess
import time
from datetime import datetime, timezone

CLAUDE_BIN = os.environ.get("CLAUDE_BIN", "claude")
BASE_DIR = "/opt/claude-ideas"
LOCK_DIR = os.path.join(BASE_DIR, ".locks")
STATE_FILE = os.path.join(BASE_DIR, "limits-state.json")

# Treat the access token as expired this long before it really is.
# Access tokens last ~8 hours. The fetcher runs hourly, so a 90-minute
# lead renews on the last hourly run *before* expiry. A daily keepalive
# alone would miss an 8-hour token.
LEAD_MS = 90 * 60 * 1000

SCRUB_ENV = (
    "CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_OAUTH_REFRESH_TOKEN",
    "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN",
    "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY",
)


def config_dir(home, acct):
    return os.path.join(home, f".claude-account-{acct}")


def creds_path(home, acct):
    return os.path.join(config_dir(home, acct), ".credentials.json")


def now_ms():
    return datetime.now(timezone.utc).timestamp() * 1000


def read_oauth(path):
    """Return the claudeAiOauth dict, or None. Retries briefly so we never
    trip over the CLI mid-write."""
    for _ in range(5):
        try:
            with open(path) as f:
                return json.load(f).get("claudeAiOauth") or {}
        except FileNotFoundError:
            return None
        except Exception:
            time.sleep(0.4)
    return None


def token_valid(oauth, lead_ms=LEAD_MS):
    if not oauth:
        return False
    tok = oauth.get("accessToken") or ""
    exp = oauth.get("expiresAt") or 0
    return bool(tok) and (exp - now_ms()) > lead_ms


def creds_mtime(path):
    try:
        return os.path.getmtime(path)
    except OSError:
        return None


def creds_age_seconds(home, acct):
    m = creds_mtime(creds_path(home, acct))
    return None if m is None else int(time.time() - m)


def account_email(home, acct):
    path = os.path.join(config_dir(home, acct), ".claude.json")
    try:
        return (json.load(open(path)).get("oauthAccount") or {}).get("emailAddress") or f"account {acct}"
    except Exception:
        return f"account {acct}"


@contextlib.contextmanager
def acct_lock(acct, timeout=150):
    """Per-account lock shared by fetch + keepalive so two of our scripts
    never run the CLI on the same account at once. (A sidecar file, because
    the CLI replaces .credentials.json and a lock on it would be lost.)"""
    os.makedirs(LOCK_DIR, exist_ok=True)
    fh = open(os.path.join(LOCK_DIR, f"acct-{acct}.lock"), "a")
    deadline = time.time() + timeout
    try:
        while True:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.time() > deadline:
                    raise TimeoutError("could not get account lock")
                time.sleep(1)
        yield
    finally:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        finally:
            fh.close()


def cli_refresh(home, acct, log=print):
    """Let the CLI refresh the token by running one tiny headless request.
    Returns (ok, detail). Never prints tokens."""
    env = {k: v for k, v in os.environ.items() if k not in SCRUB_ENV}
    env["CLAUDE_CONFIG_DIR"] = config_dir(home, acct)
    env["HOME"] = home
    path = creds_path(home, acct)
    before = creds_mtime(path)
    try:
        r = subprocess.run(
            [CLAUDE_BIN, "-p", "ok", "--model", "haiku", "--no-session-persistence"],
            env=env, cwd="/tmp", stdin=subprocess.DEVNULL,
            capture_output=True, timeout=90,
        )
    except Exception as e:
        return False, f"cli call failed: {type(e).__name__}"
    out = (r.stdout + r.stderr).decode(errors="replace")
    oauth = read_oauth(path)
    if token_valid(oauth, lead_ms=60 * 1000):
        return True, ("refreshed by CLI" if creds_mtime(path) != before else "token already valid")
    if "authenticate" in out.lower() or "401" in out or "invalid" in out.lower():
        return False, "login expired (CLI could not refresh; sign in again)"
    return False, f"CLI exit {r.returncode}; token still not valid"


def cli_prompt(home, acct, prompt="hi", timeout=90):
    """One tiny headless CLI request (used by the session warmer).
    Never prints tokens. Returns (ok, detail)."""
    env = {k: v for k, v in os.environ.items() if k not in SCRUB_ENV}
    env["CLAUDE_CONFIG_DIR"] = config_dir(home, acct)
    env["HOME"] = home
    try:
        r = subprocess.run(
            [CLAUDE_BIN, "-p", prompt, "--model", "haiku", "--no-session-persistence"],
            env=env, cwd="/tmp", stdin=subprocess.DEVNULL,
            capture_output=True, timeout=timeout,
        )
    except Exception as e:
        return False, f"cli call failed: {type(e).__name__}"
    out = (r.stdout + r.stderr).decode(errors="replace")
    if r.returncode == 0:
        return True, "ok"
    low = out.lower()
    if "authenticate" in low or "401" in out or "invalid" in low:
        return False, "login expired (CLI could not refresh; sign in again)"
    if "rate limit" in low or "usage limit" in low or "429" in out:
        return False, "CLI rate-limited or usage cap reached"
    return False, f"CLI exit {r.returncode}"


def load_state():
    try:
        with open(STATE_FILE) as f:
            d = json.load(f)
            return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def save_state(state):
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f)
    os.replace(tmp, STATE_FILE)
    try:
        os.chmod(STATE_FILE, 0o664)
    except OSError:
        pass
