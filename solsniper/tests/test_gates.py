"""Tests for the rule set.

Gates are pure functions of a snapshot, which is the whole reason they are
testable. Each test states the trap the gate exists to catch.

These run against the SHIPPED config.yaml, so they also assert that the
default thresholds behave the way the README claims they do.
"""

import time

import pytest

from sniper.config import load_config
from sniper.gates import evaluate
from sniper.models import (
    BundleStats,
    DeployerFacts,
    GateOutcome,
    HolderStats,
    LaunchSnapshot,
    MarketFacts,
    MintFacts,
)

AUTHORITY = "9WzDXwBbmkg8ZTbNMqUxvQRAyrZzDsGYdLVL9zYtAWWM"
TOKEN_2022 = "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb"
TOKEN_SPL = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"


@pytest.fixture(scope="module")
def cfg():
    return load_config()


def snapshot(**overrides) -> LaunchSnapshot:
    """A token that passes every gate. Tests break exactly one thing."""
    mint_kw = dict(
        mint="So11111111111111111111111111111111111111112",
        program=TOKEN_SPL,
        decimals=6,
        supply=1_000_000_000_000_000,
        mint_authority=None,
        freeze_authority=None,
        is_initialized=True,
        extensions=[],
        transfer_fee_bps=0,
        transfer_fee_authority=None,
    )
    market_kw = dict(
        liquidity_usd=60_000.0,
        price_usd=0.0001,
        exit_price_impact_bps=120,
        route_exists=True,
        round_trip_return_pct=96.0,
        round_trip_simulated=True,
    )
    holders_kw = dict(
        holder_count=400, top1_share_pct=6.0, top10_share_pct=22.0, incomplete=False
    )
    bundle_kw = dict(
        bundle_wallets=8, bundle_bought_pct=18.0, bundle_still_held_pct=9.0, analysed=True
    )
    deployer_kw = dict(
        address=AUTHORITY, blocklisted=False, funded_within_h=800.0, prior_launches=3
    )

    for key, val in overrides.items():
        for group in (mint_kw, market_kw, holders_kw, bundle_kw, deployer_kw):
            if key in group:
                group[key] = val
                break
        else:
            raise KeyError("no such snapshot field: {}".format(key))

    return LaunchSnapshot(
        mint=mint_kw["mint"],
        venue="pumpfun",
        captured_at=time.time(),
        age_s=180.0,
        mint_facts=MintFacts(**mint_kw),
        market=MarketFacts(**market_kw),
        holders=HolderStats(**holders_kw),
        bundle=BundleStats(**bundle_kw),
        deployer=DeployerFacts(**deployer_kw),
    )


def reasons(report):
    return set(report.reject_reasons)


class TestBaseline:
    def test_clean_token_passes_every_gate(self, cfg):
        report = evaluate(snapshot(), cfg)
        assert not report.rejected, report.summary()
        assert report.size_multiplier == 1.0

    def test_every_gate_outcome_is_recorded(self, cfg):
        """Passes are logged too. That record is what tells you at the end of
        Phase 2 which gates are load-bearing and which never fire."""
        report = evaluate(snapshot(), cfg)
        assert len(report.results) >= 14
        assert all(r.outcome is not None for r in report.results)


class TestAuthorityGates:
    def test_live_mint_authority_rejects(self, cfg):
        """They can print unlimited supply and dilute you to nothing."""
        r = evaluate(snapshot(mint_authority=AUTHORITY), cfg)
        assert "mint_authority" in reasons(r)

    def test_live_freeze_authority_rejects(self, cfg):
        """They can freeze your account so you cannot sell. The most common
        Solana honeypot mechanism."""
        r = evaluate(snapshot(freeze_authority=AUTHORITY), cfg)
        assert "freeze_authority" in reasons(r)

    def test_unparseable_mint_rejects(self, cfg):
        snap = snapshot()
        snap.mint_facts.parse_error = "account not found"
        assert "mint_parse" in reasons(evaluate(snap, cfg))

    def test_zero_supply_rejects(self, cfg):
        assert "mint_parse" in reasons(evaluate(snapshot(supply=0), cfg))


class TestExtensionAllowlist:
    def test_transfer_hook_rejects(self, cfg):
        r = evaluate(
            snapshot(program=TOKEN_2022, extensions=["transfer_hook"]), cfg
        )
        assert "token2022_extensions" in reasons(r)

    def test_permanent_delegate_rejects(self, cfg):
        r = evaluate(
            snapshot(program=TOKEN_2022, extensions=["permanent_delegate"]), cfg
        )
        assert "token2022_extensions" in reasons(r)

    def test_pausable_rejects(self, cfg):
        r = evaluate(snapshot(program=TOKEN_2022, extensions=["pausable"]), cfg)
        assert "token2022_extensions" in reasons(r)

    def test_allowlisted_metadata_extension_passes(self, cfg):
        r = evaluate(
            snapshot(program=TOKEN_2022, extensions=["metadata_pointer", "token_metadata"]),
            cfg,
        )
        assert not r.rejected, r.summary()

    def test_unknown_extension_rejects_by_default(self, cfg):
        """The allowlist must fail CLOSED. A blocklist would let a brand-new
        hostile extension straight through, which is the whole argument for
        this design."""
        r = evaluate(
            snapshot(program=TOKEN_2022, extensions=["unknown_9999"]), cfg
        )
        assert "token2022_extensions" in reasons(r)

    def test_one_bad_extension_among_good_ones_still_rejects(self, cfg):
        r = evaluate(
            snapshot(
                program=TOKEN_2022,
                extensions=["metadata_pointer", "transfer_hook", "token_metadata"],
            ),
            cfg,
        )
        assert "token2022_extensions" in reasons(r)


class TestTransferFee:
    def test_nonzero_fee_rejects(self, cfg):
        r = evaluate(snapshot(program=TOKEN_2022, transfer_fee_bps=500), cfg)
        assert "transfer_fee" in reasons(r)

    def test_live_fee_authority_rejects_even_at_zero_bps(self, cfg):
        """Today's 0 bps is worth nothing if the authority can raise it."""
        r = evaluate(
            snapshot(
                program=TOKEN_2022, transfer_fee_bps=0, transfer_fee_authority=AUTHORITY
            ),
            cfg,
        )
        assert "transfer_fee" in reasons(r)

    def test_spl_token_skips_fee_checks(self, cfg):
        assert not evaluate(snapshot(program=TOKEN_SPL), cfg).rejected


class TestHoneypotGates:
    def test_no_sell_route_rejects(self, cfg):
        """Buyable but not sellable is the definition of a honeypot."""
        r = evaluate(snapshot(route_exists=False), cfg)
        assert "route_exists" in reasons(r)

    def test_lossy_round_trip_rejects(self, cfg):
        r = evaluate(snapshot(round_trip_return_pct=61.0), cfg)
        assert "round_trip" in reasons(r)

    def test_unpriced_round_trip_rejects(self, cfg):
        """Unknown is not safe."""
        snap = snapshot()
        snap.market.round_trip_return_pct = None
        assert "round_trip" in reasons(evaluate(snap, cfg))

    def test_round_trip_at_threshold_passes(self, cfg):
        assert not evaluate(snapshot(round_trip_return_pct=90.0), cfg).rejected


class TestLiquidityGates:
    def test_thin_liquidity_rejects(self, cfg):
        assert "liquidity" in reasons(evaluate(snapshot(liquidity_usd=4_000.0), cfg))

    def test_high_exit_impact_rejects(self, cfg):
        """If our own exit moves the price this far, we are the exit liquidity."""
        r = evaluate(snapshot(exit_price_impact_bps=900), cfg)
        assert "exit_impact" in reasons(r)

    def test_position_too_large_for_pool_rejects(self, cfg):
        original = cfg.capital.position_fraction
        cfg.capital.position_fraction = 0.9  # $90 into a $16k pool
        try:
            r = evaluate(snapshot(liquidity_usd=16_000.0, exit_price_impact_bps=100), cfg)
            assert "pool_share" in reasons(r)
        finally:
            cfg.capital.position_fraction = original

    def test_pool_share_is_redundant_at_the_shipped_bankroll(self, cfg):
        """Documents a real overlap rather than pretending it is not there.

        At $9 positions the liquidity floor ($15k) already caps pool share at
        ~6 bps, well under the 50 bps limit, so this gate cannot fire before
        the liquidity gate does. It earns its place as a guard for when
        sizing or the floor is changed later - and the `report` command will
        correctly list it as never-fired until then.
        """
        size = cfg.capital.starting_bankroll_usd * cfg.capital.position_fraction
        max_share_bps = size / cfg.gates.liquidity.min_liquidity_usd * 10_000
        assert max_share_bps < cfg.gates.liquidity.max_pool_share_bps


class TestDistributionGates:
    def test_whale_top_holder_rejects(self, cfg):
        """One wallet at 15%+ can end the token in a single transaction."""
        assert "top_holder" in reasons(evaluate(snapshot(top1_share_pct=31.0), cfg))

    def test_concentrated_top10_rejects(self, cfg):
        r = evaluate(snapshot(top1_share_pct=9.0, top10_share_pct=61.0), cfg)
        assert "top10_holders" in reasons(r)

    def test_bundle_still_holding_rejects(self, cfg):
        r = evaluate(snapshot(bundle_still_held_pct=44.0), cfg)
        assert "bundle_share" in reasons(r)

    def test_bundle_that_bought_big_but_sold_out_passes(self, cfg):
        """Bundling is a technique, not a verdict. What matters is whether
        those wallets still hold the supply they took."""
        r = evaluate(
            snapshot(bundle_bought_pct=70.0, bundle_still_held_pct=3.0), cfg
        )
        assert not r.rejected, r.summary()

    def test_unreadable_holder_data_rejects_rather_than_waving_through(self, cfg):
        """The public RPC rate-limits getTokenLargestAccounts. Skipping the
        concentration checks when that happens would wave through a token
        with 90% of supply in one wallet, so missing data is a rejection -
        the same rule every other gate here follows."""
        snap = snapshot(top1_share_pct=0.0, top10_share_pct=0.0)
        snap.holders.available = False
        snap.holders.unavailable_reason = "rate limited"
        report = evaluate(snap, cfg)
        assert "distribution_data" in reasons(report)

    def test_partial_holder_data_is_still_usable(self, cfg):
        """A capped top-20 list is a partial view, not blindness. The top-1
        and top-10 numbers it yields are exact and must still be enforced."""
        snap = snapshot(top1_share_pct=31.0)
        snap.holders.incomplete = True   # tail cut off, but we saw the top
        snap.holders.available = True
        assert "top_holder" in reasons(evaluate(snap, cfg))

    def test_operator_can_disable_the_requirement_explicitly(self, cfg):
        cfg.gates.distribution.require_holder_data = False
        try:
            snap = snapshot(top1_share_pct=0.0, top10_share_pct=0.0)
            snap.holders.available = False
            report = evaluate(snap, cfg)
            outcomes = {r.name: r.outcome for r in report.results}
            assert outcomes["distribution_data"] is GateOutcome.SKIP
            assert outcomes["top_holder"] is GateOutcome.SKIP
        finally:
            cfg.gates.distribution.require_holder_data = True


class TestDeployerGates:
    def test_blocklisted_deployer_rejects(self, cfg):
        assert "deployer_blocklist" in reasons(evaluate(snapshot(blocklisted=True), cfg))

    def test_fresh_deployer_wallet_flags_not_rejects(self, cfg):
        """Plenty of honest launches use a fresh wallet, so this halves the
        position rather than refusing the trade."""
        report = evaluate(snapshot(funded_within_h=3.0), cfg)
        assert not report.rejected
        assert "deployer_age" in report.soft_flags
        assert report.size_multiplier == pytest.approx(0.5)


class TestSoftFlagStacking:
    def test_single_flag_halves_size(self, cfg):
        report = evaluate(snapshot(funded_within_h=2.0), cfg)
        assert report.size_multiplier == pytest.approx(0.5)

    def test_two_flags_quarter_size(self, cfg):
        report = evaluate(snapshot(funded_within_h=2.0, holder_count=10), cfg)
        assert len(report.soft_flags) == 2
        assert report.size_multiplier == pytest.approx(0.25)

    def test_enough_flags_reject_outright(self, cfg):
        cfg.gates.soft.max_flags_before_reject = 2
        try:
            report = evaluate(snapshot(funded_within_h=2.0, holder_count=10), cfg)
            assert "soft_flag_limit" in reasons(report)
        finally:
            cfg.gates.soft.max_flags_before_reject = 3


class TestFailureBehaviour:
    def test_evaluation_stops_at_the_first_reject(self, cfg):
        """The gate that fired is the reason. Recording later gates would
        imply we checked things we never reached."""
        report = evaluate(snapshot(mint_authority=AUTHORITY), cfg)
        assert report.results[-1].is_reject
        assert len(report.reject_reasons) == 1

    def test_a_raising_gate_fails_closed(self, cfg, monkeypatch):
        """A bug in a gate must never let a token through."""
        import sniper.gates as gates_mod

        def exploding(snap, cfg):
            raise ValueError("boom")

        exploding.__name__ = "gate_exploder"
        monkeypatch.setattr(gates_mod, "GATES", [exploding])
        report = gates_mod.evaluate(snapshot(), cfg)
        assert report.rejected
        assert "exploder" in reasons(report)


class TestInfrastructureVersusToken:
    """A rate limit is not a verdict on a token.

    Observed live: 719 of 720 evaluations rejected on `mint_parse` because the
    RPC was refusing reads. mint_parse is terminal, so all 719 tokens were
    retired permanently - discarded for a reason that had nothing to do with
    them.
    """

    def test_a_fetch_failure_is_not_terminal(self, cfg):
        snap = snapshot()
        snap.mint_facts.fetch_failed = True
        snap.mint_facts.parse_error = "getAccountInfo failed after 3 attempts: rate limited"
        report = evaluate(snap, cfg)
        assert "mint_unreadable" in report.reject_reasons
        assert report.permanent is False, "a rate limit must not retire a token"

    def test_a_genuinely_bad_mint_is_terminal(self, cfg):
        """Zero supply is a fact about the token and does not change."""
        report = evaluate(snapshot(supply=0), cfg)
        assert "mint_parse" in report.reject_reasons
        assert report.permanent is True

    def test_unreadable_is_checked_before_parse(self, cfg):
        """Otherwise the parse gate reports the infrastructure error as though
        the token were malformed."""
        snap = snapshot()
        snap.mint_facts.fetch_failed = True
        snap.mint_facts.parse_error = "rate limited"
        names = [r.name for r in evaluate(snap, cfg).results]
        assert names[0] == "mint_unreadable"

    def test_a_readable_mint_passes_both(self, cfg):
        report = evaluate(snapshot(), cfg)
        outcomes = {r.name: r.outcome for r in report.results}
        assert outcomes["mint_unreadable"] is GateOutcome.PASS
        assert outcomes["mint_parse"] is GateOutcome.PASS
