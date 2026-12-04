"""
Phase 2: a battery of distinct entry signals, tested for genuine directional edge.

Each signal(cs) scans one day's 1-minute candles and returns the FIRST event as
(entry_idx, side, stop_dist_price) — one trade/day for independence. A common
bracket evaluator enters next-bar-open, sizes the stop from ATR, targets rr*risk,
applies realistic costs, and returns the trade's R. We pool across the S&P 500,
split train/test, and look for a win rate ABOVE the breakeven line (the thing the
"one candle" entry never achieved).

Reuses the cached 1m data (_bigcache_1m.pkl).
"""
from __future__ import annotations

import pickle
import sys
from statistics import mean

from research import stats

START = "2026-05-16"
SPREAD_BPS = 3.0
MIN_RISK_PCT = 0.10
CUTOFF = (15, 30)   # no new entries after
FLAT = (15, 55)
TF = sys.argv[1] if len(sys.argv) > 1 else "1m"


def load():
    with open(f"_bigcache_{TF}.pkl", "rb") as f:
        return pickle.load(f)["intraday"]


def _typ(c):
    return (c.high + c.low + c.close) / 3


def vwap_series(cs):
    out, pv, vv = [], 0.0, 0.0
    for c in cs:
        pv += _typ(c) * c.volume; vv += c.volume
        out.append(pv / vv if vv else c.close)
    return out


def atr_series(cs, n=15):
    out, trs = [], []
    for i, c in enumerate(cs):
        tr = c.high - c.low if i == 0 else max(
            c.high - c.low, abs(c.high - cs[i - 1].close), abs(c.low - cs[i - 1].close))
        trs.append(tr)
        out.append(sum(trs[-n:]) / min(len(trs), n))
    return out


def _hm(c):
    return (c.t.hour, c.t.minute)


# ---- signals ----------------------------------------------------------------
def sig_orb(cs, vol_mult=2.0):
    orc = [c for c in cs if (9, 30) <= _hm(c) < (9, 45)]
    if len(orc) < 10:
        return []
    H = max(c.high for c in orc); L = min(c.low for c in orc)
    atr = atr_series(cs); vols = [c.volume for c in cs]
    for i, c in enumerate(cs):
        if _hm(c) < (9, 45):
            continue
        if _hm(c) >= CUTOFF:
            break
        av = mean(vols[max(0, i - 20):i]) if i else 0
        volok = c.volume >= vol_mult * av if (vol_mult and av) else (vol_mult == 0)
        sd = atr[i] or c.close * 0.002
        if c.close > H and volok:
            return [(i, "long", sd)]
        if c.close < L and volok:
            return [(i, "short", sd)]
    return []


def sig_orb_plain(cs):
    return sig_orb(cs, vol_mult=0.0)


def sig_vwap_reclaim(cs):
    vw = vwap_series(cs); atr = atr_series(cs)
    for i in range(2, len(cs)):
        c, p = cs[i], cs[i - 1]
        if _hm(c) < (9, 40):
            continue
        if _hm(c) >= CUTOFF:
            break
        if p.close < vw[i - 1] and c.close > vw[i]:
            return [(i, "long", atr[i] or c.close * 0.002)]
        if p.close > vw[i - 1] and c.close < vw[i]:
            return [(i, "short", atr[i] or c.close * 0.002)]
    return []


def sig_vwap_pullback(cs):
    vw = vwap_series(cs); atr = atr_series(cs)
    for i in range(3, len(cs)):
        c = cs[i]
        if _hm(c) < (9, 45):
            continue
        if _hm(c) >= CUTOFF:
            break
        if c.close > vw[i] and c.low <= vw[i] and c.close > c.open:
            return [(i, "long", atr[i] or c.close * 0.002)]
        if c.close < vw[i] and c.high >= vw[i] and c.close < c.open:
            return [(i, "short", atr[i] or c.close * 0.002)]
    return []


def sig_momentum(cs):
    atr = atr_series(cs)
    for i in range(3, len(cs)):
        c = cs[i]
        if _hm(c) < (9, 40):
            continue
        if _hm(c) >= CUTOFF:
            break
        a, b, d = cs[i - 2], cs[i - 1], cs[i]
        if d.close > b.close > a.close and d.volume > b.volume:
            return [(i, "long", atr[i] or c.close * 0.002)]
        if d.close < b.close < a.close and d.volume > b.volume:
            return [(i, "short", atr[i] or c.close * 0.002)]
    return []


def sig_meanrev(cs, move_pct=0.5):
    atr = atr_series(cs)
    for i in range(5, len(cs)):
        c = cs[i]
        if _hm(c) < (9, 45):
            continue
        if _hm(c) >= CUTOFF:
            break
        ref = cs[i - 5].close
        chg = (c.close - ref) / ref * 100 if ref else 0
        if chg > move_pct:
            return [(i, "short", atr[i] or c.close * 0.002)]
        if chg < -move_pct:
            return [(i, "long", atr[i] or c.close * 0.002)]
    return []


SIGNALS = {
    "ORB-vol": sig_orb, "ORB-plain": sig_orb_plain,
    "VWAP-reclaim": sig_vwap_reclaim, "VWAP-pullback": sig_vwap_pullback,
    "Momentum-3bar": sig_momentum, "Mean-revert": sig_meanrev,
}


def bracket_R(cs, entry_idx, side, stop_dist, rr=2.0, gross=False, stop_mult=1.0):
    stop_dist = stop_dist * stop_mult
    if entry_idx + 1 >= len(cs) or stop_dist <= 0:
        return None
    entry = cs[entry_idx + 1].open
    if entry <= 0 or stop_dist / entry * 100 < MIN_RISK_PCT:
        return None
    risk = stop_dist
    if side == "long":
        stop, target = entry - stop_dist, entry + rr * stop_dist
    else:
        stop, target = entry + stop_dist, entry - rr * stop_dist
    cost = (entry * SPREAD_BPS / 10000) / risk if not gross else 0.0
    for n in range(entry_idx + 2, len(cs)):
        c = cs[n]
        if _hm(c) >= FLAT:
            break
        if side == "long":
            hs, ht = c.low <= stop, c.high >= target
        else:
            hs, ht = c.high >= stop, c.low <= target
        if hs:
            return round(-1.0 - 2 * cost, 4)
        if ht:
            return round(rr - cost, 4)
    last = cs[-1]
    r = (last.close - entry) / risk if side == "long" else (entry - last.close) / risk
    return round(r - 2 * cost, 4)


def evaluate(intraday, sigfn, rr=2.0, gross=False, stop_mult=1.0):
    trades = []
    for s, byday in intraday.items():
        for day, cs in byday.items():
            if day < START or len(cs) < 30:
                continue
            ev = sigfn(cs)
            if not ev:
                continue
            i, side, sd = ev[0]
            r = bracket_R(cs, i, side, sd, rr, gross, stop_mult)
            if r is not None:
                trades.append((day, r))
    return trades


def tt(trades):
    days = sorted({d for d, _ in trades})
    if not days:
        return None
    sp = days[len(days) // 2]
    return (stats([r for _, r in trades]),
            stats([r for d, r in trades if d < sp]),
            stats([r for d, r in trades if d >= sp]))


def main():
    intraday = load()
    print(f"[{TF}] loaded {len(intraday)} symbols; rr=2.0 (breakeven win = 33.3%)\n")
    print(f"  {'signal':14} {'mode':6} {'n':>5} {'win':>6} {'expR':>7} {'train':>7} {'test':>7} {'SE':>6}")
    for name, fn in SIGNALS.items():
        for mode, gross in [("gross", True), ("net", False)]:
            tr = evaluate(intraday, fn, rr=2.0, gross=gross)
            days = sorted({d for d, _ in tr})
            if not days:
                print(f"  {name:14} {mode:6} no trades"); continue
            sp = days[len(days) // 2]
            a = stats([r for _, r in tr])
            trn = stats([r for d, r in tr if d < sp])
            te = stats([r for d, r in tr if d >= sp])
            print(f"  {name:14} {mode:6} {a['n']:>5} {str(a['win'])+'%':>6} "
                  f"{str(a['expR']):>7} {str(trn['expR']):>7} {str(te['expR']):>7} {str(a['se']):>6}")

    # Phase 2b: stop-width x R:R sweep (NET) on the signals with gross edge
    print("\n=== stop-width x R:R sweep (NET, realistic) — wider stops cut cost drag ===")
    for name in ("VWAP-reclaim", "VWAP-pullback", "Mean-revert"):
        print(f"\n{name}:")
        for sm in (1, 2, 3, 4, 6):
            for rr in (1.5, 2.0, 2.5, 3.0):
                res = tt(evaluate(intraday, SIGNALS[name], rr=rr, gross=False, stop_mult=sm))
                if not res:
                    continue
                a, trn, te = res
                pos = (te["expR"] or -9) > 0 and (trn["expR"] or -9) > 0
                flag = "  <== net+ both" if pos else ""
                print(f"  stop {sm}xATR rr {rr}: n={a['n']:>4} win={a['win']}% "
                      f"net expR={a['expR']} (train {trn['expR']} test {te['expR']}){flag}")


if __name__ == "__main__":
    main()
