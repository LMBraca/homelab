"""
The "one candle" strategy engine — a faithful, deterministic implementation of
the three-step method described in the video transcript:

  1. Opening range: the first 5-minute candle (09:30–09:34 ET). Mark its high and
     its low. These are the day's two levels (max seller / max buyer pressure).
  2. Fair value gap that BREAKS THROUGH a level: on the 1-minute chart, wait for a
     3-candle FVG whose gap straddles one of the two levels — above the high => the
     break is bullish (long); below the low => bearish (short). The FVG *is* the
     breakout; there is no separate "candle closes beyond the level" step.
  3. Confirmation: a retest of that FVG, immediately followed by an engulfing candle
     in the trade direction (the engulfing candle engulfs the retest candle). Enter
     on the engulfing candle's close, put the stop one tick beyond the retest
     candle, and target a fixed 3:1 reward.

Exactly one trade per day. The engine is a pure function of the candle list, so
re-running it on a partial (live) or full (backtest) day is idempotent.

Transcript ambiguities and the choices made to resolve them faithfully:
  * "a fair value gap to break through one of these levels" -> the 3-candle FVG's
    gap must straddle the level (gap_low <= level <= gap_high). A gap that forms
    entirely beyond a level is a continuation, not a break, so it is ignored.
  * "a retest ... followed by an engulfing candle ... stop one tick beyond the
    retest candle" -> the engulfing candle engulfs the retest candle, which couples
    the two events, anchors the stop, and keeps risk strictly positive.
These choices are isolated here and documented in README.md so they are easy to
audit or tune.
"""
from __future__ import annotations

from dataclasses import dataclass, asdict
from typing import Optional

from config import RISK_REWARD, TICK, FLATTEN_AT, NO_NEW_TRADES_AFTER
from data import Candle

_OR_MINUTES = {(9, 30), (9, 31), (9, 32), (9, 33), (9, 34)}


@dataclass
class Trade:
    symbol: str
    day: str                  # YYYY-MM-DD (ET)
    side: str                 # 'long' | 'short'
    entry: float
    stop: float
    target: float
    risk_per_share: float
    entry_time: str           # ISO ET
    status: str = "open"      # 'open' | 'win' | 'loss' | 'flat'
    exit: Optional[float] = None
    exit_time: Optional[str] = None
    exit_reason: Optional[str] = None  # 'target' | 'stop' | 'flatten'
    r_multiple: Optional[float] = None
    # context for the dashboard
    or_high: float = 0.0
    or_low: float = 0.0
    fvg_low: float = 0.0
    fvg_high: float = 0.0
    retest_time: Optional[str] = None


@dataclass
class DayResult:
    symbol: str
    day: str
    phase: str                # see PHASES below
    or_high: Optional[float] = None
    or_low: Optional[float] = None
    bias: Optional[str] = None
    fvg_low: Optional[float] = None
    fvg_high: Optional[float] = None
    retest_time: Optional[str] = None
    trade: Optional[Trade] = None

    def to_json(self) -> dict:
        return asdict(self)


# phase lifecycle, in order:
#   no_data -> waiting_or -> waiting_fvg -> waiting_confirm -> in_trade -> closed
# plus terminal 'no_trade' if the session ended without a valid setup.


def _is_bull_engulf(prev: Candle, cur: Candle) -> bool:
    return cur.is_bull and cur.close >= prev.body_top and cur.open <= prev.body_bottom


def _is_bear_engulf(prev: Candle, cur: Candle) -> bool:
    return cur.is_bear and cur.close <= prev.body_bottom and cur.open >= prev.body_top


def _session_ended(candles: list[Candle]) -> bool:
    """True once we hold candles at/after the flatten time (full session present)."""
    if not candles:
        return False
    last = candles[-1]
    return (last.t.hour, last.t.minute) >= FLATTEN_AT


def run_day(symbol: str, candles: list[Candle]) -> DayResult:
    """Run the strategy over a day's 1-minute session candles (sorted ascending).

    `candles` may be partial (live, intra-session) or complete (backtest).
    """
    day = candles[0].t.strftime("%Y-%m-%d") if candles else ""
    res = DayResult(symbol=symbol, day=day, phase="no_data")
    if not candles:
        return res

    # --- Step 1: opening range (first 5-minute candle, 09:30–09:34) ----------
    or_candles = [c for c in candles if (c.t.hour, c.t.minute) in _OR_MINUTES]
    if not or_candles:
        res.phase = "waiting_or"
        return res
    or_high = max(c.high for c in or_candles)
    or_low = min(c.low for c in or_candles)
    res.or_high, res.or_low = round(or_high, 4), round(or_low, 4)
    # OR is only final once the 09:34 candle has printed.
    if not any((c.t.hour, c.t.minute) == (9, 34) for c in or_candles):
        res.phase = "waiting_or"
        return res

    # Everything from 09:35 on is fair game for a setup.
    post = [c for c in candles if (c.t.hour, c.t.minute) >= (9, 35)]
    res.phase = "waiting_fvg"
    if len(post) < 3:
        return res

    # --- Step 2: first FVG whose gap BREAKS THROUGH a level ------------------
    # Bullish FVG (gap up, c1.high < c3.low) straddling OR-high  -> long.
    # Bearish FVG (gap down, c1.low > c3.high) straddling OR-low -> short.
    bias = None
    fvg_low = fvg_high = None
    fvg_idx = None
    for j in range(2, len(post)):
        c1, c3 = post[j - 2], post[j]   # c2 = post[j-1] is the displacement candle
        if (c3.t.hour, c3.t.minute) >= NO_NEW_TRADES_AFTER:
            break
        if c1.high < c3.low and c1.high <= or_high <= c3.low:
            bias, fvg_low, fvg_high, fvg_idx = "long", c1.high, c3.low, j
            break
        if c1.low > c3.high and c3.high <= or_low <= c1.low:
            bias, fvg_low, fvg_high, fvg_idx = "short", c3.high, c1.low, j
            break
    if fvg_idx is None:
        res.phase = "no_trade" if _session_ended(candles) else "waiting_fvg"
        return res
    res.bias = bias
    res.fvg_low, res.fvg_high = round(fvg_low, 4), round(fvg_high, 4)
    res.phase = "waiting_confirm"

    # --- Step 3: retest of the FVG immediately followed by an engulfing candle.
    # The engulfing candle (entry trigger) engulfs the retest candle, and the
    # retest candle must trade back into the FVG zone.
    retest = entry_c = None
    entry_idx = None
    for m in range(fvg_idx + 1, len(post)):
        rt, cur = post[m - 1], post[m]
        if (cur.t.hour, cur.t.minute) >= NO_NEW_TRADES_AFTER:
            break
        in_gap = rt.low <= fvg_high and rt.high >= fvg_low
        if not in_gap:
            continue
        if bias == "long" and _is_bull_engulf(rt, cur):
            retest, entry_c, entry_idx = rt, cur, m
            break
        if bias == "short" and _is_bear_engulf(rt, cur):
            retest, entry_c, entry_idx = rt, cur, m
            break
    if entry_idx is None:
        res.phase = "no_trade" if _session_ended(candles) else "waiting_confirm"
        return res
    res.retest_time = retest.t.isoformat()

    # --- Build the trade: entry at engulf close, stop one tick beyond retest --
    entry = entry_c.close
    if bias == "long":
        stop = round(retest.low - TICK, 4)
        risk = entry - stop
        target = entry + RISK_REWARD * risk
    else:
        stop = round(retest.high + TICK, 4)
        risk = stop - entry
        target = entry - RISK_REWARD * risk
    if risk <= 0:   # degenerate; treat the day as no-trade
        res.phase = "no_trade" if _session_ended(candles) else "waiting_confirm"
        return res

    trade = Trade(
        symbol=symbol, day=day, side=bias,
        entry=round(entry, 4), stop=round(stop, 4), target=round(target, 4),
        risk_per_share=round(risk, 4), entry_time=entry_c.t.isoformat(),
        or_high=round(or_high, 4), or_low=round(or_low, 4),
        fvg_low=round(fvg_low, 4), fvg_high=round(fvg_high, 4),
        retest_time=retest.t.isoformat(),
    )
    res.trade = trade
    res.phase = "in_trade"

    # --- Manage the position: stop or target, candle by candle ---------------
    for n in range(entry_idx + 1, len(post)):
        c = post[n]
        if bias == "long":
            hit_stop, hit_tgt = c.low <= stop, c.high >= target
        else:
            hit_stop, hit_tgt = c.high >= stop, c.low <= target
        # If a single candle spans both, assume the stop filled first (worst case).
        if hit_stop:
            _close(trade, "stop", stop, c)
            break
        if hit_tgt:
            _close(trade, "target", target, c)
            break

    # End-of-day flatten if still open and the session has reached the cutoff.
    if trade.status == "open" and _session_ended(candles):
        last = post[-1]
        _close(trade, "flatten", last.close, last)

    res.phase = "closed" if trade.status != "open" else "in_trade"
    return res


def _close(trade: Trade, reason: str, price: float, candle: Candle) -> None:
    trade.exit = round(price, 4)
    trade.exit_time = candle.t.isoformat()
    trade.exit_reason = reason
    if trade.side == "long":
        r = (price - trade.entry) / trade.risk_per_share
    else:
        r = (trade.entry - price) / trade.risk_per_share
    trade.r_multiple = round(r, 3)
    if reason == "target":
        trade.status = "win"
    elif reason == "stop":
        trade.status = "loss"
    else:  # flatten
        trade.status = "win" if r > 0 else "loss" if r < 0 else "flat"
