"""Phase 1: the read-only listener.

Subscribes to launchpad and AMM programs over websocket and records every
token creation it sees. It makes no judgements and takes no positions - it
builds the dataset that Phases 2 and 3 depend on. A rule set validated
against a thousand recorded launches is worth something; one validated
against a handful is worth nothing.

Detection is by log-line matching rather than instruction decoding. That is
cruder, but it survives program upgrades that keep instruction names and it
costs no extra RPC call per event.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from typing import Any, Callable, Dict, List, Optional, Set

import websockets

from .constants import (
    SYSTEM_PROGRAM,
    TOKEN_2022_PROGRAM,
    TOKEN_PROGRAM,
    VENUES,
    WSOL_MINT,
)
from .models import Launch
from .rpc import RpcClient, RpcError, redact_url

log = logging.getLogger(__name__)


# Compiled once per venue. A marker matches only at a word boundary, so
# "Instruction: Create" cannot match "Instruction: CreateIdempotent", while
# Raydium's "initialize2" still matches "initialize2: InitializeInstruction2 {..}"
# because the next character is punctuation rather than a letter or digit.
_MARKER_CACHE: Dict[str, List[Any]] = {}


def _markers(venue: str, raw: Any) -> List[Any]:
    cached = _MARKER_CACHE.get(venue)
    if cached is None:
        cached = [
            re.compile(re.escape(m) + r"(?![A-Za-z0-9])") for m in raw
        ]
        _MARKER_CACHE[venue] = cached
    return cached


# Addresses that appear in every transaction and are never the new mint.
_NEVER_A_MINT = {
    WSOL_MINT,
    TOKEN_PROGRAM,
    TOKEN_2022_PROGRAM,
    SYSTEM_PROGRAM,
    "SysvarRent111111111111111111111111111111111",
    "SysvarC1ock11111111111111111111111111111111",
    "ComputeBudget111111111111111111111111111111",
    "ATokenGPvbdGVxr1b2hvZbsiqW5xWH25efTNsLJA8knL",
    "MetaqbxxUerdq28cj1RbAWkYQm3ybzjb6a8bt518x1s",
}


class LaunchListener:
    """Watches one or more venues and emits Launch records."""

    def __init__(
        self,
        ws_url: str,
        rpc: RpcClient,
        venues: List[str],
        commitment: str = "confirmed",
        reconnect_base_s: float = 1.0,
        reconnect_max_s: float = 60.0,
        max_queue: int = 5000,
        rate_limit_max_s: float = 1800.0,
    ):
        self.ws_url = ws_url
        self.rpc = rpc
        self.venues = venues
        self.commitment = commitment
        self.reconnect_base_s = reconnect_base_s
        self.reconnect_max_s = reconnect_max_s
        self.rate_limit_max_s = rate_limit_max_s
        self._rate_limited_since = None
        self.queue: asyncio.Queue = asyncio.Queue(maxsize=max_queue)
        self._seen: Set[str] = set()
        self._running = False
        self.stats = {
            "events": 0,
            "launches": 0,
            "dropped": 0,
            "resolve_failures": 0,
            "handler_errors": 0,
            "rate_limited": 0,
            "connected_at": None,
        }

    async def run(self, on_launch: Optional[Callable[[Launch], Any]] = None) -> None:
        """Connect, subscribe, and stream until cancelled. Reconnects forever."""
        self._running = True
        backoff = self.reconnect_base_s

        while self._running:
            try:
                # The public endpoint is congested enough that a 20s pong
                # deadline drops a healthy connection several times an hour,
                # and every drop loses the launches in the reconnect gap.
                async with websockets.connect(
                    self.ws_url,
                    ping_interval=30,
                    ping_timeout=90,
                    close_timeout=10,
                    max_size=8 * 1024 * 1024,
                ) as ws:
                    await self._subscribe(ws)
                    log.info(
                        "listening on %s for: %s",
                        redact_url(self.ws_url), ", ".join(self.venues),
                    )
                    backoff = self.reconnect_base_s
                    self._rate_limited_since = None
                    self.stats["connected_at"] = time.time()

                    async for raw in ws:
                        if not self._running:
                            break
                        try:
                            await self._handle(raw, on_launch)
                        except asyncio.CancelledError:
                            raise
                        except Exception as exc:  # noqa: BLE001
                            # One malformed notification must not cost us the
                            # connection. Dropping a single event is cheap;
                            # a reconnect loses every launch in the gap.
                            self.stats["handler_errors"] += 1
                            log.debug(
                                "skipping bad notification (%s)", exc, exc_info=True
                            )

            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - a dropped socket is normal
                text = str(exc)
                if "429" in text or "rate" in text.lower():
                    # A 429 on CONNECT is a quota decision, not a blip. Retrying
                    # it on the ordinary ladder is both futile and harmful:
                    # observed live, 785 attempts over 13 hours never once
                    # reconnected, and hammering a rate limiter is a good way
                    # to stay rate-limited. Back off hard and say so plainly,
                    # because this state looks identical to "running fine" from
                    # every other counter.
                    self.stats["rate_limited"] += 1
                    self._rate_limited_since = self._rate_limited_since or time.time()
                    backoff = min(max(backoff * 3, 300.0), self.rate_limit_max_s)
                    log.error(
                        "websocket REFUSED (rate limited) - listener is DOWN, no "
                        "launches are being seen. Down for %.0f min, %d refusals. "
                        "Retrying in %.0f min.",
                        (time.time() - self._rate_limited_since) / 60.0,
                        self.stats["rate_limited"],
                        backoff / 60.0,
                    )
                else:
                    log.warning("websocket dropped (%s); reconnecting in %.0fs", exc, backoff)
                    backoff = min(backoff * 2, self.reconnect_max_s)
                log.debug("drop detail", exc_info=True)
                await asyncio.sleep(backoff)

    def stop(self) -> None:
        self._running = False

    async def _subscribe(self, ws) -> None:
        for i, venue in enumerate(self.venues):
            spec = VENUES.get(venue)
            if not spec:
                continue
            await ws.send(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": i + 1,
                        "method": "logsSubscribe",
                        "params": [
                            {"mentions": [spec["program"]]},
                            {"commitment": self.commitment},
                        ],
                    }
                )
            )

    async def _handle(self, raw: str, on_launch) -> None:
        try:
            msg = json.loads(raw)
        except json.JSONDecodeError:
            return

        params = msg.get("params")
        if not params:
            return  # subscription confirmation

        value = (params.get("result") or {}).get("value") or {}
        signature = value.get("signature")
        logs = value.get("logs") or []
        if not signature or value.get("err"):
            return

        self.stats["events"] += 1

        venue = self._match_venue(logs)
        if not venue:
            return
        if signature in self._seen:
            return
        self._seen.add(signature)
        if len(self._seen) > 50_000:
            self._seen.clear()  # unbounded growth is the only real leak here

        mint, deployer = await self._resolve(signature)
        if not mint:
            self.stats["resolve_failures"] += 1
            return

        launch = Launch(
            mint=mint,
            venue=venue,
            signature=signature,
            slot=(params.get("result") or {}).get("context", {}).get("slot", 0),
            detected_at=time.time(),
            deployer=deployer,
        )
        self.stats["launches"] += 1

        if on_launch:
            res = on_launch(launch)
            if asyncio.iscoroutine(res):
                await res

        try:
            self.queue.put_nowait(launch)
        except asyncio.QueueFull:
            self.stats["dropped"] += 1

    def _match_venue(self, logs: List[str]) -> Optional[str]:
        """Which venue, if any, just created a token in this transaction.

        Matching is per-line and word-bounded, NOT a substring search over the
        whole log blob. A plain substring match treats every pump.fun *buy* as
        a launch, because "Instruction: Create" is a prefix of
        "Instruction: CreateIdempotent" - the associated-token-account
        creation that every buy emits. That misread produced 123 wasted
        getTransaction calls for every real launch and consumed ~91% of the
        RPC budget resolving transactions that were never launches.
        """
        for venue in self.venues:
            spec = VENUES.get(venue)
            if not spec:
                continue
            for pattern in _markers(venue, spec["create_markers"]):
                for line in logs:
                    if pattern.match(line.strip()):
                        return venue
        return None

    async def _resolve(self, signature: str):
        """Pull the new mint and its deployer out of the creation transaction.

        The mint is identified as the account the transaction newly created
        under a token program - which is robust across venues without having
        to decode each launchpad's own instruction layout.
        """
        try:
            tx = await self.rpc.get_transaction(signature)
        except RpcError as exc:
            log.debug("could not fetch %s: %s", signature[:12], exc)
            return None, None
        if not isinstance(tx, dict):
            return None, None

        # A transaction the node could not parse comes back as [data, encoding]
        # rather than an object. Nothing useful can be read from it.
        transaction = tx.get("transaction")
        if not isinstance(transaction, dict):
            return None, None
        message = transaction.get("message")
        if not isinstance(message, dict):
            return None, None
        accounts = message.get("accountKeys") or []
        deployer = None
        for acct in accounts:
            if isinstance(acct, dict) and acct.get("signer"):
                deployer = acct.get("pubkey")
                break

        # Preferred: a post-token-balance entry naming a mint that had no
        # pre-balance is almost always the token just created.
        meta = tx.get("meta") or {}
        pre_mints = {b.get("mint") for b in (meta.get("preTokenBalances") or [])}
        post_mints = [b.get("mint") for b in (meta.get("postTokenBalances") or [])]
        for mint in post_mints:
            if mint and mint not in pre_mints and mint not in _NEVER_A_MINT:
                return mint, deployer

        # Fallback: an initializeMint instruction in the parsed instruction list.
        for ix in _all_instructions(tx):
            parsed = ix.get("parsed") or {}
            if parsed.get("type") in ("initializeMint", "initializeMint2"):
                mint = (parsed.get("info") or {}).get("mint")
                if mint and mint not in _NEVER_A_MINT:
                    return mint, deployer

        return None, deployer


def _all_instructions(tx: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Top-level and inner instructions, skipping anything not an object."""
    transaction = tx.get("transaction")
    message = transaction.get("message") if isinstance(transaction, dict) else None
    raw = (message or {}).get("instructions") or []
    for inner in (tx.get("meta") or {}).get("innerInstructions") or []:
        if isinstance(inner, dict):
            raw = list(raw) + list(inner.get("instructions") or [])
    return [ix for ix in raw if isinstance(ix, dict)]
