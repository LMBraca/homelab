# Claude Project Idea Generator

Host-side tooling for the homelab dashboard's Claude limits view, plus an optional on-demand idea generator and build watcher.

As of 2026-12-04 the old `claude-idea-generator.sh` cron is **removed**. Session starts are now handled by `session-warmer.sh`, which (with `IDEAS=on` in `/opt/claude-ideas/warmer.conf`) uses each start to generate one software idea instead of sending a plain "hi". See "Software idea generator". Limits are fetched hourly; a daily keepalive rotates OAuth refresh tokens so they don't expire from idleness. The dashboard "Refresh now" button still triggers an on-demand fetch via the systemd path unit.

## Deployment Steps

### 1. Push files to server

```bash
cd ~/path-to/homelab-server
./push-to-server.sh
```

### 2. SSH into the server

```bash
ssh luis@100.87.156.88
```

### 3. Run the setup script (one time)

```bash
chmod +x /opt/homelab/scripts/claude-ideas/setup-claude-accounts.sh
chmod +x /opt/homelab/scripts/claude-ideas/claude-idea-generator.sh
/opt/homelab/scripts/claude-ideas/setup-claude-accounts.sh
```

This will:
- Install Claude Code if needed
- Create `/opt/claude-ideas/` output directory
- Create 3 separate config dirs (`~/.claude-account-1`, `-2`, `-3`)
- Walk you through `claude /login` for each account (opens browser via Tailscale) — populates `~/.claude-account-N/.credentials.json`, which is the single auth source for the generator, fetcher, and keepalive

> The `claude setup-token` step in `setup-claude-accounts.sh` is no longer required. Long-lived `sk-ant-oat01-` tokens auth correctly but bypass the 5h subscription session window, so we don't use them.

### 4. Test each account

```bash
unset CLAUDE_CODE_OAUTH_TOKEN
for i in 1 2 3; do
  echo "=== acct $i ==="
  CLAUDE_CONFIG_DIR=$HOME/.claude-account-$i \
    claude -p "hello" --model haiku --no-session-persistence
done
```

All three should return a normal greeting. If one says "Not logged in", re-run
`/opt/homelab/scripts/claude-ideas/relogin-account.sh start N   # then paste the code` for that account.

### 5. Install the cron jobs

As `luis` on the host (NOT inside any container — the cron MUST run on the host because that's the only context that can write `.credentials.json`):

```bash
# Install only the limits/keepalive/alert lines (no generator).
# Review crontab-entries.txt first; do not re-add the generator.
( crontab -l 2>/dev/null; cat /opt/homelab/scripts/claude-ideas/crontab-entries.txt ) | crontab -
crontab -l   # should show hourly fetch, daily keepalive, hourly alert — no idea-generator
```

### 6. Install the dashboard "Refresh now" trigger watcher

The dashboard container cannot write `.credentials.json` (its bind mount is `:ro`, by design — single-writer rule). So the "Refresh now" button now drops a trigger file at `/opt/claude-ideas/.refresh-requested`, and a host-side systemd path unit runs `fetch-claude-limits.sh` as `luis` when it appears.

Install the path + service units once:

```bash
sudo cp /opt/homelab/scripts/claude-ideas/claude-limits-refresh.path    /etc/systemd/system/
sudo cp /opt/homelab/scripts/claude-ideas/claude-limits-refresh.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now claude-limits-refresh.path
systemctl status claude-limits-refresh.path
```

Smoke-test the trigger:

```bash
touch /opt/claude-ideas/.refresh-requested
sleep 3
journalctl -u claude-limits-refresh.service -n 30 --no-pager
cat /opt/claude-ideas/limits.json | python3 -m json.tool | head -20
```

### 7. Install the build watcher (dashboard "Build" button)

The build watcher picks up dashboard-submitted build jobs and runs Claude
Code inside a **per-build transient systemd unit**, so any dev servers Claude
spawns via the Bash tool (`npm run dev`, `tsx watch`, `node --watch`) are
contained in their own cgroup and reaped when the build finishes, fails, or
hits `RuntimeMaxSec`. The watcher itself runs as a `--user` service so it can
call `systemd-run --user`.

One-time setup as `luis`:

```bash
# Enable user-systemd persistence (so the watcher and its child units run
# even when nobody is logged in)
sudo loginctl enable-linger luis

# If the old SYSTEM-level service exists, take it down first
sudo systemctl disable --now claude-build-watcher 2>/dev/null || true
sudo rm -f /etc/systemd/system/claude-build-watcher.service
sudo systemctl daemon-reload

# Install the user-level unit + slice
mkdir -p ~/.config/systemd/user
cp /opt/homelab/scripts/claude-ideas/claude-build-watcher.service ~/.config/systemd/user/
cp /opt/homelab/scripts/claude-ideas/claude-builds.slice          ~/.config/systemd/user/

systemctl --user daemon-reload
systemctl --user enable --now claude-build-watcher
systemctl --user status claude-build-watcher
```

Smoke-test from the dashboard ("Build" any project) and confirm the
transient unit shows up:

```bash
systemctl --user list-units 'claude-build-*'
journalctl --user -u 'claude-build-*' -n 50 --no-pager
```

When you need to nuke every leftover build process (e.g. after a code
change, or to clean up zombies):

```bash
systemctl --user stop 'claude-build-*.service'   # kills the cgroups, not the watcher
# or, full reset:
systemctl --user restart claude-build-watcher
```

### 8. Verify cron is running

```bash
crontab -l
# After the first hourly fetch (or a dashboard "Refresh now"):
python3 -m json.tool /opt/claude-ideas/limits.json | head -20
```

## Schedule

Ideas are generated by the session warmer (cron, every 5 minutes) whenever it starts a 5-hour window. Do not add `claude-idea-generator.sh` back to cron.

| Job | Times (America/Tijuana, same as the host clock) |
|-----|-----------------------------------------------|
| `fetch-claude-limits.sh` | hourly, at minute 0 |
| `keepalive-claude-tokens.sh` | daily, 3:17 AM |
| `alert-claude-limits.sh` | hourly, at minute 5 |

Do not run the limits fetcher more often than hourly — a 3-minute interval produced HTTP 429s. Use the dashboard "Refresh now" button (the `claude-limits-refresh` path unit) for an on-demand update.

## Files

| File | Purpose |
|------|---------|
| `setup-claude-accounts.sh` | One-time install & per-account `claude /login`. The `setup-token` step it offers is no longer needed — leave it skipped |
| `claude-idea-generator.sh` | Generates one idea. **On-demand only** (not in cron as of 2026-12-04). Authenticates via `~/.claude-account-N/.credentials.json` under an exclusive `flock` |
| `fetch-claude-limits.sh` | Hourly: fetches usage limits + refreshes short-lived access tokens. Holds an exclusive flock on `.credentials.json` so it can't race with the keep-alive or generator scripts. Falls back to last-known-good with `stale: true` when refresh fails so the dashboard degrades gracefully |
| `keepalive-claude-tokens.sh` | Daily: forces a `refresh_token` rotation on every account so refresh tokens don't expire from idleness |
| `alert-claude-limits.sh` | Hourly: alerts if any account stays in error state for 2+ consecutive checks. Edit `notify()` to wire to ntfy/Home Assistant |
| `build-watcher.sh` | user-systemd-managed: picks up build jobs from the dashboard and spawns each in its own transient `claude-build-<id>.service` cgroup |
| `run-build.sh` | Runs `claude -p` for one build under `timeout 1800`. Status flows queued → running → zipping → done/error |
| `claude-build-watcher.service` | The watcher itself — install into `~/.config/systemd/user/` (linger required) |
| `claude-builds.slice` | Resource ceilings shared across all concurrent builds (Memory, Tasks, CPUWeight) |
| `claude-limits-refresh.path` + `.service` | systemd path watcher: host-side runs `fetch-claude-limits.sh` as `luis` when the dashboard drops `/opt/claude-ideas/.refresh-requested` |
| `session-warmer.sh` | Cron every 5 min: starts a 5-hour window on any idle account (04:00–22:59). With `IDEAS=on` it launches `idea-job.py` instead of a plain ping |
| `idea-job.py` | Background job per start: runs `generate-idea.py` (10-min cap), falls back to a plain "hi" if the generator failed before Claude got a request, refreshes limits, writes `generator.log` |
| `generate-idea.py` | One software idea per run via `claude -p --model sonnet` with WebSearch/WebFetch only; gates, dedupe, routing to the jsonl files |
| `idea-prompt.md`, `seeds.json` | Prompt template and the rotating market/angle seeds (56 markets x 10 angles) |
| `crontab-entries.txt` | Cron entries to paste (hourly fetch, daily keepalive, hourly alert, 5-minute warmer) |

## Authentication architecture

All three scripts (`claude-idea-generator.sh`, `fetch-claude-limits.sh`,
`keepalive-claude-tokens.sh`) authenticate through the **subscription OAuth
flow** in `~/.claude-account-N/.credentials.json` — the same path your
interactive `claude` sessions use.

We tried switching the generator to long-lived `sk-ant-oat01-` tokens (via
`claude setup-token`) after the 2026-04-21 outage to dodge the refresh-token
race. That worked for auth but failed the bigger goal: long-lived tokens
route through a separate billing bucket that `api.anthropic.com/api/oauth/usage`
doesn't report, so they don't open the 5-hour subscription session window —
which was the whole point of running ideas on a 4.5-hour schedule. Reverted. The generator is no longer scheduled; `/login` OAuth is still required for the limits dashboard.

### `flock`-based serialization on `.credentials.json`

All three writers acquire an **exclusive POSIX `flock`** on the per-account
`.credentials.json` before mutating it:

- `fetch-claude-limits.sh` — Python `fcntl.flock(LOCK_EX)` while reading +
  refreshing the access token
- `keepalive-claude-tokens.sh` — same, daily forced refresh
- `claude-idea-generator.sh` — bash `flock -x` held across the entire
  `claude -p` invocation, since the CLI itself may rotate the refresh token
  mid-call

Bash `flock` and Python `fcntl.flock` use the same kernel primitive, so the
three serialize cleanly. The dashboard API container is bind-mounted `:ro` on
the creds files, so it can never become a fourth writer.

If `.credentials.json` ever does get bricked (browser tab killed mid-rotation,
disk full, etc.), recover with:

```bash
/opt/homelab/scripts/claude-ideas/relogin-account.sh start N   # then paste the code
```

## Output

If you run the generator by hand, ideas append to `/opt/claude-ideas/project-ideas.jsonl` (legacy `.txt` is unused). Logs go to `/opt/claude-ideas/generator.log`. The dashboard Ideas view reads the JSONL file; an empty file shows an empty list.

## Notes

- The `CLAUDE_CONFIG_DIR` env var tells Claude Code which account to use
- `--no-session-persistence` keeps it stateless (no leftover sessions)
- Each run counts against that account's usage quota
- The generator is not in cron. Scheduled jobs are: fetch, session warmer, keepalive, and alert
- If an account's session expires, run `/opt/homelab/scripts/claude-ideas/relogin-account.sh start N`

## Auth model and re-login (2026-12-04)

The Claude Code CLI owns `~/.claude-account-N/.credentials.json` (it rotates the
single-use refresh token). `fetch-claude-limits.sh` and `keepalive-claude-tokens.sh`
only READ it (shared helper: `claude_creds.py`). When an access token is expired
they have the CLI refresh it with one tiny headless `claude -p` call, then re-read
the file. They never call the OAuth endpoint and never write credentials.

* `api.anthropic.com/api/oauth/usage` rate-limits **per account token** (HTTP 429,
  `Retry-After` ~900 s); a missing/garbage token gets 401. Polling with an expired
  token every few minutes kept the 429 alive. The fetcher never sends an expired
  token and honours Retry-After via `/opt/claude-ideas/limits-state.json`
  (backoff resets automatically when the credentials file changes, e.g. after login).
* Failures never wipe data: last-good values stay, flagged `stale`, with `error`.
* `claude auth status` only reads local files; it says "loggedIn" even with dead
  tokens. Use `relogin-account.sh status` to see real token state.
* `claude auth login` has no prompt to paste the authorization code, so it cannot
  be completed from a remote shell. Use `relogin-account.sh start N` (prints a URL),
  approve in any browser, then `relogin-account.sh paste N 'code#state'`.
* Claude's hard sign-in lifetime cannot be extended by use; when it ends the
  keepalive/alert logs say "login expired" and the account needs `relogin-account.sh`.
* Access tokens last ~8 hours. The hourly fetcher renews any token that will
  expire within 90 minutes (lightest option that actually keeps up). The 3:17 AM
  keepalive is only a backup. Do not run `claude -p` against a *copy* of
  `.credentials.json` to test refresh: the refresh token is single-use and
  rotating it in a copy invalidates the real file (copy the new file back if
  you do this).
* Dashboard labels come from each dir's `.claude.json` email, not a fixed
  slot-to-account map. After a re-login, a slot may hold a different email.

## Session warmer (2026-12-04)

The old idea generator existed to keep every Claude account inside an active
5-hour session window, not for the ideas themselves. `session-warmer.sh` does
that with one tiny `claude -p hi --model haiku` call and no projects.

Cron runs it every 5 minutes. Each run reads `/opt/claude-ideas/limits.json`
locally and only calls the CLI when a window needs to be started:

* A session is active when `five_hour.resets_at` is still in the future (or we
  just started one and wrote an estimated reset).
* If an account is idle between `ANCHOR` and `QUIET_START` (defaults 04:00 and
  23:00, America/Tijuana), the warmer starts a window, then refreshes that
  account's limits (honouring the usage-endpoint backoff).
* Nothing is started between `QUIET_START` and `ANCHOR`, so the 04:00 window
  always lands and resets at 09:00.
* An account at 100% weekly is skipped until that weekly window resets — a
  ping cannot open a session while the weekly cap is exhausted.
* Expired logins are skipped; `alert-claude-limits.sh` already pages those.
* At most one start per account per 4.5 hours; a lock file prevents overlap.
* The usage API can lag about a minute after the ping, so the warmer
  re-fetches a couple of times before recording an estimated resets_at.

Times live in `/opt/claude-ideas/warmer.conf` (`ANCHOR=04:00`, `QUIET_START=23:00`).
Logs: `/opt/claude-ideas/warmer.log`.

## Software idea generator (2026-12-04)

Luis wanted the warmer's session-starting pings to produce ideas "either for my CV or as a potential business",
software only, and not based on his own history.

**Flow.** `session-warmer.sh` decides an account needs a window (same rules as before: 04:00–22:59, idle window,
weekly < 99.5%, login valid, 4.5 h per-account gap, warmer lock). With `IDEAS=on` it launches `idea-job.py N`
detached instead of sending `claude -p hi`. The job waits (N-1) minutes (stagger), runs `generate-idea.py`
(10-minute cap, per-account lock `.locks/idea-N.lock` so runs never overlap), refreshes `limits.json` ~100 s in
and at the end, and writes the `generator.log` lines the dashboard health check reads.
If the access token is near expiry the warmer sends the plain ping instead (the CLI refresh is a ping anyway).

**Fallback.** `generate-idea.py` exits 10 (script/config error before launching Claude) or 11 (Claude never got a
request through: login/auth error). The job then sends the plain "hi" so the session still starts. If that also fails
the warmer's start stamp is cleared and retried after 30 minutes.

**The idea.** Software only (web/mobile/SaaS/dev tools/APIs/AI apps), one solo developer, MVP in 2–6 weekends.
No personal profile: `/opt/claude-ideas/profile.md` holds neutral builder constraints only. Each run gets a random
market (56) and angle (10) from `seeds.json`, avoiding the last 18 markets, and alternates the `cv` and `business`
tracks (`/opt/claude-ideas/idea-state.json`). The prompt forces: a named user and a painful concrete scene,
demand evidence from pages actually fetched, 3–5 competitors and why each fails, kill rules, a self-score, a
7.5 gate, and honesty rules (no invented facts, no padding evidence). Research budget: 6 searches + 4 fetches.

**Code gates after the model answers** (a miss goes to `rejected-ideas.jsonl` with the reason): score ≥ 7.5;
no hardware/IoT words; at least 2 evidence URLs reachable (dead links dropped); at least 2 competitors with URLs;
not a duplicate (name/tagline similarity) of anything in project-ideas, rejected-ideas, graveyard, samples or
seen-ideas.txt. Candidates the model killed are fed back as "researched and dead".

**Where things go.** Accepted: `/opt/claude-ideas/project-ideas.jsonl` (what the dashboard Ideas view reads) plus a
full copy in `/opt/claude-ideas/ideas-archive/`. Rejected: `rejected-ideas.jsonl`. Job log: `idea-jobs.log`.

**Daily cap (2026-12-04, Luis).** One idea per account per day: the idea run happens on an account's first
session start at or after `IDEAS_EARLIEST` (17:00) if it has not had one that calendar day (attempts count,
accepted or rejected; tracked as `idea_days` in `warmer-state.json`). Every other start, including 04:00, is a
plain "hi". Settings: `IDEAS_PER_ACCOUNT_PER_DAY=1`, `IDEAS_EARLIEST=17:00`. Simulate with
`session-warmer.sh --dry-run --force N --now 17:30` (`--now` is dry-run only).

**Cost.** Measured 2026-12-04: about 5 minutes and roughly 22% of a 5-hour window / ~3% of weekly per run
(the earlier 8% / 0.65% estimate was too low). Older note: About 8 minutes and ~8% of a 5-hour window, ~0.65% of the weekly limit per run (measured on sonnet,
medium effort). At most one run per account per day (see Daily cap).

**Operate.** `IDEAS=off` in `warmer.conf` returns to plain pings. Manual test:
`session-warmer.sh --dry-run --force N` (shows what it would do) and `session-warmer.sh --force N` (runs it now,
ignoring the active-window and 4.5 h guards; weekly/login guards still apply).
Single run without the warmer: `generate-idea.py --account N --track cv --out /tmp/x.jsonl` (sample mode: no archive).

**Dashboard (not changed; needs Copilot cloud).** The label "last idea" should read "last session warm" for
the generator.log heartbeat; the Ideas view could show `score`, `track`, `domain` and the evidence links, which
are now in each record.
