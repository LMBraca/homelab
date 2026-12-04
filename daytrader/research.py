"""
Parameterised research engine for pre-registered experiments (see EXPERIMENTS.md).

run_day_x mirrors production strategy.run_day EXACTLY when all filters are off
(verified against the −0.223 R baseline before any variant is trusted), then adds
economically-motivated filters as toggles. Everything is scored in R-multiples,
pooled across the universe, with a chronological train/test split.

Reads the data cache written by optimize.py (_optcache.pkl) so iteration is fast.
"""
from __future__ import annotations

import json
import math
import pickle
import sys

from config import RISK_REWARD, TICK, FLATTEN_AT, NO_NEW_TRADES_AFTER, UNIVERSE
from strategy import _is_bull_engulf, _is_bear_engulf
from data import Candle  # noqa: F401  (unpickling Candle objects)

START = "2026-05-16"
_OR = {(9, 30), (9, 31), (9, 32), (9, 33), (9, 34)}


def load():
    with open("_optcache.pkl", "rb") as f:
        b = pickle.load(f)
    return b["daily"], b["intraday"]


def _bucket(c):           # 5-minute bucket index
    return (c.t.hour * 60 + c.t.minute) // 5


def run_day_x(candles, *, vol_lead=False, min_fvg_pct=0.0,
              entry_before=None, engulf_vol=False,
              realistic_entry=False, spread_bps=0.0, stop_slip_bps=0.0,
              min_risk_pct=0.0, rr=RISK_REWARD):
    """Return (net) r_multiple of the day's trade, or None if no trade. Mirrors
    strategy.run_day with optional filters; with realistic_entry/spread/slip it
    models real execution (next-bar-open fill, spread, stop slippage)."""
    if not candles:
        return None
    orc = [c for c in candles if (c.t.hour, c.t.minute) in _OR]
    if not orc or not any((c.t.hour, c.t.minute) == (9, 34) for c in orc):
        return None
    or_high = max(c.high for c in orc)
    or_low = min(c.low for c in orc)
    post = [c for c in candles if (c.t.hour, c.t.minute) >= (9, 35)]
    if len(post) < 3:
        return None

    # opening 5-min volume bucket (for vol_lead filter)
    open_bucket = (9 * 60 + 30) // 5
    bucket_vol = {}
    for c in candles:
        bucket_vol[_bucket(c)] = bucket_vol.get(_bucket(c), 0.0) + c.volume

    # Step 2: first FVG straddling a level
    bias = fvg_low = fvg_high = fvg_idx = None
    for j in range(2, len(post)):
        c1, c3 = post[j - 2], post[j]
        if (c3.t.hour, c3.t.minute) >= NO_NEW_TRADES_AFTER:
            break
        if c1.high < c3.low and c1.high <= or_high <= c3.low:
            bias, fvg_low, fvg_high, fvg_idx = "long", c1.high, c3.low, j
            break
        if c1.low > c3.high and c3.high <= or_low <= c1.low:
            bias, fvg_low, fvg_high, fvg_idx = "short", c3.high, c1.low, j
            break
    if fvg_idx is None:
        return None

    # H2: minimum FVG size as % of price
    ref = (fvg_low + fvg_high) / 2 or 1.0
    if min_fvg_pct > 0 and (fvg_high - fvg_low) / ref * 100 < min_fvg_pct:
        return None

    # Step 3: coupled retest + engulf
    retest = entry_c = entry_idx = None
    for m in range(fvg_idx + 1, len(post)):
        rt, cur = post[m - 1], post[m]
        if (cur.t.hour, cur.t.minute) >= NO_NEW_TRADES_AFTER:
            break
        if not (rt.low <= fvg_high and rt.high >= fvg_low):
            continue
        if bias == "long" and _is_bull_engulf(rt, cur):
            retest, entry_c, entry_idx = rt, cur, m
            break
        if bias == "short" and _is_bear_engulf(rt, cur):
            retest, entry_c, entry_idx = rt, cur, m
            break
    if entry_idx is None:
        return None

    # H3: morning-only entry window
    if entry_before and (entry_c.t.hour, entry_c.t.minute) >= entry_before:
        return None
    # H4: engulfing candle must carry more volume than the retest candle
    if engulf_vol and entry_c.volume <= retest.volume:
        return None
    # H1: opening 5-min candle must be the volume leader up to the entry bar
    if vol_lead:
        entry_bk = _bucket(entry_c)
        prior_max = max((v for b, v in bucket_vol.items() if b <= entry_bk), default=0)
        if bucket_vol.get(open_bucket, 0) < prior_max:
            return None

    # Entry fill: idealized = signal-candle close; realistic = next bar's open
    # (you can only act AFTER seeing the close), which models execution lag/chasing.
    if realistic_entry:
        if entry_idx + 1 >= len(post):
            return None
        entry = post[entry_idx + 1].open
        manage_start = entry_idx + 2
    else:
        entry = entry_c.close
        manage_start = entry_idx + 1

    if bias == "long":
        stop = round(retest.low - TICK, 4); risk = entry - stop
        target = entry + rr * risk
    else:
        stop = round(retest.high + TICK, 4); risk = stop - entry
        target = entry - rr * risk
    if risk <= 0:
        return None
    # Structural realism: a stop tighter than min_risk_pct of price is untradeable
    # (transaction costs would dominate); a real trader skips it.
    if min_risk_pct and (risk / entry * 100) < min_risk_pct:
        return None

    # Cost model (in R): cross the spread round-trip on every trade; a stopped-out
    # trade also eats market-order slippage beyond the stop.
    spread_R = (entry * spread_bps / 10000) / risk if spread_bps else 0.0
    slip_R = (entry * stop_slip_bps / 10000) / risk if stop_slip_bps else 0.0

    for n in range(manage_start, len(post)):
        c = post[n]
        if bias == "long":
            hit_stop, hit_tgt = c.low <= stop, c.high >= target
        else:
            hit_stop, hit_tgt = c.high >= stop, c.low <= target
        if hit_stop:
            return round(-1.0 - spread_R - slip_R, 4)
        if hit_tgt:
            return round(rr - spread_R, 4)
    # EOD flatten at last bar (market exit -> spread + slippage)
    last = post[-1]
    r = (last.close - entry) / risk if bias == "long" else (entry - last.close) / risk
    return round(r - spread_R - slip_R, 4)


def stats(rs):
    n = len(rs)
    if not n:
        return {"n": 0, "win": None, "expR": None, "se": None}
    wins = sum(1 for r in rs if r > 0)
    mean = sum(rs) / n
    var = sum((r - mean) ** 2 for r in rs) / (n - 1) if n > 1 else 0.0
    se = math.sqrt(var / n) if n > 1 else None
    srt = sorted(rs)
    med = srt[n // 2] if n % 2 else (srt[n // 2 - 1] + srt[n // 2]) / 2
    return {"n": n, "win": round(wins / n * 100, 1), "expR": round(mean, 3),
            "med": round(med, 3), "se": round(se, 3) if se else None}


def pool(intraday, **filters):
    out = {}
    for s in UNIVERSE:
        for day, candles in intraday.get(s, {}).items():
            if day < START:
                continue
            r = run_day_x(candles, **filters)
            if r is not None:
                out[(s, day)] = (day, r)
    return out


def evaluate(intraday, days, split, label, **filters):
    p = pool(intraday, **filters)
    allR = [r for _, r in p.values()]
    tr = [r for d, r in p.values() if d < split]
    te = [r for d, r in p.values() if d >= split]
    return {"label": label, "filters": filters,
            "all": stats(allR), "train": stats(tr), "test": stats(te)}


def validate_1m():
    """Fetch real 1-minute data (faithful timeframe, ~8 days) and test the
    baseline vs the best combo C1 — the honest cross-check on un-approximated data."""
    from data import fetch_intraday
    print("Fetching real 1m data (~8 days) for validation...")
    intraday = {}
    for s in UNIVERSE:
        try:
            cs = fetch_intraday(s, "1m", "8d")
        except Exception:
            cs = []
        d = {}
        for c in cs:
            if (c.t.hour, c.t.minute) >= (9, 30) and (c.t.hour, c.t.minute) < (16, 0):
                d.setdefault(c.t.strftime("%Y-%m-%d"), []).append(c)
        intraday[s] = d
        import time; time.sleep(0.12)
    days = sorted({d for s in UNIVERSE for d in intraday.get(s, {}) if d >= START})
    if not days:
        print("no 1m data"); return
    split = days[len(days) // 2]
    print(f"1m sessions {days[0]}..{days[-1]}  split@{split}\n")
    for lbl, f in [("H0 baseline", {}), ("C1 fvg0.10+first-hour",
                                          {"min_fvg_pct": 0.10, "entry_before": (10, 30)})]:
        r = evaluate(intraday, days, split, lbl, **f)
        a, tr, te = r["all"], r["train"], r["test"]
        print(f"  {lbl:24} n={a['n']:3} win={a['win']}% expR={a['expR']} (SE {a['se']}) "
              f"| train {tr['expR']} test {te['expR']}")


def main():
    if "1m" in sys.argv:
        validate_1m(); return
    daily, intraday = load()
    days = sorted({d for s in UNIVERSE for d in intraday.get(s, {}) if d >= START})
    split = days[len(days) // 2]

    experiments = [
        ("H0 baseline (filters off)", {}),
        ("C1 fvg0.10 + first-hour", {"min_fvg_pct": 0.10, "entry_before": (10, 30)}),
        ("C2 fvg0.10 + morning", {"min_fvg_pct": 0.10, "entry_before": (12, 0)}),
        ("C3 fvg0.15 + first-hour", {"min_fvg_pct": 0.15, "entry_before": (10, 30)}),
    ]
    rows = [evaluate(intraday, days, split, lbl, **f) for lbl, f in experiments]

    print(f"sessions {days[0]}..{days[-1]}  split@{split}\n")
    print(f"  {'experiment':30} {'ALL n/win/expR(SE)':>26} {'TRAIN expR':>11} {'TEST expR':>10}")
    for r in rows:
        a, tr, te = r["all"], r["train"], r["test"]
        c_all = f"{a['n']}/{a['win']}%/{a['expR']}({a['se']})"
        print(f"  {r['label']:30} {c_all:>26} {str(tr['expR']):>11} {str(te['expR']):>10}")

    with open("research_results.json", "w", encoding="utf-8") as f:
        json.dump(rows, f, indent=2)
    print("\nWrote research_results.json")


if __name__ == "__main__":
    main()
