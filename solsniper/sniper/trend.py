"""Per-position price trend.

Pure maths over a rolling window of price samples. No I/O, no config, no
decisions - positions.py asks it questions and applies the rules. Keeping it
pure is what makes the exit logic testable against synthetic price paths
instead of against the market.

Why this replaces a clock: a time stop asks "has it been 90 seconds?", which
is a proxy for the question that actually matters - "is this still going
anywhere?". Measuring the price directly answers that, and answers it early
when a token rolls over, which is the whole point of getting out before the
decline.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from typing import Deque, Optional, Tuple


@dataclass
class Trend:
    """A rolling price history for one position."""

    entry_price: float
    max_samples: int = 400
    samples: Deque[Tuple[float, float]] = field(default_factory=deque)
    peak_price: float = 0.0
    peak_at: float = 0.0
    trough_price: float = 0.0

    def __post_init__(self) -> None:
        if self.peak_price <= 0:
            self.peak_price = self.entry_price
        if self.trough_price <= 0:
            self.trough_price = self.entry_price
        if not isinstance(self.samples, deque):
            self.samples = deque(self.samples)

    # -- ingest -----------------------------------------------------------
    def observe(self, at: float, price: float) -> None:
        if price <= 0:
            return
        self.samples.append((at, price))
        while len(self.samples) > self.max_samples:
            self.samples.popleft()
        if price > self.peak_price:
            self.peak_price = price
            self.peak_at = at
        if price < self.trough_price:
            self.trough_price = price

    def window(self, seconds: float) -> list:
        if not self.samples:
            return []
        cutoff = self.samples[-1][0] - seconds
        return [(t, p) for t, p in self.samples if t >= cutoff]

    # -- levels -----------------------------------------------------------
    @property
    def last_price(self) -> Optional[float]:
        return self.samples[-1][1] if self.samples else None

    def gain_pct(self, price: Optional[float] = None) -> float:
        """Current profit against entry, in percent."""
        p = price if price is not None else self.last_price
        if not p or self.entry_price <= 0:
            return 0.0
        return (p / self.entry_price - 1.0) * 100.0

    @property
    def peak_gain_pct(self) -> float:
        if self.entry_price <= 0:
            return 0.0
        return (self.peak_price / self.entry_price - 1.0) * 100.0

    def giveback_pct(self, price: Optional[float] = None) -> Optional[float]:
        """How much of the peak GAIN has been handed back, in percent of that
        gain.

        Measured against the gain rather than the price, because that is what
        a trader actually cares about: a token that ran +80% and is now +40%
        has surrendered half its move, whether or not the price fell far in
        absolute terms. None when the position never went into profit - there
        is nothing to give back.
        """
        peak = self.peak_gain_pct
        if peak <= 0:
            return None
        now = self.gain_pct(price)
        return max(0.0, (peak - now) / peak * 100.0)

    # -- motion -----------------------------------------------------------
    def velocity_pct_per_min(self, seconds: float) -> Optional[float]:
        """Least-squares slope of price over the window, as % of mean price
        per minute.

        A regression rather than first-to-last, because polls are noisy: one
        bad quote at either end of the window would otherwise invent a trend
        that is not there, and this number decides whether to sell.
        """
        pts = self.window(seconds)
        if len(pts) < 3:
            return None
        t0 = pts[0][0]
        xs = [t - t0 for t, _ in pts]
        ys = [p for _, p in pts]
        n = len(pts)
        mx = sum(xs) / n
        my = sum(ys) / n
        var = sum((x - mx) ** 2 for x in xs)
        if var <= 0 or my <= 0:
            return None
        slope = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / var
        return slope / my * 100.0 * 60.0

    def is_stalled(self, seconds: float, band_pct: float) -> bool:
        """Has the price gone nowhere across the whole window?

        This is the honest version of the time stop: not "it has been N
        seconds" but "it has been N seconds AND nothing happened in any of
        them". Requires the window to be genuinely covered, so a position is
        never called dead on two samples.
        """
        pts = self.window(seconds)
        if len(pts) < 3:
            return False
        if pts[-1][0] - pts[0][0] < seconds * 0.8:
            return False  # window not actually covered yet
        lo = min(p for _, p in pts)
        hi = max(p for _, p in pts)
        if lo <= 0:
            return False
        return (hi / lo - 1.0) * 100.0 <= band_pct

    def rolled_over(
        self, seconds: float, velocity_threshold_pct_per_min: float
    ) -> bool:
        """Was it climbing, and is it now falling hard?

        Both halves matter. Falling alone is noise on a memecoin; falling
        after a run is the rug or the top, and that is the moment the whole
        strategy exists to catch.
        """
        v = self.velocity_pct_per_min(seconds)
        if v is None:
            return False
        return self.peak_gain_pct > 0 and v <= velocity_threshold_pct_per_min
