"""Position sizing and P&L for the paper accounts (shared by live + backtest).

`trade` is a Trade dataclass from either strategy engine (strategy_vwap or
strategy_firstcandle) — only the shared fields are touched, so both work.
"""
from __future__ import annotations

from config import RISK_PCT


def shares_for(trade, balance: float) -> float:
    """How many (fractional) shares to take given the account balance.

    RISK_PCT > 0: risk a fixed fraction of the account; size so a stop-out loses
    exactly that fraction. RISK_PCT == 0: deploy the full balance as notional.
    """
    if RISK_PCT > 0:
        risk_dollars = balance * RISK_PCT
        if trade.risk_per_share <= 0:
            return 0.0
        return risk_dollars / trade.risk_per_share
    return balance / trade.entry if trade.entry > 0 else 0.0


def trade_pnl(trade, balance: float) -> float:
    """Realized dollar P&L of a closed trade against the balance at entry."""
    if trade.exit is None:
        return 0.0
    shares = shares_for(trade, balance)
    move = (trade.exit - trade.entry) if trade.side == "long" else (trade.entry - trade.exit)
    return round(shares * move, 4)
