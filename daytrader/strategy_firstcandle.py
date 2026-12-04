"""
"First candle" strategy engine — a faithful, deterministic implementation of the
value-area breakout method described in the second video transcript:

  1. Opening range: the first 15-minute candle (09:30–09:44 ET). Mark its high
     and low.
  2. Volume profile: over those same 15 minutes, build the price-volume profile
     and take the VALUE AREA — the price band where 70% of the opening-range
     volume traded (expand outward from the point of control).
  3. Breakout: wait for a 5-minute candle to CLOSE past one of the value-area
     edges — a close above VAH ⇒ long, below VAL ⇒ short — then enter on the
     breakout. Target a fixed 2:1 reward:risk.

Exactly one trade per day. Pure, idempotent function of the candle list, so the
live loop can re-run it every poll and on restart without double-counting.

Transcript ambiguities and the choices made to resolve them:
  * "a five minute candle closure past one of these levels" — "these levels" is
    read as the value-area edges (VAH/VAL), the levels the transcript defines
    immediately before that line. 5-minute candles are clock-aligned buckets of
    1-minute bars (09:45–09:49, 09:50–09:54, …) and only COMPLETE buckets count,
    so a partially-formed live bucket can never trigger (and later un-trigger).
  * The transcript fixes the 2:1 target but never places the stop. The stop goes
    at the OPPOSITE value-area edge — the natural invalidation of a value-area
    breakout — and the 2:1 target is measured off that risk.
  * Entry realism matches the rest of the project: fill at the NEXT 1-minute
    bar's open after the breakout 5-minute candle completes.
  * Volume profile: each 1-minute candle's volume is spread uniformly across its
    high–low range over FC_PROFILE_BINS fixed-width bins; the value area grows
    from the point-of-control bin toward the heavier neighbour until it holds
    FC_VA_PCT of total volume (the standard value-area algorithm).
"""
from __future__ import annotations

from dataclasses import dataclass, asdict
from typing import Optional

from config import (FC_OR_MINUTES, FC_VA_PCT, FC_PROFILE_BINS, FC_CONFIRM_MINUTES,
                    FC_RR, FC_MIN_RISK_PCT, MARKET_OPEN, NO_NEW_TRADES_AFTER,
                    FLATTEN_AT)
from data import Candle

# The opening range covers minutes [09:30, 09:30 + FC_OR_MINUTES).
_OR_END = (MARKET_OPEN[0], MARKET_OPEN[1] + FC_OR_MINUTES)   # first minute AFTER the OR


@dataclass
class Trade:
    symbol: str
    day: str
    side: str                 # 'long' | 'short'
    entry: float
    stop: float
    target: float
    risk_per_share: float
    entry_time: str
    status: str = "open"      # open | win | loss | flat
    exit: Optional[float] = None
    exit_time: Optional[str] = None
    exit_reason: Optional[str] = None  # target | stop | flatten
    r_multiple: Optional[float] = None
    # context for the dashboard
    or_high: float = 0.0
    or_low: float = 0.0
    va_high: float = 0.0
    va_low: float = 0.0
    signal_time: Optional[str] = None  # close time of the breakout 5-min candle


@dataclass
class DayResult:
    symbol: str
    day: str
    phase: str                # no_data | waiting_or | waiting_breakout | in_trade | closed | no_trade
    or_high: Optional[float] = None
    or_low: Optional[float] = None
    va_high: Optional[float] = None
    va_low: Optional[float] = None
    signal_time: Optional[str] = None
    side: Optional[str] = None
    trade: Optional[Trade] = None

    def to_json(self) -> dict:
        return asdict(self)


def _hm(c: Candle) -> tuple[int, int]:
    return (c.t.hour, c.t.minute)


def _session_ended(candles: list[Candle]) -> bool:
    return bool(candles) and _hm(candles[-1]) >= FLATTEN_AT


def _value_area(or_candles: list[Candle]) -> tuple[float, float]:
    """Value area (VAL, VAH) of the opening-range volume profile.

    Uniform-spread histogram over FC_PROFILE_BINS bins, then expand from the
    point of control toward the heavier adjacent bin until FC_VA_PCT of the
    total volume is inside. Degenerate profiles (zero volume / zero range)
    fall back to the raw opening range.
    """
    lo = min(c.low for c in or_candles)
    hi = max(c.high for c in or_candles)
    total = sum(c.volume for c in or_candles)
    if hi <= lo or total <= 0:
        return lo, hi
    width = (hi - lo) / FC_PROFILE_BINS
    bins = [0.0] * FC_PROFILE_BINS
    for c in or_candles:
        if c.volume <= 0:
            continue
        if c.high <= c.low:      # zero-range bar: all volume at one price
            k = min(int((c.low - lo) / width), FC_PROFILE_BINS - 1)
            bins[k] += c.volume
            continue
        # spread the bar's volume uniformly across the bins it overlaps
        for k in range(FC_PROFILE_BINS):
            b_lo, b_hi = lo + k * width, lo + (k + 1) * width
            overlap = min(c.high, b_hi) - max(c.low, b_lo)
            if overlap > 0:
                bins[k] += c.volume * overlap / (c.high - c.low)
    poc = max(range(FC_PROFILE_BINS), key=lambda k: bins[k])
    lo_k = hi_k = poc
    acc = bins[poc]
    while acc < FC_VA_PCT * total and (lo_k > 0 or hi_k < FC_PROFILE_BINS - 1):
        below = bins[lo_k - 1] if lo_k > 0 else -1.0
        above = bins[hi_k + 1] if hi_k < FC_PROFILE_BINS - 1 else -1.0
        if above > below:
            hi_k += 1; acc += bins[hi_k]
        else:
            lo_k -= 1; acc += bins[lo_k]
    return lo + lo_k * width, lo + (hi_k + 1) * width


def _bucket(c: Candle) -> int:
    """Clock-aligned 5-minute bucket id of a candle (minutes since midnight // 5)."""
    return (c.t.hour * 60 + c.t.minute) // FC_CONFIRM_MINUTES


def run_day(symbol: str, candles: list[Candle]) -> DayResult:
    """Run the first-candle system over a day's 1-minute session candles."""
    day = candles[0].t.strftime("%Y-%m-%d") if candles else ""
    res = DayResult(symbol=symbol, day=day, phase="no_data")
    if not candles:
        return res

    # --- Step 1+2: opening range and its value area --------------------------
    or_candles = [c for c in candles if _hm(c) < _OR_END]
    post = [c for c in candles if _hm(c) >= _OR_END]
    if not or_candles or not post:
        # The OR only finalizes once a bar AFTER it exists (a live 09:44 bar is
        # still forming; sparse tickers may skip minutes entirely).
        res.phase = "waiting_or" if not _session_ended(candles) else "no_trade"
        return res
    or_high = max(c.high for c in or_candles)
    or_low = min(c.low for c in or_candles)
    va_low, va_high = _value_area(or_candles)
    res.or_high, res.or_low = round(or_high, 4), round(or_low, 4)
    res.va_low, res.va_high = round(va_low, 4), round(va_high, 4)
    res.phase = "waiting_breakout"

    # --- Step 3: first COMPLETE 5-min candle closing past VAH/VAL ------------
    # Group post-OR 1-minute bars into clock-aligned 5-minute buckets. A bucket
    # is complete once a bar from a later bucket exists (or the session ended);
    # its close is the close of its last 1-minute bar.
    side = None
    entry_idx = None            # index into `post` of the 1-min entry bar
    sig_close_c = None          # last 1-min bar of the breakout 5-min candle
    i = 0
    while i < len(post):
        b = _bucket(post[i])
        j = i
        while j + 1 < len(post) and _bucket(post[j + 1]) == b:
            j += 1
        complete = (j + 1 < len(post)) or _session_ended(candles)
        if not complete:
            break
        last = post[j]
        if _hm(last) >= NO_NEW_TRADES_AFTER:
            break
        if last.close > va_high:
            side = "long"
        elif last.close < va_low:
            side = "short"
        if side is not None:
            if j + 1 < len(post):
                entry_idx, sig_close_c = j + 1, last
            # else: breakout printed but the fill bar hasn't arrived yet (live)
            break
        i = j + 1
    if side is None or sig_close_c is None:
        res.phase = "no_trade" if _session_ended(candles) else "waiting_breakout"
        return res
    res.side = side
    res.signal_time = sig_close_c.t.isoformat()

    # --- Build the trade: entry next 1-min open, stop at the far VA edge -----
    entry_c = post[entry_idx]
    entry = entry_c.open
    stop = va_low if side == "long" else va_high
    risk = (entry - stop) if side == "long" else (stop - entry)
    if risk <= 0 or entry <= 0 or (risk / entry * 100) < FC_MIN_RISK_PCT:
        res.phase = "no_trade" if _session_ended(candles) else "waiting_breakout"
        return res
    target = entry + FC_RR * risk if side == "long" else entry - FC_RR * risk

    trade = Trade(
        symbol=symbol, day=day, side=side, entry=round(entry, 4),
        stop=round(stop, 4), target=round(target, 4),
        risk_per_share=round(risk, 4), entry_time=entry_c.t.isoformat(),
        or_high=round(or_high, 4), or_low=round(or_low, 4),
        va_high=round(va_high, 4), va_low=round(va_low, 4),
        signal_time=res.signal_time,
    )
    res.trade = trade
    res.phase = "in_trade"

    # --- Manage: stop or target, candle by candle ----------------------------
    for n in range(entry_idx + 1, len(post)):
        c = post[n]
        if side == "long":
            hit_stop, hit_tgt = c.low <= trade.stop, c.high >= trade.target
        else:
            hit_stop, hit_tgt = c.high >= trade.stop, c.low <= trade.target
        if hit_stop:   # worst-case: assume the stop fills first
            _close(trade, "stop", trade.stop, c); break
        if hit_tgt:
            _close(trade, "target", trade.target, c); break

    if trade.status == "open" and _session_ended(candles):
        last = post[-1]
        _close(trade, "flatten", last.close, last)

    res.phase = "closed" if trade.status != "open" else "in_trade"
    return res


def _close(trade: Trade, reason: str, price: float, candle: Candle) -> None:
    trade.exit = round(price, 4)
    trade.exit_time = candle.t.isoformat()
    trade.exit_reason = reason
    r = ((price - trade.entry) if trade.side == "long" else (trade.entry - price)) / trade.risk_per_share
    trade.r_multiple = round(r, 3)
    if reason == "target":
        trade.status = "win"
    elif reason == "stop":
        trade.status = "loss"
    else:
        trade.status = "win" if r > 0 else "loss" if r < 0 else "flat"
