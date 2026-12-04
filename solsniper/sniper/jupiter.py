"""Jupiter aggregator client: quotes, swap instructions, and the round-trip
honeypot simulation.

Jupiter is the router, not a broker. It finds a path across whichever AMM
holds the liquidity and hands back instructions we sign ourselves. Keys never
leave this process.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

import httpx

from .constants import LAMPORTS_PER_SOL, USDC_MINT, WSOL_MINT

log = logging.getLogger(__name__)


class JupiterError(Exception):
    pass


class NoRouteError(JupiterError):
    """No path exists between the two mints at this size.

    For a sell quote this is the strongest honeypot signal available: the
    token can be bought but there is no way out.
    """


@dataclass
class Quote:
    input_mint: str
    output_mint: str
    in_amount: int
    out_amount: int
    other_amount_threshold: int
    price_impact_pct: float
    raw: Dict[str, Any]

    @property
    def price_impact_bps(self) -> int:
        return int(round(self.price_impact_pct * 10_000))


class JupiterClient:
    def __init__(
        self,
        base: str = "https://lite-api.jup.ag/swap/v1",
        timeout_s: float = 15.0,
        min_interval_s: float = 1.1,
        max_retries: int = 3,
    ):
        self.base = base.rstrip("/")
        self.min_interval_s = min_interval_s
        self.max_retries = max_retries
        self._client = httpx.AsyncClient(timeout=timeout_s)
        self._last_call = 0.0
        self._lock = asyncio.Lock()

    async def close(self) -> None:
        await self._client.aclose()

    async def _throttle(self) -> None:
        async with self._lock:
            wait = self.min_interval_s - (time.monotonic() - self._last_call)
            if wait > 0:
                await asyncio.sleep(wait)
            self._last_call = time.monotonic()

    async def _get(self, path: str, params: Dict[str, Any]) -> Dict[str, Any]:
        last_err = ""
        for attempt in range(self.max_retries):
            await self._throttle()
            try:
                resp = await self._client.get(self.base + path, params=params)
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_err = "transport: {}".format(exc)
            else:
                if resp.status_code == 200:
                    return resp.json()
                if resp.status_code == 429:
                    # The free tier uses a 60s sliding window. A burst of
                    # launches will hit it; back off rather than hammering.
                    await asyncio.sleep(2.0 * (attempt + 1))
                    last_err = "rate limited"
                    continue
                if resp.status_code in (400, 404):
                    body = resp.text[:300]
                    if "COULD_NOT_FIND_ANY_ROUTE" in body or "No routes" in body:
                        raise NoRouteError(body)
                    raise JupiterError("{} -> {}: {}".format(path, resp.status_code, body))
                last_err = "http {}".format(resp.status_code)
            if attempt < self.max_retries - 1:
                await asyncio.sleep(0.5 * (attempt + 1))
        raise JupiterError("{} failed after {} attempts: {}".format(path, self.max_retries, last_err))

    async def _post(self, path: str, body: Dict[str, Any]) -> Dict[str, Any]:
        last_err = ""
        for attempt in range(self.max_retries):
            await self._throttle()
            try:
                resp = await self._client.post(self.base + path, json=body)
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_err = "transport: {}".format(exc)
            else:
                if resp.status_code == 200:
                    return resp.json()
                if resp.status_code == 429:
                    await asyncio.sleep(2.0 * (attempt + 1))
                    last_err = "rate limited"
                    continue
                raise JupiterError(
                    "{} -> {}: {}".format(path, resp.status_code, resp.text[:300])
                )
            if attempt < self.max_retries - 1:
                await asyncio.sleep(0.5 * (attempt + 1))
        raise JupiterError("{} failed after {} attempts: {}".format(path, self.max_retries, last_err))

    # -- quotes -----------------------------------------------------------
    async def quote(
        self,
        input_mint: str,
        output_mint: str,
        amount: int,
        slippage_bps: int,
        only_direct: bool = False,
    ) -> Quote:
        params = {
            "inputMint": input_mint,
            "outputMint": output_mint,
            "amount": str(amount),
            "slippageBps": str(slippage_bps),
            "onlyDirectRoutes": "true" if only_direct else "false",
        }
        data = await self._get("/quote", params)
        if not data or "outAmount" not in data:
            raise NoRouteError("no route {} -> {}".format(input_mint[:8], output_mint[:8]))
        return Quote(
            input_mint=input_mint,
            output_mint=output_mint,
            in_amount=int(data["inAmount"]),
            out_amount=int(data["outAmount"]),
            other_amount_threshold=int(data.get("otherAmountThreshold", 0)),
            price_impact_pct=float(data.get("priceImpactPct") or 0.0),
            raw=data,
        )

    async def sol_price_usd(self) -> Optional[float]:
        """Price 1 SOL in USDC. Keeps the friction model honest across a session."""
        try:
            q = await self.quote(WSOL_MINT, USDC_MINT, LAMPORTS_PER_SOL, 50)
        except JupiterError as exc:
            log.warning("could not price SOL: %s", exc)
            return None
        return q.out_amount / 1e6

    async def token_price_usd(self, mint: str, decimals: int) -> Optional[float]:
        """Price one whole token in USD by quoting a sale into USDC.

        Quoting the actual sale rather than reading a pool price means the
        number already includes the impact of getting out, which is the only
        price that matters to us.
        """
        try:
            q = await self.quote(mint, USDC_MINT, 10 ** decimals, 500)
        except JupiterError:
            return None
        return q.out_amount / 1e6

    # -- swap building ----------------------------------------------------
    async def swap_instructions(
        self,
        quote: Quote,
        user_pubkey: str,
        wrap_unwrap_sol: bool = True,
        priority_fee_lamports: Optional[int] = None,
    ) -> Dict[str, Any]:
        body: Dict[str, Any] = {
            "quoteResponse": quote.raw,
            "userPublicKey": user_pubkey,
            "wrapAndUnwrapSol": wrap_unwrap_sol,
            "dynamicComputeUnitLimit": True,
        }
        if priority_fee_lamports is not None:
            body["prioritizationFeeLamports"] = {
                "priorityLevelWithMaxLamports": {
                    "maxLamports": priority_fee_lamports,
                    "priorityLevel": "high",
                }
            }
        return await self._post("/swap-instructions", body)

    async def swap_transaction(
        self,
        quote: Quote,
        user_pubkey: str,
        wrap_unwrap_sol: bool = True,
        priority_fee_lamports: Optional[int] = None,
    ) -> str:
        """Returns a base64 unsigned VersionedTransaction."""
        body: Dict[str, Any] = {
            "quoteResponse": quote.raw,
            "userPublicKey": user_pubkey,
            "wrapAndUnwrapSol": wrap_unwrap_sol,
            "dynamicComputeUnitLimit": True,
        }
        if priority_fee_lamports is not None:
            body["prioritizationFeeLamports"] = {
                "priorityLevelWithMaxLamports": {
                    "maxLamports": priority_fee_lamports,
                    "priorityLevel": "high",
                }
            }
        data = await self._post("/swap", body)
        tx = data.get("swapTransaction")
        if not tx:
            raise JupiterError("swap response had no transaction")
        return tx


# --------------------------------------------------------------------------
# Round-trip probe
# --------------------------------------------------------------------------
@dataclass
class RoundTrip:
    """Result of pricing a full buy-then-sell cycle at our intended size."""

    sellable: bool
    return_pct: Optional[float]      # SOL back / SOL in, as a percentage
    buy_impact_bps: int
    sell_impact_bps: int
    price_usd: Optional[float]
    error: Optional[str] = None
    tokens_for_position: int = 0     # raw base units our position would buy


async def probe_round_trip(
    jup: JupiterClient,
    mint: str,
    decimals: int,
    sol_in_lamports: int,
    entry_slippage_bps: int,
    exit_slippage_bps: int,
    sol_price_usd: float,
) -> RoundTrip:
    """Quote SOL -> token -> SOL at our real size.

    This is the honeypot test and the slippage measurement in one. Chaining
    the buy's output into the sell quote means the sell is priced against the
    size we would actually be holding, which is the only size that matters.

    Two honest limitations:
      * Quotes are priced against current state, so the sell leg does not see
        the price impact our own buy just caused. Real round trips come back
        worse than this number, not better.
      * A quote is not an execution. A token can quote fine and still fail on
        a transfer hook at send time. `simulate_round_trip` in execution.py
        closes that gap for live trading.
    """
    try:
        buy = await jup.quote(WSOL_MINT, mint, sol_in_lamports, entry_slippage_bps)
    except NoRouteError as exc:
        return RoundTrip(False, None, 0, 0, None, "no buy route: {}".format(exc)[:200])
    except JupiterError as exc:
        return RoundTrip(False, None, 0, 0, None, "buy quote failed: {}".format(exc)[:200])

    if buy.out_amount <= 0:
        return RoundTrip(False, None, buy.price_impact_bps, 0, None, "buy quote returned 0")

    # Sell slightly less than the buy delivers, so rounding and slippage on
    # the buy leg cannot make the sell leg unaffordable.
    sell_amount = int(buy.out_amount * 0.98)
    if sell_amount <= 0:
        return RoundTrip(False, None, buy.price_impact_bps, 0, None, "buy output too small to sell")

    try:
        sell = await jup.quote(mint, WSOL_MINT, sell_amount, exit_slippage_bps)
    except NoRouteError as exc:
        # Buyable but not sellable. This is the definition of a honeypot.
        return RoundTrip(
            False, None, buy.price_impact_bps, 0, None, "NO SELL ROUTE: {}".format(exc)[:200]
        )
    except JupiterError as exc:
        return RoundTrip(
            False, None, buy.price_impact_bps, 0, None, "sell quote failed: {}".format(exc)[:200]
        )

    # Scale the sell back up to the full holding for a like-for-like ratio.
    sol_back = sell.out_amount / 0.98
    return_pct = (sol_back / sol_in_lamports) * 100.0
    tokens_whole = buy.out_amount / (10 ** decimals)
    price_usd = (
        (sol_in_lamports / LAMPORTS_PER_SOL * sol_price_usd) / tokens_whole
        if tokens_whole > 0
        else None
    )

    return RoundTrip(
        sellable=True,
        return_pct=return_pct,
        buy_impact_bps=buy.price_impact_bps,
        sell_impact_bps=sell.price_impact_bps,
        price_usd=price_usd,
        tokens_for_position=buy.out_amount,
    )


async def probe_depth(
    jup: JupiterClient,
    mint: str,
    tokens_for_position: int,
    position_usd: float,
    probe_usd: float,
    slippage_bps: int,
) -> Optional[float]:
    """Estimate pool depth by quoting an exit far larger than ours.

    Measuring depth at our own size does not work. A $9 sell into a
    multi-million-dollar pool has a true price impact near zero, so the
    handful of basis points the router reports is the swap fee and routing
    overhead, not depth - and dividing by it produces a number that is wrong
    by three orders of magnitude.

    So we quote a deliberately large exit instead, where impact is real and
    measurable, and read depth off that. For a constant-product pool a trade
    of size x against reserve R moves the price by roughly x/R, so
    R ~ probe / impact.

    Returns None when the probe cannot be routed, which is itself the answer:
    a pool that cannot absorb the probe is thinner than the probe.
    """
    if tokens_for_position <= 0 or position_usd <= 0:
        return None

    scale = probe_usd / position_usd
    probe_tokens = int(tokens_for_position * scale)
    if probe_tokens <= 0:
        return None

    try:
        q = await jup.quote(mint, WSOL_MINT, probe_tokens, slippage_bps)
    except NoRouteError:
        return 0.0  # cannot route the probe at all: thinner than probe_usd
    except JupiterError as exc:
        log.debug("depth probe failed for %s: %s", mint[:8], exc)
        return None

    impact = abs(q.price_impact_pct)
    if impact <= 0.0001:
        # Below the router's resolution. The pool is deeper than this probe
        # can measure, so report a lower bound rather than dividing by ~0.
        return probe_usd * 10_000.0
    return probe_usd / impact
