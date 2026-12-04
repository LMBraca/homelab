"""Tests for holder-concentration analysis.

The distinction this module exists to make: a pool vault holding most of the
supply is the pool doing its job; a wallet holding most of the supply is the
token's obituary. Getting it wrong in one direction buys rugs, and in the
other rejects every healthy token on a launchpad.

Regression under test: pump.fun derives a fresh bonding-curve PDA per mint, so
no static address list can contain it. Before the fix the curve was counted as
the top holder and healthy tokens were rejected at 28% "concentration" that
was actually their own liquidity.
"""

import asyncio

import pytest

from sniper.analysis import analyse_holders
from sniper.constants import PUMPFUN_PROGRAM, RAYDIUM_V4_PROGRAM, SYSTEM_PROGRAM

SUPPLY = 1_000_000_000_000_000
CURVE = "WurhZSANkfBRyXxBK8Pz9TDqGPegR9vTEu31C7rUQWD"
WHALE = "9WzDXwBbmkg8ZTbNMqUxvQRAyrZzDsGYdLVL9zYtAWWM"


def run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


class FakeRpc:
    """Serves canned largest-accounts and account-owner responses."""

    commitment = "confirmed"

    def __init__(self, holders, programs):
        # holders: [(token_account, owner_wallet, amount)]
        self.holders = holders
        self.programs = programs  # owner_wallet -> owning program
        self.calls = []

    async def get_token_largest_accounts(self, mint):
        return [{"address": a, "amount": str(amt)} for a, _, amt in self.holders]

    async def get_multiple_accounts(self, keys, encoding="base64"):
        self.calls.append(("owners", tuple(keys)))
        by_acct = {a: o for a, o, _ in self.holders}
        return [
            {"data": {"parsed": {"info": {"owner": by_acct.get(k)}}}} for k in keys
        ]

    async def call(self, method, params):
        self.calls.append((method, tuple(params[0])))
        assert method == "getMultipleAccounts"
        return {
            "value": [
                {"owner": self.programs.get(k, SYSTEM_PROGRAM)} for k in params[0]
            ]
        }


def build(rows, programs=None):
    return FakeRpc(rows, programs or {})


class TestPoolExclusion:
    def test_pumpfun_bonding_curve_is_not_a_holder(self):
        """The regression. 56% of supply sitting in the curve is liquidity."""
        rpc = build(
            [("acc1", CURVE, int(SUPPLY * 0.56)), ("acc2", WHALE, int(SUPPLY * 0.03))],
            {CURVE: PUMPFUN_PROGRAM},
        )
        h = run(analyse_holders(rpc, "mint", SUPPLY, count_holders=False))
        assert CURVE in h.excluded
        assert h.top1_share_pct == pytest.approx(3.0, abs=0.01)

    def test_raydium_pool_pda_is_excluded_too(self):
        rpc = build(
            [("acc1", CURVE, int(SUPPLY * 0.80)), ("acc2", WHALE, int(SUPPLY * 0.05))],
            {CURVE: RAYDIUM_V4_PROGRAM},
        )
        h = run(analyse_holders(rpc, "mint", SUPPLY, count_holders=False))
        assert h.top1_share_pct == pytest.approx(5.0, abs=0.01)

    def test_a_genuine_whale_is_still_counted(self):
        """The gate must not become useless in the other direction."""
        rpc = build([("acc1", WHALE, int(SUPPLY * 0.40))], {})
        h = run(analyse_holders(rpc, "mint", SUPPLY, count_holders=False))
        assert h.excluded == []
        assert h.top1_share_pct == pytest.approx(40.0, abs=0.01)

    def test_top10_excludes_the_pool_as_well(self):
        rows = [("pool", CURVE, int(SUPPLY * 0.50))]
        rows += [("w%d" % i, "wallet%d" % i, int(SUPPLY * 0.02)) for i in range(10)]
        rpc = build(rows, {CURVE: PUMPFUN_PROGRAM})
        h = run(analyse_holders(rpc, "mint", SUPPLY, count_holders=False))
        assert h.top10_share_pct == pytest.approx(20.0, abs=0.1)


class TestFailureModes:
    def test_pool_lookup_is_one_batched_call(self):
        """Cost control: this runs on every token reaching the holders stage."""
        rows = [("a%d" % i, "owner%d" % i, 1000) for i in range(20)]
        rpc = build(rows, {})
        run(analyse_holders(rpc, "mint", SUPPLY, count_holders=False))
        pool_calls = [c for c in rpc.calls if c[0] == "getMultipleAccounts"]
        assert len(pool_calls) == 1

    def test_lookup_failure_fails_strict_not_loose(self):
        """If we cannot tell pools from wallets, the pool counts as a holder -
        which rejects the token. A miss must cost opportunity, never safety."""
        from sniper.rpc import RpcError

        rpc = build([("acc1", CURVE, int(SUPPLY * 0.60))], {CURVE: PUMPFUN_PROGRAM})

        async def boom(method, params):
            raise RpcError("endpoint down")

        rpc.call = boom
        h = run(analyse_holders(rpc, "mint", SUPPLY, count_holders=False))
        assert h.excluded == []
        assert h.top1_share_pct == pytest.approx(60.0, abs=0.01)
