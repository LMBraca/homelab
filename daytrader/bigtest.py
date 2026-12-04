"""
Batch 3: large-universe evaluation (see EXPERIMENTS.md).

Pulls intraday data for the whole S&P 500 (not just 24 names) to get enough
trades for tight standard errors, then re-tests the baseline and the surviving
filters on real 1-minute (faithful) and 2-minute (longer) data, with the same
train/test discipline. Reuses the verified engine from research.py.

Usage:
    python bigtest.py 1m        # faithful timeframe, ~8 days
    python bigtest.py 2m        # ~21 days
Caches fetched data so filter re-runs are instant.
"""
from __future__ import annotations

import csv
import io
import os
import pickle
import sys
import time
import urllib.request

from research import run_day_x, stats

START = "2026-05-16"
SP500_CSV = "https://raw.githubusercontent.com/datasets/s-and-p-500-companies/main/data/constituents.csv"
_FALLBACK = ["SPY", "QQQ", "AAPL", "MSFT", "NVDA", "AMZN", "META", "GOOGL", "TSLA",
             "AMD", "AVGO", "NFLX", "INTC", "MU", "COIN", "PLTR", "SMCI", "BA",
             "JPM", "V", "MA", "UNH", "HD", "XOM", "CVX", "LLY", "WMT", "PG"]
_HDRS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                       "AppleWebKit/537.36 Chrome/124.0 Safari/537.36"}


def universe():
    try:
        req = urllib.request.Request(SP500_CSV, headers=_HDRS)
        text = urllib.request.urlopen(req, timeout=20).read().decode("utf-8")
        syms = [r["Symbol"].strip().replace(".", "-")
                for r in csv.DictReader(io.StringIO(text)) if r.get("Symbol")]
        # add the core ETFs/high-beta names that aren't in the index
        extra = ["SPY", "QQQ", "IWM", "COIN", "MARA", "RIOT", "SMCI", "PLTR", "MU"]
        out = list(dict.fromkeys(syms + extra))
        print(f"universe: {len(out)} symbols (S&P 500 + ETFs)")
        return out
    except Exception as e:
        print(f"constituents fetch failed ({e}); using {len(_FALLBACK)}-name fallback")
        return _FALLBACK


def fetch_all(tf):
    cache = f"_bigcache_{tf}.pkl"
    if os.path.exists(cache):
        with open(cache, "rb") as f:
            b = pickle.load(f)
        if b.get("date") == time.strftime("%Y-%m-%d"):
            print(f"(cached {tf}: {len(b['intraday'])} symbols)")
            return b["intraday"]
    from data import fetch_intraday
    syms = universe()
    rng = "8d" if tf == "1m" else "1mo"
    intraday, ok, fail = {}, 0, 0
    t0 = time.time()
    for i, s in enumerate(syms):
        try:
            cs = fetch_intraday(s, tf, rng)
            d = {}
            for c in cs:
                if (c.t.hour, c.t.minute) >= (9, 30) and (c.t.hour, c.t.minute) < (16, 0):
                    d.setdefault(c.t.strftime("%Y-%m-%d"), []).append(c)
            if d:
                intraday[s] = d; ok += 1
            else:
                fail += 1
        except Exception:
            fail += 1
        if (i + 1) % 50 == 0:
            print(f"  {i+1}/{len(syms)}  ok={ok} fail={fail}  ({time.time()-t0:.0f}s)")
        time.sleep(0.08)
    print(f"fetched {ok} symbols ({fail} empty/failed) in {time.time()-t0:.0f}s")
    with open(cache, "wb") as f:
        pickle.dump({"date": time.strftime("%Y-%m-%d"), "intraday": intraday}, f)
    return intraday


def evaluate(intraday, label, **filters):
    p = {}
    for s, byday in intraday.items():
        for day, candles in byday.items():
            if day < START:
                continue
            r = run_day_x(candles, **filters)
            if r is not None:
                p[(s, day)] = (day, r)
    days = sorted({d for _, (d, _) in p.items()})
    if not days:
        print(f"  {label}: no trades"); return
    split = days[len(days) // 2]
    allR = [r for _, r in p.values()]
    tr = [r for d, r in p.values() if d < split]
    te = [r for d, r in p.values() if d >= split]
    a, st, se = stats(allR), stats(tr), stats(te)
    print(f"  {label:28} n={a['n']:5} win={a['win']}% expR={a['expR']} medR={a['med']} "
          f"(SE {a['se']}) | train {st['expR']} test {se['expR']}")
    return a


def main():
    tf = sys.argv[1] if len(sys.argv) > 1 else "1m"
    intraday = fetch_all(tf)
    days = sorted({d for s in intraday for d in intraday[s] if d >= START})
    print(f"\n{tf}: {len(intraday)} symbols, sessions {days[0]}..{days[-1]}\n")
    print("-- gross (idealized) --")
    evaluate(intraday, "H0 baseline", )
    evaluate(intraday, "H2 min-FVG 0.10%", min_fvg_pct=0.10)
    evaluate(intraday, "H3 first-hour", entry_before=(10, 30))
    evaluate(intraday, "C1 fvg0.10+first-hour", min_fvg_pct=0.10, entry_before=(10, 30))
    print("\n-- H0 under REAL execution (min stop 0.10% of price, untradeable skipped) --")
    evaluate(intraday, "idealized (close,0cost)")
    evaluate(intraday, "realistic entry, no cost", realistic_entry=True, min_risk_pct=0.10)
    evaluate(intraday, "realistic + 3bps/3bps", realistic_entry=True, spread_bps=3, stop_slip_bps=3, min_risk_pct=0.10)
    evaluate(intraday, "conservative 5bps/5bps", realistic_entry=True, spread_bps=5, stop_slip_bps=5, min_risk_pct=0.10)


if __name__ == "__main__":
    main()
