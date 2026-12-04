# solsniper

A filtered late-entry Solana memecoin trading bot, built in four phases with
real go/no-go gates between them.

**It is deliberately not a sniper.** See [Why this is not a sniper](#why-this-is-not-a-sniper).

---

## The two numbers that shaped this

**Round-trip friction on a $10 position is 4–26% of the position**, depending
on how early you enter. Most of it is *fixed per trade* — a Jito tip costs the
same on $10 as on $10,000 — so small accounts are structurally disadvantaged.

**A +20% take-profit needs a ~76% win rate to break even.** A +200% target
needs 19%. Plausible filtered win rates run 25–40%, so any target below
roughly **+80%** cannot be traded profitably at this size, no matter how good
the filters are.

Run the maths yourself against your own config:

```bash
python -m sniper.cli friction
```

This is why the default exit is a **ladder** (bank half at 2x, trail the rest)
and not a small fixed take-profit. A strategy of "10% here, 20% there" is
structurally backwards for an asset class where losers go to −100%.

---

## Requirements

- **Python 3.9+** (developed and tested on 3.9.13; 3.11+ gives better asyncio)
- **An RPC endpoint that is not the public one.** This is not optional — see below.

```bash
python -m venv .venv
.venv\Scripts\activate          # Windows
# source .venv/bin/activate     # macOS / Linux
pip install -r requirements.txt
cp .env.example .env            # then edit it
```

### You need a real RPC key

The public `api.mainnet-beta.solana.com` endpoint **rate-limits
`getTokenLargestAccounts`**, which is how the bot reads supply concentration —
the single most predictive scam signal available.

The bot handles this by **refusing to trade** rather than trading blind:

```
FAIL  distribution_data   cannot read holder distribution - refusing to trade blind
      observed: getTokenLargestAccounts failed after 3 attempts: rate limited
```

That is correct behaviour, not a bug. Every other gate here treats missing
data as a rejection; this one has to as well, or a token with 90% of supply in
one wallet sails through on the grounds that we could not look.

Measured on the public endpoint: **~1 launch captured in 3 minutes**, against
the 6–10/minute pump.fun actually produces, plus frequent websocket drops. A
free Helius or QuickNode key fixes both. Put it in `.env`:

```
SNIPER_RPC_HTTP=https://mainnet.helius-rpc.com/?api-key=...
SNIPER_RPC_WS=wss://mainnet.helius-rpc.com/?api-key=...
```

If you genuinely want to run blind, set `gates.distribution.require_holder_data:
false` — deliberately, knowing what you are giving up.

---

## The dashboard

`http://<host>:8801` — served automatically whenever `paper` or `live` is
running. It shows:

- **Bankroll** — the equity curve, one point per closed trade, with a dashed
  line at the opening balance so "even" is always visible. Hover for the trade
  behind each step.
- **Decision funnel** — launches seen → evaluated → passed → traded.
- **Why tokens were rejected** — which gate ended each evaluation, ranked.
- **The $100 journey** — phase gates plus a *projected time to funding real
  money*, extrapolated from your observed launch rate and pass rate. It says
  "not yet estimable" rather than inventing a number when there isn't data.
- **Decision log** — every evaluation. Click any row for the complete
  gate-by-gate record: authorities, extensions, depth, exit impact, round-trip
  return, holder concentration, bundle share, deployer age, and every fill.
- **Closed trades**, open positions, gate activity (including a never-fired
  list), and the running configuration.
- **Export CSV** for offline analysis, or `GET /api/trades.csv?mode=paper`.

The web layer is **read-only** and opens its own SQLite connection. It can be
restarted, or crash, without affecting trading. `sniper.cli serve` runs the
dashboard alone against an existing database, with no engine.

Set `web.enabled: false` in `config.yaml` to run headless.

## Outcome tracking — the training data

Every token the bot judges is **re-priced at 5, 15, 30 and 60 minutes after
the decision** — the ones it rejected as well as the ones it bought. Cost is
Jupiter quotes, not RPC credits, so it doesn't touch the Helius budget.

This closes a hole that made two things impossible. A snapshot records what a
token looked like when it was judged; nothing recorded what it did *next*, so:

```bash
python -m sniper.cli calibration
```

...could not previously be answered. It reports, per rejecting gate, how often
those tokens went on to rug versus double:

| Rejecting gate | n | rugged | median peak | hit +100% | |
|---|---|---|---|---|---|
| `liquidity` | 20 | 0% | +80% | 35% | costing you money |
| `top_holder` | 11 | 82% | −40% | 0% | earning its place |
| `route_exists` | 7 | 100% | −40% | 0% | doing its job |

*(illustrative shape, not real results)*

"Too strict" stops being a feeling and becomes a number.

### The dataset

```bash
python -m sniper.cli dataset --out data/training.csv
# or: http://<host>:8801/api/dataset.csv
```

One row per evaluated token: every snapshot feature joined to the realised
outcome (`max_gain_pct`, `time_to_peak_s`, `rugged`, …). That's the shape a
model trains on, and **it cannot be reconstructed after the fact** — if it
isn't recorded as it happens, the history is gone.

Two things to know before training anything on it:

- **Rows are ordered by `eval_at`, and evaluation must be walk-forward.**
  Train on early rows, test on later ones. A random train/test split on
  time-series data leaks the future into training and produces a model that
  backtests beautifully and loses money.
- **Sample size.** At ~3% of tokens doubling, 1,000 launches gives ~30
  positives (noise), 5,000 gives ~150 (marginal), 50,000 gives ~1,500
  (workable). At the observed capture rate that last figure is about two
  weeks.

Gradient-boosted trees over these ~25 tabular features, not deep learning.
And keep the hard safety gates as rules regardless — a live mint authority is
not a probabilistic question, and a model that learns "60% chance of honeypot
is acceptable" is worse than no model.

## The four phases

Each phase has gates that can genuinely fail and send you backwards. Check
where you stand at any time with `python -m sniper.cli status`.

### How launches are discovered

**By polling a new-pools index, not a websocket subscription.**

A `logsSubscribe` on `mentions: [pump.fun]` delivers *every* transaction
touching the program — every buy, every sell — to find the few that are
creations. Measured live: **9,137,063 websocket messages yielded 728
launches**, roughly 40–80 GB/day. The provider began refusing the connection
with HTTP 429, and the listener sat dead for **13 hours** while every other
health signal looked normal.

Polling returns only creations:

| | Websocket | Polling |
|---|---|---|
| Launches seen | 135/hr | **~4,200/hr** |
| Data volume | 40–80 GB/day | ~6 requests/min |
| RPC credits | high | **zero** |
| Free tier | dies in hours | fine |

The trade is latency — a pool is seen up to one poll interval late, and the
index itself lags ~3 minutes. That costs this strategy **nothing**, because it
waits `maturation.min_age_s` (two minutes) before evaluating anything. Paying
for millisecond discovery and then sitting on it for two minutes was never a
coherent design.

The engine measures whether it is keeping up: one page spans ~33 seconds at
current volume, so a 15-second poll gives a 2.2× margin. If launches start
ageing off the page between polls it says so, because that failure is
otherwise silent. Set `listener.source: websocket` to go back to a
subscription on a paid tier.

### Phase 1 — record reality

```bash
python -m sniper.cli listen
```

Subscribes to pump.fun, PumpSwap and Raydium over websocket and logs every
token creation with its mint, deployer, venue and slot. Trades nothing.

> **Gate:** 1,000+ launches captured, and snapshots replayable.

### Phase 2 — paper trade against it

```bash
python -m sniper.cli paper
python -m sniper.cli report
```

Runs the full rule set and simulates fills at real Jupiter quotes, charged the
network costs a quote cannot see. Every gate outcome is stored — passes,
rejections and skips — so `report` can tell you which gates are load-bearing
and which have never once fired.

> **Gate:** 500+ paper trades, positive expectancy, and a 95% confidence
> interval that excludes zero.
>
> Why 500 and not 200: at 200 trades a 30% win rate carries a Wilson interval
> of roughly 24–37%, which spans "profitable" and "not". A positive mean whose
> interval straddles zero is not evidence of an edge — it is evidence of not
> enough trades.

### Phase 3 — live at minimum size

```bash
python -m sniper.cli live      # requires typing LIVE to confirm
```

Real money, `$8–10` positions, from a burner wallet funded with the bankroll
and nothing else. Paper and live share **exactly one code path** — only the
executor differs — which is what makes the divergence gate meaningful.

> **Gate:** 100+ live trades with realised PnL within 30% of paper. If live
> diverges badly, your fill model is wrong: go back to Phase 2.

### Phase 4 — scale, or stop

> **Gate:** positive expectancy across a regime change, not one good week.

If Phase 3 failed, the correct outcome is to stop. You will have spent weeks
and learned real distributed-systems and market-microstructure engineering for
a $100 tuition, which is a good trade.

---

## Why this is not a sniper

Competitive launch sniping in 2026 means co-located bare-metal RPC, Yellowstone
gRPC with server-side filters, Jito ShredStream and pre-signed transaction
templates — a sub-150ms budget against an amateur path measured at 430–680ms.
That stack runs **$500–$2,200/month**.

You will not win that race with $100. So this bot does not enter it.

Instead it **waits** (`maturation.min_age_s`, default 120s), lets the launch
block reveal whether insiders are holding or distributing, lets liquidity
establish, and only then decides. The edge comes from rejecting bad tokens,
not from arriving first — the one axis where a small account is not
automatically outgunned.

`friction.jito_tip_lamports` therefore defaults to **0**. When you are not
racing anyone, the tip buys nothing.

---

## The rule set

Any single hard gate ends evaluation. No scoring, no weighted average, no
override. Soft gates halve the position and stack.

Inspect any token against the live rules:

```bash
python -m sniper.cli check <mint-address>
```

| Gate | Severity | Catches |
|---|---|---|
| `mint_parse` | reject | Unreadable mint. Unknown is not safe. |
| `mint_authority` | reject | Deployer can print unlimited supply |
| `freeze_authority` | reject | Your account can be frozen so you cannot sell |
| `token2022_extensions` | reject | Transfer hooks, permanent delegate, pausable, … |
| `transfer_fee` | reject | Exit tax, or an authority that can add one later |
| `route_exists` | reject | Buyable but not sellable — a honeypot |
| `round_trip` | reject | Buy+sell priced at our real size loses >10% |
| `liquidity` | reject | Pool too thin to survive anyone else's exit |
| `exit_impact` | reject | *Our own* exit moves the price too far |
| `pool_share` | reject | Position too large a share of the pool |
| `distribution_data` | reject | Cannot read holder concentration at all |
| `top_holder` | reject | One wallet >15% can end the token alone |
| `top10_holders` | reject | Same risk, spread to look innocent |
| `bundle_share` | reject | Launch block still holds >25% of supply |
| `deployer_blocklist` | reject | Deployer has rugged before |
| `holder_count` | size down | Few holders — little organic demand |
| `deployer_age` | size down | Wallet funded <24h ago, no history |

Three design decisions worth knowing about:

**The Token-2022 check is an allowlist, not a blocklist.** Any extension not
explicitly cleared rejects the token. A blocklist fails *open* the day a new
hostile extension ships; an allowlist fails closed, which is the right
direction for a check whose failure mode is "cannot sell".

**Bundling is a technique, not a verdict.** Teams bundle to stop snipers taking
the entire opening supply. What decides the trade is how much the launch block
took *and whether those wallets still hold it*, so both are measured.

**Depth and exit impact are measured at two different sizes.** A $9 sell into a
deep pool has a true price impact near zero, so the few basis points a router
reports back are fee and routing overhead — dividing by that number values a
$1.9M pool at $8,600. Depth therefore uses a separate, much larger probe
(`probe_size_usd`, default $2,000) where impact is above the noise floor, while
exit impact stays quoted at our real size because that is what leaving actually
costs us.

---

## Exits

Precedence, highest first:

1. **hard stop** (−35%) — capital preservation outranks everything
2. **max hold** (1h) — no longer the trade we entered
3. **ladder** (sell 50% at 2x) — recover the cost basis
4. **trailing stop** (−30% from peak) — protect the runner
5. **time stop** (flat after 90s) — pumped then flatlined; it already failed

A position that cannot be sold is booked as a **realised total loss**, not left
open. Counting an unsellable bag any other way is precisely the bias that makes
published memecoin win rates lie: the widely-quoted "73% of pump.fun traders
were profitable in April 2026" measures *realised* PnL only, so every wallet
still holding a worthless token is invisible.

---

## Circuit breakers

Halt on −25% in 24h, 5 consecutive losses, or −50% total drawdown. Halts are
**persisted** — a restart does not clear one:

```bash
python -m sniper.cli clear-halt --mode live
```

Most catastrophic bot losses are one bad rule executed several hundred times
before anybody noticed.

---

## Reclaiming rent

Every first-time token purchase locks **0.00203928 SOL (~$0.21)** as rent.
Selling does not return it — the empty account persists and keeps holding your
SOL. Across 100 trades that is ~$21 stranded: **a fifth of a $100 bankroll**.

Positions close their own token account on exit. To sweep any that escaped:

```bash
python -m sniper.cli sweep-rent
```

---

## Commands

| Command | Does |
|---|---|
| `listen` | Phase 1 — record launches, trade nothing |
| `paper` | Phase 2 — full rules, simulated fills |
| `live` | Phase 3 — real money, minimum size |
| `status` | Where you stand against the phase gates |
| `report` | Performance, gate firing rates, exit mix |
| `friction` | Trade costs and break-even maths |
| `check <mint>` | Run the rule set against one token now |
| `replay` | Re-run *current* rules over stored snapshots |
| `sweep-rent` | Close empty token accounts |
| `clear-halt` | Lift a circuit breaker, deliberately |

`replay` is what makes tuning honest: change a threshold, replay against every
snapshot you have recorded, and see what it would have rejected — without
waiting for new launches, and without the temptation to fit the rule to the
last trade that hurt.

---

## Tests

```bash
python -m pytest tests -q      # 105 tests
```

Weighted towards the parts whose failure mode is losing money: mint parsing
(`test_token2022.py` builds account bytes against the documented on-chain
layout), the rule set, the friction maths, and the exit state machine.

The gate tests run against the **shipped `config.yaml`**, so they also assert
that the default thresholds behave the way this README claims.

---

## Configuration

Every threshold lives in `config.yaml`; there are no magic numbers in the code.
Unknown keys are a hard error at startup — silently ignoring a typo is how a
safety gate ends up disabled without anyone noticing.

Config is validated eagerly, including cross-field checks. For example,
`min_position_usd` must sit below `position_fraction × bankroll ×
size_down_factor`, or a single caution flag silently becomes a rejection.

---

## Known limitations

- **Bundle analysis needs a young token.** It scans up to
  `bundle_scan_max_sigs` signatures back to find the creation slot. If the page
  comes back full, the token is older than the window and the check reports
  *not analysed* rather than inventing a number.
- **Holder count** uses `getProgramAccounts` with a memcmp filter, which most
  endpoints refuse. It degrades to a skipped soft gate.
- **The free Jupiter tier intermittently returns degraded quotes** (observed:
  a 100%-price-impact route on a deeply liquid token). The gates fail closed,
  so the cost is a missed trade rather than a bad one.
- **Log-marker detection** is cruder than decoding each launchpad's
  instructions. It survives program upgrades that keep instruction names, but a
  renamed instruction means missed launches until `constants.py` is updated.
- **Round-trip quotes do not see their own impact.** The sell leg is priced
  against pre-buy state, so real round trips come back *worse* than the probe
  suggests, never better.

---

## Before you fund anything

- Every swap is a **taxable event**. Fills are logged to SQLite from the first
  trade; export them rather than reconstructing from a block explorer later.
- **Use a burner wallet.** The bot's key sits in a process that talks to the
  internet and executes untrusted token programs. Assume it can be stolen and
  cap the loss at what is in it. `.env` is gitignored; keep it that way.
- A spectacular +100% year on $100 is **$100**. The return on this project is
  the engineering and the market understanding. Treat the money as tuition and
  every decision above gets easier.

The base rate for this activity is loss. Nothing here is financial advice.
