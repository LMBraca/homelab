"""Tests for outcome tracking - the label half of a training example.

A snapshot says what a token looked like when we judged it. Without a record
of what it did NEXT, two things are impossible: knowing whether the gates are
too strict, and training anything at all. These tests focus on the properties
that would silently corrupt a dataset if they broke.
"""

import asyncio
import tempfile
import time
from pathlib import Path

import pytest

from sniper.outcomes import (
    OutcomeTracker,
    build_dataset,
    calibration_report,
    summarise,
)
from sniper.store import Store

CHECKPOINTS = [300.0, 900.0, 1800.0]


class FakeJup:
    """Returns a scripted price path, per mint."""

    def __init__(self, paths):
        self.paths = {k: list(v) for k, v in paths.items()}
        self.calls = 0

    async def token_price_usd(self, mint, decimals):
        self.calls += 1
        path = self.paths.get(mint)
        if not path:
            return None
        return path.pop(0)


@pytest.fixture
def store():
    tmp = tempfile.TemporaryDirectory()
    s = Store(Path(tmp.name) / "t.db")
    yield s
    s.close()
    tmp.cleanup()


def run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def track_and_sample(store, mint, verdict, ref, path, gate=None):
    jup = FakeJup({mint: path})
    tr = OutcomeTracker(store, jup, CHECKPOINTS)
    # Backdate the evaluation so every checkpoint is already due.
    tr.track(mint, verdict, gate, ref, 6, time.time() - 10_000)
    for _ in range(len(CHECKPOINTS)):
        run(tr.tick())
    return tr


class TestScheduling:
    def test_a_token_is_followed_once_only(self, store):
        """The first opinion owns the label. A re-evaluation must not
        re-baseline the reference price, or the outcome silently changes
        meaning."""
        tr = OutcomeTracker(store, FakeJup({"m": [1.0]}), CHECKPOINTS)
        assert tr.track("m", "reject", "liquidity", 1.0, 6, time.time()) is True
        assert tr.track("m", "pass", None, 5.0, 6, time.time()) is False
        assert store.tracking_stats()["tracked"] == 1

    def test_a_token_with_no_price_is_not_followed(self, store):
        """Rejected on a live mint authority: permanently dead, and
        re-pricing it would spend quotes to learn nothing."""
        tr = OutcomeTracker(store, FakeJup({}), CHECKPOINTS)
        assert tr.track("m", "reject", "mint_authority", 0.0, 6, time.time()) is False

    def test_samples_are_not_due_before_the_first_checkpoint(self, store):
        tr = OutcomeTracker(store, FakeJup({"m": [1.0]}), CHECKPOINTS)
        tr.track("m", "pass", None, 1.0, 6, time.time())
        assert store.due_observations() == []

    def test_tracking_finishes_after_the_last_checkpoint(self, store):
        track_and_sample(store, "m", "pass", 1.0, [1.0, 1.0, 1.0])
        stats = store.tracking_stats()
        assert stats["observations"] == 3
        assert stats["complete"] == 1


class TestLabels:
    def test_a_pump_is_recorded_as_a_peak(self, store):
        track_and_sample(store, "m", "reject", 1.0, [1.5, 2.4, 1.1], gate="liquidity")
        s = summarise(store)[0]
        assert s.max_gain_pct == pytest.approx(140.0)
        assert s.final_gain_pct == pytest.approx(10.0)
        assert s.doubled is True

    def test_a_dead_route_is_recorded_as_a_rug(self, store):
        """None from the router means there is no way out - the position
        could not have been exited at any price."""
        track_and_sample(store, "m", "pass", 1.0, [1.2, None, None])
        s = summarise(store)[0]
        assert s.rugged is True
        assert s.min_gain_pct == pytest.approx(-100.0)

    def test_a_flat_token_is_neither(self, store):
        track_and_sample(store, "m", "pass", 1.0, [1.01, 0.99, 1.0])
        s = summarise(store)[0]
        assert s.rugged is False
        assert s.doubled is False

    def test_peak_timing_is_kept(self, store):
        track_and_sample(store, "m", "pass", 1.0, [1.1, 3.0, 1.2])
        s = summarise(store)[0]
        assert s.time_to_peak_s is not None


class TestCalibration:
    def test_it_separates_passes_from_rejects(self, store):
        track_and_sample(store, "good", "pass", 1.0, [1.5, 2.2, 1.8])
        track_and_sample(store, "bad", "reject", 1.0, [0.9, None, None],
                         gate="liquidity")
        rep = calibration_report(store)
        assert rep["tracked"] == 2
        assert rep["passed"]["n"] == 1
        assert rep["rejected"]["n"] == 1
        assert rep["rejected"]["rugged_pct"] == pytest.approx(100.0)

    def test_it_attributes_outcomes_to_the_gate_that_rejected(self, store):
        """The whole point: which gate is throwing away winners?"""
        track_and_sample(store, "a", "reject", 1.0, [2.5, 3.0, 2.0], gate="liquidity")
        track_and_sample(store, "b", "reject", 1.0, [0.5, None, None], gate="top_holder")
        by_gate = calibration_report(store)["by_reject_gate"]
        assert by_gate["liquidity"]["hit_rates"]["+100%"] == pytest.approx(100.0)
        assert by_gate["top_holder"]["hit_rates"]["+100%"] == pytest.approx(0.0)
        assert by_gate["top_holder"]["rugged_pct"] == pytest.approx(100.0)

    def test_empty_store_reports_nothing_rather_than_failing(self, store):
        assert calibration_report(store)["tracked"] == 0


class TestDataset:
    def _snapshot(self, store, mint, verdict="pass"):
        from sniper.models import (
            BundleStats,
            DeployerFacts,
            HolderStats,
            LaunchSnapshot,
            MarketFacts,
            MintFacts,
        )

        snap = LaunchSnapshot(
            mint=mint, venue="pumpfun", captured_at=time.time(), age_s=180.0,
            mint_facts=MintFacts(mint, "TokenkegQ", 6, 10 ** 15, None, None, True),
            market=MarketFacts(50000.0, 0.001, 120, True, 97.0, True),
            holders=HolderStats(200, 6.0, 24.0, available=True),
            bundle=BundleStats(5, 12.0, 4.0, analysed=True),
            deployer=DeployerFacts("dep", funded_within_h=100.0, prior_launches=8),
        )
        store.record_snapshot(snap)
        store.conn.execute(
            "INSERT INTO evaluations (mint, evaluated_at, verdict, size_mult, summary) "
            "VALUES (?,?,?,?,?)",
            (mint, time.time(), verdict, 1.0, verdict.upper()),
        )
        store.conn.commit()

    def test_features_are_joined_to_labels(self, store):
        self._snapshot(store, "m")
        track_and_sample(store, "m", "pass", 0.001, [0.0015, 0.0025, 0.0012])
        rows = build_dataset(store)
        assert len(rows) == 1
        r = rows[0]
        assert r["top10_share_pct"] == 24.0                 # a feature
        assert r["max_gain_pct"] == pytest.approx(150.0)    # the label
        assert r["rugged"] == 0

    def test_a_snapshot_without_an_outcome_is_not_an_example(self, store):
        """Half an example is not a training row."""
        self._snapshot(store, "m")
        assert build_dataset(store) == []

    def test_rows_are_ordered_by_time(self, store):
        """Walk-forward evaluation depends on this ordering; a random split
        on time-series data leaks the future into training."""
        for mint in ("a", "b", "c"):
            self._snapshot(store, mint)
            track_and_sample(store, mint, "pass", 1.0, [1.1, 1.2, 1.3])
            time.sleep(0.01)
        rows = build_dataset(store)
        assert [r["eval_at"] for r in rows] == sorted(r["eval_at"] for r in rows)

    def test_csv_has_a_stable_header(self, store):
        from sniper.outcomes import FEATURE_COLUMNS, dataset_csv

        self._snapshot(store, "m")
        track_and_sample(store, "m", "pass", 1.0, [1.1, 1.2, 1.3])
        assert dataset_csv(store).splitlines()[0] == ",".join(FEATURE_COLUMNS)


class TestResilience:
    def test_a_router_failure_does_not_stall_the_schedule(self, store):
        """Tracking is best-effort: a lost sample costs one row, a stuck
        scheduler costs the whole dataset."""

        class Broken:
            async def token_price_usd(self, mint, decimals):
                raise RuntimeError("router down")

        tr = OutcomeTracker(store, Broken(), CHECKPOINTS)
        tr.track("m", "pass", None, 1.0, 6, time.time() - 10_000)
        for _ in range(len(CHECKPOINTS)):
            run(tr.tick())
        assert store.tracking_stats()["complete"] == 1
        assert tr.failed == len(CHECKPOINTS)
