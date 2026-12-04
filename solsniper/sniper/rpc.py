"""Solana JSON-RPC client.

Async, rate-limited client-side, with retry and backoff. The public mainnet
endpoint will 429 aggressively; the throttle here is what keeps a run alive
on the free tier. A paid key raises min_interval_s' ceiling, not its need.
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
import re
import time
from contextlib import contextmanager
from typing import Any, Dict, Iterator, List, Optional
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx

log = logging.getLogger(__name__)


class RpcError(Exception):
    """A JSON-RPC level error, or exhausted retries."""


# --------------------------------------------------------------------------
# Credential redaction
#
# Provider keys ride in the URL: Helius puts them in the query string,
# QuickNode in a path segment. A log line is the most durable place a secret
# can land - it goes to disk, to `docker logs`, and into anything that ships
# logs onward - so no URL reaches a logger without passing through here.
# --------------------------------------------------------------------------
_SECRET_PARAMS = {"api-key", "api_key", "apikey", "key", "token", "access-token", "auth"}
_LONG_SEGMENT = re.compile(r"/[A-Za-z0-9_-]{16,}")


def redact_url(url: str) -> str:
    """Return `url` with any embedded credential replaced by ***."""
    if not url:
        return ""
    try:
        parts = urlsplit(url)
    except ValueError:
        return "<unparseable url>"

    # safe="*" keeps the mask readable; urlencode would otherwise turn it into
    # %2A%2A%2A, which is still redacted but unreadable in a log.
    query = urlencode(
        [
            (k, "***" if k.lower() in _SECRET_PARAMS else v)
            for k, v in parse_qsl(parts.query, keep_blank_values=True)
        ],
        safe="*",
    )
    netloc = parts.netloc
    if "@" in netloc:  # user:pass@host
        netloc = "***@" + netloc.rsplit("@", 1)[1]
    path = _LONG_SEGMENT.sub("/***", parts.path)
    return urlunsplit((parts.scheme, netloc, path, query, ""))


# --------------------------------------------------------------------------
# Per-task call accounting
#
# The client is shared: the listener resolves launches on the same connection
# the evaluator uses. A single global counter therefore cannot say what one
# evaluation cost - it picks up whatever the listener happened to do in the
# same seconds, which on a metered endpoint is exactly the number you need to
# be right about.
#
# A ContextVar fixes it. Awaiting stays in the same context, so every call the
# evaluator makes downstream is attributed to it, while the listener - a task
# created earlier, holding its own copy of the context - is not counted.
# --------------------------------------------------------------------------
_call_scope: contextvars.ContextVar = contextvars.ContextVar("rpc_call_scope", default=None)


class CallScope:
    __slots__ = ("calls",)

    def __init__(self) -> None:
        self.calls = 0


@contextmanager
def count_calls() -> Iterator[CallScope]:
    """Count RPC calls made by this coroutine and everything it awaits."""
    scope = CallScope()
    token = _call_scope.set(scope)
    try:
        yield scope
    finally:
        _call_scope.reset(token)


class RpcClient:
    def __init__(
        self,
        url: str,
        commitment: str = "confirmed",
        timeout_s: float = 20.0,
        max_retries: int = 3,
        backoff_base_s: float = 0.4,
        min_interval_s: float = 0.15,
    ):
        self.url = url
        self.safe_url = redact_url(url)
        self.commitment = commitment
        self.max_retries = max_retries
        self.backoff_base_s = backoff_base_s
        self.min_interval_s = min_interval_s
        self._client = httpx.AsyncClient(
            timeout=timeout_s, headers={"content-type": "application/json"}
        )
        self._id = 0
        self._last_call = 0.0
        self._lock = asyncio.Lock()
        self.call_count = 0

    def _scrub(self, text: str) -> str:
        """Remove the endpoint URL - and therefore its key - from any message
        that came back from the HTTP layer."""
        return text.replace(self.url, self.safe_url) if self.url else text

    async def close(self) -> None:
        await self._client.aclose()

    async def _throttle(self) -> None:
        async with self._lock:
            wait = self.min_interval_s - (time.monotonic() - self._last_call)
            if wait > 0:
                await asyncio.sleep(wait)
            self._last_call = time.monotonic()

    async def call(self, method: str, params: Optional[List[Any]] = None) -> Any:
        self._id += 1
        payload = {
            "jsonrpc": "2.0",
            "id": self._id,
            "method": method,
            "params": params or [],
        }
        last_err: Optional[str] = None

        for attempt in range(self.max_retries):
            await self._throttle()
            self.call_count += 1
            scope = _call_scope.get()
            if scope is not None:
                scope.calls += 1
            try:
                resp = await self._client.post(self.url, json=payload)
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                # httpx puts the request URL in its exception text.
                last_err = "transport: {}".format(self._scrub(str(exc)))
            else:
                if resp.status_code == 429:
                    # Honour Retry-After when the endpoint bothers to send it.
                    retry_after = resp.headers.get("retry-after")
                    delay = (
                        float(retry_after)
                        if retry_after and retry_after.replace(".", "").isdigit()
                        else self.backoff_base_s * (2 ** attempt)
                    )
                    log.debug("rpc 429 on %s, backing off %.1fs", method, delay)
                    await asyncio.sleep(delay)
                    last_err = "rate limited"
                    continue
                if resp.status_code >= 500:
                    last_err = "http {}".format(resp.status_code)
                elif resp.status_code != 200:
                    raise RpcError(
                        "{} -> http {}: {}".format(method, resp.status_code, resp.text[:200])
                    )
                else:
                    body = resp.json()
                    if "error" in body:
                        err = body["error"]
                        # Node-side transient conditions are worth a retry.
                        if err.get("code") in (-32005, -32004, -32603):
                            last_err = "node: {}".format(err.get("message"))
                        else:
                            raise RpcError(
                                "{} -> {} {}".format(
                                    method, err.get("code"), err.get("message")
                                )
                            )
                    else:
                        return body.get("result")

            if attempt < self.max_retries - 1:
                await asyncio.sleep(self.backoff_base_s * (2 ** attempt))

        raise RpcError("{} failed after {} attempts: {}".format(method, self.max_retries, last_err))

    # -- typed helpers ----------------------------------------------------
    async def get_account_info(
        self, pubkey: str, encoding: str = "base64"
    ) -> Optional[Dict[str, Any]]:
        res = await self.call(
            "getAccountInfo",
            [pubkey, {"encoding": encoding, "commitment": self.commitment}],
        )
        return (res or {}).get("value")

    async def get_multiple_accounts(
        self, pubkeys: List[str], encoding: str = "base64"
    ) -> List[Optional[Dict[str, Any]]]:
        """Batched account reads. 100 per call is the RPC limit."""
        out: List[Optional[Dict[str, Any]]] = []
        for i in range(0, len(pubkeys), 100):
            chunk = pubkeys[i : i + 100]
            res = await self.call(
                "getMultipleAccounts",
                [chunk, {"encoding": encoding, "commitment": self.commitment}],
            )
            out.extend((res or {}).get("value") or [None] * len(chunk))
        return out

    async def get_token_largest_accounts(self, mint: str) -> List[Dict[str, Any]]:
        res = await self.call(
            "getTokenLargestAccounts", [mint, {"commitment": self.commitment}]
        )
        return (res or {}).get("value") or []

    async def get_token_supply(self, mint: str) -> Optional[Dict[str, Any]]:
        res = await self.call("getTokenSupply", [mint, {"commitment": self.commitment}])
        return (res or {}).get("value")

    async def get_signatures_for_address(
        self, address: str, limit: int = 1000, before: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        params: Dict[str, Any] = {"limit": min(limit, 1000), "commitment": self.commitment}
        if before:
            params["before"] = before
        return await self.call("getSignaturesForAddress", [address, params]) or []

    async def get_transaction(self, signature: str) -> Optional[Dict[str, Any]]:
        return await self.call(
            "getTransaction",
            [
                signature,
                {
                    "encoding": "jsonParsed",
                    "commitment": self.commitment,
                    "maxSupportedTransactionVersion": 0,
                },
            ],
        )

    async def get_balance(self, pubkey: str) -> int:
        res = await self.call("getBalance", [pubkey, {"commitment": self.commitment}])
        return int((res or {}).get("value", 0))

    async def get_token_accounts_by_owner(
        self, owner: str, program: str
    ) -> List[Dict[str, Any]]:
        res = await self.call(
            "getTokenAccountsByOwner",
            [
                owner,
                {"programId": program},
                {"encoding": "jsonParsed", "commitment": self.commitment},
            ],
        )
        return (res or {}).get("value") or []

    async def get_latest_blockhash(self) -> Dict[str, Any]:
        res = await self.call(
            "getLatestBlockhash", [{"commitment": self.commitment}]
        )
        return (res or {}).get("value") or {}

    async def simulate_transaction(
        self, tx_b64: str, sig_verify: bool = False, replace_blockhash: bool = True
    ) -> Dict[str, Any]:
        res = await self.call(
            "simulateTransaction",
            [
                tx_b64,
                {
                    "encoding": "base64",
                    "sigVerify": sig_verify,
                    "replaceRecentBlockhash": replace_blockhash,
                    "commitment": self.commitment,
                },
            ],
        )
        return (res or {}).get("value") or {}

    async def send_transaction(self, tx_b64: str, skip_preflight: bool = False) -> str:
        return await self.call(
            "sendTransaction",
            [
                tx_b64,
                {
                    "encoding": "base64",
                    "skipPreflight": skip_preflight,
                    "maxRetries": 3,
                    "preflightCommitment": self.commitment,
                },
            ],
        )

    async def confirm_signature(
        self, signature: str, timeout_s: float = 45.0, poll_s: float = 1.5
    ) -> Dict[str, Any]:
        """Poll until the signature lands or the timeout expires.

        Returns {"confirmed": bool, "err": Any}. A timeout is reported as
        unconfirmed rather than raised - the caller decides what that means
        for an open position, and the answer is usually 'treat as filled and
        reconcile from chain', never 'retry the buy'.
        """
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            res = await self.call(
                "getSignatureStatuses", [[signature], {"searchTransactionHistory": False}]
            )
            value = ((res or {}).get("value") or [None])[0]
            if value:
                status = value.get("confirmationStatus")
                if value.get("err"):
                    return {"confirmed": False, "err": value["err"]}
                if status in ("confirmed", "finalized"):
                    return {"confirmed": True, "err": None}
            await asyncio.sleep(poll_s)
        return {"confirmed": False, "err": "timeout"}
