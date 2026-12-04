"""Derived on-chain facts: holder concentration, launch-block bundles, and
deployer reputation.

Everything here reads the chain and turns it into a number the gate engine
can compare against a threshold. No decisions are made in this module.
"""

from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

from .constants import (
    BURN_ADDRESSES,
    KNOWN_POOL_AUTHORITIES,
    POOL_OWNER_PROGRAMS,
    TOKEN_2022_PROGRAM,
    TOKEN_PROGRAM,
)
from .models import BundleStats, DeployerFacts, HolderStats
from .rpc import RpcClient, RpcError

log = logging.getLogger(__name__)


# --------------------------------------------------------------------------
# Holder concentration
# --------------------------------------------------------------------------
async def analyse_holders(
    rpc: RpcClient,
    mint: str,
    supply: int,
    extra_exclusions: Optional[Set[str]] = None,
    count_holders: bool = True,
) -> HolderStats:
    """Top-holder concentration with pool vaults and burn addresses removed.

    A pool vault holding 80% of supply is the pool doing its job. A wallet
    holding 80% is the token's obituary. Conflating the two makes the gate
    useless in both directions, so we resolve each large token account to its
    owner and drop the ones that are infrastructure.
    """
    if supply <= 0:
        return HolderStats(
            0, 0.0, 0.0, incomplete=True, available=False,
            unavailable_reason="unknown supply",
        )

    try:
        largest = await rpc.get_token_largest_accounts(mint)
    except RpcError as exc:
        # The public endpoint rate-limits this call, which means the
        # concentration gates cannot run at all. That is reported honestly
        # rather than treated as "nothing to see here".
        log.warning(
            "holder data unavailable for %s (%s) - concentration gates cannot run",
            mint[:8], exc,
        )
        return HolderStats(
            0, 0.0, 0.0, incomplete=True, available=False,
            unavailable_reason=str(exc)[:160],
        )

    if not largest:
        return HolderStats(
            0, 0.0, 0.0, incomplete=True, available=False,
            unavailable_reason="no token accounts returned",
        )

    # Resolve owners in one batched call rather than N round trips.
    addresses = [a["address"] for a in largest]
    owners: Dict[str, Optional[str]] = {}
    try:
        infos = await rpc.get_multiple_accounts(addresses, encoding="jsonParsed")
        for addr, info in zip(addresses, infos):
            owners[addr] = _owner_of(info)
    except RpcError as exc:
        log.debug("owner resolution failed for %s: %s", mint[:8], exc)

    exclusions = set(BURN_ADDRESSES) | set(KNOWN_POOL_AUTHORITIES)
    if extra_exclusions:
        exclusions |= extra_exclusions
    exclusions |= await _pool_owned(rpc, [o for o in owners.values() if o])

    holders: List[Dict[str, Any]] = []
    excluded: List[str] = []
    for entry in largest:
        addr = entry["address"]
        amount = int(entry.get("amount", 0))
        owner = owners.get(addr)
        if owner in exclusions or addr in exclusions:
            excluded.append(owner or addr)
            continue
        holders.append(
            {
                "account": addr,
                "owner": owner,
                "amount": amount,
                "share_pct": amount / supply * 100.0,
            }
        )

    holders.sort(key=lambda h: h["amount"], reverse=True)
    top1 = holders[0]["share_pct"] if holders else 0.0
    top10 = sum(h["share_pct"] for h in holders[:10])

    # getProgramAccounts with a memcmp filter is billed at 10x on metered
    # endpoints and most providers refuse it outright. It only feeds a soft
    # gate, so it is off by default - the cost is not worth the signal.
    holder_count = await _holder_count(rpc, mint) if count_holders else 0

    return HolderStats(
        holder_count=holder_count,
        top1_share_pct=top1,
        top10_share_pct=top10,
        top_holders=holders[:10],
        excluded=excluded,
        # getTokenLargestAccounts caps at 20, so top-10 is exact but the
        # holder count below it is an estimate unless we page all accounts.
        incomplete=len(largest) >= 20,
    )


async def _pool_owned(rpc: RpcClient, owners: List[str]) -> Set[str]:
    """Of these holder addresses, which are pool PDAs rather than wallets?

    A pool vault holding 80% of supply is the pool doing its job; a wallet
    holding 80% is the token's obituary. Telling them apart cannot be done
    from a fixed address list, because pump.fun derives a fresh bonding-curve
    PDA per mint - so we ask the chain which program owns each holder account
    and treat the launchpad's own PDAs as infrastructure.

    One batched call, with a zero-length data slice: we only need each
    account's owning program, never its contents.
    """
    unique = sorted(set(owners))
    if not unique:
        return set()
    try:
        res = await rpc.call(
            "getMultipleAccounts",
            [
                unique,
                {
                    "encoding": "base64",
                    "commitment": rpc.commitment,
                    "dataSlice": {"offset": 0, "length": 0},
                },
            ],
        )
    except RpcError as exc:
        # Failing to identify pools makes the gate stricter, never looser,
        # so a miss here costs opportunity rather than safety.
        log.debug("pool-owner lookup failed: %s", exc)
        return set()

    out: Set[str] = set()
    for addr, info in zip(unique, (res or {}).get("value") or []):
        if info and info.get("owner") in POOL_OWNER_PROGRAMS:
            out.add(addr)
    if out:
        log.debug("excluded %d pool PDA(s) from holder concentration", len(out))
    return out


def _owner_of(info: Optional[Dict[str, Any]]) -> Optional[str]:
    if not info:
        return None
    data = info.get("data")
    if isinstance(data, dict):
        parsed = data.get("parsed") or {}
        return ((parsed.get("info") or {}).get("owner"))
    return None


async def _holder_count(rpc: RpcClient, mint: str) -> int:
    """Count token accounts with a non-zero balance.

    getProgramAccounts with a memcmp on the mint is heavy and many public
    endpoints refuse it outright. We try, and fall back to 0 with the
    incomplete flag rather than blocking evaluation on it.
    """
    for program in (TOKEN_PROGRAM, TOKEN_2022_PROGRAM):
        try:
            res = await rpc.call(
                "getProgramAccounts",
                [
                    program,
                    {
                        "encoding": "base64",
                        "commitment": rpc.commitment,
                        "dataSlice": {"offset": 0, "length": 0},
                        "filters": [
                            {"dataSize": 165},
                            {"memcmp": {"offset": 0, "bytes": mint}},
                        ],
                    },
                ],
            )
            if res:
                return len(res)
        except RpcError:
            continue
    return 0


# --------------------------------------------------------------------------
# Launch-block bundle analysis
# --------------------------------------------------------------------------
async def analyse_bundle(
    rpc: RpcClient,
    mint: str,
    supply: int,
    max_sigs: int = 400,
    enabled: bool = True,
) -> BundleStats:
    """Who bought in the creation slot, and are they still holding?

    Bundling is a technique, not a verdict. Teams bundle to stop snipers
    taking the entire opening supply, which is legitimate. The question that
    decides a trade is how much supply the launch block took and whether
    those wallets have started distributing.

    This is the most RPC-expensive check in the system: one signature page
    plus one getTransaction per candidate. On the public endpoint it is often
    the thing that makes an evaluation time out, which is why it is optional.
    """
    if not enabled:
        return BundleStats(0, 0.0, 0.0, analysed=False, note="disabled in config")
    if supply <= 0:
        return BundleStats(0, 0.0, 0.0, analysed=False, note="unknown supply")

    try:
        sigs = await rpc.get_signatures_for_address(mint, limit=min(max_sigs, 1000))
    except RpcError as exc:
        return BundleStats(0, 0.0, 0.0, analysed=False, note="sig fetch failed: {}".format(exc)[:120])

    if not sigs:
        return BundleStats(0, 0.0, 0.0, analysed=False, note="no signatures")

    # A full page means we never reached the beginning of history, so the
    # oldest signature we hold is NOT the creation transaction and every
    # number below would be meaningless. Say so rather than inventing one.
    page_size = min(max_sigs, 1000)
    if len(sigs) >= page_size:
        return BundleStats(
            0, 0.0, 0.0, analysed=False,
            note="more than {} txs - older than the scan window".format(page_size),
        )

    # Signatures come newest-first; the creation transaction is the oldest.
    sigs_sorted = sorted(sigs, key=lambda s: s.get("slot") or 0)
    creation_slot = sigs_sorted[0].get("slot") or 0
    # The launch bundle is everything in the creation slot and the next one.
    launch_sigs = [
        s["signature"]
        for s in sigs_sorted
        if (s.get("slot") or 0) <= creation_slot + 1 and not s.get("err")
    ][:40]

    buyers: Dict[str, int] = {}
    for sig in launch_sigs:
        try:
            tx = await rpc.get_transaction(sig)
        except RpcError:
            continue
        if not tx:
            continue
        for owner, delta in _token_deltas(tx, mint).items():
            if delta > 0:
                buyers[owner] = buyers.get(owner, 0) + delta

    if not buyers:
        return BundleStats(0, 0.0, 0.0, analysed=True, note="no launch-block buys found")

    bought = sum(buyers.values())
    bought_pct = bought / supply * 100.0

    still_held = 0
    for owner in list(buyers)[:25]:
        held = await _owner_token_balance(rpc, owner, mint)
        still_held += min(held, buyers[owner])

    return BundleStats(
        bundle_wallets=len(buyers),
        bundle_bought_pct=bought_pct,
        bundle_still_held_pct=still_held / supply * 100.0,
        analysed=True,
    )


def _token_deltas(tx: Dict[str, Any], mint: str) -> Dict[str, int]:
    """Net change in this mint per owner, from pre/post token balances."""
    meta = tx.get("meta") or {}
    pre = {
        (b.get("owner"), b.get("accountIndex")): int(
            (b.get("uiTokenAmount") or {}).get("amount") or 0
        )
        for b in (meta.get("preTokenBalances") or [])
        if b.get("mint") == mint
    }
    post = {
        (b.get("owner"), b.get("accountIndex")): int(
            (b.get("uiTokenAmount") or {}).get("amount") or 0
        )
        for b in (meta.get("postTokenBalances") or [])
        if b.get("mint") == mint
    }
    deltas: Dict[str, int] = {}
    for key in set(pre) | set(post):
        owner = key[0]
        if not owner:
            continue
        deltas[owner] = deltas.get(owner, 0) + (post.get(key, 0) - pre.get(key, 0))
    return deltas


async def _owner_token_balance(rpc: RpcClient, owner: str, mint: str) -> int:
    try:
        res = await rpc.call(
            "getTokenAccountsByOwner",
            [
                owner,
                {"mint": mint},
                {"encoding": "jsonParsed", "commitment": rpc.commitment},
            ],
        )
    except RpcError:
        return 0
    total = 0
    for acct in (res or {}).get("value") or []:
        info = (((acct.get("account") or {}).get("data") or {}).get("parsed") or {}).get("info") or {}
        total += int((info.get("tokenAmount") or {}).get("amount") or 0)
    return total


# --------------------------------------------------------------------------
# Deployer reputation
# --------------------------------------------------------------------------
class DeployerRegistry:
    """Persistent blocklist of addresses that have rugged before.

    Serial ruggers reuse infrastructure far more than they should. The list
    is a plain text file so you can append to it by hand the moment a token
    goes bad, and diff it in version control.
    """

    def __init__(self, path: Path):
        self.path = path
        self._blocked: Set[str] = set()
        self.reload()

    def reload(self) -> None:
        self._blocked.clear()
        if not self.path.exists():
            return
        for line in self.path.read_text(encoding="utf-8").splitlines():
            entry = line.split("#", 1)[0].strip()
            if entry:
                self._blocked.add(entry)

    def is_blocked(self, address: Optional[str]) -> bool:
        return bool(address) and address in self._blocked

    def block(self, address: str, note: str = "") -> None:
        if self.is_blocked(address):
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as fh:
            suffix = "  # {}".format(note) if note else ""
            fh.write("{}{}\n".format(address, suffix))
        self._blocked.add(address)

    def __len__(self) -> int:
        return len(self._blocked)


async def analyse_deployer(
    rpc: RpcClient, address: Optional[str], registry: DeployerRegistry
) -> DeployerFacts:
    """Blocklist status plus how long the deployer wallet has existed.

    A wallet funded from a CEX withdrawal hours ago, with no other history,
    is the standard disposable-identity pattern. Not disqualifying on its
    own - plenty of honest launches use a fresh wallet - so it drives a
    size-down rather than a rejection.
    """
    if not address:
        return DeployerFacts(address=None)

    facts = DeployerFacts(address=address, blocklisted=registry.is_blocked(address))

    try:
        sigs = await rpc.get_signatures_for_address(address, limit=1000)
    except RpcError:
        return facts

    if sigs:
        oldest = min((s.get("blockTime") or 0) for s in sigs if s.get("blockTime"))
        if oldest:
            facts.first_seen_at = float(oldest)
            facts.funded_within_h = (time.time() - oldest) / 3600.0
        # A full page back means the wallet is older than this window, which
        # is itself reassuring - fresh rug wallets rarely have 1000 txs.
        facts.prior_launches = len(sigs)

    return facts
