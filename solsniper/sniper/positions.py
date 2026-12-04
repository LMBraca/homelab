"""Position management: the ladder, the stops, and the exits.

Part Two of the brief established that a take-profit below roughly +80%
cannot clear its own friction at a plausible win rate. The ladder here is the
mechanism that produces the fat right tail the maths requires: bank half at
2x to recover the cost basis, then trail the remainder and let it run. A
single fixed take-profit cannot do that.

Exit precedence, highest first:
    1. hard stop      - capital preservation always wins
    2. max hold       - a position open this long is not the trade we entered
    3. ladder         - bank the cost basis when the target prints
    4. trailing stop  - protect the runner's gains
    5. time stop      - pumped then flatlined; the trade already failed
"""

from __future__ import annotations

import logging
import time
from typing import Callable, Dict, List, Optional, Tuple

from .config import Config
from .execution import Executor
from .models import (
    ExitReason,
    Fill,
    Position,
    PositionState,
    Trade,
)
from .store import Store
from .trend import Trend

log = logging.getLogger(__name__)


class PositionManager:
    def __init__(
        self,
        cfg: Config,
        store: Store,
        executor: Executor,
        now: Optional[Callable[[], float]] = None,
    ):
        # Injectable clock. Exit rules are time-dependent, and a test that
        # replays a price path in microseconds cannot exercise them against
        # the real clock - the whole window collapses to an instant.
        self.now = now or time.time
        self.cfg = cfg
        self.store = store
        self.executor = executor
        self.positions: Dict[str, Position] = {}
        self._decimals: Dict[str, int] = {}
        self._peak_multiple: Dict[str, float] = {}
        self._trend: Dict[str, Trend] = {}

    # -- lifecycle --------------------------------------------------------
    def restore(self) -> int:
        """Reload open positions after a restart.

        A crash must not orphan a position: the tokens are real and still
        need managing.
        """
        for pos in self.store.load_open_positions(self.executor.mode):
            self.positions[pos.mint] = pos
            self._peak_multiple[pos.mint] = max(
                1.0, pos.high_water_usd / pos.entry_price_usd if pos.entry_price_usd else 1.0
            )
            # A restart loses the sample history, so trend rules re-arm from
            # the recorded high-water mark rather than pretending to know a
            # path they never saw.
            self._trend[pos.mint] = Trend(
                entry_price=pos.entry_price_usd,
                peak_price=pos.high_water_usd or pos.entry_price_usd,
            )
        if self.positions:
            log.warning("restored %d open position(s) from a previous run", len(self.positions))
        return len(self.positions)

    @property
    def open_count(self) -> int:
        return len(self.positions)

    def holds(self, mint: str) -> bool:
        return mint in self.positions

    async def open(
        self,
        mint: str,
        venue: str,
        decimals: int,
        usd_amount: float,
        sol_price_usd: float,
        size_multiplier: float = 1.0,
    ) -> Optional[Position]:
        if mint in self.positions:
            return None

        fill = await self.executor.buy(mint, decimals, usd_amount, sol_price_usd)
        self.store.record_fill(fill, None, self.executor.mode)

        if not fill.success or fill.token_amount <= 0:
            log.warning("entry failed for %s: %s", mint[:8], fill.error)
            return None

        pos = Position(
            mint=mint,
            venue=venue,
            opened_at=fill.at,
            entry_price_usd=fill.price_usd,
            entry_sol=fill.sol_amount,
            entry_usd=usd_amount,
            token_amount=fill.token_amount,
            initial_token_amount=fill.token_amount,
            high_water_usd=fill.price_usd,
            fees_usd=fill.fee_usd,
            size_multiplier=size_multiplier,
        )
        self.store.open_position(pos, self.executor.mode)
        self.store.record_fill(fill, pos.id, self.executor.mode)
        self.positions[mint] = pos
        self._decimals[mint] = decimals
        self._peak_multiple[mint] = 1.0
        self._trend[mint] = Trend(entry_price=fill.price_usd)

        log.info(
            "OPEN  %s  $%.2f @ $%.8f  (x%.2f size)",
            mint[:8], usd_amount, fill.price_usd, size_multiplier,
        )
        return pos

    # -- the loop ---------------------------------------------------------
    async def poll(self, sol_price_usd: float) -> List[Trade]:
        """Check every open position once and act on whatever fires."""
        closed: List[Trade] = []
        for mint in list(self.positions):
            pos = self.positions.get(mint)
            if not pos:
                continue
            try:
                trade = await self._poll_one(pos, sol_price_usd)
                if trade:
                    closed.append(trade)
            except Exception as exc:  # noqa: BLE001 - one bad position must not stall the rest
                log.exception("error managing %s: %s", mint[:8], exc)
        return closed

    async def _poll_one(self, pos: Position, sol_price_usd: float) -> Optional[Trade]:
        decimals = self._decimals.get(pos.mint, 6)
        price = await self.executor.price_usd(pos.mint, decimals)

        if price is None or price <= 0:
            # Losing the price feed on an open position is itself a signal:
            # it usually means the route is gone. Try to leave.
            log.warning("no price for %s - attempting exit", pos.mint[:8])
            return await self._close(pos, ExitReason.ERROR, sol_price_usd, price or 0.0)

        trend = self._trend.get(pos.mint)
        if trend:
            trend.observe(self.now(), price)

        if price > pos.high_water_usd:
            pos.high_water_usd = price
            self.store.update_position(pos)

        multiple = price / pos.entry_price_usd if pos.entry_price_usd else 1.0
        self._peak_multiple[pos.mint] = max(self._peak_multiple.get(pos.mint, 1.0), multiple)

        reason = self._exit_reason(pos, price, multiple)
        if reason is ExitReason.LADDER:
            await self._take_ladder_step(pos, price, sol_price_usd)
            return None
        if reason is not None:
            return await self._close(pos, reason, sol_price_usd, price)
        return None

    def _exit_reason(
        self, pos: Position, price: float, multiple: float
    ) -> Optional[ExitReason]:
        ex = self.cfg.exits
        m = ex.momentum
        held = self.now() - pos.opened_at
        trend = self._trend.get(pos.mint)

        # 1. Hard stop. Capital preservation outranks everything.
        drawdown_pct = (1.0 - multiple) * 100.0
        if drawdown_pct >= ex.hard_stop_pct:
            return ExitReason.HARD_STOP

        # 2. Max hold.
        if held >= ex.max_hold_s:
            return ExitReason.MAX_HOLD

        # 3. Ladder.
        step = self._next_ladder_step(pos)
        if step and multiple >= step.at_multiple:
            return ExitReason.LADDER

        # 4. Protect a gain that has already happened.
        #
        #    This is the rule the strategy was missing. The ladder needs a 2x
        #    and the trailing stop used to apply only after it, so a token
        #    that ran +80% and rolled over had NO protection - it rode all the
        #    way back to the hard stop at -35%. Catching the pump and then
        #    giving it all back is the exact failure this bot exists to avoid.
        #
        #    Once a position has gained enough to be worth protecting, it may
        #    surrender only part of that gain before we take what is left.
        if m.enabled and trend:
            giveback = trend.giveback_pct(price)
            if (
                giveback is not None
                and trend.peak_gain_pct >= m.arm_profit_pct
                and giveback >= m.max_giveback_pct
            ):
                return ExitReason.GIVEBACK

            # 5. Rolled over: it was climbing and is now falling hard. On a
            #    memecoin this is the top or the rug, and it is the moment
            #    worth reacting to rather than waiting out.
            if trend.gain_pct(price) >= m.reversal_min_gain_pct and trend.rolled_over(
                m.lookback_s, m.reversal_velocity_pct_per_min
            ):
                return ExitReason.REVERSAL

        # 6. Trailing stop on the runner, measured from its high-water mark.
        if pos.state is PositionState.RUNNER and pos.high_water_usd > 0:
            fall_pct = (1.0 - price / pos.high_water_usd) * 100.0
            if fall_pct >= ex.trailing_stop_pct:
                return ExitReason.TRAILING_STOP

        # 7. Stalled: the honest version of a time stop. Not "N seconds have
        #    passed" but "N seconds passed and the price did nothing in any of
        #    them". Measuring the price rather than the clock means a position
        #    that is still moving is never cut for being slow.
        if m.enabled and trend and pos.state is PositionState.OPEN:
            if trend.is_stalled(m.stall_window_s, m.stall_band_pct):
                return ExitReason.STALL

        # 8. Time stop as a backstop only, for when momentum is disabled or
        #    there were never enough samples to judge.
        if held >= ex.time_stop_s and pos.state is PositionState.OPEN:
            if abs(multiple - 1.0) * 100.0 <= ex.time_stop_flat_band_pct:
                return ExitReason.TIME_STOP

        return None

    def _next_ladder_step(self, pos: Position):
        ladder = self.cfg.exits.ladder
        if pos.ladder_steps_taken >= len(ladder):
            return None
        return ladder[pos.ladder_steps_taken]

    async def _take_ladder_step(
        self, pos: Position, price: float, sol_price_usd: float
    ) -> None:
        """Bank part of the position and let the rest run."""
        step = self._next_ladder_step(pos)
        if not step:
            return

        decimals = self._decimals.get(pos.mint, 6)
        sell_amount = pos.initial_token_amount * step.sell_fraction
        sell_amount = min(sell_amount, pos.token_amount)
        if sell_amount <= 0:
            return

        fill = await self.executor.sell(pos.mint, decimals, sell_amount, sol_price_usd)
        self.store.record_fill(fill, pos.id, self.executor.mode)
        if not fill.success:
            log.warning("ladder sell failed for %s: %s", pos.mint[:8], fill.error)
            return

        proceeds = fill.sol_amount * sol_price_usd
        pos.token_amount -= sell_amount
        pos.realised_usd += proceeds
        pos.fees_usd += fill.fee_usd
        pos.ladder_steps_taken += 1
        pos.state = PositionState.RUNNER
        self.store.update_position(pos)

        log.info(
            "LADDER %s  sold %.0f%% at %.2fx  banked $%.2f  (cost basis %s)",
            pos.mint[:8],
            step.sell_fraction * 100,
            price / pos.entry_price_usd if pos.entry_price_usd else 0,
            proceeds,
            "recovered" if pos.realised_usd >= pos.entry_usd else "partial",
        )

        if pos.token_amount <= 0:
            await self._finalise(pos, ExitReason.LADDER, price)

    async def _close(
        self, pos: Position, reason: ExitReason, sol_price_usd: float, price: float
    ) -> Optional[Trade]:
        decimals = self._decimals.get(pos.mint, 6)

        if pos.token_amount > 0:
            fill = await self.executor.sell(
                pos.mint, decimals, pos.token_amount, sol_price_usd
            )
            self.store.record_fill(fill, pos.id, self.executor.mode)
            if fill.success:
                pos.realised_usd += fill.sol_amount * sol_price_usd
                pos.fees_usd += fill.fee_usd
                pos.token_amount = 0.0
            else:
                # We cannot get out. Mark the position closed at zero rather
                # than leaving it open forever pretending to hold value: an
                # unsellable bag is a realised loss, and counting it any other
                # way is exactly the bias that makes published win rates lie.
                log.error(
                    "EXIT FAILED for %s (%s) - recording as total loss",
                    pos.mint[:8], fill.error,
                )
                pos.token_amount = 0.0
                reason = ExitReason.ERROR

        return await self._finalise(pos, reason, price)

    async def _finalise(
        self, pos: Position, reason: ExitReason, price: float
    ) -> Trade:
        pos.state = PositionState.CLOSED
        pos.closed_at = self.now()
        pos.exit_reason = reason
        self.store.update_position(pos)

        # Reclaim the rent. ~$0.21 a position, which is ~2% of every trade at
        # a $100 bankroll.
        if self.cfg.friction.reclaim_ata_rent:
            try:
                await self.executor.close_token_account(pos.mint)
            except Exception as exc:  # noqa: BLE001
                log.debug("ATA close failed for %s: %s", pos.mint[:8], exc)

        pnl = pos.realised_usd - pos.entry_usd - pos.fees_usd
        trade = Trade(
            mint=pos.mint,
            venue=pos.venue,
            mode=self.executor.mode,
            opened_at=pos.opened_at,
            closed_at=pos.closed_at,
            hold_s=pos.closed_at - pos.opened_at,
            entry_usd=pos.entry_usd,
            proceeds_usd=pos.realised_usd,
            fees_usd=pos.fees_usd,
            pnl_usd=pnl,
            r_multiple=pnl / pos.entry_usd if pos.entry_usd else 0.0,
            exit_reason=reason.value,
            size_multiplier=pos.size_multiplier,
            max_multiple_seen=self._peak_multiple.get(pos.mint, 1.0),
        )
        self.store.record_trade(trade)

        self.positions.pop(pos.mint, None)
        self._decimals.pop(pos.mint, None)
        self._peak_multiple.pop(pos.mint, None)
        self._trend.pop(pos.mint, None)

        log.info(
            "CLOSE %s  %s  PnL $%+.2f (%+.1f%%)  held %.0fs  peak %.2fx",
            pos.mint[:8],
            reason.value,
            pnl,
            trade.r_multiple * 100,
            trade.hold_s,
            trade.max_multiple_seen,
        )
        return trade

    async def close_all(self, sol_price_usd: float, reason: ExitReason = ExitReason.SHUTDOWN) -> List[Trade]:
        """Flatten everything. Used on shutdown and when a breaker trips."""
        out = []
        for mint in list(self.positions):
            pos = self.positions.get(mint)
            if not pos:
                continue
            decimals = self._decimals.get(mint, 6)
            price = await self.executor.price_usd(mint, decimals) or 0.0
            trade = await self._close(pos, reason, sol_price_usd, price)
            if trade:
                out.append(trade)
        return out
