"""
VWAP-reclaim strategy engine — the live/production strategy.

This is the one signal that showed a real, twice-validated directional edge in
the research (EXPERIMENTS.md): enter when price closes back across the intraday
VWAP (a reclaim from below = long, from above = short), stop a wide multiple of
ATR away (so the fixed transaction cost is small relative to risk), target a
fixed reward:risk. Exactly one trade per day per symbol.

Like the old engine it is a pure, idempotent function of the candle list, so the
live loop can re-run it every poll and on restart without double-counting.

Entry realism: we fill at the NEXT bar's open after the signal candle closes (you
can only act once you've seen the close) — this matches how the edge was measured.
Paper P&L is gross of spread; the validated net edge assumes limit-order entries
near VWAP to keep costs ~1.5 bps.
"""
from __future__ import annotations

from dataclasses import dataclass, asdict
from typing import Optional

from config import (VWAP_ATR_LEN, VWAP_STOP_ATR_MULT, VWAP_RR, VWAP_MIN_RISK_PCT,
                    VWAP_SIGNAL_START, NO_NEW_TRADES_AFTER, FLATTEN_AT)
from data import Candle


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
    vwap: float = 0.0
    atr: float = 0.0
    signal_time: Optional[str] = None


@dataclass
class DayResult:
    symbol: str
    day: str
    phase: str                # no_data | waiting_signal | in_trade | closed | no_trade
    vwap: Optional[float] = None
    atr: Optional[float] = None
    signal_time: Optional[str] = None
    side: Optional[str] = None
    trade: Optional[Trade] = None

    def to_json(self) -> dict:
        return asdict(self)


def _hm(c: Candle) -> tuple[int, int]:
    return (c.t.hour, c.t.minute)


def _vwap_series(candles: list[Candle]) -> list[float]:
    out, pv, vv = [], 0.0, 0.0
    for c in candles:
        typ = (c.high + c.low + c.close) / 3
        pv += typ * c.volume; vv += c.volume
        out.append(pv / vv if vv else c.close)
    return out


def _atr_series(candles: list[Candle], n: int) -> list[float]:
    out, trs = [], []
    for i, c in enumerate(candles):
        tr = c.high - c.low if i == 0 else max(
            c.high - c.low, abs(c.high - candles[i - 1].close), abs(c.low - candles[i - 1].close))
        trs.append(tr)
        out.append(sum(trs[-n:]) / min(len(trs), n))
    return out


def run_day(symbol: str, candles: list[Candle]) -> DayResult:
    """Run VWAP-reclaim over a day's 1-minute session candles (ascending)."""
    day = candles[0].t.strftime("%Y-%m-%d") if candles else ""
    res = DayResult(symbol=symbol, day=day, phase="no_data")
    if len(candles) < 5:
        return res

    vw = _vwap_series(candles)
    atr = _atr_series(candles, VWAP_ATR_LEN)
    res.phase = "waiting_signal"

    # --- find the first VWAP reclaim in the trading window --------------------
    sig_idx = side = None
    for i in range(1, len(candles)):
        c, p = candles[i], candles[i - 1]
        if _hm(c) < VWAP_SIGNAL_START:
            continue
        if _hm(c) >= NO_NEW_TRADES_AFTER:
            break
        if p.close < vw[i - 1] and c.close > vw[i]:
            sig_idx, side = i, "long"; break
        if p.close > vw[i - 1] and c.close < vw[i]:
            sig_idx, side = i, "short"; break
    if sig_idx is None:
        res.phase = "no_trade" if _session_ended(candles) else "waiting_signal"
        return res

    res.side = side
    res.signal_time = candles[sig_idx].t.isoformat()
    res.vwap = round(vw[sig_idx], 4)
    res.atr = round(atr[sig_idx], 4)

    # --- entry fills at the NEXT bar's open ----------------------------------
    if sig_idx + 1 >= len(candles):
        # signal printed but the fill bar hasn't arrived yet (live, intra-minute)
        return res
    entry_c = candles[sig_idx + 1]
    entry = entry_c.open
    stop_dist = VWAP_STOP_ATR_MULT * atr[sig_idx]
    if stop_dist <= 0 or entry <= 0 or (stop_dist / entry * 100) < VWAP_MIN_RISK_PCT:
        res.phase = "no_trade" if _session_ended(candles) else "waiting_signal"
        return res

    if side == "long":
        stop = round(entry - stop_dist, 4)
        target = round(entry + VWAP_RR * stop_dist, 4)
    else:
        stop = round(entry + stop_dist, 4)
        target = round(entry - VWAP_RR * stop_dist, 4)

    trade = Trade(
        symbol=symbol, day=day, side=side, entry=round(entry, 4), stop=stop,
        target=target, risk_per_share=round(stop_dist, 4),
        entry_time=entry_c.t.isoformat(), vwap=res.vwap, atr=res.atr,
        signal_time=res.signal_time,
    )
    res.trade = trade
    res.phase = "in_trade"

    # --- manage: stop or target, candle by candle ----------------------------
    for n in range(sig_idx + 2, len(candles)):
        c = candles[n]
        if side == "long":
            hit_stop, hit_tgt = c.low <= stop, c.high >= target
        else:
            hit_stop, hit_tgt = c.high >= stop, c.low <= target
        if hit_stop:   # worst-case: assume the stop fills first
            _close(trade, "stop", stop, c); break
        if hit_tgt:
            _close(trade, "target", target, c); break

    if trade.status == "open" and _session_ended(candles):
        last = candles[-1]
        _close(trade, "flatten", last.close, last)

    res.phase = "closed" if trade.status != "open" else "in_trade"
    return res


def _session_ended(candles: list[Candle]) -> bool:
    return bool(candles) and (candles[-1].t.hour, candles[-1].t.minute) >= FLATTEN_AT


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
