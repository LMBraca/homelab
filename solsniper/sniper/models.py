"""Domain types.

These are the nouns the whole system agrees on. Everything crossing a module
boundary is one of these, not a bare dict, so a missing field is an
AttributeError at the boundary rather than a KeyError three layers deep.
"""

from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Any, Dict, List, Optional


# --------------------------------------------------------------------------
# Discovery
# --------------------------------------------------------------------------
@dataclass
class Launch:
    """A token creation event seen on the wire. No judgement attached yet."""

    mint: str
    venue: str
    signature: str
    slot: int
    detected_at: float
    deployer: Optional[str] = None
    evaluations: int = 0
    status: str = "pending"  # pending | evaluated | traded | expired | error
    last_error: Optional[str] = None
    last_evaluated_at: Optional[float] = None

    @property
    def age_s(self) -> float:
        return time.time() - self.detected_at


# --------------------------------------------------------------------------
# On-chain facts
# --------------------------------------------------------------------------
@dataclass
class MintFacts:
    """What the mint account itself says. Authority state and extensions."""

    mint: str
    program: str  # TOKEN_PROGRAM or TOKEN_2022_PROGRAM
    decimals: int
    supply: int
    mint_authority: Optional[str]
    freeze_authority: Optional[str]
    is_initialized: bool
    extensions: List[str] = field(default_factory=list)
    transfer_fee_bps: int = 0
    transfer_fee_authority: Optional[str] = None
    parse_error: Optional[str] = None
    # True when the account could not be FETCHED (rate limit, timeout, node
    # error) as opposed to fetched-and-found-bad. The difference decides
    # whether the token is retired or looked at again: infrastructure failing
    # says nothing at all about the token.
    fetch_failed: bool = False

    @property
    def is_token_2022(self) -> bool:
        from .constants import TOKEN_2022_PROGRAM

        return self.program == TOKEN_2022_PROGRAM

    @property
    def ui_supply(self) -> float:
        return self.supply / (10 ** self.decimals) if self.decimals >= 0 else 0.0


@dataclass
class HolderStats:
    """Supply concentration, with pool vaults and burns excluded."""

    holder_count: int
    top1_share_pct: float
    top10_share_pct: float
    top_holders: List[Dict[str, Any]] = field(default_factory=list)
    excluded: List[str] = field(default_factory=list)
    # incomplete: we saw the top accounts but the tail is cut off (the RPC
    # caps largest-accounts at 20). available: we saw nothing at all. The
    # difference matters - the first is a partial view, the second is blind.
    incomplete: bool = False
    available: bool = True
    unavailable_reason: Optional[str] = None


@dataclass
class BundleStats:
    """Who bought in the launch block, and whether they are still holding.

    Bundling is not itself dishonest - teams use it to stop snipers taking the
    whole opening supply. What matters is how much was taken and what those
    wallets did next, so we track both the original take and the current hold.
    """

    bundle_wallets: int
    bundle_bought_pct: float
    bundle_still_held_pct: float
    analysed: bool = True
    note: Optional[str] = None


@dataclass
class DeployerFacts:
    address: Optional[str]
    blocklisted: bool = False
    first_seen_at: Optional[float] = None
    funded_within_h: Optional[float] = None
    prior_launches: int = 0


@dataclass
class MarketFacts:
    """Tradeability, measured with real quotes rather than inferred from a pool."""

    liquidity_usd: float
    price_usd: float
    exit_price_impact_bps: int
    route_exists: bool
    round_trip_return_pct: Optional[float] = None
    round_trip_simulated: bool = False
    sim_error: Optional[str] = None


@dataclass
class LaunchSnapshot:
    """Everything known about a token at one instant. The gate engine's input."""

    mint: str
    venue: str
    captured_at: float
    age_s: float
    mint_facts: MintFacts
    market: MarketFacts
    holders: HolderStats
    bundle: BundleStats
    deployer: DeployerFacts
    errors: List[str] = field(default_factory=list)
    # How far the staged pipeline got before something rejected. A snapshot
    # that stopped early is a legitimate partial record, not a corrupt one.
    stages_completed: int = 0

    def to_json(self) -> str:
        return json.dumps(asdict(self), sort_keys=True, default=str)


# --------------------------------------------------------------------------
# Gates
# --------------------------------------------------------------------------
class GateOutcome(str, Enum):
    PASS = "pass"
    REJECT = "reject"        # hard: ends evaluation
    SIZE_DOWN = "size_down"  # soft: halves size, stacks
    SKIP = "skip"            # gate disabled or data unavailable


@dataclass
class GateResult:
    name: str
    outcome: GateOutcome
    reason: str
    observed: Optional[str] = None
    threshold: Optional[str] = None

    @property
    def is_reject(self) -> bool:
        return self.outcome is GateOutcome.REJECT


@dataclass
class GateReport:
    """The full decision record for one evaluation.

    Every gate outcome is stored, including passes and skips. This is what
    tells you at the end of Phase 2 which gates are load-bearing and which
    have never once fired.
    """

    mint: str
    evaluated_at: float
    results: List[GateResult] = field(default_factory=list)
    size_multiplier: float = 1.0

    @property
    def rejected(self) -> bool:
        return any(r.is_reject for r in self.results)

    @property
    def reject_reasons(self) -> List[str]:
        return [r.name for r in self.results if r.is_reject]

    @property
    def soft_flags(self) -> List[str]:
        return [r.name for r in self.results if r.outcome is GateOutcome.SIZE_DOWN]

    @property
    def verdict(self) -> str:
        return "reject" if self.rejected else "pass"

    @property
    def permanent(self) -> bool:
        """Is this rejection final, or just 'not yet'?

        Depth, routability and holder spread all move. A rejection on one of
        those means the token was not tradeable at the moment we looked, and
        it earns another look inside the maturation window.
        """
        from .gates import TERMINAL_GATES

        return any(r in TERMINAL_GATES for r in self.reject_reasons)

    def summary(self) -> str:
        if self.rejected:
            return "REJECT ({})".format(", ".join(self.reject_reasons))
        flags = self.soft_flags
        if flags:
            return "PASS x{:.2f} (flags: {})".format(
                self.size_multiplier, ", ".join(flags)
            )
        return "PASS"


# --------------------------------------------------------------------------
# Trading
# --------------------------------------------------------------------------
class PositionState(str, Enum):
    OPEN = "open"
    RUNNER = "runner"  # ladder step taken, cost basis recovered
    CLOSED = "closed"


class ExitReason(str, Enum):
    LADDER = "ladder"
    TRAILING_STOP = "trailing_stop"
    HARD_STOP = "hard_stop"
    GIVEBACK = "giveback"        # ran up, handed too much of it back
    REVERSAL = "reversal"        # was climbing, now falling hard
    STALL = "stall"              # price went nowhere, measured not timed
    TIME_STOP = "time_stop"      # backstop when momentum data is unavailable
    MAX_HOLD = "max_hold"
    SHUTDOWN = "shutdown"
    ERROR = "error"


@dataclass
class Fill:
    """One executed leg. Paper and live produce identical shapes."""

    mint: str
    side: str  # buy | sell
    at: float
    sol_amount: float       # SOL in (buy) or out (sell), after slippage
    token_amount: float     # raw base units
    price_usd: float        # USD per whole token at fill
    fee_usd: float          # all friction charged to this leg
    slippage_bps: int
    signature: Optional[str] = None
    success: bool = True
    error: Optional[str] = None


@dataclass
class Position:
    mint: str
    venue: str
    opened_at: float
    entry_price_usd: float
    entry_sol: float
    entry_usd: float          # capital committed, excluding fees
    token_amount: float       # raw base units still held
    initial_token_amount: float
    state: PositionState = PositionState.OPEN
    high_water_usd: float = 0.0
    realised_usd: float = 0.0     # proceeds banked from partial exits
    fees_usd: float = 0.0
    ladder_steps_taken: int = 0
    closed_at: Optional[float] = None
    exit_reason: Optional[ExitReason] = None
    size_multiplier: float = 1.0
    id: Optional[int] = None

    @property
    def hold_s(self) -> float:
        end = self.closed_at if self.closed_at else time.time()
        return end - self.opened_at

    @property
    def remaining_fraction(self) -> float:
        if self.initial_token_amount <= 0:
            return 0.0
        return self.token_amount / self.initial_token_amount

    def unrealised_usd(self, price_usd: float) -> float:
        whole = self.token_amount
        return whole * price_usd

    def pnl_usd(self, price_usd: float = 0.0) -> float:
        """Total PnL including fees. Pass a live price for open positions."""
        return (
            self.realised_usd + self.unrealised_usd(price_usd) - self.entry_usd - self.fees_usd
        )

    def r_multiple(self, price_usd: float = 0.0) -> float:
        """PnL as a multiple of capital committed. The unit expectancy is in."""
        if self.entry_usd <= 0:
            return 0.0
        return self.pnl_usd(price_usd) / self.entry_usd


@dataclass
class Trade:
    """A completed round trip. One row per closed position."""

    mint: str
    venue: str
    mode: str  # paper | live
    opened_at: float
    closed_at: float
    hold_s: float
    entry_usd: float
    proceeds_usd: float
    fees_usd: float
    pnl_usd: float
    r_multiple: float
    exit_reason: str
    size_multiplier: float
    max_multiple_seen: float = 1.0
    id: Optional[int] = None

    @property
    def is_win(self) -> bool:
        return self.pnl_usd > 0
