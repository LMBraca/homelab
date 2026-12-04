"""The rule set.

Every gate is a pure function of a LaunchSnapshot and config. No network, no
I/O, no state. That makes the whole rule set replayable against stored
snapshots and trivially testable, which is the only reason to trust it.

Two severities:
  REJECT     - hard. Ends evaluation. No scoring, no weighting, no override.
  SIZE_DOWN  - soft. Halves the position and stacks; enough flags reject.

Gates run cheapest-first so an obvious rejection costs nothing.
"""

from __future__ import annotations

import time
from enum import IntEnum
from typing import Callable, List, Optional, Tuple

from .config import Config
from .models import GateOutcome, GateReport, GateResult, LaunchSnapshot

GateFn = Callable[[LaunchSnapshot, Config], GateResult]


class Stage(IntEnum):
    """Which slice of data a gate needs, ordered by what that data costs.

    The point of the ordering is that most tokens die on the cheapest check.
    Gathering holder distribution for a token whose mint authority is still
    live spends ~20 RPC credits to learn nothing, and on a metered endpoint
    that waste is the difference between a month of runtime and two days.
    """

    MINT = 1      # 1 RPC: getAccountInfo on the mint
    MARKET = 2    # 0 RPC: router quotes only, billed by Jupiter not the node
    DEPLOYER = 3  # 1 RPC: one signature page
    HOLDERS = 4   # 2-4 RPC, one of which is billed at 10x
    BUNDLE = 5    # up to ~66 RPC. Off by default for a reason.


def _ok(name: str, reason: str, observed: str = "") -> GateResult:
    return GateResult(name, GateOutcome.PASS, reason, observed or None)


def _reject(name: str, reason: str, observed: str = "", threshold: str = "") -> GateResult:
    return GateResult(name, GateOutcome.REJECT, reason, observed or None, threshold or None)


def _soft(name: str, reason: str, observed: str = "", threshold: str = "") -> GateResult:
    return GateResult(name, GateOutcome.SIZE_DOWN, reason, observed or None, threshold or None)


def _skip(name: str, reason: str) -> GateResult:
    return GateResult(name, GateOutcome.SKIP, reason)


# ==========================================================================
# Stage 2 - can this token be sold at all? (authority and extension state)
# ==========================================================================
def gate_mint_readable(snap: LaunchSnapshot, cfg: Config) -> GateResult:
    """Could we read the account at all?

    Separate from mint_parse on purpose. "The RPC rate-limited us" and "this
    token has no supply" both stop the evaluation, but they mean opposite
    things: one is a fact about our infrastructure, the other a fact about the
    token. Conflating them retired 719 perfectly good tokens during one
    rate-limit episode, because mint_parse is terminal and this is not.
    """
    mf = snap.mint_facts
    if mf.fetch_failed:
        return _reject(
            "mint_unreadable",
            "could not reach the RPC to read this mint - not a verdict on the token",
            mf.parse_error,
        )
    return _ok("mint_unreadable", "mint account fetched")


def gate_mint_parse(snap: LaunchSnapshot, cfg: Config) -> GateResult:
    """We read the account. Is it a usable token? Unknown is not safe."""
    mf = snap.mint_facts
    if mf.parse_error:
        return _reject("mint_parse", "mint account is unreadable or malformed", mf.parse_error)
    if not mf.is_initialized:
        return _reject("mint_parse", "mint not initialised")
    if mf.supply <= 0:
        return _reject("mint_parse", "zero supply")
    return _ok("mint_parse", "mint readable", "decimals={} supply={}".format(mf.decimals, mf.supply))


def gate_mint_authority(snap: LaunchSnapshot, cfg: Config) -> GateResult:
    """Live mint authority means the deployer can print supply at will."""
    if not cfg.gates.authority.require_mint_authority_revoked:
        return _skip("mint_authority", "check disabled")
    auth = snap.mint_facts.mint_authority
    if auth:
        return _reject(
            "mint_authority",
            "mint authority still live - supply can be printed and diluted to zero",
            auth,
            "must be null",
        )
    return _ok("mint_authority", "revoked")


def gate_freeze_authority(snap: LaunchSnapshot, cfg: Config) -> GateResult:
    """Live freeze authority lets the issuer freeze your account so you
    cannot sell. The most common Solana honeypot mechanism."""
    if not cfg.gates.authority.require_freeze_authority_revoked:
        return _skip("freeze_authority", "check disabled")
    auth = snap.mint_facts.freeze_authority
    if auth:
        return _reject(
            "freeze_authority",
            "freeze authority still live - your token account can be frozen",
            auth,
            "must be null",
        )
    return _ok("freeze_authority", "revoked")


def gate_token2022_extensions(snap: LaunchSnapshot, cfg: Config) -> GateResult:
    """Allowlist, not blocklist.

    Any extension we have not explicitly cleared rejects the token. A
    blocklist fails open the day a new extension ships; an allowlist fails
    closed, which is the correct direction for a check whose failure mode is
    'cannot sell'.
    """
    mf = snap.mint_facts
    if not mf.is_token_2022 or not mf.extensions:
        return _ok("token2022_extensions", "no extensions")

    allowed = set(cfg.gates.authority.allowed_token2022_extensions)
    disallowed = [e for e in mf.extensions if e not in allowed]
    if disallowed:
        return _reject(
            "token2022_extensions",
            "extension(s) can block, tax or seize transfers",
            ", ".join(disallowed),
            "allowlist: {}".format(", ".join(sorted(allowed)) or "(empty)"),
        )
    return _ok("token2022_extensions", "all extensions allowlisted", ", ".join(mf.extensions))


def gate_transfer_fee(snap: LaunchSnapshot, cfg: Config) -> GateResult:
    """A transfer fee taxes the exit. A mutable fee authority means today's
    0 bps is worth nothing tomorrow."""
    ac = cfg.gates.authority
    mf = snap.mint_facts
    if not mf.is_token_2022:
        return _ok("transfer_fee", "not token-2022")
    if ac.reject_nonzero_transfer_fee and mf.transfer_fee_bps > 0:
        return _reject(
            "transfer_fee",
            "non-zero transfer fee taxes every sale",
            "{} bps".format(mf.transfer_fee_bps),
            "0 bps",
        )
    if ac.reject_mutable_transfer_fee_authority and mf.transfer_fee_authority:
        return _reject(
            "transfer_fee",
            "transfer fee authority live - fee can be raised after you buy",
            mf.transfer_fee_authority,
            "must be null",
        )
    return _ok("transfer_fee", "no fee, no fee authority")


# ==========================================================================
# Stage 3 - honeypot and tradeability
# ==========================================================================
def gate_route_exists(snap: LaunchSnapshot, cfg: Config) -> GateResult:
    """Buyable but not sellable is the definition of a honeypot."""
    m = snap.market
    if not m.route_exists:
        return _reject(
            "route_exists",
            "no sell route back to SOL",
            m.sim_error or "router found no path",
        )
    return _ok("route_exists", "sell route found")


def gate_round_trip(snap: LaunchSnapshot, cfg: Config) -> GateResult:
    """Buy and sell priced at our real size, chained so the sell is quoted
    against the size we would actually hold."""
    hc = cfg.gates.honeypot
    if not hc.require_round_trip_sim:
        return _skip("round_trip", "check disabled")
    m = snap.market
    if not m.round_trip_simulated or m.round_trip_return_pct is None:
        return _reject("round_trip", "round trip could not be priced", m.sim_error or "no result")
    if m.round_trip_return_pct < hc.min_round_trip_return_pct:
        return _reject(
            "round_trip",
            "round trip loses too much - hidden tax, or the book is too thin",
            "{:.1f}% returned".format(m.round_trip_return_pct),
            ">= {:.1f}%".format(hc.min_round_trip_return_pct),
        )
    return _ok("round_trip", "round trip clears", "{:.1f}%".format(m.round_trip_return_pct))


def gate_liquidity(snap: LaunchSnapshot, cfg: Config) -> GateResult:
    """Below the floor you cannot exit without destroying your own price.

    This gate removes the large majority of launches. That is the point."""
    lc = cfg.gates.liquidity
    liq = snap.market.liquidity_usd
    if liq < lc.min_liquidity_usd:
        return _reject(
            "liquidity",
            "too thin to exit",
            "${:,.0f}".format(liq),
            ">= ${:,.0f}".format(lc.min_liquidity_usd),
        )
    return _ok("liquidity", "sufficient depth", "${:,.0f}".format(liq))


def gate_exit_impact(snap: LaunchSnapshot, cfg: Config) -> GateResult:
    """Measured cost of our own exit. Above the cap we are the exit liquidity."""
    lc = cfg.gates.liquidity
    impact = snap.market.exit_price_impact_bps
    if impact > lc.max_exit_price_impact_bps:
        return _reject(
            "exit_impact",
            "our own exit moves the price too far - we would be the exit liquidity",
            "{} bps".format(impact),
            "<= {} bps".format(lc.max_exit_price_impact_bps),
        )
    return _ok("exit_impact", "exit impact acceptable", "{} bps".format(impact))


# ==========================================================================
# Stage 4 - who actually holds this token?
# ==========================================================================
def gate_distribution_data(snap: LaunchSnapshot, cfg: Config) -> GateResult:
    """Refuse to trade blind on supply concentration.

    Every other gate here treats missing data as a rejection - an unreadable
    mint rejects, an unpriceable round trip rejects. Distribution has to
    follow the same rule, because holder concentration is the strongest scam
    signal available and skipping it neutrally would wave through a token
    with 90% of supply in one wallet on the grounds that we could not look.

    The public Solana RPC rate-limits getTokenLargestAccounts, so on the free
    endpoint this gate rejects everything. That is the correct outcome: it is
    telling you the bot cannot see, not that the tokens are fine. Point the
    config at an endpoint that serves the call.
    """
    dc = cfg.gates.distribution
    if not dc.require_holder_data:
        return _skip("distribution_data", "holder-data requirement disabled in config")
    h = snap.holders
    if not h.available:
        return _reject(
            "distribution_data",
            "cannot read holder distribution - refusing to trade blind",
            h.unavailable_reason or "no holder data",
            "needs an RPC that serves getTokenLargestAccounts",
        )
    return _ok("distribution_data", "holder data available")


def gate_top_holder(snap: LaunchSnapshot, cfg: Config) -> GateResult:
    """One wallet at 15% can end the token in a single transaction."""
    dc = cfg.gates.distribution
    h = snap.holders
    if not h.available:
        return _skip("top_holder", "holder data unavailable")
    if h.top1_share_pct > dc.max_top1_share_pct:
        return _reject(
            "top_holder",
            "single wallet holds enough to end the token alone",
            "{:.1f}%".format(h.top1_share_pct),
            "<= {:.1f}%".format(dc.max_top1_share_pct),
        )
    return _ok("top_holder", "top holder within limit", "{:.1f}%".format(h.top1_share_pct))


def gate_top10_holders(snap: LaunchSnapshot, cfg: Config) -> GateResult:
    """The same risk, distributed to look innocent."""
    dc = cfg.gates.distribution
    h = snap.holders
    if not h.available:
        return _skip("top10_holders", "holder data unavailable")
    if h.top10_share_pct > dc.max_top10_share_pct:
        return _reject(
            "top10_holders",
            "supply concentrated across a small group",
            "{:.1f}%".format(h.top10_share_pct),
            "<= {:.1f}%".format(dc.max_top10_share_pct),
        )
    return _ok("top10_holders", "distribution acceptable", "{:.1f}%".format(h.top10_share_pct))


def gate_bundle_share(snap: LaunchSnapshot, cfg: Config) -> GateResult:
    """Bundling is a technique, not a verdict.

    What decides the trade is how much the launch block took and whether
    those wallets are still holding it.
    """
    dc = cfg.gates.distribution
    b = snap.bundle
    if not b.analysed:
        return _skip("bundle_share", b.note or "bundle analysis unavailable")
    if b.bundle_still_held_pct > dc.max_bundle_share_pct:
        return _reject(
            "bundle_share",
            "launch block still holds too much supply",
            "{:.1f}% held of {:.1f}% bought".format(
                b.bundle_still_held_pct, b.bundle_bought_pct
            ),
            "<= {:.1f}%".format(dc.max_bundle_share_pct),
        )
    return _ok(
        "bundle_share",
        "insider supply within limit",
        "{:.1f}% held across {} wallets".format(b.bundle_still_held_pct, b.bundle_wallets),
    )


def gate_holder_count(snap: LaunchSnapshot, cfg: Config) -> GateResult:
    """Too few holders means no organic demand, only the launch group."""
    dc = cfg.gates.distribution
    n = snap.holders.holder_count
    if n <= 0:
        return _skip("holder_count", "holder count unavailable on this endpoint")
    if n < dc.min_holder_count:
        return _soft(
            "holder_count",
            "few holders - little organic demand yet",
            str(n),
            ">= {}".format(dc.min_holder_count),
        )
    return _ok("holder_count", "holder base present", str(n))


# ==========================================================================
# Deployer reputation
# ==========================================================================
def gate_deployer_blocklist(snap: LaunchSnapshot, cfg: Config) -> GateResult:
    """Serial ruggers reuse infrastructure far more than they should."""
    dc = cfg.gates.deployer
    d = snap.deployer
    if not dc.reject_if_blocklisted:
        return _skip("deployer_blocklist", "check disabled")
    if not d.address:
        return _skip("deployer_blocklist", "deployer unknown")
    if d.blocklisted:
        return _reject("deployer_blocklist", "deployer has rugged before", d.address)
    return _ok("deployer_blocklist", "deployer not blocklisted")


def gate_deployer_age(snap: LaunchSnapshot, cfg: Config) -> GateResult:
    """A fresh wallet funded from a CEX with no history is the standard
    disposable identity. Common enough among honest launches to be a
    size-down rather than a rejection."""
    dc = cfg.gates.deployer
    d = snap.deployer
    if d.funded_within_h is None:
        return _skip("deployer_age", "deployer history unavailable")
    if d.funded_within_h < dc.size_down_if_funded_within_h:
        return _soft(
            "deployer_age",
            "deployer wallet is brand new",
            "{:.1f}h old".format(d.funded_within_h),
            ">= {}h".format(dc.size_down_if_funded_within_h),
        )
    return _ok("deployer_age", "deployer has history", "{:.0f}h old".format(d.funded_within_h))


# ==========================================================================
# Sizing sanity
# ==========================================================================
def gate_pool_share(snap: LaunchSnapshot, cfg: Config) -> GateResult:
    """Our position as a fraction of pool depth. A second, independent read
    on the same risk as exit_impact - if either says we are too big, we are."""
    lc = cfg.gates.liquidity
    liq = snap.market.liquidity_usd
    if liq <= 0:
        return _skip("pool_share", "liquidity unknown")
    size_usd = max(
        cfg.capital.min_position_usd,
        cfg.capital.starting_bankroll_usd * cfg.capital.position_fraction,
    )
    share_bps = int(size_usd / liq * 10_000)
    if share_bps > lc.max_pool_share_bps:
        return _reject(
            "pool_share",
            "position is too large a share of the pool",
            "{} bps".format(share_bps),
            "<= {} bps".format(lc.max_pool_share_bps),
        )
    return _ok("pool_share", "position sized within pool", "{} bps".format(share_bps))


# --------------------------------------------------------------------------
# Registry - grouped by the data each gate needs, cheapest data first.
# --------------------------------------------------------------------------
STAGED_GATES: List[Tuple[Stage, GateFn]] = [
    (Stage.MINT, gate_mint_readable),
    (Stage.MINT, gate_mint_parse),
    (Stage.MINT, gate_mint_authority),
    (Stage.MINT, gate_freeze_authority),
    (Stage.MINT, gate_token2022_extensions),
    (Stage.MINT, gate_transfer_fee),
    (Stage.MARKET, gate_route_exists),
    (Stage.MARKET, gate_round_trip),
    (Stage.MARKET, gate_liquidity),
    (Stage.MARKET, gate_exit_impact),
    (Stage.MARKET, gate_pool_share),
    (Stage.DEPLOYER, gate_deployer_blocklist),
    (Stage.DEPLOYER, gate_deployer_age),
    (Stage.HOLDERS, gate_distribution_data),
    (Stage.HOLDERS, gate_top_holder),
    (Stage.HOLDERS, gate_top10_holders),
    (Stage.HOLDERS, gate_holder_count),
    (Stage.BUNDLE, gate_bundle_share),
]

# Flat view, in the same order. Used by evaluate() and by the tests.
GATES: List[GateFn] = [fn for _, fn in STAGED_GATES]

STAGES: List[Stage] = [Stage.MINT, Stage.MARKET, Stage.DEPLOYER, Stage.HOLDERS, Stage.BUNDLE]

# Rejections that state a permanent fact about the token. A live mint
# authority will still be live in ten minutes; a deployer that has rugged
# before always will have. Once one of these fires the token is finished.
#
# Everything NOT listed here is a snapshot of a moving quantity - depth,
# routability, holder distribution - and says only that the token was not
# tradeable *yet*. Treating those as final is how a bot rejects a token at two
# minutes old for having no liquidity and never notices it graduate.
TERMINAL_GATES = frozenset({
    "mint_parse",
    "mint_authority",
    "freeze_authority",
    "token2022_extensions",
    "transfer_fee",
    "deployer_blocklist",
    "soft_flag_limit",
})


def _run_gate(gate: GateFn, snap: LaunchSnapshot, cfg: Config) -> GateResult:
    try:
        return gate(snap, cfg)
    except Exception as exc:  # noqa: BLE001 - a broken gate must not pass a token
        return _reject(
            getattr(gate, "__name__", "unknown").replace("gate_", ""),
            "gate raised - failing closed",
            "{}: {}".format(type(exc).__name__, exc)[:200],
        )


def run_stage(
    report: GateReport, snap: LaunchSnapshot, cfg: Config, stage: Stage
) -> bool:
    """Run one stage's gates into `report`. False means stop: something rejected.

    Used by the staged pipeline, which interleaves fetching and gating so a
    token that fails a cheap check never costs us the expensive data.
    """
    for gate_stage, gate in STAGED_GATES:
        if gate_stage is not stage:
            continue
        result = _run_gate(gate, snap, cfg)
        report.results.append(result)
        if result.is_reject:
            return False
    return True


def finalise(report: GateReport, cfg: Config) -> GateReport:
    """Apply soft-flag stacking once every stage has run."""
    flags = report.soft_flags
    soft = cfg.gates.soft
    if len(flags) >= soft.max_flags_before_reject:
        report.results.append(
            _reject(
                "soft_flag_limit",
                "too many caution flags on one token",
                "{} flags: {}".format(len(flags), ", ".join(flags)),
                "< {}".format(soft.max_flags_before_reject),
            )
        )
        return report
    report.size_multiplier = soft.size_down_factor ** len(flags)
    return report


def evaluate(snap: LaunchSnapshot, cfg: Config) -> GateReport:
    """Run the whole rule set against a COMPLETE snapshot.

    This is the path used by tests and by `replay`, where all the data has
    already been gathered and there is nothing left to save by short-
    circuiting. Production uses the staged pipeline instead; both share
    _run_gate and finalise, so there is one definition of what each gate does.

    Stops at the first hard reject. Recording later gates would imply we
    checked things we never reached.
    """
    report = GateReport(mint=snap.mint, evaluated_at=time.time())

    for gate in GATES:
        result = _run_gate(gate, snap, cfg)
        report.results.append(result)
        if result.is_reject:
            return report

    return finalise(report, cfg)
