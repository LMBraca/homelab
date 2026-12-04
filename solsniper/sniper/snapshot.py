"""Snapshot assembly.

Gathers everything known about a token at one instant into a LaunchSnapshot,
which is the only input the gate engine accepts. Keeping collection and
judgement in separate modules means a snapshot can be replayed through a
changed rule set later - which is exactly what Phase 2 does.
"""

from __future__ import annotations

import logging
import time
from typing import Optional, Tuple

from .analysis import DeployerRegistry, analyse_bundle, analyse_deployer, analyse_holders
from .config import Config
from .constants import LAMPORTS_PER_SOL, TOKEN_2022_PROGRAM, TOKEN_PROGRAM
from .jupiter import JupiterClient, probe_depth, probe_round_trip
from .models import (
    BundleStats,
    DeployerFacts,
    GateReport,
    HolderStats,
    Launch,
    LaunchSnapshot,
    MarketFacts,
    MintFacts,
)
from .rpc import RpcClient, RpcError
from .token2022 import MintParseError, decode_account_data, parse_mint

log = logging.getLogger(__name__)


class SnapshotBuilder:
    def __init__(
        self,
        cfg: Config,
        rpc: RpcClient,
        jup: JupiterClient,
        registry: DeployerRegistry,
    ):
        self.cfg = cfg
        self.rpc = rpc
        self.jup = jup
        self.registry = registry
        self.sol_price_usd = cfg.friction.sol_price_usd

    async def refresh_sol_price(self) -> float:
        price = await self.jup.sol_price_usd()
        if price and price > 0:
            self.sol_price_usd = price
        return self.sol_price_usd

    # -- staged construction ---------------------------------------------
    def blank(self, launch: Launch) -> LaunchSnapshot:
        """A snapshot with nothing filled in yet.

        Every placeholder is deliberately in its most pessimistic state - no
        route, no holder data - so that a stage which never runs can only ever
        cause a rejection, never an accidental pass.
        """
        now = time.time()
        return LaunchSnapshot(
            mint=launch.mint,
            venue=launch.venue,
            captured_at=now,
            age_s=now - launch.detected_at,
            mint_facts=MintFacts(
                mint=launch.mint,
                program=TOKEN_PROGRAM,
                decimals=0,
                supply=0,
                mint_authority=None,
                freeze_authority=None,
                is_initialized=False,
                parse_error="not fetched",
            ),
            market=MarketFacts(0.0, 0.0, 0, False, sim_error="not fetched"),
            holders=HolderStats(
                0, 0.0, 0.0, incomplete=True, available=False,
                unavailable_reason="not fetched",
            ),
            bundle=BundleStats(0, 0.0, 0.0, analysed=False, note="not fetched"),
            deployer=DeployerFacts(address=launch.deployer),
        )

    async def fill_stage(
        self, snap: LaunchSnapshot, launch: Launch, position_usd: float, stage: "Stage"
    ) -> None:
        """Fetch exactly the data one stage needs, in place."""
        from .gates import Stage

        if stage is Stage.MINT:
            snap.mint_facts = await self._mint_facts(launch.mint)
            if snap.mint_facts.parse_error:
                snap.errors.append(snap.mint_facts.parse_error)

        elif stage is Stage.MARKET:
            snap.market = await self._market_facts(snap.mint_facts, position_usd)
            if snap.market.sim_error:
                snap.errors.append(snap.market.sim_error)

        elif stage is Stage.DEPLOYER:
            # Polling discovery gives us the mint but not who made it, so the
            # deployer is resolved here rather than at discovery time. That is
            # the better place for it anyway: only tokens that already cleared
            # the mint and market gates get this far, so we pay one RPC call
            # for the few percent that matter instead of for every launch.
            deployer = launch.deployer or await self._resolve_deployer(launch.mint)
            snap.deployer = await analyse_deployer(self.rpc, deployer, self.registry)

        elif stage is Stage.HOLDERS:
            if snap.mint_facts.supply > 0:
                snap.holders = await analyse_holders(
                    self.rpc,
                    launch.mint,
                    snap.mint_facts.supply,
                    count_holders=self.cfg.gates.distribution.enable_holder_count,
                )
            else:
                snap.holders = HolderStats(
                    0, 0.0, 0.0, incomplete=True, available=False,
                    unavailable_reason="unknown supply",
                )

        elif stage is Stage.BUNDLE:
            if snap.mint_facts.supply > 0:
                snap.bundle = await analyse_bundle(
                    self.rpc,
                    launch.mint,
                    snap.mint_facts.supply,
                    max_sigs=self.cfg.gates.distribution.bundle_scan_max_sigs,
                    enabled=self.cfg.gates.distribution.enable_bundle_analysis,
                )
            else:
                snap.bundle = BundleStats(
                    0, 0.0, 0.0, analysed=False, note="unknown supply"
                )

        snap.stages_completed = max(snap.stages_completed, int(stage))

    async def _resolve_deployer(self, mint: str) -> Optional[str]:
        """Who created this mint, from its oldest transaction.

        Discovery by polling returns the token but not its creator. Rather
        than fetching that for every launch seen, it is resolved lazily here
        - by which point the token has already survived the mint and market
        gates, so the call is spent on something worth knowing about.

        Returns None on any failure; the deployer gates then skip, which is
        the same behaviour as an unknown deployer has always had.
        """
        try:
            sigs = await self.rpc.get_signatures_for_address(mint, limit=1000)
        except RpcError as exc:
            log.debug("deployer lookup failed for %s: %s", mint[:8], exc)
            return None
        if not sigs:
            return None
        oldest = min(sigs, key=lambda s: s.get("slot") or 0)
        try:
            tx = await self.rpc.get_transaction(oldest["signature"])
        except RpcError:
            return None
        if not isinstance(tx, dict):
            return None
        message = ((tx.get("transaction") or {}).get("message") or {})
        for acct in message.get("accountKeys") or []:
            if isinstance(acct, dict) and acct.get("signer"):
                return acct.get("pubkey")
        return None

    async def build(self, launch: Launch, position_usd: float) -> LaunchSnapshot:
        """Assemble a COMPLETE snapshot, every stage, regardless of rejections.

        Used by `check`, where you want to see every gate's verdict on one
        token and the RPC cost does not matter. The engine uses the staged
        pipeline instead - see evaluate_staged().

        Never raises: failures become recorded errors so the gate engine can
        reject on missing data rather than crash on it.
        """
        from .gates import STAGES

        snap = self.blank(launch)
        for stage in STAGES:
            await self.fill_stage(snap, launch, position_usd, stage)
        return snap

    # -- pieces -----------------------------------------------------------
    async def _mint_facts(self, mint: str) -> MintFacts:
        empty = MintFacts(
            mint=mint,
            program=TOKEN_PROGRAM,
            decimals=0,
            supply=0,
            mint_authority=None,
            freeze_authority=None,
            is_initialized=False,
        )
        try:
            value = await self.rpc.get_account_info(mint)
        except RpcError as exc:
            # Infrastructure failing says nothing about the token. Marking this
            # as a fetch failure keeps it out of the terminal rejection path,
            # so a rate limit cannot permanently retire a perfectly good mint -
            # which is exactly what happened to 719 tokens in one run.
            empty.parse_error = "mint account read failed: {}".format(exc)[:200]
            empty.fetch_failed = True
            return empty

        if not value:
            # Ambiguous this early: the account may simply not have propagated
            # yet. Treated as a fetch failure so it earns another look.
            empty.parse_error = "mint account not found"
            empty.fetch_failed = True
            return empty

        program = value.get("owner") or TOKEN_PROGRAM
        if program not in (TOKEN_PROGRAM, TOKEN_2022_PROGRAM):
            empty.program = program
            empty.parse_error = "mint owned by unexpected program: {}".format(program)
            return empty

        try:
            raw = decode_account_data(value)
            parsed = parse_mint(raw)
        except (MintParseError, Exception) as exc:  # noqa: BLE001 - parse must never crash a run
            empty.program = program
            empty.parse_error = "mint parse failed: {}".format(exc)[:200]
            return empty

        return MintFacts(
            mint=mint,
            program=program,
            decimals=parsed.decimals,
            supply=parsed.supply,
            mint_authority=parsed.mint_authority,
            freeze_authority=parsed.freeze_authority,
            is_initialized=parsed.is_initialized,
            extensions=parsed.extensions,
            transfer_fee_bps=parsed.transfer_fee_bps,
            transfer_fee_authority=parsed.transfer_fee_authority,
        )

    async def _market_facts(self, mf: MintFacts, position_usd: float) -> MarketFacts:
        """Price, exit impact and depth, all measured from live quotes.

        Two separate measurements, at two different sizes, because they answer
        two different questions:

          * exit impact, quoted at OUR size - what it costs us to leave.
          * depth, quoted at a much larger probe size - whether the pool is
            substantial enough that someone else cannot drain it out from
            under us. Our own size is far too small to measure this; see
            probe_depth().

        Both are AMM-agnostic, because a router quote does not care which
        program holds the liquidity.
        """
        if mf.supply <= 0 or not mf.is_initialized:
            return MarketFacts(0.0, 0.0, 0, False, sim_error="mint not tradeable")

        sol_in = int(position_usd / max(self.sol_price_usd, 1e-9) * LAMPORTS_PER_SOL)
        if sol_in <= 0:
            return MarketFacts(0.0, 0.0, 0, False, sim_error="position size rounds to zero")

        rt = await probe_round_trip(
            self.jup,
            mint=mf.mint,
            decimals=mf.decimals,
            sol_in_lamports=sol_in,
            entry_slippage_bps=self.cfg.exits.entry_slippage_bps,
            exit_slippage_bps=self.cfg.exits.exit_slippage_bps,
            sol_price_usd=self.sol_price_usd,
        )

        if not rt.sellable:
            return MarketFacts(
                liquidity_usd=0.0,
                price_usd=0.0,
                exit_price_impact_bps=0,
                route_exists=False,
                round_trip_simulated=True,
                sim_error=rt.error,
            )

        # Depth is measured with a separate, much larger probe. See
        # probe_depth() for why our own size cannot measure it.
        depth = await probe_depth(
            self.jup,
            mint=mf.mint,
            tokens_for_position=rt.tokens_for_position,
            position_usd=position_usd,
            probe_usd=self.cfg.gates.liquidity.probe_size_usd,
            slippage_bps=self.cfg.exits.exit_slippage_bps,
        )
        sim_error = None
        if depth is None:
            depth = 0.0
            sim_error = "depth probe unavailable"

        return MarketFacts(
            liquidity_usd=depth,
            price_usd=rt.price_usd or 0.0,
            exit_price_impact_bps=rt.sell_impact_bps,
            route_exists=True,
            round_trip_return_pct=rt.return_pct,
            round_trip_simulated=True,
            sim_error=sim_error,
        )


# --------------------------------------------------------------------------
# Staged pipeline
# --------------------------------------------------------------------------
async def evaluate_staged(
    builder: SnapshotBuilder,
    launch: Launch,
    position_usd: float,
    cfg: Config,
) -> Tuple[LaunchSnapshot, GateReport]:
    """Fetch and gate in alternating steps, stopping at the first rejection.

    This is the production path. It exists because gathering everything before
    checking anything is expensive in exactly the wrong direction: the
    majority of tokens fail on mint or freeze authority, which costs one RPC
    call to read, and doing the holder analysis first spends roughly twenty
    credits to learn something we then throw away.

    Ordering is by data cost, not by importance - see gates.Stage. The verdict
    is identical to evaluate(); only the RPC bill differs.
    """
    from .gates import STAGES, finalise, run_stage

    snap = builder.blank(launch)
    report = GateReport(mint=launch.mint, evaluated_at=time.time())

    for stage in STAGES:
        try:
            await builder.fill_stage(snap, launch, position_usd, stage)
        except Exception as exc:  # noqa: BLE001 - a fetch failure is a rejection
            snap.errors.append("{} fetch failed: {}".format(stage.name, exc)[:200])
            log.debug("stage %s failed for %s: %s", stage.name, launch.mint[:8], exc)

        if not run_stage(report, snap, cfg, stage):
            return snap, report

    return snap, finalise(report, cfg)
