"""
Final validation of the only signal with real edge — VWAP-reclaim.
Tests it at a fixed, mid-region config (stop 4xATR, rr 2.5) across BOTH windows
(1m / 2m) and across cost/liquidity assumptions, since a flat 3bps is too harsh
for mega-caps. Reports net expR + train/test, and the Kelly risk fraction.
"""
import pickle
from statistics import mean
import math

import signals
from research import stats

# ~55 of the most liquid US equities + ETFs (genuinely tight spreads).
LIQUID = set((
    "SPY QQQ IWM DIA AAPL MSFT NVDA AMZN META GOOGL GOOG TSLA AMD AVGO NFLX INTC "
    "MU JPM BAC WFC V MA UNH HD XOM CVX LLY WMT PG KO PEP COST CSCO ORCL CRM ADBE "
    "QCOM TXN IBM GE BA DIS VZ T PFE MRK ABBV CAT GS MS C COIN PLTR UBER"
).split())


def load(tf):
    return pickle.load(open(f"_bigcache_{tf}.pkl", "rb"))["intraday"]


def eval_vwap(intraday, stop_mult=4, rr=2.5, spread_bps=3.0, syms=None):
    signals.SPREAD_BPS = spread_bps
    trades = []
    for s, byday in intraday.items():
        if syms and s not in syms:
            continue
        for day, cs in byday.items():
            if day < signals.START or len(cs) < 30:
                continue
            ev = signals.sig_vwap_reclaim(cs)
            if not ev:
                continue
            i, side, sd = ev[0]
            r = signals.bracket_R(cs, i, side, sd, rr, False, stop_mult)
            if r is not None:
                trades.append((day, r))
    return trades


def kelly(rs):
    worst = min(rs); best_f, best_g = 0.0, 0.0
    fmax = 0.95 / abs(worst) if worst < 0 else 0.95
    f = 0.0
    while f <= min(1.0, fmax):
        if all(1 + f * r > 0 for r in rs):
            g = mean(math.log(1 + f * r) for r in rs)
            if g > best_g:
                best_g, best_f = g, f
        f += 0.005
    return round(best_f, 3)


print("VWAP-reclaim, stop 4xATR, rr 2.5\n")
print(f"  {'window/cost':24} {'n':>5} {'win':>6} {'net expR':>9} {'train':>7} {'test':>7} {'kelly':>6}")
for tf in ("1m", "2m"):
    intr = load(tf)
    for label, syms, sp in [("full @3bps", None, 3.0), ("full @1.5bps", None, 1.5),
                            ("liquid55 @1.5bps", LIQUID, 1.5), ("liquid55 @1.0bps", LIQUID, 1.0)]:
        tr = eval_vwap(intr, spread_bps=sp, syms=syms)
        days = sorted({d for d, _ in tr})
        sp_d = days[len(days) // 2]
        a = stats([r for _, r in tr])
        trn = stats([r for d, r in tr if d < sp_d])
        te = stats([r for d, r in tr if d >= sp_d])
        k = kelly([r for _, r in tr]) if a["expR"] and a["expR"] > 0 else 0.0
        print(f"  {tf+' '+label:24} {a['n']:>5} {str(a['win'])+'%':>6} "
              f"{str(a['expR']):>9} {str(trn['expR']):>7} {str(te['expR']):>7} {str(k):>6}")
