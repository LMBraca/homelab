"""
Live orchestrator for the parallel strategy race.

Every VARIANT in config.VARIANTS is an independent $100 paper account with the
same one-trade-per-day rule: each session it watches its universe (the full
watchlist, or the fundamentals-screened subset for *_fund variants) and takes
the FIRST valid entry of the day from any of its signals (VWAP-reclaim and/or
the first-candle system). Once a variant's trade is entered, its day "locks" to
that symbol+signal and the engine only manages that position.

One tick fetches each symbol's candles ONCE and runs every variant against the
shared data — six independent pollers would multiply Yahoo traffic sixfold for
identical bytes. The fundamentals screen runs at most once per day (cached in
fundamentals.py).

Crash-safe & idempotent, same as before: every tick re-fetches the full session
and re-runs the pure run_day of whichever signal owns the lock, and the locked
symbol/strategy are read back from the DB on restart, so nothing is held only
in memory.
"""
from __future__ import annotations

import time
import traceback
from datetime import datetime, date

from config import (ET, MARKET_OPEN, MARKET_CLOSE, POLL_SECONDS, HOLIDAYS_2026,
                    WATCHLIST, VARIANTS)
from data import session_candles, DataError, Candle
import strategy_vwap
import strategy_firstcandle
import fundamentals
from store import Store

# signal name (as used in VARIANTS["signals"] and the DB `strategy` column)
# -> that signal's pure day engine
ENGINES = {
    "vwap": strategy_vwap.run_day,
    "fc": strategy_firstcandle.run_day,
}


def _hm(now: datetime) -> tuple[int, int]:
    return (now.hour, now.minute)


def is_trading_day(d: date) -> bool:
    if d.weekday() >= 5:
        return False
    return d.strftime("%Y-%m-%d") not in HOLIDAYS_2026


def evaluate_variant(name: str, universe: list[str],
                     candles_by_sym: dict[str, list[Candle]],
                     ended: bool, day: str):
    """Pick a variant's trade for a day from pre-fetched candles — the single
    source of truth for variant selection, shared by the live tick() and the
    offline backfill so they can never drift.

    Runs each of the variant's signals over every symbol in its universe and
    takes the FIRST valid entry of the day (ties broken by symbol then signal,
    deterministic). Returns (DayResult, strategy_name) on a trade, or
    (no_trade / waiting DayResult, None) when nothing set up.
    """
    candidates = []
    for sym in universe:
        cs = candles_by_sym.get(sym)
        if not cs:
            continue
        for sig in VARIANTS[name]["signals"]:
            res = ENGINES[sig](sym, cs)
            if res.trade is not None:
                candidates.append((res.trade.entry_time, sym, sig, res))
    if candidates:
        candidates.sort(key=lambda x: (x[0], x[1], x[2]))
        _, _, sig, res = candidates[0]
        return res, sig
    return strategy_vwap.DayResult(
        symbol="", day=day, phase="no_trade" if ended else "waiting_signal"), None


class Engine:
    def __init__(self, store: Store | None = None):
        self.store = store or Store()
        self.running = False
        self._fund_logged_day = None    # log the screen verdict once per day
        self._fund_error_day = None     # ...and a screen failure once per day

    # ---- fundamentals universe -------------------------------------------
    def _screened_watchlist(self, day: str) -> list[str]:
        """Fundamentals-filtered watchlist for the *_fund variants. On total
        screen failure with no earlier screen to reuse, they sit the day out."""
        try:
            res = fundamentals.screen(WATCHLIST, day)
        except fundamentals.FundError as e:
            if self._fund_error_day != day:
                self._fund_error_day = day
                self.store.log("error", f"fundamentals screen failed: {e}", day)
            return []
        if self._fund_logged_day != day:
            self._fund_logged_day = day
            passed = res["passed"]
            self.store.log("scan",
                           f"fundamentals screen: {len(passed)}/{len(WATCHLIST)} pass"
                           + (f" — {', '.join(passed)}" if passed else ""), day)
        return res["passed"]

    # ---- one iteration ----------------------------------------------------
    def tick(self, now: datetime | None = None) -> None:
        now = now or datetime.now(ET)
        day = now.strftime("%Y-%m-%d")
        if not is_trading_day(now.date()) or _hm(now) < MARKET_OPEN:
            return

        # Classify each variant: terminal today, managing a lock, or scanning.
        managing: dict[str, dict] = {}      # variant -> its locked row
        scanning: list[str] = []
        for name in VARIANTS:
            row = self.store.get_day(name, day)
            if row and row.get("symbol") and row.get("phase") in ("in_trade", "closed"):
                if row["phase"] == "in_trade":
                    managing[name] = row
                continue                    # closed = terminal
            if row and row.get("phase") == "no_trade":
                continue                    # terminal: nothing set up today
            scanning.append(name)
        if not managing and not scanning:
            return

        # Universes (screen runs at most once per day, cached in fundamentals).
        screened = None
        universes: dict[str, list[str]] = {}
        for name in scanning:
            if VARIANTS[name]["screened"]:
                if screened is None:
                    screened = self._screened_watchlist(day)
                universes[name] = screened
            else:
                universes[name] = WATCHLIST

        # Fetch each needed symbol ONCE; all variants share the candles.
        needed = {row["symbol"] for row in managing.values()}
        for syms in universes.values():
            needed.update(syms)
        candles: dict[str, list[Candle]] = {}
        for sym in sorted(needed):
            try:
                candles[sym] = session_candles(sym, on=now.date(),
                                               interval="1m", day_range="1d")
            except DataError as e:
                if sym in {row["symbol"] for row in managing.values()}:
                    self.store.log("error", f"data fetch failed for {sym}: {e}", day)
                # scanning variants just skip a symbol with no data this tick

        # Manage locked variants.
        for name, row in managing.items():
            sym, strat = row["symbol"], row.get("strategy") or "vwap"
            if sym not in candles:
                continue
            prev = self.store.get_day(name, day)
            res = ENGINES[strat](sym, candles[sym])
            self.store.save_day(name, res, strategy=strat)
            self._log_transitions(name, prev, res, day)

        # Scan the rest via the shared selector (same logic the backfill uses).
        ended = _hm(now) >= MARKET_CLOSE
        for name in scanning:
            res, sig = evaluate_variant(name, universes[name], candles, ended, day)
            prev = self.store.get_day(name, day)
            self.store.save_day(name, res, strategy=sig)
            if res.trade is not None:
                self._log_transitions(name, prev, res, day)
            elif ended:
                self.store.log("info", f"[{name}] no setup today", day, variant=name)

    def _log_transitions(self, variant: str, prev: dict | None, res, day: str) -> None:
        if res.phase == (prev.get("phase") if prev else None):
            return
        t = res.trade
        if res.phase == "in_trade" and t:
            self.store.log("entry",
                           f"[{variant}] {t.side.upper()} {t.symbol} @ {t.entry} "
                           f"stop {t.stop} target {t.target}", day, variant=variant)
        elif res.phase == "closed" and t and t.exit is not None:
            self.store.log("exit",
                           f"[{variant}] {t.symbol} {t.status.upper()} via {t.exit_reason} "
                           f"@ {t.exit} (R={t.r_multiple})", day, variant=variant)

    # ---- main loop --------------------------------------------------------
    def run_forever(self) -> None:
        self.running = True
        self.store.log("info",
                       f"engine started ({len(VARIANTS)} variants: "
                       f"{', '.join(VARIANTS)}; {len(WATCHLIST)} symbols)")
        while self.running:
            try:
                now = datetime.now(ET)
                self.tick(now)
                in_session = (is_trading_day(now.date())
                              and MARKET_OPEN <= _hm(now) < MARKET_CLOSE)
                time.sleep(POLL_SECONDS if in_session else 30)
            except KeyboardInterrupt:
                break
            except Exception as e:
                self.store.log("error", f"tick crashed: {e}\n{traceback.format_exc()}")
                time.sleep(30)
        self.store.log("info", "engine stopped")


if __name__ == "__main__":
    Engine().run_forever()
