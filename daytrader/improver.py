"""
Batch 5: the optimisation loop. Searches the levers I hadn't varied —
risk:reward ratio, entry filters, stock type, and risk % — over the full S&P 500
1-minute sample, under REALISTIC execution (next-bar fills, 3bps spread+slip,
untradeable micro-stops skipped). Ranks by OUT-OF-SAMPLE (test) expectancy so a
train-only mirage can't win. Then derives the growth-optimal risk fraction.

Reuses the verified engine (research.run_day_x) and the cached 1m data.
"""
from __future__ import annotations

import math
import pickle
from statistics import mean

from research import run_day_x, stats

START = "2026-05-16"
EXEC = dict(realistic_entry=True, spread_bps=3, stop_slip_bps=3, min_risk_pct=0.10)
RRS = [1.0, 1.5, 2.0, 2.5, 3.0, 4.0]
FILTERS = {"none": {}, "fvg0.10": {"min_fvg_pct": 0.10}, "first-hour": {"entry_before": (10, 30)}}


def load():
    with open("_bigcache_1m.pkl", "rb") as f:
        return pickle.load(f)["intraday"]


def sym_chars(intraday):
    ch = {}
    for s, byday in intraday.items():
        closes, dranges = [], []
        for day, cs in byday.items():
            closes += [c.close for c in cs]
            hi = max(c.high for c in cs); lo = min(c.low for c in cs); cl = cs[-1].close
            if cl:
                dranges.append((hi - lo) / cl * 100)
        if closes:
            ch[s] = (mean(closes), mean(dranges) if dranges else 0.0)
    return ch


def pool(intraday, **kw):
    out = []
    for s, byday in intraday.items():
        for day, cs in byday.items():
            if day < START:
                continue
            r = run_day_x(cs, **kw)
            if r is not None:
                out.append((s, day, r))
    return out


def split_stats(trades):
    days = sorted({d for _, d, _ in trades})
    if not days:
        return None
    sp = days[len(days) // 2]
    allR = [r for _, _, r in trades]
    tr = [r for _, d, r in trades if d < sp]
    te = [r for _, d, r in trades if d >= sp]
    return stats(allR), stats(tr), stats(te)


def kelly(rs):
    """Growth-optimal risk fraction f maximising mean log(1+f*r). 0 if no edge."""
    best_f, best_g = 0.0, 0.0
    worst = min(rs)
    fmax = 0.95 / abs(worst) if worst < 0 else 0.95
    f = 0.0
    while f <= min(1.0, fmax):
        g = mean(math.log(1 + f * r) for r in rs) if all(1 + f * r > 0 for r in rs) else -9
        if g > best_g:
            best_g, best_f = g, f
        f += 0.01
    return round(best_f, 3), round(best_g, 5)


def main():
    intraday = load()
    chars = sym_chars(intraday)
    print(f"loaded {len(intraday)} symbols\n")

    # ---- RR x filter grid, ranked by TEST net expR ----
    rows = []
    for rr in RRS:
        for fname, f in FILTERS.items():
            tr = pool(intraday, rr=rr, **f, **EXEC)
            s = split_stats(tr)
            if s:
                a, trn, te = s
                rows.append((rr, fname, a, trn, te))
    rows.sort(key=lambda x: (x[4]["expR"] is None, -(x[4]["expR"] or -9)))
    print("=== RR x filter (NET, realistic exec) ranked by TEST expR ===")
    print(f"  {'RR':>4} {'filter':11} {'n':>5} {'win':>6} {'allR':>7} {'trainR':>8} {'testR':>8}")
    for rr, fn, a, trn, te in rows:
        print(f"  {rr:>4} {fn:11} {a['n']:>5} {str(a['win'])+'%':>6} "
              f"{str(a['expR']):>7} {str(trn['expR']):>8} {str(te['expR']):>8}")

    # ---- gross (no-cost) RR curve for reference ----
    print("\n=== RR curve GROSS (no cost, idealized) — does any RR have raw edge? ===")
    for rr in RRS:
        tr = pool(intraday, rr=rr)
        a = stats([r for _, _, r in tr])
        print(f"  RR {rr}: n={a['n']} win={a['win']}% expR={a['expR']} (SE {a['se']})")

    # ---- stock-type breakdown at RR=2 (net) ----
    print("\n=== stock TYPE breakdown (RR=2.0, NET) ===")
    tr = pool(intraday, rr=2.0, **EXEC)
    def bucket(trades, keyfn, edges, labels):
        for lo, hi, lab in zip([float('-inf')] + edges, edges + [float('inf')], labels):
            rs = [r for s, d, r in trades if lo <= keyfn(s) < hi]
            if rs:
                st = stats(rs)
                print(f"  {lab:16} n={st['n']:>5} win={st['win']}% expR={st['expR']} (SE {st['se']})")
    print(" by price:")
    bucket(tr, lambda s: chars.get(s, (0, 0))[0], [50, 150, 400],
           ["<$50", "$50-150", "$150-400", ">$400"])
    print(" by daily range %:")
    bucket(tr, lambda s: chars.get(s, (0, 0))[1], [2, 4],
           ["calm <2%", "mid 2-4%", "wild >4%"])

    # ---- best config + risk % ----
    best = rows[0]
    print(f"\n=== BEST by TEST expR: RR={best[0]} filter={best[1]} "
          f"(all expR {best[2]['expR']}, train {best[3]['expR']}, test {best[4]['expR']}) ===")
    btr = pool(intraday, rr=best[0], **FILTERS[best[1]], **EXEC)
    f_opt, g = kelly([r for _, _, r in btr])
    print(f"  growth-optimal risk fraction (Kelly): {f_opt*100:.1f}%  (log-growth/trade {g})")
    if f_opt == 0:
        print("  => negative/zero edge: optimal risk is 0% (do not trade).")


if __name__ == "__main__":
    main()
