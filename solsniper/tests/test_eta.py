"""Tests for the projected time-to-funding.

Regression under test: the ETA multiplied a per-LAUNCH rate by a per-EVALUATION
rate. Since a launch is re-evaluated up to six times as it matures, the
per-evaluation pass rate falls steadily as retries accumulate - for no reason
connected to the strategy - so the ETA climbed monotonically over a run.

Observed live: 551 hours reported against 173 hours measured directly, an
inflation of exactly the 3.2x evaluations-per-launch ratio.
"""

import tempfile
import time
from pathlib import Path

import pytest

from sniper.config import load_config
from sniper.store import Store
from sniper.web import _eta


@pytest.fixture
def store():
    tmp = tempfile.TemporaryDirectory()
    s = Store(Path(tmp.name) / "t.db")
    yield s
    s.close()
    tmp.cleanup()


def seed(store, launches, evaluations, passed, hours):
    """Write a history with a given evaluations-per-launch ratio."""
    from sniper.models import Launch

    now = time.time()
    for i in range(launches):
        # Spread detections evenly across the observed window.
        at = now - hours * 3600 * (1 - i / max(launches - 1, 1))
        store.record_launch(Launch("m%d" % i, "pumpfun", "s", 1, at))
    for i in range(evaluations):
        verdict = "pass" if i < passed else "reject"
        store.conn.execute(
            "INSERT INTO evaluations (mint, evaluated_at, verdict, size_mult, summary) "
            "VALUES (?,?,?,?,?)",
            ("m%d" % (i % max(launches, 1)), now, verdict, 1.0, verdict),
        )
    store.conn.commit()


def eta_for(store, cfg, launches, evaluations, passed, hours, closed=0):
    seed(store, launches, evaluations, passed, hours)
    return _eta(store.conn, cfg, launches, evaluations, passed, closed)


class TestRetriesDoNotInflateTheEstimate:
    def test_estimate_is_unchanged_by_the_number_of_looks(self, store):
        """The regression, stated directly: evaluating the same launches more
        times must not change how long the run is projected to take."""
        cfg = load_config()
        a = eta_for(store, cfg, launches=250, evaluations=250, passed=5, hours=1.73)

        tmp = tempfile.TemporaryDirectory()
        s2 = Store(Path(tmp.name) / "b.db")
        try:
            b = eta_for(s2, cfg, launches=250, evaluations=800, passed=5, hours=1.73)
            assert a["hours_to_phase2"] == pytest.approx(b["hours_to_phase2"], rel=0.01)
        finally:
            s2.close()
            tmp.cleanup()

    def test_pass_rate_is_reported_per_launch(self, store):
        cfg = load_config()
        e = eta_for(store, cfg, launches=250, evaluations=800, passed=5, hours=1.73)
        assert e["pass_rate"] == pytest.approx(5 / 250)
        assert e["evals_per_launch"] == pytest.approx(800 / 250)

    def test_projection_matches_a_direct_measurement(self, store):
        """5 passes in 1.73h is 2.89/hour; 496 more trades is about 7 days."""
        cfg = load_config()
        e = eta_for(store, cfg, launches=250, evaluations=800, passed=5,
                    hours=1.73, closed=4)
        assert e["passes_per_hour"] == pytest.approx(5 / 1.73, rel=0.01)
        assert e["hours_to_phase2"] / 24 == pytest.approx(7.2, abs=0.5)


class TestHonestUncertainty:
    def test_a_small_sample_produces_a_wide_range(self, store):
        """Five passes cannot support a point estimate, and the payload must
        say so rather than implying precision."""
        cfg = load_config()
        e = eta_for(store, cfg, launches=250, evaluations=800, passed=5, hours=1.73)
        lo, hi, mid = (
            e["hours_to_phase2_low"], e["hours_to_phase2_high"], e["hours_to_phase2"]
        )
        assert lo < mid < hi
        assert hi / lo > 3, "range should be visibly wide at n=5"

    def test_the_range_narrows_as_passes_accumulate(self, store):
        cfg = load_config()
        small = eta_for(store, cfg, 250, 800, 5, 1.73)

        tmp = tempfile.TemporaryDirectory()
        s2 = Store(Path(tmp.name) / "b.db")
        try:
            big = eta_for(s2, cfg, 5000, 16000, 100, 34.6)
            small_span = small["hours_to_phase2_high"] / small["hours_to_phase2_low"]
            big_span = big["hours_to_phase2_high"] / big["hours_to_phase2_low"]
            assert big_span < small_span
        finally:
            s2.close()
            tmp.cleanup()


class TestMissingData:
    def test_no_passes_yet_says_so(self, store):
        cfg = load_config()
        e = eta_for(store, cfg, launches=250, evaluations=800, passed=0, hours=1.73)
        assert e["hours_to_phase2"] is None
        assert "no passing tokens" in e["blocked_by"]

    def test_too_few_launches_says_so(self, store):
        cfg = load_config()
        e = eta_for(store, cfg, launches=10, evaluations=10, passed=1, hours=0.5)
        assert e["pass_rate"] is None
        assert "50+" in e["blocked_by"]

    def test_target_already_met_is_zero_not_none(self, store):
        cfg = load_config()
        e = eta_for(store, cfg, launches=250, evaluations=800, passed=5,
                    hours=1.73, closed=500)
        assert e["need_trades"] == 0
        assert e["hours_to_phase2"] == 0.0
