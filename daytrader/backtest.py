"""
Backtest / replay harness — validates the live engine against real historical days.

Yahoo serves ~7 days of 1-minute history, so this replays the last several sessions
for a symbol (or the scanner's pick each day) and prints the trades + equity curve.

Usage:
    python backtest.py SPY            # one symbol over the last ~5 sessions
    python backtest.py SMCI TSLA AMD  # several symbols
"""
from __future__ import annotations

import sys
from collections import defaultdict

from config import STARTING_CASH
from data import fetch_intraday, Candle
from strategy import run_day
from money import trade_pnl, shares_for


def sessions_by_day(symbol: str, day_range: str = "5d") -> dict[str, list[Candle]]:
    candles = fetch_intraday(symbol, interval="1m", day_range=day_range, include_prepost=False)
    days: dict[str, list[Candle]] = defaultdict(list)
    for c in candles:
        if (c.t.hour, c.t.minute) >= (9, 30) and (c.t.hour, c.t.minute) < (16, 0):
            days[c.t.strftime("%Y-%m-%d")].append(c)
    return dict(sorted(days.items()))


def run(symbols: list[str]) -> None:
    balance = STARTING_CASH
    print(f"Starting paper balance: ${balance:.2f}\n")
    print(f"{'date':11} {'sym':6} {'side':5} {'entry':>9} {'stop':>9} {'target':>9} "
          f"{'exit':>9} {'why':8} {'R':>6} {'P&L $':>9} {'bal $':>9}")
    print("-" * 104)

    wins = losses = flats = no_trade = 0
    for sym in symbols:
        days = sessions_by_day(sym)
        for day, candles in days.items():
            res = run_day(sym, candles)
            t = res.trade
            if not t or t.status == "open":
                no_trade += 1
                print(f"{day:11} {sym:6} {'-':5} {'':>9} {'':>9} {'':>9} {'':>9} "
                      f"{res.phase:8} {'':>6} {'':>9} {balance:>9.2f}")
                continue
            sh = shares_for(t, balance)
            pnl = trade_pnl(t, balance)
            balance += pnl
            if t.status == "win":
                wins += 1
            elif t.status == "loss":
                losses += 1
            else:
                flats += 1
            print(f"{day:11} {sym:6} {t.side:5} {t.entry:>9.2f} {t.stop:>9.2f} "
                  f"{t.target:>9.2f} {t.exit:>9.2f} {t.exit_reason or '':8} "
                  f"{t.r_multiple:>6.2f} {pnl:>9.2f} {balance:>9.2f}")

    n = wins + losses + flats
    print("-" * 104)
    print(f"trades: {n}  wins: {wins}  losses: {losses}  flat: {flats}  "
          f"no-trade days: {no_trade}")
    if n:
        print(f"win rate: {wins / n * 100:.0f}%   "
              f"final balance: ${balance:.2f}   "
              f"return: {(balance / STARTING_CASH - 1) * 100:+.2f}%")


if __name__ == "__main__":
    syms = [s.upper() for s in sys.argv[1:]] or ["SPY"]
    run(syms)
