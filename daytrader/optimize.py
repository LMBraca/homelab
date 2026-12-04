"""
Disciplined evaluation of symbol-selection choices for the one-candle strategy.

Anti-overfitting rules baked in:
  * Metrics are in R-multiples (risk-normalised), so results don't depend on the
    20% sizing luck — expectancy in R is the honest measure of edge.
  * Chronological TRAIN/TEST split (earlier half tunes, later half validates).
    A config that looks great on TRAIN but bad on TEST is overfit, and we say so.
  * A small, pre-declared, economically-motivated set of configs + a coarse weight
    sweep {0,.25,.5,.75,1} — not a fine grid we could cherry-pick from.
  * The base edge is measured by POOLING every trade across the universe (most
    trades = most statistical power), before any selection is applied.

Data caveat (same as simulate.py): 2-minute candles (1m history is only ~8 days),
so absolute R is pessimistically biased by the coarse-bar stop-first rule. The
bias hits every config equally, so the *relative* comparison is still meaningful.
"""
from __future__ import annotations

import json
import math
import os
import pickle
import time
from collections import defaultdict

from config import UNIVERSE, MIN_AVG_DOLLAR_VOLUME
from data import fetch_intraday, fetch_daily
from strategy import run_day
from scanner import _atr_pct, _range_expansion, _avg_dollar_vol

START = "2026-05-16"
INTERVAL = "2m"
CACHE = "_optcache.pkl"

# Pre-declared symbol classes (mega-cap/index/blue-chip vs high-beta movers).
CLEAN = ["SPY", "QQQ", "IWM", "AAPL", "MSFT", "AMZN", "GOOGL", "META",
         "NFLX", "DIS", "UBER", "BA", "BABA"]
VOLATILE = [s for s in UNIVERSE if s not in CLEAN]


def session_by_day(candles):
    d = defaultdict(list)
    for c in candles:
        if (c.t.hour, c.t.minute) >= (9, 30) and (c.t.hour, c.t.minute) < (16, 0):
            d[c.t.strftime("%Y-%m-%d")].append(c)
    return dict(d)


def load_data():
    if os.path.exists(CACHE):
        with open(CACHE, "rb") as f:
            blob = pickle.load(f)
        if blob.get("date") == time.strftime("%Y-%m-%d"):
            print("(using cached data)")
            return blob["daily"], blob["intraday"]
    print(f"Fetching {len(UNIVERSE)} symbols (daily 3mo + {INTERVAL} 1mo)...")
    daily, intraday = {}, {}
    for s in UNIVERSE:
        try: daily[s] = fetch_daily(s, "3mo")
        except Exception: daily[s] = []
        try: intraday[s] = session_by_day(fetch_intraday(s, INTERVAL, "1mo"))
        except Exception: intraday[s] = {}
        time.sleep(0.12)
    with open(CACHE, "wb") as f:
        pickle.dump({"date": time.strftime("%Y-%m-%d"), "daily": daily, "intraday": intraday}, f)
    return daily, intraday


def build_pool(intraday):
    """trades[(sym,day)] = r_multiple for every closed trade; also days list."""
    trades, days = {}, set()
    for s in UNIVERSE:
        for day, candles in intraday.get(s, {}).items():
            if day < START:
                continue
            days.add(day)
            t = run_day(s, candles).trade
            if t and t.status in ("win", "loss", "flat") and t.r_multiple is not None:
                trades[(s, day)] = t.r_multiple
    return trades, sorted(days)


def scan_asof(daily, day, w, mode="vol"):
    """As-of pick. mode 'vol': score=w*normATR+(1-w)*normExp. 'low': lowest ATR liquid."""
    rows = []
    for s in UNIVERSE:
        ds = [c for c in daily.get(s, []) if c.t.strftime("%Y-%m-%d") < day]
        if len(ds) < 6:
            continue
        adv = _avg_dollar_vol(ds)
        rows.append({"s": s, "adv": adv, "atr": _atr_pct(ds), "rexp": _range_expansion(ds),
                     "liq": adv >= MIN_AVG_DOLLAR_VOLUME})
    if not rows:
        return None
    liq = [r for r in rows if r["liq"]] or rows
    if mode == "low":
        return min(liq, key=lambda r: r["atr"])["s"]
    max_atr = max((r["atr"] for r in liq), default=1.0) or 1.0
    max_exp = max((r["rexp"] for r in liq), default=1.0) or 1.0
    for r in rows:
        r["score"] = (w * (r["atr"] / max_atr) + (1 - w) * min(r["rexp"] / max_exp, 1.0)) * (1.0 if r["liq"] else 0.4)
    return max(rows, key=lambda r: r["score"])["s"]


def select(cfg, daily, days):
    """Return [(day, sym)] picks for a config (no hindsight)."""
    picks = []
    for day in days:
        if cfg["kind"] == "fixed":
            picks.append((day, cfg["sym"]))
        elif cfg["kind"] == "scan":
            uni = cfg.get("universe", UNIVERSE)
            sym = scan_asof_universe(daily, day, cfg["w"], cfg.get("mode", "vol"), uni)
            picks.append((day, sym))
    return picks


def scan_asof_universe(daily, day, w, mode, uni):
    rows = []
    for s in uni:
        ds = [c for c in daily.get(s, []) if c.t.strftime("%Y-%m-%d") < day]
        if len(ds) < 6:
            continue
        adv = _avg_dollar_vol(ds)
        rows.append({"s": s, "adv": adv, "atr": _atr_pct(ds), "rexp": _range_expansion(ds),
                     "liq": adv >= MIN_AVG_DOLLAR_VOLUME})
    if not rows:
        return None
    liq = [r for r in rows if r["liq"]] or rows
    if mode == "low":
        return min(liq, key=lambda r: r["atr"])["s"]
    max_atr = max((r["atr"] for r in liq), default=1.0) or 1.0
    max_exp = max((r["rexp"] for r in liq), default=1.0) or 1.0
    for r in rows:
        r["score"] = (w * (r["atr"] / max_atr) + (1 - w) * min(r["rexp"] / max_exp, 1.0)) * (1.0 if r["liq"] else 0.4)
    return max(rows, key=lambda r: r["score"])["s"]


def stats(rs):
    n = len(rs)
    if not n:
        return {"n": 0, "win": None, "expR": None, "totR": 0.0, "se": None}
    wins = sum(1 for r in rs if r > 0)
    mean = sum(rs) / n
    var = sum((r - mean) ** 2 for r in rs) / (n - 1) if n > 1 else 0.0
    se = math.sqrt(var / n) if n > 1 else None
    return {"n": n, "win": round(wins / n * 100, 1), "expR": round(mean, 3),
            "totR": round(sum(rs), 2), "se": round(se, 3) if se else None}


def eval_cfg(cfg, daily, trades, days, split):
    picks = select(cfg, daily, days)
    tr = [trades[(s, d)] for d, s in picks if s and (s, d) in trades and d < split]
    te = [trades[(s, d)] for d, s in picks if s and (s, d) in trades and d >= split]
    al = [trades[(s, d)] for d, s in picks if s and (s, d) in trades]
    return {"train": stats(tr), "test": stats(te), "all": stats(al)}


def main():
    daily, intraday = load_data()
    trades, days = build_pool(intraday)
    split = days[len(days) // 2]
    print(f"\n{len(days)} sessions {days[0]}..{days[-1]}  (train < {split} <= test)")
    print(f"pooled closed trades across universe: {len(trades)}\n")

    # ---- base edge (pooled) -------------------------------------------------
    allR = list(trades.values())
    cleanR = [r for (s, d), r in trades.items() if s in CLEAN]
    volR = [r for (s, d), r in trades.items() if s in VOLATILE]
    print("=== BASE STRATEGY EDGE (pooled, no selection) ===")
    for name, rs in [("ALL symbols", allR), ("CLEAN names", cleanR), ("VOLATILE names", volR)]:
        st = stats(rs)
        print(f"  {name:16} n={st['n']:3}  win={st['win']}%  expR={st['expR']}  (SE {st['se']})")

    # ---- selection configs (pre-declared) -----------------------------------
    configs = [
        {"name": "fixed SPY",          "kind": "fixed", "sym": "SPY"},
        {"name": "fixed QQQ",          "kind": "fixed", "sym": "QQQ"},
        {"name": "scan w=1.0 (maxvol)","kind": "scan",  "w": 1.0},
        {"name": "scan w=0.75 (cur)",  "kind": "scan",  "w": 0.75},
        {"name": "scan w=0.50",        "kind": "scan",  "w": 0.50},
        {"name": "scan w=0.25",        "kind": "scan",  "w": 0.25},
        {"name": "scan w=0.0 (rexp)",  "kind": "scan",  "w": 0.0},
        {"name": "scan lowvol",        "kind": "scan",  "w": 0.5, "mode": "low"},
        {"name": "largecap scan w=.5", "kind": "scan",  "w": 0.5, "universe": CLEAN},
    ]
    results = []
    for cfg in configs:
        r = eval_cfg(cfg, daily, trades, days, split)
        r["name"] = cfg["name"]
        results.append(r)

    print("\n=== SELECTION CONFIGS (expectancy in R) ===")
    print(f"  {'config':22} {'train(n,expR)':>18} {'test(n,expR)':>18} {'all(n,expR,win)':>22}")
    for r in sorted(results, key=lambda x: (x['test']['expR'] is None, -(x['test']['expR'] or -9))):
        tr, te, al = r["train"], r["test"], r["all"]
        c_tr = f"{tr['n']},{tr['expR']}"
        c_te = f"{te['n']},{te['expR']}"
        c_al = f"{al['n']},{al['expR']},{al['win']}%"
        print(f"  {r['name']:22} {c_tr:>18} {c_te:>18} {c_al:>22}")

    out = {"sessions": len(days), "span": [days[0], days[-1]], "split": split,
           "pooled_trades": len(trades),
           "base": {"all": stats(allR), "clean": stats(cleanR), "volatile": stats(volR)},
           "configs": results}
    with open("optimization.json", "w", encoding="utf-8") as f:
        json.dump(out, f, indent=2)
    print("\nWrote optimization.json")


if __name__ == "__main__":
    main()
