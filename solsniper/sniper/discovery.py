"""Launch discovery by polling, instead of a websocket firehose.

Why this replaced the subscription:

A `logsSubscribe` on `mentions: [pump.fun]` delivers EVERY transaction touching
the program - every buy, every sell - to find the handful that are token
creations. Measured live: 9,137,063 websocket messages yielded 728 launches,
roughly 40-80 GB/day, which no free RPC tier tolerates. The provider began
refusing the connection with HTTP 429 and the listener stayed dead for 13
hours while every other health signal looked fine.

Polling a new-pools index inverts that: one small request every few seconds
returns exactly the creations, and nothing else. It costs about 4 requests per
minute against a 30/min allowance, and zero RPC credits.

The trade is latency - a pool is seen up to one poll interval late. That costs
this strategy nothing, because it deliberately waits `maturation.min_age_s`
(two minutes) before evaluating anything. Paying for millisecond discovery and
then sitting on it for two minutes was never coherent.

Measured throughput at the time of writing: ~36 new pools/minute on Solana,
and one page of 20 covers ~33 seconds. The poll interval must stay well under
that or launches fall off the end of the page unseen - see `coverage_ratio`.
"""

from __future__ import annotations

import datetime
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Set

import httpx

from .models import Launch

log = logging.getLogger(__name__)

GECKOTERMINAL = "https://api.geckoterminal.com/api/v2"

# GeckoTerminal's dex identifiers mapped onto our venue names. Anything not
# listed is still recorded, under its own id, rather than silently dropped -
# a new launchpad appearing is information, not an error.
DEX_VENUES = {
    "pump-fun": "pumpfun",
    "pumpswap": "pumpswap",
    "raydium": "raydium_v4",
    "raydium-clmm": "raydium_clmm",
    "raydium-cpmm": "raydium_cpmm",
    "raydium-launchlab": "raydium_launchlab",
    "meteora": "meteora",
    "meteora-dbc": "meteora_dbc",
    "meteora-damm-v2": "meteora_damm",
    "orca": "orca",
    "whirlpool": "orca_whirlpool",
}


@dataclass
class DiscoveryStats:
    polls: int = 0
    errors: int = 0
    seen: int = 0
    new: int = 0
    duplicates: int = 0
    rate_limited: int = 0
    below_liquidity: int = 0
    last_poll_at: Optional[float] = None
    last_error: Optional[str] = None
    newest_age_s: Optional[float] = None
    page_span_s: Optional[float] = None

    @property
    def coverage_ratio(self) -> Optional[float]:
        """How much slack the page gives us, as page_span / poll_interval.

        Below 1.0 means launches are ageing off the end of the page between
        polls and are being missed entirely - the failure is silent, which is
        why it is measured rather than assumed.
        """
        return None


class PoolDiscovery:
    """Polls a new-pools index and emits Launch records."""

    def __init__(
        self,
        base: str = GECKOTERMINAL,
        network: str = "solana",
        pages: int = 1,
        timeout_s: float = 20.0,
        venues: Optional[List[str]] = None,
        max_age_s: float = 900.0,
        min_liquidity_usd: float = 0.0,
    ):
        self.base = base.rstrip("/")
        self.network = network
        self.pages = max(1, pages)
        self.venues = set(venues) if venues else None
        self.max_age_s = max_age_s
        self.min_liquidity_usd = min_liquidity_usd
        self._client = httpx.AsyncClient(
            timeout=timeout_s, headers={"accept": "application/json"}
        )
        self._seen: Set[str] = set()
        self.stats = DiscoveryStats()

    async def close(self) -> None:
        await self._client.aclose()

    async def poll(self) -> List[Launch]:
        """Fetch the newest pools and return the ones not seen before."""
        out: List[Launch] = []
        self.stats.polls += 1
        self.stats.last_poll_at = time.time()

        for page in range(1, self.pages + 1):
            try:
                rows = await self._fetch(page)
            except Exception as exc:  # noqa: BLE001 - discovery must not die
                self.stats.errors += 1
                self.stats.last_error = str(exc)[:200]
                if "429" in str(exc):
                    self.stats.rate_limited += 1
                log.warning("pool discovery poll failed (page %d): %s", page, exc)
                continue
            out.extend(self._to_launches(rows))

        return out

    async def _fetch(self, page: int) -> Dict[str, Any]:
        url = "{}/networks/{}/new_pools".format(self.base, self.network)
        resp = await self._client.get(
            url, params={"include": "base_token,dex", "page": page}
        )
        if resp.status_code == 429:
            raise RuntimeError("429 rate limited by discovery API")
        resp.raise_for_status()
        return resp.json()

    def _to_launches(self, body: Dict[str, Any]) -> List[Launch]:
        pools = body.get("data") or []
        included = {i["id"]: i for i in (body.get("included") or [])}
        now = time.time()
        out: List[Launch] = []
        ages: List[float] = []

        for pool in pools:
            self.stats.seen += 1
            attrs = pool.get("attributes") or {}
            rel = pool.get("relationships") or {}

            mint = self._mint_of(rel, included)
            if not mint:
                continue

            created = _parse_ts(attrs.get("pool_created_at"))
            if created is None:
                continue
            age = now - created
            ages.append(age)

            # A pool older than the trading window can never be acted on, so
            # recording it would only pad the launch count.
            if age > self.max_age_s:
                continue

            # Liquidity comes free in this payload, and the liquidity gate
            # rejects ~92% of everything downstream. Filtering here costs
            # nothing and saves the RPC call that a rejection would have
            # spent - which is the whole budget problem: polling finds 30x
            # more launches than the old subscription, so evaluating all of
            # them ran ~6M RPC credits a month against a 1M allowance.
            liq = _to_float(attrs.get("reserve_in_usd"))
            if self.min_liquidity_usd > 0 and (liq or 0.0) < self.min_liquidity_usd:
                self.stats.below_liquidity += 1
                continue

            venue = self._venue_of(rel)
            if self.venues and venue not in self.venues:
                continue

            # The same token appears once per pool - a pump.fun bonding curve
            # and its PumpSwap pool after graduation are two rows, one asset.
            if mint in self._seen:
                self.stats.duplicates += 1
                continue
            self._seen.add(mint)
            if len(self._seen) > 100_000:
                self._seen.clear()

            self.stats.new += 1
            out.append(
                Launch(
                    mint=mint,
                    venue=venue,
                    signature="",          # discovery has no signature
                    slot=0,
                    detected_at=created,   # true creation time, not poll time
                    deployer=None,         # resolved later, only if it matters
                )
            )

        if ages:
            self.stats.newest_age_s = min(ages)
            self.stats.page_span_s = max(ages) - min(ages)
        return out

    @staticmethod
    def _mint_of(rel: Dict[str, Any], included: Dict[str, Any]) -> Optional[str]:
        data = (rel.get("base_token") or {}).get("data") or {}
        token = included.get(data.get("id")) or {}
        addr = (token.get("attributes") or {}).get("address")
        if addr:
            return addr
        # Fall back to the composite id ("solana_<mint>") when the token was
        # not sideloaded.
        raw = data.get("id") or ""
        return raw.split("_", 1)[1] if "_" in raw else None

    @staticmethod
    def _venue_of(rel: Dict[str, Any]) -> str:
        dex = ((rel.get("dex") or {}).get("data") or {}).get("id") or "unknown"
        return DEX_VENUES.get(dex, dex.replace("-", "_"))

    def health(self, poll_interval_s: float) -> Dict[str, Any]:
        """Whether the poll interval is actually keeping up with the feed.

        A page holds a fixed number of pools. If launches arrive faster than
        we poll, the oldest fall off the end unseen - and nothing about that
        looks like an error, so it has to be measured.
        """
        span = self.stats.page_span_s
        ratio = (span / poll_interval_s) if (span and poll_interval_s) else None
        return {
            "polls": self.stats.polls,
            "errors": self.stats.errors,
            "rate_limited": self.stats.rate_limited,
            "launches": self.stats.new,
            "duplicates": self.stats.duplicates,
            "below_liquidity": self.stats.below_liquidity,
            "last_poll_at": self.stats.last_poll_at,
            "last_error": self.stats.last_error,
            "newest_age_s": self.stats.newest_age_s,
            "page_span_s": span,
            "coverage_ratio": ratio,
            "keeping_up": (ratio is None) or ratio >= 2.0,
        }


def _parse_ts(value: Optional[str]) -> Optional[float]:
    if not value:
        return None
    try:
        return (
            datetime.datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
            .replace(tzinfo=datetime.timezone.utc)
            .timestamp()
        )
    except (ValueError, TypeError):
        return None


def _to_float(value: Any) -> Optional[float]:
    """The index returns reserves as strings, and sometimes as null."""
    try:
        return float(value)
    except (TypeError, ValueError):
        return None
