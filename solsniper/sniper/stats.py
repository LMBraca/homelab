"""Performance statistics and the phase gates.

The point of this module is to make it hard to lie to yourself. Two habits
in particular are guarded against here:

  * Reading a win rate off a small sample. At 200 trades a 30% win rate has a
    95% interval spanning roughly 24-37%, which covers both "profitable" and
    "not". The Wilson interval is used rather than the normal approximation
    because the normal one is wrong at exactly the small n and extreme p
    where this matters.

  * Judging on win rate at all. Expectancy per trade is the number that
    decides whether a strategy makes money, and a strategy with a 25% win
    rate can be excellent. Both are reported; expectancy leads.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Dict, List, Optional

from .config import Config
from .models import Trade
from .store import Store


# --------------------------------------------------------------------------
# Interval estimation
# --------------------------------------------------------------------------
def wilson_interval(successes: int, n: int, z: float = 1.96) -> Optional[tuple]:
    """95% Wilson score interval for a proportion.

    Correct at small n and near 0 or 1, where the textbook normal
    approximation produces intervals that run past the ends of [0, 1].
    """
    if n <= 0:
        return None
    p = successes / n
    denom = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / denom
    margin = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return (max(0.0, centre - margin), min(1.0, centre + margin))


@dataclass
class Performance:
    n: int
    wins: int
    win_rate: float
    win_rate_ci: Optional[tuple]
    expectancy_r: float          # mean R-multiple per trade
    expectancy_se: float         # standard error of that mean
    expectancy_ci: Optional[tuple]
    total_pnl_usd: float
    total_fees_usd: float
    gross_win_usd: float
    gross_loss_usd: float
    profit_factor: Optional[float]
    avg_win_r: float
    avg_loss_r: float
    max_win_r: float
    max_loss_r: float
    median_hold_s: float
    exit_reasons: Dict[str, int]

    @property
    def is_profitable(self) -> bool:
        return self.expectancy_r > 0

    @property
    def expectancy_significant(self) -> bool:
        """Is expectancy distinguishable from zero at ~95%?

        A positive mean with an interval straddling zero is not evidence of
        edge; it is evidence of not enough trades.
        """
        ci = self.expectancy_ci
        return bool(ci and ci[0] > 0)


def summarise(trades: List[Trade]) -> Performance:
    n = len(trades)
    if n == 0:
        return Performance(
            0, 0, 0.0, None, 0.0, 0.0, None, 0.0, 0.0, 0.0, 0.0, None,
            0.0, 0.0, 0.0, 0.0, 0.0, {},
        )

    rs = [t.r_multiple for t in trades]
    wins = [t for t in trades if t.pnl_usd > 0]
    losses = [t for t in trades if t.pnl_usd <= 0]

    mean_r = sum(rs) / n
    if n > 1:
        variance = sum((r - mean_r) ** 2 for r in rs) / (n - 1)
        se = math.sqrt(variance / n)
    else:
        se = 0.0

    gross_win = sum(t.pnl_usd for t in wins)
    gross_loss = abs(sum(t.pnl_usd for t in losses))

    holds = sorted(t.hold_s for t in trades)
    median_hold = holds[n // 2] if n % 2 else (holds[n // 2 - 1] + holds[n // 2]) / 2

    reasons: Dict[str, int] = {}
    for t in trades:
        reasons[t.exit_reason] = reasons.get(t.exit_reason, 0) + 1

    return Performance(
        n=n,
        wins=len(wins),
        win_rate=len(wins) / n,
        win_rate_ci=wilson_interval(len(wins), n),
        expectancy_r=mean_r,
        expectancy_se=se,
        expectancy_ci=(mean_r - 1.96 * se, mean_r + 1.96 * se) if se > 0 else None,
        total_pnl_usd=sum(t.pnl_usd for t in trades),
        total_fees_usd=sum(t.fees_usd for t in trades),
        gross_win_usd=gross_win,
        gross_loss_usd=gross_loss,
        profit_factor=(gross_win / gross_loss) if gross_loss > 0 else None,
        avg_win_r=(sum(t.r_multiple for t in wins) / len(wins)) if wins else 0.0,
        avg_loss_r=(sum(t.r_multiple for t in losses) / len(losses)) if losses else 0.0,
        max_win_r=max(rs),
        max_loss_r=min(rs),
        median_hold_s=median_hold,
        exit_reasons=reasons,
    )


# --------------------------------------------------------------------------
# Phase gates
# --------------------------------------------------------------------------
@dataclass
class PhaseGate:
    phase: int
    name: str
    passed: bool
    detail: str
    blocking: bool = True


def evaluate_phase_gates(cfg: Config, store: Store) -> List[PhaseGate]:
    """Where the project actually stands. A gate that can never fail is
    decoration, so each of these can genuinely send you backwards."""
    pg = cfg.phase_gates
    gates: List[PhaseGate] = []

    # --- Phase 1: enough recorded reality to test against ---
    launches = store.count_launches()
    gates.append(
        PhaseGate(
            1,
            "launches captured",
            launches >= pg.p1_min_launches,
            "{:,} / {:,}".format(launches, pg.p1_min_launches),
        )
    )
    snapshots = store.conn.execute("SELECT COUNT(*) c FROM snapshots").fetchone()["c"]
    gates.append(
        PhaseGate(
            1,
            "snapshots replayable",
            snapshots > 0,
            "{:,} stored".format(snapshots),
        )
    )

    # --- Phase 2: paper edge, with enough trades to believe it ---
    paper = summarise(store.trades("paper"))
    gates.append(
        PhaseGate(
            2,
            "paper trades",
            paper.n >= pg.p2_min_paper_trades,
            "{:,} / {:,}".format(paper.n, pg.p2_min_paper_trades),
        )
    )
    gates.append(
        PhaseGate(
            2,
            "paper expectancy positive",
            paper.expectancy_r > 0,
            "{:+.3f}R per trade".format(paper.expectancy_r),
        )
    )
    gates.append(
        PhaseGate(
            2,
            "expectancy distinguishable from zero",
            paper.expectancy_significant,
            (
                "95% CI [{:+.3f}, {:+.3f}]".format(*paper.expectancy_ci)
                if paper.expectancy_ci
                else "not enough trades"
            ),
        )
    )

    # --- Phase 3: live tracks paper ---
    live = summarise(store.trades("live"))
    gates.append(
        PhaseGate(
            3,
            "live trades",
            live.n >= pg.p3_min_live_trades,
            "{:,} / {:,}".format(live.n, pg.p3_min_live_trades),
        )
    )
    if live.n > 0 and paper.n > 0 and abs(paper.expectancy_r) > 1e-9:
        divergence = abs(live.expectancy_r - paper.expectancy_r) / abs(paper.expectancy_r) * 100.0
        gates.append(
            PhaseGate(
                3,
                "live within {:.0f}% of paper".format(pg.p3_max_divergence_pct),
                divergence <= pg.p3_max_divergence_pct,
                "live {:+.3f}R vs paper {:+.3f}R ({:.0f}% apart)".format(
                    live.expectancy_r, paper.expectancy_r, divergence
                ),
            )
        )
    else:
        gates.append(
            PhaseGate(3, "live within tolerance of paper", False, "no live trades yet")
        )

    # --- Phase 4: does it survive a change of weather? ---
    gates.append(
        PhaseGate(
            4,
            "positive across regimes",
            _regime_consistent(store.trades("live")),
            _regime_detail(store.trades("live")),
        )
    )
    return gates


def _split_halves(trades: List[Trade]):
    if len(trades) < 20:
        return None, None
    ordered = sorted(trades, key=lambda t: t.closed_at)
    mid = len(ordered) // 2
    return ordered[:mid], ordered[mid:]


def _regime_consistent(trades: List[Trade]) -> bool:
    """Crude but honest: split the record in half chronologically and require
    both halves to be positive. One good week is not an edge."""
    first, second = _split_halves(trades)
    if not first:
        return False
    return summarise(first).expectancy_r > 0 and summarise(second).expectancy_r > 0


def _regime_detail(trades: List[Trade]) -> str:
    first, second = _split_halves(trades)
    if not first:
        return "needs 20+ live trades to split"
    return "first half {:+.3f}R, second half {:+.3f}R".format(
        summarise(first).expectancy_r, summarise(second).expectancy_r
    )


def current_phase(gates: List[PhaseGate]) -> int:
    """The highest phase whose gates are all green, plus one."""
    for phase in (1, 2, 3, 4):
        phase_gates = [g for g in gates if g.phase == phase]
        if phase_gates and not all(g.passed for g in phase_gates):
            return phase
    return 4
