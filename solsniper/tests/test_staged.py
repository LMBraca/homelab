"""Tests for the staged evaluation pipeline.

The pipeline exists to cut RPC cost, so it has exactly one correctness
obligation: **it must reach the same verdict as evaluating a complete
snapshot**. If staging could change an answer, it would be an optimisation
that silently alters the strategy.

These tests assert that, and that it genuinely stops fetching once something
rejects.
"""

import asyncio

import pytest

from sniper.config import load_config
from sniper.gates import STAGED_GATES, STAGES, Stage, evaluate
from sniper.snapshot import evaluate_staged
from tests.test_gates import snapshot  # the all-passing baseline token


@pytest.fixture(scope="module")
def cfg():
    return load_config()


def run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


class RecordingBuilder:
    """Serves a pre-built snapshot one stage at a time, logging what was asked.

    Stands in for the real builder so a test can see which stages the pipeline
    would have paid RPC calls for.
    """

    def __init__(self, full):
        self.full = full
        self.fetched = []

    def blank(self, launch):
        from sniper.models import (
            BundleStats, DeployerFacts, HolderStats, LaunchSnapshot,
            MarketFacts, MintFacts,
        )
        return LaunchSnapshot(
            mint=self.full.mint,
            venue=self.full.venue,
            captured_at=self.full.captured_at,
            age_s=self.full.age_s,
            mint_facts=MintFacts(
                mint=self.full.mint, program="", decimals=0, supply=0,
                mint_authority=None, freeze_authority=None, is_initialized=False,
                parse_error="not fetched",
            ),
            market=MarketFacts(0.0, 0.0, 0, False, sim_error="not fetched"),
            holders=HolderStats(0, 0.0, 0.0, incomplete=True, available=False,
                                unavailable_reason="not fetched"),
            bundle=BundleStats(0, 0.0, 0.0, analysed=False, note="not fetched"),
            deployer=DeployerFacts(address=None),
        )

    async def fill_stage(self, snap, launch, position_usd, stage):
        self.fetched.append(stage)
        if stage is Stage.MINT:
            snap.mint_facts = self.full.mint_facts
        elif stage is Stage.MARKET:
            snap.market = self.full.market
        elif stage is Stage.DEPLOYER:
            snap.deployer = self.full.deployer
        elif stage is Stage.HOLDERS:
            snap.holders = self.full.holders
        elif stage is Stage.BUNDLE:
            snap.bundle = self.full.bundle
        snap.stages_completed = max(snap.stages_completed, int(stage))


class FakeLaunch:
    def __init__(self, snap):
        self.mint = snap.mint
        self.venue = snap.venue
        self.detected_at = snap.captured_at
        self.deployer = snap.deployer.address


def staged(full, cfg):
    b = RecordingBuilder(full)
    snap, report = run(evaluate_staged(b, FakeLaunch(full), 9.0, cfg))
    return b, report


class TestVerdictsMatch:
    """The whole justification for the optimisation."""

    def test_clean_token_passes_both_ways(self, cfg):
        full = snapshot()
        _, report = staged(full, cfg)
        assert report.verdict == evaluate(full, cfg).verdict == "pass"

    @pytest.mark.parametrize(
        "override,gate",
        [
            ({"mint_authority": "9WzDXwBbmkg8ZTbNMqUxvQRAyrZzDsGYdLVL9zYtAWWM"}, "mint_authority"),
            ({"freeze_authority": "9WzDXwBbmkg8ZTbNMqUxvQRAyrZzDsGYdLVL9zYtAWWM"}, "freeze_authority"),
            ({"route_exists": False}, "route_exists"),
            ({"round_trip_return_pct": 40.0}, "round_trip"),
            ({"liquidity_usd": 900.0}, "liquidity"),
            ({"exit_price_impact_bps": 5000}, "exit_impact"),
            ({"top1_share_pct": 44.0}, "top_holder"),
            ({"top10_share_pct": 80.0}, "top10_holders"),
            ({"blocklisted": True}, "deployer_blocklist"),
        ],
    )
    def test_same_rejection_reason_both_ways(self, cfg, override, gate):
        full = snapshot(**override)
        _, staged_report = staged(full, cfg)
        full_report = evaluate(full, cfg)
        assert gate in staged_report.reject_reasons
        assert gate in full_report.reject_reasons

    def test_soft_flag_sizing_matches(self, cfg):
        """Soft flags are applied after the last stage, so staging must not
        lose them."""
        full = snapshot(funded_within_h=2.0)
        _, staged_report = staged(full, cfg)
        assert staged_report.size_multiplier == evaluate(full, cfg).size_multiplier
        assert staged_report.size_multiplier == pytest.approx(0.5)


class TestShortCircuit:
    def test_authority_failure_stops_after_the_first_stage(self, cfg):
        """The saving that pays for the whole design: a token whose mint
        authority is live costs one fetch, not five."""
        full = snapshot(mint_authority="9WzDXwBbmkg8ZTbNMqUxvQRAyrZzDsGYdLVL9zYtAWWM")
        b, _ = staged(full, cfg)
        assert b.fetched == [Stage.MINT]

    def test_market_failure_stops_before_holder_data(self, cfg):
        """Holder analysis is the expensive call. A token with no sell route
        must never reach it."""
        full = snapshot(route_exists=False)
        b, _ = staged(full, cfg)
        assert Stage.HOLDERS not in b.fetched
        assert Stage.BUNDLE not in b.fetched

    def test_a_passing_token_fetches_everything(self, cfg):
        full = snapshot()
        b, _ = staged(full, cfg)
        assert b.fetched == STAGES

    def test_cheapest_stage_runs_first(self, cfg):
        full = snapshot()
        b, _ = staged(full, cfg)
        assert b.fetched == sorted(b.fetched)


class TestRegistryIntegrity:
    def test_every_gate_is_assigned_a_stage(self):
        """A gate missing from STAGED_GATES would silently never run in
        production while still passing the unit tests."""
        import sniper.gates as g

        staged_fns = {fn for _, fn in STAGED_GATES}
        assert staged_fns == set(g.GATES)
        assert len(STAGED_GATES) == len(g.GATES)

    def test_stages_are_ordered_by_cost(self):
        assert STAGES == sorted(STAGES)
        assert STAGES[0] is Stage.MINT      # 1 RPC call
        assert STAGES[-1] is Stage.BUNDLE   # up to ~66


class TestCallAccounting:
    """The listener and the evaluator share one RPC client, so a global
    counter cannot say what a single evaluation cost. On a metered endpoint
    that is the number the whole credit budget rests on."""

    def test_scope_counts_only_its_own_calls(self):
        from sniper.rpc import count_calls

        with count_calls() as outer:
            _fake_call()
            _fake_call()
            assert outer.calls == 2

    def test_calls_outside_a_scope_are_not_counted_anywhere(self):
        from sniper.rpc import count_calls

        _fake_call()  # no scope active
        with count_calls() as scope:
            _fake_call()
        assert scope.calls == 1

    def test_a_separate_task_does_not_pollute_the_scope(self):
        """A task created before the scope opens - like the listener - holds
        its own copy of the context and must not be attributed to us."""
        from sniper.rpc import count_calls

        async def go():
            async def noisy_neighbour():
                for _ in range(5):
                    _fake_call()
                    await asyncio.sleep(0)

            task = asyncio.ensure_future(noisy_neighbour())
            with count_calls() as scope:
                _fake_call()
                await asyncio.sleep(0)
                await task
                mine = scope.calls
            return mine

        assert run(go()) == 1


def _fake_call():
    """Mimic the one line RpcClient.call() runs per request."""
    from sniper.rpc import _call_scope

    scope = _call_scope.get()
    if scope is not None:
        scope.calls += 1


class TestRejectionFinality:
    """A rejection on a moving quantity means 'not yet', not 'never'.

    Before this distinction existed, a token rejected at two minutes old for
    thin liquidity was retired permanently - so the bot could never buy
    anything that needed time to develop, which is every token worth buying.
    """

    @pytest.mark.parametrize("gate,override", [
        ("mint_authority", {"mint_authority": "9WzDXwBbmkg8ZTbNMqUxvQRAyrZzDsGYdLVL9zYtAWWM"}),
        ("freeze_authority", {"freeze_authority": "9WzDXwBbmkg8ZTbNMqUxvQRAyrZzDsGYdLVL9zYtAWWM"}),
        ("deployer_blocklist", {"blocklisted": True}),
    ])
    def test_permanent_facts_retire_the_token(self, cfg, gate, override):
        report = evaluate(snapshot(**override), cfg)
        assert gate in report.reject_reasons
        assert report.permanent is True

    @pytest.mark.parametrize("gate,override", [
        ("liquidity", {"liquidity_usd": 900.0}),
        ("route_exists", {"route_exists": False}),
        ("exit_impact", {"exit_price_impact_bps": 5000}),
        ("top_holder", {"top1_share_pct": 44.0}),
        ("top10_holders", {"top10_share_pct": 80.0}),
        ("round_trip", {"round_trip_return_pct": 40.0}),
    ])
    def test_moving_quantities_earn_another_look(self, cfg, gate, override):
        report = evaluate(snapshot(**override), cfg)
        assert gate in report.reject_reasons
        assert report.permanent is False

    def test_a_pass_is_not_a_permanent_rejection(self, cfg):
        assert evaluate(snapshot(), cfg).permanent is False

    def test_every_terminal_gate_is_a_real_gate(self):
        """A typo in TERMINAL_GATES would silently make a permanent rejection
        retryable, re-evaluating dead tokens until the budget runs out."""
        import sniper.gates as g

        names = {fn.__name__.replace("gate_", "") for fn in g.GATES}
        names.add("soft_flag_limit")  # synthesised by finalise()
        assert g.TERMINAL_GATES <= names
