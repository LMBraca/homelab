"""Tests for price-trend analysis and the momentum exits.

The strategy's stated purpose is to catch a token that shoots up and get out
before the decline. That means two things must be true, and neither was before
these rules existed:

  * a gain that has already happened cannot be fully handed back
  * a roll-over is reacted to, not waited out on a timer
"""

import pytest

from sniper.trend import Trend


def feed(entry, path, step=3.0, t0=1000.0):
    """Replay a price path at a fixed poll interval."""
    tr = Trend(entry_price=entry)
    for i, p in enumerate(path):
        tr.observe(t0 + i * step, p)
    return tr


class TestLevels:
    def test_gain_is_measured_against_entry(self):
        tr = feed(1.0, [1.0, 1.5])
        assert tr.gain_pct() == pytest.approx(50.0)

    def test_peak_gain_remembers_the_high(self):
        tr = feed(1.0, [1.0, 1.8, 1.2])
        assert tr.peak_gain_pct == pytest.approx(80.0)
        assert tr.gain_pct() == pytest.approx(20.0)

    def test_giveback_is_a_share_of_the_gain_not_the_price(self):
        """Ran +80%, now +40% - half the move surrendered, regardless of how
        far the price itself fell."""
        tr = feed(1.0, [1.0, 1.8, 1.4])
        assert tr.giveback_pct() == pytest.approx(50.0, abs=0.5)

    def test_no_giveback_when_never_in_profit(self):
        tr = feed(1.0, [1.0, 0.9, 0.8])
        assert tr.giveback_pct() is None

    def test_giveback_is_zero_at_a_new_high(self):
        tr = feed(1.0, [1.0, 1.3, 1.9])
        assert tr.giveback_pct() == pytest.approx(0.0)


class TestVelocity:
    def test_rising_series_has_positive_velocity(self):
        tr = feed(1.0, [1.0, 1.1, 1.2, 1.3, 1.4])
        assert tr.velocity_pct_per_min(60) > 0

    def test_falling_series_has_negative_velocity(self):
        tr = feed(1.0, [1.4, 1.3, 1.2, 1.1, 1.0])
        assert tr.velocity_pct_per_min(60) < 0

    def test_flat_series_is_near_zero(self):
        tr = feed(1.0, [1.0] * 10)
        assert abs(tr.velocity_pct_per_min(60)) < 1e-6

    def test_too_few_samples_gives_no_answer(self):
        """Refusing to guess matters: this number decides whether to sell."""
        assert feed(1.0, [1.0, 1.1]).velocity_pct_per_min(60) is None

    def test_a_single_bad_quote_does_not_invent_a_trend(self):
        """Least-squares over the window, not first-to-last - one outlier at
        the edge would otherwise fabricate a crash."""
        clean = feed(1.0, [1.0] * 10)
        spiked = feed(1.0, [1.0] * 9 + [0.85])
        assert abs(spiked.velocity_pct_per_min(60)) < 40
        assert clean.velocity_pct_per_min(60) == pytest.approx(0.0, abs=1e-6)


class TestStall:
    def test_a_dead_price_is_stalled(self):
        tr = feed(1.0, [1.0, 1.005, 0.998, 1.002, 1.0] * 25)
        assert tr.is_stalled(seconds=300, band_pct=4.0) is True

    def test_a_moving_price_is_not_stalled(self):
        tr = feed(1.0, [1.0 + i * 0.01 for i in range(120)])
        assert tr.is_stalled(seconds=300, band_pct=4.0) is False

    def test_not_stalled_before_the_window_is_covered(self):
        """A position is never called dead on two samples."""
        tr = feed(1.0, [1.0, 1.0, 1.0])
        assert tr.is_stalled(seconds=300, band_pct=4.0) is False

    def test_stall_ignores_direction_only_magnitude(self):
        tr = feed(1.0, [1.0, 0.99, 1.01] * 50)
        assert tr.is_stalled(seconds=300, band_pct=4.0) is True


class TestRollover:
    def test_climb_then_collapse_is_a_rollover(self):
        """The pump-and-dump shape this bot exists to catch: 60s of climb,
        then 45s of collapse, at a 3s poll interval."""
        climb = [1.0 + i * 0.05 for i in range(20)]
        fall = [1.95 - i * 0.06 for i in range(1, 16)]
        tr = feed(1.0, climb + fall)
        assert tr.rolled_over(seconds=45, velocity_threshold_pct_per_min=-15.0) is True

    def test_a_window_spanning_both_legs_is_blind(self):
        """Documents why lookback_s is short, so nobody lengthens it as a
        smoothing knob: a window covering the climb AND the fall averages them
        out and reports no trend."""
        climb = [1.0 + i * 0.05 for i in range(20)]
        fall = [1.95 - i * 0.06 for i in range(1, 16)]
        tr = feed(1.0, climb + fall)
        assert tr.velocity_pct_per_min(45) < -50    # sees the collapse
        assert tr.velocity_pct_per_min(120) > -15   # blind to it
        # The giveback rule is the backstop for exactly this case.
        assert tr.giveback_pct() > 45.0

    def test_a_steady_climb_is_not_a_rollover(self):
        tr = feed(1.0, [1.0 + i * 0.05 for i in range(20)])
        assert tr.rolled_over(seconds=45, velocity_threshold_pct_per_min=-15.0) is False

    def test_a_token_that_only_ever_fell_is_not_a_rollover(self):
        """Never ran, so there is no top to catch - the hard stop owns this."""
        tr = feed(1.0, [1.0 - i * 0.01 for i in range(20)])
        assert tr.rolled_over(seconds=45, velocity_threshold_pct_per_min=-15.0) is False

    def test_a_mild_drift_down_is_not_a_rollover(self):
        tr = feed(1.0, [1.3 - i * 0.0005 for i in range(20)])
        assert tr.rolled_over(seconds=45, velocity_threshold_pct_per_min=-15.0) is False


class TestRestartBehaviour:
    def test_peak_survives_a_restart(self):
        """Sample history is lost on restart; the high-water mark is not, so
        giveback protection re-arms rather than starting from zero."""
        tr = Trend(entry_price=1.0, peak_price=1.8)
        tr.observe(1000.0, 1.4)
        assert tr.peak_gain_pct == pytest.approx(80.0)
        assert tr.giveback_pct() == pytest.approx(50.0, abs=0.5)
