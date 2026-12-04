"""Tests for exit logic and circuit breakers.

Driven by a scripted executor so a whole price path can be replayed
deterministically. These assert the behaviour the brief argued for: the
ladder banks the cost basis, the stops fire in the right precedence, and a
position that cannot be sold is recorded as a realised loss rather than
quietly left open.
"""

import asyncio
import tempfile
import time
from pathlib import Path

import pytest

from sniper.config import load_config
from sniper.execution import Executor
from sniper.models import ExitReason, Fill, PositionState
from sniper.positions import PositionManager
from sniper.risk import RiskManager
from sniper.store import Store

MINT = "So11111111111111111111111111111111111111112"
DECIMALS = 6


class ScriptedExecutor(Executor):
    """Replays a fixed price path. Fills are frictionless unless told otherwise."""

    mode = "paper"

    def __init__(self, prices, fee=0.0, sell_fails=False):
        self.prices = list(prices)
        self.fee = fee
        self.sell_fails = sell_fails
        self.sells = []
        self.closed_atas = []
        self._i = 0

    async def price_usd(self, mint, decimals):
        # prices[0] is the entry; each poll advances one step along the path.
        self._i += 1
        return self.prices[min(self._i, len(self.prices) - 1)]

    async def buy(self, mint, decimals, usd_amount, sol_price_usd):
        price = self.prices[0]
        tokens = (usd_amount / price) * (10 ** decimals)
        return Fill(mint, "buy", time.time(), usd_amount / sol_price_usd, tokens,
                    price, self.fee, 0, success=True)

    async def sell(self, mint, decimals, token_amount, sol_price_usd):
        if self.sell_fails:
            return Fill(mint, "sell", time.time(), 0.0, 0.0, 0.0, 0.0, 0,
                        success=False, error="no sell route")
        price = self.prices[min(self._i, len(self.prices) - 1)]
        usd = (token_amount / (10 ** decimals)) * price
        self.sells.append((token_amount, price, usd))
        return Fill(mint, "sell", time.time(), usd / sol_price_usd, token_amount,
                    price, self.fee, 0, success=True)

    async def close_token_account(self, mint):
        self.closed_atas.append(mint)
        return True


@pytest.fixture
def env():
    cfg = load_config()
    tmp = tempfile.TemporaryDirectory()
    store = Store(Path(tmp.name) / "t.db")
    yield cfg, store
    store.close()
    tmp.cleanup()


def run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


class FakeClock:
    """Advances by one poll interval each time it is read.

    Exit rules are time-dependent; replaying a price path in microseconds
    against the real clock would collapse every window to an instant and the
    time-based rules would never fire.
    """

    def __init__(self, step=3.0, start=1_000_000.0):
        self.t = start
        self.step = step

    def __call__(self):
        self.t += self.step
        return self.t


async def open_and_poll(cfg, store, prices, polls=1, clock=None, **kw):
    ex = ScriptedExecutor(prices, **kw)
    pm = PositionManager(cfg, store, ex, now=clock)
    await pm.open(MINT, "pumpfun", DECIMALS, 9.0, 104.0)
    trades = []
    for _ in range(polls):
        trades.extend(await pm.poll(104.0))
    return ex, pm, trades


class TestEntry:
    def test_open_records_a_position(self, env):
        cfg, store = env
        ex, pm, _ = run(open_and_poll(cfg, store, [0.001], polls=0))
        assert pm.open_count == 1
        assert pm.holds(MINT)

    def test_will_not_double_enter_the_same_mint(self, env):
        cfg, store = env

        async def go():
            ex = ScriptedExecutor([0.001])
            pm = PositionManager(cfg, store, ex)
            await pm.open(MINT, "pumpfun", DECIMALS, 9.0, 104.0)
            second = await pm.open(MINT, "pumpfun", DECIMALS, 9.0, 104.0)
            return pm, second

        pm, second = run(go())
        assert second is None
        assert pm.open_count == 1


class TestHardStop:
    def test_stop_fires_below_threshold(self, env):
        cfg, store = env
        # -40% against a 35% stop.
        _, pm, trades = run(open_and_poll(cfg, store, [0.001, 0.0006]))
        assert len(trades) == 1
        assert trades[0].exit_reason == ExitReason.HARD_STOP.value
        assert trades[0].pnl_usd < 0
        assert pm.open_count == 0

    def test_stop_does_not_fire_above_threshold(self, env):
        cfg, store = env
        _, pm, trades = run(open_and_poll(cfg, store, [0.001, 0.00085]))
        assert trades == []
        assert pm.open_count == 1

    def test_max_hold_outranks_the_ladder(self, env):
        """Exit precedence is real: a position past its maximum hold is
        flattened outright, not partially laddered, even at a 2x."""
        cfg, store = env
        original = cfg.exits.max_hold_s
        cfg.exits.max_hold_s = 0
        try:
            _, pm, trades = run(open_and_poll(cfg, store, [0.001, 0.002]))
            assert len(trades) == 1
            assert trades[0].exit_reason == ExitReason.MAX_HOLD.value
            assert pm.open_count == 0
        finally:
            cfg.exits.max_hold_s = original


class TestLadder:
    def test_two_x_banks_half_the_position(self, env):
        cfg, store = env
        ex, pm, trades = run(open_and_poll(cfg, store, [0.001, 0.002]))
        assert trades == []                      # still holding the runner
        assert len(ex.sells) == 1
        pos = pm.positions[MINT]
        assert pos.state is PositionState.RUNNER
        assert pos.ladder_steps_taken == 1
        assert pos.remaining_fraction == pytest.approx(0.5)

    def test_ladder_recovers_the_cost_basis(self, env):
        """Selling half at 2x returns the original stake. That is the whole
        point of the step - what runs afterwards is free."""
        cfg, store = env
        _, pm, _ = run(open_and_poll(cfg, store, [0.001, 0.002]))
        assert pm.positions[MINT].realised_usd == pytest.approx(9.0, rel=0.02)

    def test_ladder_does_not_fire_below_the_multiple(self, env):
        cfg, store = env
        ex, pm, _ = run(open_and_poll(cfg, store, [0.001, 0.0019]))
        assert ex.sells == []
        assert pm.positions[MINT].state is PositionState.OPEN


class TestTrailingStop:
    def test_runner_trails_from_the_high_water_mark(self, env):
        cfg, store = env
        # 2x fires the ladder, 4x sets the peak, then -30% off that peak.
        _, pm, trades = run(
            open_and_poll(cfg, store, [0.001, 0.002, 0.004, 0.0027], polls=3)
        )
        assert len(trades) == 1
        assert trades[0].exit_reason == ExitReason.TRAILING_STOP.value
        assert trades[0].pnl_usd > 0          # banked at 2x plus the runner
        assert trades[0].max_multiple_seen >= 3.9

    def test_trailing_stop_does_not_apply_before_the_ladder(self, env):
        """An OPEN position uses the hard stop; only a RUNNER trails."""
        cfg, store = env
        _, pm, trades = run(open_and_poll(cfg, store, [0.001, 0.0012, 0.00095], polls=2))
        assert trades == []
        assert pm.positions[MINT].state is PositionState.OPEN


class TestTimeStop:
    def test_flat_position_is_cut_after_the_window(self, env):
        """Tokens that pump then flatline rarely re-pump."""
        cfg, store = env
        cfg.exits.time_stop_s = 0
        _, _, trades = run(open_and_poll(cfg, store, [0.001, 0.001]))
        assert trades[0].exit_reason == ExitReason.TIME_STOP.value

    def test_moving_position_is_left_alone(self, env):
        cfg, store = env
        cfg.exits.time_stop_s = 0
        _, pm, trades = run(open_and_poll(cfg, store, [0.001, 0.0013]))
        assert trades == []
        assert pm.open_count == 1


class TestUnsellablePosition:
    def test_failed_exit_is_booked_as_a_realised_loss(self, env):
        """An unsellable bag is a loss. Counting it any other way is exactly
        the bias that makes published memecoin win rates lie."""
        cfg, store = env
        _, pm, trades = run(
            open_and_poll(cfg, store, [0.001, 0.0005], sell_fails=True)
        )
        assert len(trades) == 1
        assert trades[0].exit_reason == ExitReason.ERROR.value
        assert trades[0].proceeds_usd == 0.0
        assert trades[0].r_multiple == pytest.approx(-1.0)
        assert pm.open_count == 0


class TestRentReclaim:
    def test_token_account_is_closed_on_exit(self, env):
        cfg, store = env
        ex, _, _ = run(open_and_poll(cfg, store, [0.001, 0.0005]))
        assert MINT in ex.closed_atas


class TestPersistence:
    def test_open_positions_survive_a_restart(self, env):
        """A crash must not orphan a position - the tokens are real and still
        need managing."""
        cfg, store = env
        run(open_and_poll(cfg, store, [0.001], polls=0))
        revived = PositionManager(cfg, store, ScriptedExecutor([0.001]))
        assert revived.restore() == 1
        assert revived.holds(MINT)

    def test_closed_trade_is_recorded(self, env):
        cfg, store = env
        run(open_and_poll(cfg, store, [0.001, 0.0005]))
        assert len(store.trades("paper")) == 1


class TestRiskManager:
    def test_sizing_is_a_fraction_of_the_current_bankroll(self, env):
        cfg, store = env
        rm = RiskManager(cfg, store, "paper")
        assert rm.position_size_usd() == pytest.approx(9.0)

    def test_soft_flags_shrink_the_size(self, env):
        cfg, store = env
        rm = RiskManager(cfg, store, "paper")
        assert rm.position_size_usd(0.5) == pytest.approx(4.5)

    def test_size_below_the_floor_returns_none(self, env):
        cfg, store = env
        rm = RiskManager(cfg, store, "paper")
        assert rm.position_size_usd(0.1) is None

    def test_losses_shrink_position_size(self, env):
        """Fixed-fractional off the current bankroll, so there is no path to
        a martingale."""
        cfg, store = env
        rm = RiskManager(cfg, store, "paper")
        before = rm.position_size_usd()
        run(open_and_poll(cfg, store, [0.001, 0.0005]))
        assert rm.position_size_usd() < before

    def test_concurrency_cap_is_enforced(self, env):
        cfg, store = env
        rm = RiskManager(cfg, store, "paper")
        assert rm.can_open(cfg.capital.max_concurrent_positions - 1)
        assert not rm.can_open(cfg.capital.max_concurrent_positions)

    def test_loss_streak_trips_the_breaker(self, env):
        cfg, store = env
        rm = RiskManager(cfg, store, "paper")
        for _ in range(cfg.risk.consecutive_loss_halt):
            run(open_and_poll(cfg, store, [0.001, 0.0005]))
        assert rm.check_halt().halted

    def test_halt_survives_a_restart(self, env):
        """A restart must not silently resume a strategy that just blew up."""
        cfg, store = env
        store.record_halt("paper", "loss_streak", "5 in a row")
        assert RiskManager(cfg, store, "paper").check_halt().halted

    def test_clearing_a_halt_is_explicit(self, env):
        cfg, store = env
        store.record_halt("paper", "loss_streak", "5 in a row")
        rm = RiskManager(cfg, store, "paper")
        assert rm.clear() == 1
        assert not rm.check_halt().halted


class TestRecheckScheduling:
    def test_a_rejected_launch_stays_queued_for_another_look(self, env):
        """The queue is what makes retries possible at all."""
        import time as _t
        from sniper.models import Launch

        cfg, store = env
        store.record_launch(Launch("mintA", "pumpfun", "sig", 1, _t.time() - 300))
        assert len(store.due_launches(120, 1800, 6, recheck_gap_s=0)) == 1
        store.update_launch("mintA", bump_evaluations=True)
        # Still pending: nothing marked it evaluated.
        assert len(store.due_launches(120, 1800, 6, recheck_gap_s=0)) == 1

    def test_recheck_gap_spaces_retries_out(self, env):
        """Without a gap the retry budget burns in the first minute, over a
        window where the answer cannot have changed."""
        import time as _t
        from sniper.models import Launch

        cfg, store = env
        store.record_launch(Launch("mintB", "pumpfun", "sig", 1, _t.time() - 300))
        store.update_launch("mintB", bump_evaluations=True)
        assert store.due_launches(120, 1800, 6, recheck_gap_s=240) == []
        assert len(store.due_launches(120, 1800, 6, recheck_gap_s=0)) == 1

    def test_retry_budget_is_finite(self, env):
        import time as _t
        from sniper.models import Launch

        cfg, store = env
        store.record_launch(Launch("mintC", "pumpfun", "sig", 1, _t.time() - 300))
        for _ in range(6):
            store.update_launch("mintC", bump_evaluations=True)
        assert store.due_launches(120, 1800, 6, recheck_gap_s=0) == []

    def test_marking_evaluated_removes_it_for_good(self, env):
        import time as _t
        from sniper.models import Launch

        cfg, store = env
        store.record_launch(Launch("mintD", "pumpfun", "sig", 1, _t.time() - 300))
        store.update_launch("mintD", status="evaluated")
        assert store.due_launches(120, 1800, 6, recheck_gap_s=0) == []


class TestTimeStopCalibration:
    """The time stop must not end trades before the ladder can ever fire.

    Observed in production: four of four exits were time_stop at +/- a few
    cents, because a 90s window against a 2x target cuts every position while
    it is still flat. The rule fires ONLY when price has not moved, so a short
    window guarantees a portfolio of flat outcomes.
    """

    def test_shipped_window_leaves_room_to_develop(self, env):
        cfg, _ = env
        assert cfg.exits.time_stop_s >= 300, (
            "a time stop this short ends trades before a 2x can form"
        )
        assert cfg.exits.time_stop_s < cfg.exits.max_hold_s

    def test_a_flat_position_is_still_cut_eventually(self, env):
        cfg, store = env
        original = cfg.exits.time_stop_s
        cfg.exits.time_stop_s = 0
        try:
            _, _, trades = run(open_and_poll(cfg, store, [0.001, 0.001]))
            assert trades[0].exit_reason == ExitReason.TIME_STOP.value
        finally:
            cfg.exits.time_stop_s = original

    def test_a_position_that_moves_survives_the_window(self, env):
        """+13% is inside no flat band worth the name - that token was the one
        real mover in the live sample and it got cut anyway."""
        cfg, store = env
        original = cfg.exits.time_stop_s
        cfg.exits.time_stop_s = 0
        try:
            _, pm, trades = run(open_and_poll(cfg, store, [0.001, 0.00113]))
            assert trades == []
            assert pm.open_count == 1
        finally:
            cfg.exits.time_stop_s = original

    def test_runner_is_never_time_stopped(self, env):
        """Once the ladder has banked the cost basis, the trailing stop owns
        the exit. A runner sitting still is a free option, not a dead trade,
        so the flat-band rule must not apply to it.

        Asserted on the predicate rather than a price path, because after a 2x
        ladder step "flat against entry" is also "down 50% from peak" - the
        trailing stop would fire first and hide what is being tested.
        """
        import time as _t

        from sniper.models import Position

        cfg, store = env
        original = cfg.exits.time_stop_s
        cfg.exits.time_stop_s = 0
        try:
            pm = PositionManager(cfg, store, ScriptedExecutor([0.001]))
            runner = Position(
                # Past the flat-band window but inside max_hold, so the test
                # isolates the time stop instead of tripping max_hold first.
                mint=MINT, venue="pumpfun", opened_at=_t.time() - 700,
                entry_price_usd=0.001, entry_sol=0.09, entry_usd=9.0,
                token_amount=1e6, initial_token_amount=2e6,
                state=PositionState.RUNNER, high_water_usd=0.001,
                ladder_steps_taken=1,
            )
            # Flat, well past the window, and no drawdown from the peak.
            assert pm._exit_reason(runner, 0.001, 1.0) is not ExitReason.TIME_STOP

            # The same position while still OPEN is cut, which is the contrast.
            runner.state = PositionState.OPEN
            runner.ladder_steps_taken = 0
            assert pm._exit_reason(runner, 0.001, 1.0) is ExitReason.TIME_STOP
        finally:
            cfg.exits.time_stop_s = original


class TestMomentumExits:
    """End-to-end exits driven by price behaviour instead of a clock.

    The strategy's whole purpose is to catch a token that shoots up and leave
    before the decline. These replay the shapes that actually happen.
    """

    def _path(self, cfg, store, prices):
        # One poll per price, on a clock that advances a poll interval each
        # read, so the trend windows span realistic durations.
        return run(open_and_poll(
            cfg, store, prices, polls=len(prices) - 1, clock=FakeClock(step=3.0)
        ))

    def test_pump_then_dump_exits_on_giveback(self, env):
        """+95% then collapse. The old rules held this all the way to -35%
        because the ladder needs 2x and the trailing stop only applied after
        it. Now the gain is protected on the way down."""
        cfg, store = env
        climb = [1.0 + i * 0.05 for i in range(20)]
        fall = [1.95 - i * 0.06 for i in range(1, 16)]
        _, pm, trades = self._path(cfg, store, [0.001 * p for p in climb + fall])
        assert len(trades) == 1
        assert trades[0].exit_reason in (
            ExitReason.GIVEBACK.value, ExitReason.REVERSAL.value
        )
        assert trades[0].pnl_usd > 0, "should have banked part of the run"

    def test_a_steady_climber_is_left_alone(self, env):
        """The failure mode being avoided: cutting a winner because a timer
        expired."""
        cfg, store = env
        _, pm, trades = self._path(
            cfg, store, [0.001 * (1.0 + i * 0.03) for i in range(40)]
        )
        assert trades == []
        assert pm.open_count == 1

    def test_a_dead_price_is_cut_on_stall_not_on_the_clock(self, env):
        cfg, store = env
        flat = [0.001, 0.001005, 0.000998, 0.001002] * 40
        _, _, trades = self._path(cfg, store, flat)
        assert len(trades) == 1
        assert trades[0].exit_reason == ExitReason.STALL.value

    def test_small_gain_is_not_protected_below_the_arm_threshold(self, env):
        """Giveback only arms once there is a gain worth protecting, or every
        wiggle above entry would trigger an exit."""
        cfg, store = env
        path = [0.001, 0.00105, 0.00102, 0.00104, 0.00103, 0.00105]
        _, pm, trades = self._path(cfg, store, path)
        assert trades == []

    def test_hard_stop_still_outranks_momentum(self, env):
        cfg, store = env
        _, _, trades = self._path(cfg, store, [0.001, 0.0009, 0.0005])
        assert trades[0].exit_reason == ExitReason.HARD_STOP.value

    def test_momentum_can_be_disabled(self, env):
        """With momentum off the old clock-based behaviour is still there as
        a backstop, so the change is reversible in config alone."""
        cfg, store = env
        cfg.exits.momentum.enabled = False
        original = cfg.exits.time_stop_s
        cfg.exits.time_stop_s = 0
        try:
            _, _, trades = run(open_and_poll(cfg, store, [0.001, 0.001]))
            assert trades[0].exit_reason == ExitReason.TIME_STOP.value
        finally:
            cfg.exits.momentum.enabled = True
            cfg.exits.time_stop_s = original
