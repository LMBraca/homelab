"""Tests for launch detection.

Regression under test: matching markers as a substring of the whole log blob
made every pump.fun BUY look like a launch, because "Instruction: Create" is a
prefix of "Instruction: CreateIdempotent" - the associated-token-account
creation every buy emits.

Observed cost in production: 12,233 wasted getTransaction calls against 99
real launches, roughly 91% of the entire RPC budget.
"""

import pytest

from sniper.listener import LaunchListener
from sniper.rpc import RpcClient


@pytest.fixture
def listener():
    return LaunchListener(
        "wss://example.com",
        RpcClient("https://example.com"),
        ["pumpfun", "pumpswap", "raydium_v4", "raydium_cpmm"],
    )


PUMPFUN_CREATE = [
    "Program 6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P invoke [1]",
    "Program log: Instruction: Create",
    "Program 6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P success",
]
PUMPFUN_BUY = [
    "Program 6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P invoke [1]",
    "Program log: Instruction: Buy",
    "Program ATokenGPvbdGVxr1b2hvZbsiqW5xWH25efTNsLJA8knL invoke [2]",
    "Program log: Instruction: CreateIdempotent",
    "Program 6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P success",
]
PUMPFUN_SELL = [
    "Program log: Instruction: Sell",
    "Program log: Instruction: CreateIdempotent",
]


class TestNoFalsePositives:
    def test_a_buy_is_not_a_launch(self, listener):
        """The regression, stated plainly."""
        assert listener._match_venue(PUMPFUN_BUY) is None

    def test_a_sell_is_not_a_launch(self, listener):
        assert listener._match_venue(PUMPFUN_SELL) is None

    def test_create_idempotent_alone_is_not_a_launch(self, listener):
        assert listener._match_venue(["Program log: Instruction: CreateIdempotent"]) is None

    def test_unrelated_traffic_is_ignored(self, listener):
        assert listener._match_venue(
            ["Program log: Instruction: Transfer", "Program log: success"]
        ) is None


class TestStillDetectsRealLaunches:
    def test_pumpfun_create(self, listener):
        assert listener._match_venue(PUMPFUN_CREATE) == "pumpfun"

    def test_pumpswap_create_pool(self, listener):
        assert listener._match_venue(
            ["Program log: Instruction: CreatePool"]
        ) == "pumpswap"

    def test_raydium_initialize2_with_trailing_payload(self, listener):
        """Raydium logs 'initialize2: InitializeInstruction2 {..}' - the marker
        is followed by punctuation, which must still match."""
        assert listener._match_venue(
            ["Program log: initialize2: InitializeInstruction2 { nonce: 254 }"]
        ) == "raydium_v4"

    def test_marker_with_surrounding_whitespace(self, listener):
        assert listener._match_venue(
            ["  Program log: Instruction: Create  "]
        ) == "pumpfun"

    def test_create_among_many_lines(self, listener):
        logs = ["Program log: Instruction: " + x for x in ("Buy", "Transfer")]
        logs.append("Program log: Instruction: Create")
        assert listener._match_venue(logs) == "pumpfun"


class TestBoundarySemantics:
    @pytest.mark.parametrize("suffix", ["Idempotent", "Pool2", "X", "9"])
    def test_alphanumeric_suffix_blocks_the_match(self, listener, suffix):
        assert listener._match_venue(
            ["Program log: Instruction: Create" + suffix]
        ) is None

    @pytest.mark.parametrize("suffix", ["", ":", " ", ": foo"])
    def test_punctuation_or_end_allows_the_match(self, listener, suffix):
        assert listener._match_venue(
            ["Program log: Instruction: Create" + suffix]
        ) == "pumpfun"
