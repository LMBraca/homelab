"""
Pre-market scanner.

The video assumes you already watch one instrument. You asked the bot to instead
pick the best candidate each morning from the prior sessions. This is a transparent
heuristic, not a prediction: the "one candle" method needs (a) deep liquidity so
the opening range is meaningful and the 5-min candle truly is the high-volume bar,
and (b) healthy intraday volatility so a 3:1 target is reachable in a day.

So each morning we score the universe on recent daily data and pick the single
name with the best liquidity-gated volatility, with a nudge toward names that are
expanding their range (yesterday hotter than their 2-week norm).
"""
from __future__ import annotations

import time
from dataclasses import dataclass, asdict

from config import UNIVERSE, MIN_AVG_DOLLAR_VOLUME, FIXED_SYMBOL
from data import fetch_daily, Candle, DataError


@dataclass
class ScanRow:
    symbol: str
    last_close: float
    avg_dollar_vol: float
    atr_pct: float          # average true range as % of price (volatility)
    range_expansion: float  # yesterday's range vs its 10-day average (>1 = hot)
    score: float
    liquid: bool


def _atr_pct(candles: list[Candle], lookback: int = 10) -> float:
    rows = candles[-(lookback + 1):]
    if len(rows) < 2:
        return 0.0
    trs = []
    for i in range(1, len(rows)):
        prev_close = rows[i - 1].close
        h, l = rows[i].high, rows[i].low
        tr = max(h - l, abs(h - prev_close), abs(l - prev_close))
        trs.append(tr)
    atr = sum(trs) / len(trs)
    price = rows[-1].close or 1.0
    return atr / price * 100.0


def _range_expansion(candles: list[Candle], lookback: int = 10) -> float:
    rows = candles[-(lookback + 1):]
    if len(rows) < 2:
        return 1.0
    ranges = [c.high - c.low for c in rows]
    avg = sum(ranges[:-1]) / max(len(ranges) - 1, 1)
    return (ranges[-1] / avg) if avg > 0 else 1.0


def _avg_dollar_vol(candles: list[Candle], lookback: int = 10) -> float:
    rows = candles[-lookback:]
    if not rows:
        return 0.0
    return sum(c.close * c.volume for c in rows) / len(rows)


def scan(universe: list[str] | None = None, polite_delay: float = 0.2) -> list[ScanRow]:
    """Score every symbol; return rows sorted best-first."""
    symbols = universe or UNIVERSE
    rows: list[ScanRow] = []
    for sym in symbols:
        try:
            daily = fetch_daily(sym, day_range="1mo")
        except DataError:
            continue
        if len(daily) < 6:
            continue
        adv = _avg_dollar_vol(daily)
        atrp = _atr_pct(daily)
        rexp = _range_expansion(daily)
        liquid = adv >= MIN_AVG_DOLLAR_VOLUME
        rows.append(ScanRow(
            symbol=sym, last_close=round(daily[-1].close, 2),
            avg_dollar_vol=adv, atr_pct=round(atrp, 3),
            range_expansion=round(rexp, 3), score=0.0, liquid=liquid,
        ))
        time.sleep(polite_delay)

    # Score only among liquid names; normalize volatility + expansion to [0,1].
    liquid_rows = [r for r in rows if r.liquid] or rows
    max_atr = max((r.atr_pct for r in liquid_rows), default=1.0) or 1.0
    max_exp = max((r.range_expansion for r in liquid_rows), default=1.0) or 1.0
    for r in rows:
        norm_atr = r.atr_pct / max_atr
        norm_exp = min(r.range_expansion / max_exp, 1.0)
        base = 0.75 * norm_atr + 0.25 * norm_exp
        r.score = round(base * (1.0 if r.liquid else 0.4), 4)

    rows.sort(key=lambda r: r.score, reverse=True)
    return rows


def pick_symbol() -> tuple[str, list[dict]]:
    """Return (chosen_symbol, ranked_rows_as_dicts).

    Honors DAYTRADER_SYMBOL if set (fixed-symbol mode).
    """
    if FIXED_SYMBOL:
        return FIXED_SYMBOL, [{"symbol": FIXED_SYMBOL, "score": None, "fixed": True}]
    rows = scan()
    if not rows:
        # Fall back to the most liquid index ETF if the scan failed entirely.
        return "SPY", []
    chosen = rows[0].symbol
    return chosen, [asdict(r) for r in rows]


if __name__ == "__main__":
    sym, ranked = pick_symbol()
    print(f"PICK: {sym}\n")
    print(f"{'sym':6} {'score':>7} {'atr%':>6} {'rexp':>6} {'$vol(M)':>9} liq")
    for r in ranked[:15]:
        if r.get("fixed"):
            continue
        print(f"{r['symbol']:6} {r['score']:>7} {r['atr_pct']:>6} "
              f"{r['range_expansion']:>6} {r['avg_dollar_vol']/1e6:>9.0f} "
              f"{'Y' if r['liquid'] else 'n'}")
