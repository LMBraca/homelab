# daytrader — parallel strategy race (paper trading)

**Six automated intraday strategy variants racing head-to-head** on **real Yahoo
Finance data and real timing**, each against its own **mock $100 account** — no
broker is connected and no real orders are ever placed. It runs unattended,
keeps every account's balance + full trade history in SQLite, and serves a live
leaderboard dashboard.

> Educational experiment, **not financial advice**. Paper money only.

## The race

Three ideas, all combinations, one paper account each, same one-trade-per-day
rule (combined variants take the *first* valid entry of the day from either
signal; the fundamentals checklist is a screen, not an entry, so it acts as a
daily watchlist filter and has no solo account):

| Variant | Entry signal(s) | Watchlist | Prior evidence |
|---|---|---|---|
| `vwap` | VWAP-reclaim | full | **validated edge** (EXPERIMENTS.md, twice OOS) |
| `fc` | first-candle | full | ORB family — failed OOS twice; racing to settle it forward |
| `vwap_fc` | both | full | untested combination |
| `vwap_fund` | VWAP-reclaim | fundamentals-screened | untested |
| `fc_fund` | first-candle | fundamentals-screened | untested |
| `vwap_fc_fund` | both | fundamentals-screened | untested |

**First-candle system** ([strategy_firstcandle.py](strategy_firstcandle.py)):
mark the first 15-minute candle's range, build its volume profile and take the
**value area** (70% of volume); the first *complete* 5-minute candle that closes
past a value-area edge triggers the breakout (above VAH ⇒ long, below VAL ⇒
short); stop at the opposite VA edge, fixed **2 : 1** target. On the cached
research window this traded ~99% of days at **−0.06 gross R/trade** — the race
exists to test it forward, not because the evidence favors it.

**Fundamentals screen** ([fundamentals.py](fundamentals.py)) — the "30-second"
checklist, applied once per day: revenue growth > 10%/yr, P/E < 25, PEG < 2,
ROE > 5%, quick ratio > 1.5. A missing metric fails (can't verify ⇒ stop —
note this rejects all banks, where Yahoo reports no quick ratio). In practice
only a couple of watchlist names pass, so the `*_fund` accounts trade a very
small universe — that concentration effect is part of what's being measured.

---

## Why VWAP-reclaim? (read this first)

This project started as a faithful automation of a YouTube *"one candle"* method
(opening-range → fair-value-gap → retest + engulfing → 3:1). That method was then
tested to destruction and **disproven**:

- Across **508 S&P 500 names / 2,142 one-minute trades**, its win rate sat *exactly
  on the mathematical breakeven line at every reward:risk ratio* — the signature of
  an entry with **zero directional edge**.
- Net of realistic execution (next-bar fills, spread, stop slippage) it lost
  **−0.33 R per trade** (t ≈ −6). No filter, stock type, or risk % rescued it.

The full pre-registered search — risk:reward sweeps, filters, stock-type buckets,
realistic-cost modelling, train/test splits — is in **[EXPERIMENTS.md](EXPERIMENTS.md)**.

That search found exactly one signal with a **real, twice-validated** directional
edge: **VWAP-reclaim**. It is now the live strategy.

---

## The strategy (VWAP-reclaim)

On the 1-minute chart, track the session **VWAP** (volume-weighted average price).

1. **Reclaim** — when price *closes back across* VWAP, that's the signal: a close
   from below to above ⇒ **long**, above to below ⇒ **short**. (Signals before
   09:40 ET are ignored — VWAP is noisy at the open.)
2. **Enter** at the next bar's open (you can only act after the signal bar closes).
3. **Stop** a wide **4 × ATR(15)** away — wide stops keep each trade's R large
   relative to fixed transaction costs, which is what makes the edge survive.
4. **Target** a fixed **2.5 : 1** reward.

Exactly **one trade per day**: the engine watches the whole watchlist and takes the
**first valid reclaim of the day** (earliest entry across all symbols), then manages
that position to its stop/target. Anything still open is flattened at 15:55 ET.

### The optimal set (from the research)

| Lever | Value | Why |
|---|---|---|
| signal | VWAP-reclaim | the only entry with edge above breakeven, on two independent windows |
| universe | broad, liquid **non-mega-cap** S&P names ([config.py](config.py) `WATCHLIST`) | the edge lives here; mega-caps had *no* edge |
| stop | 4 × ATR(15) | cuts cost-drag-per-trade |
| reward:risk | 2.5 | robust across the 2–3 region |
| risk per trade | **3%** (`RISK_PCT`) | ≈ the Kelly fraction; survives losing streaks (the old 20% compounds to ruin) |
| both-hit candle | stop assumed first | conservative |

### Honest expectation

The edge is **real but small and cost-sensitive**. Gross expectancy is
**+0.07 R/trade** (win rate ~36–48% depending on stop width, vs the breakeven for
its R:R), confirmed on both a 1-minute and a 2-minute window. **Net** of realistic
costs it's **+0.04 to +0.075 R at ~1.5 bps** (good execution: limit-order entries
near VWAP) but only **~breakeven at 3 bps**. Paper P&L here is **gross of spread**.

Because the validating out-of-sample window is short (~1–3 weeks of intraday data
is all Yahoo serves), this bot exists to **forward paper-test** the signal — to
accumulate genuinely out-of-sample live results — **not** as a green light for real
money. See [EXPERIMENTS.md](EXPERIMENTS.md) for the caveats in full.

---

## Architecture

| File | Role |
|---|---|
| [config.py](config.py) | all tunables (times, risk, watchlist, ports, **the `VARIANTS` race roster**) — **ET is forced regardless of host TZ** |
| [data.py](data.py) | Yahoo Finance client (1m/5m/daily, no API key, stdlib only) |
| [strategy_vwap.py](strategy_vwap.py) | VWAP-reclaim signal engine — deterministic, a pure function of the candle list |
| [strategy_firstcandle.py](strategy_firstcandle.py) | first-candle signal engine — 15-min OR → value area → 5-min close breakout, same pure interface |
| [fundamentals.py](fundamentals.py) | the 5-point checklist screen (Yahoo quoteSummary, cookie+crumb, once/day, cached) |
| [money.py](money.py) | position sizing + P&L (shared by both trade shapes) |
| [store.py](store.py) | crash-safe, idempotent SQLite persistence, one row per **(variant, day)**; auto-migrates the old single-account DB into the `vwap` variant |
| [engine.py](engine.py) | the live loop — fetches each symbol **once** per tick and runs every variant against the shared candles |
| [server.py](server.py) | Flask API + serves the dashboard; runs the engine in a daemon thread |
| [dashboard.html](dashboard.html) | self-contained live dashboard (leaderboard, overlaid equity curves, per-variant detail) |
| [backfill.py](backfill.py) | one-shot: reconstructs the non-vwap variants' history over the recoverable window (see below) |

### Backfilling the new variants' history

The five variants added after `vwap` start with empty accounts. To give the
leaderboard a comparable back-history, [backfill.py](backfill.py) replays the
same engines over the past sessions — starting at vwap's first recorded day —
and writes what each variant *would* have traded:

```bash
# on the server, against the live DB + fresh Yahoo:
cd /opt/homelab/daytrader
docker compose exec daytrader python backfill.py --dry-run   # preview
docker compose exec daytrader python backfill.py             # write it
```

It's **idempotent** (safe to re-run), leaves vwap's real rows untouched, and
skips today (the live engine owns the current session). **Hard limit:** it can
only reconstruct days where Yahoo still serves 1-minute candles for the whole
watchlist — about the last **8 days**. The DB never stored raw candles (only the
one symbol vwap traded), so older sessions are gone at 1m resolution and are
honestly reported as skipped, not fabricated. `*_fund` days are screened with
*current* fundamentals (Yahoo serves no point-in-time history; they barely move
over a week).

**Research / evidence (not used at runtime):** [EXPERIMENTS.md](EXPERIMENTS.md) is
the pre-registered log; [research.py](research.py), [signals.py](signals.py),
[bigtest.py](bigtest.py), [improver.py](improver.py), [final_vwap.py](final_vwap.py)
reproduce the numbers. [strategy.py](strategy.py) / [scanner.py](scanner.py) /
[backtest.py](backtest.py) are the retired one-candle code, kept only so the research
tools still import.

**Crash safety:** every tick re-fetches the full session-so-far and re-runs the
engine, then UPSERTs one row per day. `run_day()` is pure and `save_day()` is
idempotent; the day's locked symbol is read back from the DB on restart — so killing
the process mid-session and restarting reconstructs the exact same state. P&L is
never double-counted.

---

## Run it

### Local (quick look)

```bash
cd daytrader
python -m pip install -r requirements.txt

python data.py SPY                 # smoke-test the data feed
python server.py                   # live engine + dashboard on :8800

# reproduce the research (optional, fetches S&P 500 intraday data):
python bigtest.py 1m               # base-edge + realistic-cost numbers
python signals.py 1m               # the signal battery + VWAP stop/RR sweep
```

Open <http://localhost:8800>.

### Homelab (Docker, the way you'll leave it running)

```bash
# on the Ubuntu host (100.87.156.88, via Tailscale)
cd ~/homelab/daytrader
docker compose up -d --build
docker compose logs -f        # watch it watch the list and take the first reclaim
```

Dashboard: **http://100.87.156.88:8800** (Tailscale network). It also appears as a
tile on the main homelab dashboard.

State persists in `./data/daytrader.db`, so rebuilding for updates keeps the running
balance and history. To start over, stop the stack and delete `./data/`.

#### Optional: behind Caddy basic-auth

```
http://100.87.156.88:8790 {
  basicauth /* {
    luis <your-bcrypt-hash>
  }
  reverse_proxy 127.0.0.1:8800
}
```

---

## Configuration

Everything lives in [config.py](config.py); the common knobs are env vars:

| Env var | Default | Meaning |
|---|---|---|
| `DAYTRADER_SYMBOL` | _(unset → watch full list)_ | pin a single instrument, e.g. `SPY` |
| `DAYTRADER_PORT` | `8800` | dashboard / API port |
| `DAYTRADER_DB` | `data/daytrader.db` | SQLite path |
| `DAYTRADER_NO_ENGINE` | _(unset)_ | run the dashboard only, no trading loop |

Edit [config.py](config.py) for `RISK_PCT`, the VWAP knobs (`VWAP_STOP_ATR_MULT`,
`VWAP_RR`, `VWAP_ATR_LEN`, `VWAP_SIGNAL_START`), the first-candle knobs
(`FC_OR_MINUTES`, `FC_VA_PCT`, `FC_CONFIRM_MINUTES`, `FC_RR`), the fundamentals
thresholds (`FUND_*`), the `VARIANTS` roster, the `WATCHLIST`, and session times.
