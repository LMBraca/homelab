"""Position sizing and circuit breakers.

Most catastrophic bot losses are one bad rule executed several hundred times
before anybody noticed. The breakers here exist to make that impossible: they
halt the bot, and the halt is persisted, so a restart does not clear it. You
must run `clear-halt` and say so out loud.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import List, Optional

from .config import Config
from .store import Store

log = logging.getLogger(__name__)


@dataclass
class HaltState:
    halted: bool
    reason: str = ""
    detail: str = ""


class RiskManager:
    def __init__(self, cfg: Config, store: Store, mode: str):
        self.cfg = cfg
        self.store = store
        self.mode = mode
        self._session_start = time.time()

    # -- bankroll ---------------------------------------------------------
    def bankroll_usd(self) -> float:
        """Starting capital plus every realised PnL to date.

        Sizing works off this rather than a fixed number, so a losing streak
        shrinks position size automatically and there is no path to a
        martingale.
        """
        start = self.cfg.capital.starting_bankroll_usd
        realised = sum(t.pnl_usd for t in self.store.trades(self.mode))
        return start + realised

    def position_size_usd(self, size_multiplier: float = 1.0) -> Optional[float]:
        """Fixed-fractional size, clamped, or None if too small to bother."""
        cap = self.cfg.capital
        bankroll = self.bankroll_usd()
        size = bankroll * cap.position_fraction * size_multiplier
        size = min(size, cap.max_position_usd)
        if size < cap.min_position_usd:
            return None
        return size

    def can_open(self, open_positions: int) -> bool:
        return open_positions < self.cfg.capital.max_concurrent_positions

    # -- circuit breakers -------------------------------------------------
    def check_halt(self) -> HaltState:
        """Return any existing halt, checking the breakers first."""
        existing = self.store.active_halt(self.mode)
        if existing:
            return HaltState(True, existing["reason"], existing.get("detail") or "")

        breach = self._breached()
        if breach:
            reason, detail = breach
            log.error("CIRCUIT BREAKER: %s - %s", reason, detail)
            self.store.record_halt(self.mode, reason, detail)
            return HaltState(True, reason, detail)

        return HaltState(False)

    def _breached(self) -> Optional[tuple]:
        r = self.cfg.risk
        start = self.cfg.capital.starting_bankroll_usd

        # Rolling 24h realised loss.
        day_pnl = self.store.realised_pnl_since(time.time() - 86400, self.mode)
        day_limit = -abs(start * r.daily_loss_halt_pct / 100.0)
        if day_pnl <= day_limit:
            return (
                "daily_loss",
                "24h realised PnL ${:.2f} breached limit ${:.2f}".format(day_pnl, day_limit),
            )

        # Consecutive losers.
        streak = self.store.consecutive_losses(self.mode)
        if streak >= r.consecutive_loss_halt:
            return (
                "loss_streak",
                "{} consecutive losing trades (limit {})".format(
                    streak, r.consecutive_loss_halt
                ),
            )

        # Total drawdown from starting capital.
        bankroll = self.bankroll_usd()
        dd_pct = (start - bankroll) / start * 100.0 if start > 0 else 0.0
        if dd_pct >= r.max_drawdown_halt_pct:
            return (
                "max_drawdown",
                "bankroll ${:.2f} is {:.1f}% below start ${:.2f}".format(
                    bankroll, dd_pct, start
                ),
            )

        return None

    def clear(self) -> int:
        return self.store.clear_halts(self.mode)
