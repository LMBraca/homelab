"""Tests for the friction model and the break-even maths.

These encode the central finding of the research: at small size the fixed
costs dominate, so a small take-profit target is a losing trade even when it
wins. If someone later "optimises" the model into agreeing that +10% is
profitable at $10, these fail.
"""

import pytest

from sniper.config import FrictionConfig
from sniper.friction import FrictionModel
from sniper.stats import wilson_interval


def model(**overrides) -> FrictionModel:
    cfg = FrictionConfig(
        sol_price_usd=104.0,
        base_fee_lamports=5000,
        compute_unit_limit=200_000,
        priority_fee_micro_lamports=100_000,
        jito_tip_lamports=0,
        ata_rent_lamports=2_039_280,
        reclaim_ata_rent=True,
        terminal_fee_bps=0,
        amm_take_bps=60,
        assumed_slippage_bps_entry=150,
        assumed_slippage_bps_exit=150,
    )
    for k, v in overrides.items():
        setattr(cfg, k, v)
    return FrictionModel(cfg)


class TestPriorityFee:
    def test_priority_fee_uses_the_requested_cu_limit(self):
        """Charged on the limit you request, not the CU you consume."""
        m = model(priority_fee_micro_lamports=1_000_000, compute_unit_limit=200_000)
        assert m.priority_fee_lamports == 200_000

    def test_priority_fee_rounds_up(self):
        m = model(priority_fee_micro_lamports=1, compute_unit_limit=1)
        assert m.priority_fee_lamports == 1


class TestFixedVersusProportional:
    def test_fixed_costs_dominate_at_small_size(self):
        """The structural disadvantage of a small account, in one assertion.

        The fixed component - tips, network fees, rent - is identical in
        dollars at any size, so as a share of the position it is 100x heavier
        on a $10 trade than a $1,000 one.
        """
        m = model(jito_tip_lamports=1_500_000)
        small_fixed_pct = m.round_trip(10.0).fixed_usd / 10.0
        large_fixed_pct = m.round_trip(1000.0).fixed_usd / 1000.0
        assert small_fixed_pct > large_fixed_pct * 50

    def test_total_friction_is_still_worse_at_small_size(self):
        m = model(jito_tip_lamports=1_500_000)
        assert m.round_trip(10.0).as_pct_of(10.0) > m.round_trip(1000.0).as_pct_of(1000.0)

    def test_tips_are_size_independent_in_absolute_terms(self):
        m = model(jito_tip_lamports=1_500_000)
        assert m.round_trip(10.0).jito_tip_usd == pytest.approx(
            m.round_trip(1000.0).jito_tip_usd
        )

    def test_reclaiming_rent_removes_it_from_the_cost(self):
        with_reclaim = model(reclaim_ata_rent=True).round_trip(10.0)
        without = model(reclaim_ata_rent=False).round_trip(10.0)
        assert without.total_usd > with_reclaim.total_usd
        # ~$0.21 of rent, which is ~2% of a $10 position.
        assert (without.total_usd - with_reclaim.total_usd) == pytest.approx(0.212, abs=0.01)


class TestBreakEven:
    def test_launch_snipe_friction_is_severe(self):
        """Scenario A from the brief: competitive tips, thin book, 1% terminal
        fee. Should land around a quarter of the position."""
        m = model(
            jito_tip_lamports=1_500_000,
            priority_fee_micro_lamports=1_000_000,
            terminal_fee_bps=100,
            amm_take_bps=100,
            assumed_slippage_bps_entry=800,
            assumed_slippage_bps_exit=800,
            reclaim_ata_rent=False,
        )
        pct = m.round_trip(10.0).as_pct_of(10.0)
        assert 22.0 < pct < 30.0

    def test_late_entry_friction_is_manageable(self):
        """Scenario B: no tip, real liquidity, self-built execution."""
        pct = model().round_trip(10.0).as_pct_of(10.0)
        assert 2.0 < pct < 7.0

    def test_breakeven_move_exceeds_friction(self):
        """You must earn back the friction on what is LEFT after paying it,
        so the required move is always larger than the friction percentage."""
        m = model()
        friction_pct = m.round_trip(10.0).as_pct_of(10.0)
        assert m.breakeven_move_pct(10.0) > friction_pct

    def test_friction_exceeding_the_position_is_impossible_not_merely_bad(self):
        m = model(jito_tip_lamports=20_000_000)
        assert m.breakeven_move_pct(1.0) == float("inf")


class TestBreakEvenWinRate:
    def test_small_target_demands_an_impossible_win_rate(self):
        """The core finding. A +20% target with a -45% stop needs a win rate
        no memecoin strategy sustains."""
        m = model(terminal_fee_bps=100, amm_take_bps=60,
                  assumed_slippage_bps_entry=150, assumed_slippage_bps_exit=150)
        wr = m.breakeven_win_rate(10.0, take_profit_pct=20.0, stop_loss_pct=45.0)
        assert wr is not None and wr > 70.0

    def test_large_target_is_achievable(self):
        """Same friction, same stop, 3x target - now a plausible win rate."""
        m = model(terminal_fee_bps=100)
        wr = m.breakeven_win_rate(10.0, take_profit_pct=200.0, stop_loss_pct=45.0)
        assert wr is not None and wr < 30.0

    def test_requirement_falls_monotonically_as_target_rises(self):
        m = model()
        rates = [
            m.breakeven_win_rate(10.0, tp, 45.0) for tp in (20, 50, 100, 200, 500)
        ]
        assert all(r is not None for r in rates)
        assert rates == sorted(rates, reverse=True)

    def test_target_below_friction_is_unwinnable_at_any_win_rate(self):
        """If the target does not clear its own costs, the WINNERS lose money.
        No win rate rescues that, so the model reports None rather than a
        number someone might try to hit."""
        m = model(jito_tip_lamports=2_000_000, terminal_fee_bps=100)
        assert m.breakeven_win_rate(5.0, take_profit_pct=3.0, stop_loss_pct=45.0) is None

    def test_the_ladder_target_is_reachable(self):
        """The shipped 2x ladder step must sit inside a plausible win rate
        band (25-40%), or the configured strategy contradicts its own maths."""
        m = model()
        wr = m.breakeven_win_rate(9.0, take_profit_pct=100.0, stop_loss_pct=45.0)
        assert wr is not None and wr < 40.0


class TestQuoteDoubleCounting:
    def test_explicit_costs_exclude_what_a_quote_already_contains(self):
        """A router quote is already net of AMM take and price impact.
        Charging them again would make paper trading pessimistic in a way
        that hides real edge - and the mirror of that bug flatters it."""
        m = model()
        explicit = m.explicit_leg_cost(10.0)
        assert explicit.amm_fee_usd == 0.0
        assert explicit.slippage_usd == 0.0
        assert explicit.base_fee_usd > 0

    def test_terminal_fee_survives_because_a_quote_cannot_see_it(self):
        m = model(terminal_fee_bps=100)
        assert m.explicit_leg_cost(10.0).terminal_fee_usd == pytest.approx(0.10)


class TestWilsonInterval:
    def test_interval_brackets_the_estimate(self):
        lo, hi = wilson_interval(60, 200)
        assert lo < 0.30 < hi

    def test_interval_at_200_trades_spans_profitable_and_not(self):
        """The stated reason Phase 2 needs 500 trades, not 200."""
        lo, hi = wilson_interval(60, 200)
        assert (hi - lo) > 0.10

    def test_more_trades_narrow_the_interval(self):
        lo200, hi200 = wilson_interval(60, 200)
        lo500, hi500 = wilson_interval(150, 500)
        assert (hi500 - lo500) < (hi200 - lo200)

    def test_stays_inside_zero_and_one_at_extremes(self):
        """Where the textbook normal approximation runs off the end."""
        lo, hi = wilson_interval(0, 10)
        assert lo >= 0.0 and hi <= 1.0
        lo, hi = wilson_interval(10, 10)
        assert lo >= 0.0 and hi <= 1.0

    def test_empty_sample_has_no_interval(self):
        assert wilson_interval(0, 0) is None
