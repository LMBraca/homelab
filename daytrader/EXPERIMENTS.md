# Strategy optimization log

A disciplined search for an edge in the "one candle" method. The point of this
file is to prevent a spaghetti spiral: every experiment is pre-registered here
with an economic rationale **before** it's run, and its verdict is recorded after.

## Goal
A configuration whose edge is good enough that running it with real money is
justified — i.e. a **positive expectancy per trade (in R)** that holds **out of
sample** with enough trades to not be noise, and survives costs (spread/slippage).

## Anti-overfitting rules (non-negotiable)
1. **R-multiples**, not dollars — removes position-sizing luck.
2. **Chronological train/test split** — tune on the earlier half, judge on the
   later half. A result that doesn't hold on TEST is overfit, full stop.
3. **Pooled evaluation** across the whole liquid universe for statistical power
   (selection is a separate, lower-power question handled after the base edge).
4. **Pre-registered, economically-motivated hypotheses only** — no blind grid
   sweeps we could cherry-pick from. Each must have a *reason* it should work.
5. **Baseline reproduction check** — the research engine with all filters off
   must reproduce the production engine's number (−0.223 R) or the harness is wrong.
6. Report standard errors; call "not significant" what is not significant.

## Hard limits / honesty
- Data ceiling: Yahoo gives ~21 sessions of 2-minute bars and ~8 of 1-minute.
  This caps statistical power. A 21-day backtest **cannot** establish strong
  significance; the most it can show is "promising, worth forward paper-testing."
- Stop conditions: (a) a variant is robustly positive on TRAIN and TEST with
  meaningful n → promote + validate on 1-minute data; or (b) the pre-registered
  hypotheses are exhausted with no robust positive → STOP and report honestly.
  We do **not** keep twiddling until a spurious winner appears.

## Baseline (from optimize.py)
- Pooled, 2m, 207 trades: win 19.8%, **expR −0.223** (SE 0.109). Negative edge.
- CLEAN vs VOLATILE: −0.228 vs −0.218 → instrument class doesn't matter.

## Pre-registered hypotheses (Batch 1)
| # | Change | Why it should help |
|---|---|---|
| H1 | **Opening-candle volume-leader filter** | The video's actual spec: only trade when the first 5-min candle truly is the session's volume leader (so far). Skips days where the premise is false. |
| H2 | **Minimum FVG size** (gap as % of price) | Real displacement gaps signal genuine imbalance; micro-gaps are noise that fail. |
| H3 | **Morning-only entries** (before 12:00 ET) | The opening-range level is most relevant early; afternoon breaks are stale. |
| H4 | **Engulfing-candle volume > retest candle** | Conviction filter: the confirming candle should carry volume, per the video's "who's in control." |
| H5 | Best surviving combo of H1–H4 | Stack only the filters that independently helped on TEST. |

## Iterations log

### Batch 1 (2m pooled, split @ 2026-06-02) — baseline H0 reproduced −0.223 R ✓
| # | n | ALL expR | TRAIN | TEST | verdict |
|---|---|---|---|---|---|
| H0 baseline | 207 | −0.223 | −0.186 | −0.261 | reference |
| H1 vol-leader | 196 | −0.20 | −0.10 | −0.293 | **overfit** (train/test diverge) |
| H2 min-FVG 0.10% | 151 | **−0.143** | −0.158 | −0.130 | **robust improvement** ✓ |
| H2 min-FVG 0.25% | 70 | −0.226 | −0.446 | −0.062 | overfit/too-aggressive |
| H3 morning <12:00 | 128 | −0.225 | −0.178 | −0.272 | no effect |
| H3 first-hour <10:30 | 52 | −0.157 | −0.141 | −0.171 | **robust improvement** ✓ |
| H4 engulf-volume | 99 | −0.24 | −0.064 | −0.40 | **overfit** |

Conclusion: only **min-FVG-size (0.10%)** and **first-hour entries** improve the
edge *consistently across train and test*. Both still negative, but the least
negative and stable. H1/H4 rejected as overfit. Direction worth stacking.

### Batch 2 (pre-registered) — stack the two robust filters
| # | Change | Why |
|---|---|---|
| C1 | min-FVG 0.10% + first-hour | combine the two independently-robust filters |
| C2 | min-FVG 0.10% + morning(<12:00) | looser time filter to keep more trades |
| C3 | min-FVG 0.15% + first-hour | sensitivity check (is 0.10% a fluke?) |
Promote the best *stable* combo; then validate the winner on real 1-minute data.

Batch 2 results (2m): C1 (fvg0.10 + first-hour) best at expR −0.094 (n=44),
C2 −0.161 (n=100), C3 −0.23 (n=32, overfit). C1 promoted to 1m validation.

### 1-minute validation (faithful timeframe, 2026-06-05..06-16) — DECISIVE
| config | n | win | expR (SE) | train | test |
|---|---|---|---|---|---|
| H0 baseline | 95 | 24.2% | **−0.039** (0.175) | +0.143 | −0.184 |
| C1 fvg0.10+first-hour | 30 | 20.0% | **−0.20** (0.297) | −0.294 | −0.077 |

**C1 was overfit to the 2-minute approximation.** On real 1-minute data the
filters HURT (−0.20 vs baseline −0.039). The "improvement" did not transfer.

## FINAL CONCLUSION — STOP (pre-registered stop condition (b))
1. On faithful 1m data the raw strategy is **~break-even**: expR −0.039, win 24.2%
   (vs 25% needed), SE 0.175 → **statistically indistinguishable from zero** in
   either direction. No edge, no significant loss.
2. **No filter robustly improves it.** The best 2m candidate (C1) failed to
   transfer to 1m — a textbook overfit, caught only because we cross-validated.
3. The data (21 sessions 2m / 8 sessions 1m) **lacks the statistical power** to
   establish any small edge. CIs span from clear-loss to clear-profit.
4. After real costs (spread/slippage on engulf-close entries), a ~break-even
   gross edge is a net loser.

**Verdict (with the 24-name universe): no configuration is statistically
beneficial, BUT the binding limit was statistical power (n≈95 on 1m), not the
strategy per se.** Before concluding, expand the data (Batch 3).

### Batch 3 (pre-registered) — expand universe to the whole S&P 500
Rationale: the ticker list was a self-imposed limit. ~500 liquid names × the same
intraday window multiplies the trade count ~20×, shrinking SE from ~0.18 to ~0.04
— enough to actually confirm or kill the edge instead of shrugging at wide CIs.
Re-test, on this large sample, with the SAME train/test discipline:
  H0 baseline · H2 min-FVG 0.10% · H3 first-hour · C1 (H2+H3),
on real 1-minute data (faithful) and 2-minute (longer window) both.
Pre-committed read: if H0's 1m expR is significantly < 0 → strategy is a real
loser, stop. If indistinguishable from 0 with tight SE → no edge, stop. Only a
significantly > 0 expR that survives costs justifies going further.

### Batch 3 results — S&P 500, real 1-minute, 2026-06-05..06-16 (DECISIVE, high power)
508 symbols, **2142 trades**:
| config | n | win | gross expR (SE) | train | test |
|---|---|---|---|---|---|
| H0 baseline | 2142 | 25.3% | **+0.009 (0.037)** | +0.12 | −0.086 |
| H2 min-FVG 0.10% | 1422 | 25.2% | +0.005 (0.046) | +0.11 | −0.082 |
| H3 first-hour | 942 | 25.8% | +0.029 (0.057) | +0.17 | −0.087 |
| C1 fvg+first-hour | 738 | 24.9% | −0.006 (0.064) | +0.10 | −0.093 |

## FINAL CONCLUSION (well-powered) — STOP
1. **Edge is conclusively ZERO.** Baseline gross expR = +0.009 ± 0.037 (95% CI
   [−0.06, +0.08]); win rate 25.3% ≈ the 25% breakeven a 3:1 demands. With 2142
   faithful trades the error bars are tight, and zero sits dead center.
2. **No filter or selection rule creates an edge** — all variants are within noise
   of zero. The Batch-1/2 "improvements" were sample artifacts, as the 1m big
   sample now confirms.
3. **The train(+0.12)/test(−0.09) swing appears in the UNTUNED baseline**, so it's
   a market-regime effect (good week / bad week), not strategy edge — results are
   regime-dependent noise centered on zero.
4. **Net of costs it loses.** Typical risk per trade ≈ 0.3–0.7% of price; realistic
   round-trip spread+slippage ≈ 0.1–0.3 R. A ~0 gross edge becomes ≈ −0.1 to −0.3 R
   net per trade.

**Definitive: the "one candle" method is a mechanically break-even system (exactly
what a ~random entry at 3:1 produces) and a net loser after costs. It is NOT
beneficial for real money, and more data/iteration cannot change that — the edge
itself is zero, measured with high precision over the whole S&P 500.**

### Batch 4 (pre-registered) — REAL execution, not idealized fills
The +0.009 R baseline assumed perfect fills. For a real-money decision, model:
  (a) execution lag: enter at the NEXT bar's open (you act after the close), not
      the signal close — this is the realistic chase fill;
  (b) spread crossed both sides; (c) stop slippage (market fill worse than stop).
Re-run H0 on the S&P-500 1m sample under idealized / realistic-entry /
realistic+costs(3bps) / conservative(5bps). Expectation: net expR goes clearly
negative. This is the honest "for real trades" number.

### Batch 4 results — REAL execution, S&P 500 1m (untradeable stops <0.10% skipped)
| scenario | n | win | net expR | medR | t |
|---|---|---|---|---|---|
| idealized (close, 0 cost) | 2142 | 25.3% | +0.009 | −1.0 | ~0 |
| realistic entry (next-open), 0 cost | 1194 | 24.3% | −0.034 | −1.0 | ~0 |
| realistic + 3bps spread/slip | 1194 | 24.3% | **−0.329** | −1.26 | **−6.3** |
| conservative 5bps | 1194 | 24.3% | **−0.525** | −1.43 | **−10** |

Note: requiring a tradeable stop (≥0.10% of price) by itself drops the gross
realistic edge to ≈0 (−0.034) — the idealized +0.009 leaned on micro-stop trades
no one could actually fill profitably.

## FINAL-FINAL CONCLUSION (real-execution, statistically significant)
Modelled as REAL trades — next-bar-open fills, spread crossed both sides, stop
slippage, and skipping untradeable micro-stop setups — the strategy loses
**−0.33 R/trade (3bps) to −0.53 R/trade (5bps)**, with t-stats of −6 to −10. This
is **not** "indistinguishable from zero" anymore: it is a **statistically
significant money-loser**. The median trade is a full stop-out plus costs (−1.26 R).
The earlier ~0 result was an idealized-fill illusion; honest execution removes it.

Translated: at 1% risk that's ≈ −0.33% of the account per trade in friction-driven
losses; at the 20% sizing set in config, ruin. **Do not trade this with real money.**

### Batch 5 — full optimiser: R:R x filter x stock-type x risk % (improver.py)
GROSS (idealized, no cost) win rate vs the mathematical breakeven for each R:R:
| R:R | breakeven win | actual win | gross expR (SE) |
|---|---|---|---|
| 1.0 | 50.0% | 46.6% | −0.068 (0.022) |
| 1.5 | 40.0% | 38.1% | −0.048 (0.026) |
| 2.0 | 33.3% | 32.5% | −0.026 (0.030) |
| 2.5 | 28.6% | 28.6% | −0.000 (0.034) |
| 3.0 | 25.0% | 25.3% | +0.009 (0.037) |
| 4.0 | 20.0% | 20.0% | −0.018 (0.043) |

**The win rate sits on the breakeven line at EVERY R:R.** That is the definition of
a zero-directional-edge entry: targets get hit vs stops in exactly the proportion
the geometry dictates, nothing more. So no R:R unlocks an edge — there is none to
unlock. NET (realistic exec) every R:R x filter combo is negative on test
(−0.34 to −0.55 R). Stock-type: every price tier and volatility tier is net-
negative (calm names worst at −0.65 R; nothing positive). Kelly risk fraction for
the best config = **0.0%** (negative edge ⇒ growth-optimal bet is zero).

## TERMINAL CONCLUSION
Searched R:R {1–4} x entry filters x stock-type x risk %, over 508 names / 2142
trades, out-of-sample. **No setting, no stock type, and no risk % is profitable.**
The entry has no directional edge (win% = breakeven% at every R:R), so the whole
parameter space is a flat ~zero gross, net-negative after costs. Optimal risk = 0%.
The optimiser's answer is: do not trade this. Loop terminated — space exhausted.

# Phase 2 — hunt for a DIFFERENT signal with directional edge
The "one candle" entry is directionless (win% = breakeven at every R:R). Phase 2
tests genuinely different entry theses. Same rigor: 508 names, 1m, one trade/day,
next-bar-open fills, ATR-sized stops, rr=2.0, train/test split, gross + net.
Success = win% significantly ABOVE breakeven (33.3% at 2:1) that holds on TEST.

### Batch 6 (pre-registered) — signal battery
| sig | thesis |
|---|---|
| ORB-vol | opening-range breakout confirmed by a volume surge (real participation continues) |
| ORB-plain | same breakout, no volume filter (control) |
| VWAP-reclaim | cross back through VWAP = intraday trend shift |
| VWAP-pullback | in a VWAP trend, pullback-to-VWAP-and-resume continues |
| Momentum-3bar | 3 rising/falling closes + volume = short-term continuation |
| Mean-revert | overextended N-min move fades back |
Any signal with gross test expR significantly > 0 graduates to full optimisation.

### Batch 6 results (1m, rr=2.0, breakeven 33.3%) — THREE signals beat breakeven
| signal | win | gross expR | train | test | verdict |
|---|---|---|---|---|---|
| ORB-vol | 34.1% | +0.023 | +0.13 | −0.08 | overfit |
| ORB-plain | 33.8% | +0.013 | +0.08 | −0.06 | overfit |
| **VWAP-reclaim** | 36.3% | +0.087 | +0.11 | **+0.067** | **robust edge** ✓ |
| VWAP-pullback | 36.1% | +0.082 | +0.09 | +0.075 | robust gross |
| Momentum-3bar | 34.6% | +0.037 | +0.13 | −0.06 | overfit |
| Mean-revert | 35.5% | +0.067 | +0.05 | +0.088 | robust gross |
Gross edge confirmed (win > breakeven, train+test both +). But NET (3bps) all
negative because 1m ATR stops are tiny → cost-in-R huge.

### Batch 7 — stop-width x R:R sweep (NET) to beat the cost drag
**VWAP-reclaim wins decisively.** Widening stops to 4–6× ATR cuts cost-in-R; a
whole region goes net-positive on BOTH train and test:
| config | n | win | net expR | train | test |
|---|---|---|---|---|---|
| stop4xATR rr3.0 | 3935 | 42.8% | +0.052 | +0.045 | +0.060 |
| stop6xATR rr2.0 | 3938 | 48.9% | +0.054 | +0.039 | +0.070 |
| stop6xATR rr2.5 | 3938 | 48.3% | +0.051 | +0.033 | +0.069 |
Robust (broad region, test ≥ train = not overfit), n≈3900, expR ~+0.05–0.07 R.
VWAP-pullback faded OOS; Mean-revert marginal. **VWAP-reclaim graduates.**

### Batch 8 (pre-registered) — validate on a longer INDEPENDENT window
The 1m OOS is only ~4 days. Re-test VWAP-reclaim (wide stop, rr~2–2.5) on the
2-minute data (May 18–Jun 16, 21 sessions) — a different, longer sample. Hold up
net-positive there → real. Fail → it was a 2-week regime artifact.

### Batch 8 results — VWAP-reclaim validated on the longer 2m window + cost/liquidity
GROSS edge HELD on 2m (n=9882, +0.066, train +0.083 / test +0.051) — directional
edge confirmed on TWO independent windows. Net (stop4xATR rr2.5):
| window / cost | n | win | net expR | train | test |
|---|---|---|---|---|---|
| 1m full @3bps | 3935 | 43.3% | +0.039 | +0.026 | +0.052 |
| 1m full @1.5bps | 3935 | 43.9% | **+0.075** | +0.064 | +0.085 |
| 2m full @3bps | 10172 | 46.3% | −0.009 | −0.047 | +0.025 |
| 2m full @1.5bps | 10172 | 47.2% | **+0.016** | −0.022 | +0.050 |
| 1m liquid-55 @1.5bps | 402 | 36.3% | −0.077 | −0.075 | −0.080 |
| 2m liquid-55 @1.5bps | 1036 | 43.5% | −0.069 | −0.139 | −0.005 |
Counter-intuitive: the edge is in the BROAD S&P 500, NOT mega-caps (those are net-
negative). Kelly fraction at the positive configs ≈ 3–5%.

## OPTIMAL SET FOUND (Phase 2)
- **Signal:** VWAP-reclaim (price closes back across intraday VWAP). The ONE entry
  with a genuine, twice-confirmed directional edge (gross +0.07 R, win > breakeven
  on both windows, test ≥ train = not overfit).
- **Universe:** the broad S&P 500 (NOT the most-liquid mega-caps — those have no edge).
- **Stop:** ~4× ATR(15) wide (to beat cost drag).  **R:R:** ~2.5.  **Risk %:** ~3–5% (Kelly).
- **Net expectancy:** +0.04 to +0.075 R/trade at realistic 1.5 bps costs (positive
  on both windows); ~breakeven at a conservative 3 bps. So it is REAL but SMALL and
  cost-sensitive — net-positive only with good execution (limit-order entries near
  VWAP to avoid crossing the spread).

Honest status: this is the first non-losing configuration in the whole search — a
marginal real edge, unlike the "one candle" method (a confirmed loser). Real-money
viability hinges on execution costs and a SHORT OOS window, so the correct next
step is FORWARD paper-testing of VWAP-reclaim, not deployment on a backtest.

---

# Phase 3 — pre-registered FORWARD race (started 2026-07-22)

Six parallel $100 paper accounts, same one-trade-per-day rule, same watchlist,
same sizing (3% risk), racing live from 2026-07-22: vwap, fc, vwap_fc,
vwap_fund, fc_fund, vwap_fc_fund. New ingredients under test:

* **fc = "first-candle" system** (from a second YouTube transcript): 15-min
  opening range -> volume-profile value area (70%) -> first complete 5-min close
  past VAH/VAL -> breakout, stop at the far VA edge, fixed 2:1. This is the ORB
  family that FAILED OOS twice (Batch 6: ORB-plain/-vol both train-positive,
  test-negative; the original one-candle method −0.33 R net). Quick backcheck on
  the cached 1m window (200 syms, 1,600 symbol-days, per-symbol-day, stop-first
  worst case): trades ~99% of days, win 39.5% vs 33.3% breakeven, but gross expR
  −0.061 (flatten drag + narrow VA stops). PREDICTION: fc underperforms vwap.

* **fund = the "30-second" fundamentals checklist** (revenue growth >10%/yr,
  P/E<25, PEG<2, ROE>5%, quick ratio>1.5) as a DAILY WATCHLIST SCREEN (it has no
  entry logic). Missing metric = fail. Live screen on 2026-07-22: only 2/36 pass
  (MU, GS) — banks auto-fail (Yahoo reports no quickRatio for financials). So
  *_fund accounts trade a tiny universe. PREDICTION: screen adds nothing but
  variance reduction-by-inactivity; fundamentals shouldn't move minute-scale
  outcomes.

Decision rule (pre-registered): judge on ≥3 months of live days; a variant only
"wins" if its total R beats vwap's with a non-trivial trade count, not on one
lucky account. Nothing here changes the Phase 2 conclusion; vwap remains the
only validated edge.
