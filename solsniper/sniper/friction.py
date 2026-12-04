"""The friction model.

This is Part One of the research brief expressed as code. It is used in two
places, and using the same model in both is the whole point:

  * The paper executor charges simulated fills with it, so paper PnL is not
    a fantasy that ignores what trading actually costs.
  * The gate engine and CLI use it to state the break-even move a position
    must clear before it is worth opening.

Most of the cost is FIXED per trade rather than proportional. That is what
makes small accounts structurally disadvantaged: a Jito tip costs the same
on a $10 position as on a $10,000 one.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from .config import FrictionConfig
from .constants import LAMPORTS_PER_SOL


@dataclass
class FrictionBreakdown:
    """Per-leg and round-trip costs, in USD, itemised."""

    base_fee_usd: float
    priority_fee_usd: float
    jito_tip_usd: float
    ata_rent_usd: float
    terminal_fee_usd: float
    amm_fee_usd: float
    slippage_usd: float

    @property
    def fixed_usd(self) -> float:
        """Costs that do not scale with position size."""
        return (
            self.base_fee_usd
            + self.priority_fee_usd
            + self.jito_tip_usd
            + self.ata_rent_usd
        )

    @property
    def proportional_usd(self) -> float:
        return self.terminal_fee_usd + self.amm_fee_usd + self.slippage_usd

    @property
    def total_usd(self) -> float:
        return self.fixed_usd + self.proportional_usd

    def as_pct_of(self, position_usd: float) -> float:
        if position_usd <= 0:
            return 0.0
        return self.total_usd / position_usd * 100.0

    def itemised(self, position_usd: float) -> str:
        rows = [
            ("base fees", self.base_fee_usd),
            ("priority fees", self.priority_fee_usd),
            ("jito tips", self.jito_tip_usd),
            ("ATA rent", self.ata_rent_usd),
            ("terminal fee", self.terminal_fee_usd),
            ("AMM take", self.amm_fee_usd),
            ("slippage", self.slippage_usd),
        ]
        width = max(len(name) for name, _ in rows)
        lines = [
            "  {:<{w}}  ${:>7.4f}  {:>6.2f}%".format(
                name, val, (val / position_usd * 100.0) if position_usd else 0.0, w=width
            )
            for name, val in rows
        ]
        lines.append("  {:-<{w}}  {:->9}  {:->7}".format("", "", "", w=width))
        lines.append(
            "  {:<{w}}  ${:>7.4f}  {:>6.2f}%".format(
                "TOTAL", self.total_usd, self.as_pct_of(position_usd), w=width
            )
        )
        return "\n".join(lines)


class FrictionModel:
    def __init__(self, cfg: FrictionConfig, sol_price_usd: Optional[float] = None):
        self.cfg = cfg
        self.sol_price_usd = sol_price_usd or cfg.sol_price_usd

    def update_sol_price(self, price_usd: float) -> None:
        if price_usd > 0:
            self.sol_price_usd = price_usd

    def _lamports_usd(self, lamports: int) -> float:
        return lamports / LAMPORTS_PER_SOL * self.sol_price_usd

    @property
    def priority_fee_lamports(self) -> int:
        """ceil(CU price x CU limit / 1e6). Charged on the CU limit you
        request, not the CU you actually consume."""
        c = self.cfg
        return -(-c.priority_fee_micro_lamports * c.compute_unit_limit // 1_000_000)

    def leg_cost(
        self,
        position_usd: float,
        slippage_bps: Optional[int] = None,
        is_entry: bool = True,
        creates_ata: bool = False,
    ) -> FrictionBreakdown:
        """Cost of one leg (a buy or a sell)."""
        c = self.cfg
        if slippage_bps is None:
            slippage_bps = (
                c.assumed_slippage_bps_entry if is_entry else c.assumed_slippage_bps_exit
            )

        # ATA rent is only genuinely spent if we never reclaim it. Closing the
        # account on exit turns this from a cost into a float.
        rent_usd = 0.0
        if creates_ata and not c.reclaim_ata_rent:
            rent_usd = self._lamports_usd(c.ata_rent_lamports)

        return FrictionBreakdown(
            base_fee_usd=self._lamports_usd(c.base_fee_lamports),
            priority_fee_usd=self._lamports_usd(self.priority_fee_lamports),
            jito_tip_usd=self._lamports_usd(c.jito_tip_lamports),
            ata_rent_usd=rent_usd,
            terminal_fee_usd=position_usd * c.terminal_fee_bps / 10_000.0,
            amm_fee_usd=position_usd * c.amm_take_bps / 10_000.0,
            slippage_usd=position_usd * slippage_bps / 10_000.0,
        )

    def explicit_leg_cost(
        self, position_usd: float, creates_ata: bool = False
    ) -> FrictionBreakdown:
        """Costs a live router quote does NOT already contain.

        A Jupiter quote's out_amount is net of the AMM's take and of the price
        impact our own order causes. Charging amm_fee and slippage again on
        top of a quoted fill would double-count them, so a fill priced from a
        real quote is charged only what the quote cannot see: network fees,
        tips, rent, and any terminal cut.

        Use this for executing fills. Use round_trip() for planning, where
        there is no quote and every cost must be modelled.
        """
        c = self.cfg
        rent_usd = 0.0
        if creates_ata and not c.reclaim_ata_rent:
            rent_usd = self._lamports_usd(c.ata_rent_lamports)
        return FrictionBreakdown(
            base_fee_usd=self._lamports_usd(c.base_fee_lamports),
            priority_fee_usd=self._lamports_usd(self.priority_fee_lamports),
            jito_tip_usd=self._lamports_usd(c.jito_tip_lamports),
            ata_rent_usd=rent_usd,
            terminal_fee_usd=position_usd * c.terminal_fee_bps / 10_000.0,
            amm_fee_usd=0.0,   # already inside the quote
            slippage_usd=0.0,  # already inside the quote
        )

    def round_trip(
        self,
        position_usd: float,
        entry_slippage_bps: Optional[int] = None,
        exit_slippage_bps: Optional[int] = None,
    ) -> FrictionBreakdown:
        """Full buy-and-sell cost. The number that decides whether a target
        is worth taking."""
        buy = self.leg_cost(
            position_usd, entry_slippage_bps, is_entry=True, creates_ata=True
        )
        sell = self.leg_cost(position_usd, exit_slippage_bps, is_entry=False)
        # One ATA close reclaims the rent; the close transaction costs a base fee.
        close_fee = (
            self._lamports_usd(self.cfg.base_fee_lamports)
            if self.cfg.reclaim_ata_rent
            else 0.0
        )
        return FrictionBreakdown(
            base_fee_usd=buy.base_fee_usd + sell.base_fee_usd + close_fee,
            priority_fee_usd=buy.priority_fee_usd + sell.priority_fee_usd,
            jito_tip_usd=buy.jito_tip_usd + sell.jito_tip_usd,
            ata_rent_usd=buy.ata_rent_usd + sell.ata_rent_usd,
            terminal_fee_usd=buy.terminal_fee_usd + sell.terminal_fee_usd,
            amm_fee_usd=buy.amm_fee_usd + sell.amm_fee_usd,
            slippage_usd=buy.slippage_usd + sell.slippage_usd,
        )

    def breakeven_move_pct(
        self,
        position_usd: float,
        entry_slippage_bps: Optional[int] = None,
        exit_slippage_bps: Optional[int] = None,
    ) -> float:
        """Gross move the token must make for the trade to net zero.

        Friction of F on a position of P leaves P-F working, so the token
        must appreciate by P/(P-F) - 1 to return the original P.
        """
        friction = self.round_trip(position_usd, entry_slippage_bps, exit_slippage_bps)
        remaining = position_usd - friction.total_usd
        if remaining <= 0:
            return float("inf")
        return (position_usd / remaining - 1.0) * 100.0

    def breakeven_win_rate(
        self,
        position_usd: float,
        take_profit_pct: float,
        stop_loss_pct: float,
        entry_slippage_bps: Optional[int] = None,
        exit_slippage_bps: Optional[int] = None,
    ) -> Optional[float]:
        """Win rate needed to break even at a given target and stop.

        p = L / (G + L), with G and L net of friction. Returns None when the
        target does not even clear its own costs - at which point no win rate
        saves it, because the winners lose money too.
        """
        friction = self.round_trip(position_usd, entry_slippage_bps, exit_slippage_bps)
        friction_pct = friction.as_pct_of(position_usd)
        net_gain = take_profit_pct - friction_pct
        net_loss = stop_loss_pct + friction_pct
        if net_gain <= 0:
            return None
        return net_loss / (net_gain + net_loss) * 100.0
