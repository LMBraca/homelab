"""Execution: paper and live, behind one interface.

The single most important property of this module is that PaperExecutor and
LiveExecutor are interchangeable. Everything upstream - discovery, gates,
sizing, exits, circuit breakers - runs identically in both modes. If paper
and live took different code paths, the Phase 3 gate ("live PnL within 30%
of paper") would be comparing two different strategies and would mean
nothing.

Paper fills are priced from real Jupiter quotes, so real price impact is
already in them, and then charged the network costs a quote cannot see.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import random
import struct
import time
from abc import ABC, abstractmethod
from typing import Optional, Tuple

from .constants import (
    ASSOCIATED_TOKEN_PROGRAM,
    JITO_TIP_ACCOUNTS,
    JITO_TX_ENDPOINT,
    LAMPORTS_PER_SOL,
    SYSTEM_PROGRAM,
    TOKEN_2022_PROGRAM,
    TOKEN_PROGRAM,
    WSOL_MINT,
)
from .friction import FrictionModel
from .jupiter import JupiterClient, JupiterError, NoRouteError, Quote
from .models import Fill
from .rpc import RpcClient, RpcError

log = logging.getLogger(__name__)

COMPUTE_BUDGET_PROGRAM = "ComputeBudget111111111111111111111111111111"


class ExecutionError(Exception):
    pass


# ==========================================================================
# Interface
# ==========================================================================
class Executor(ABC):
    mode: str = "abstract"

    @abstractmethod
    async def buy(
        self, mint: str, decimals: int, usd_amount: float, sol_price_usd: float
    ) -> Fill:
        ...

    @abstractmethod
    async def sell(
        self, mint: str, decimals: int, token_amount: float, sol_price_usd: float
    ) -> Fill:
        ...

    @abstractmethod
    async def close_token_account(self, mint: str) -> bool:
        """Reclaim the ~0.00204 SOL of rent. At a $100 bankroll this is
        roughly 2% of every trade, so it is not optional."""
        ...

    async def price_usd(self, mint: str, decimals: int) -> Optional[float]:
        ...


# ==========================================================================
# Paper
# ==========================================================================
class PaperExecutor(Executor):
    mode = "paper"

    def __init__(self, jup: JupiterClient, friction: FrictionModel, cfg):
        self.jup = jup
        self.friction = friction
        self.cfg = cfg
        self._rng = random.Random(0xC0FFEE)  # deterministic replays

    async def price_usd(self, mint: str, decimals: int) -> Optional[float]:
        return await self.jup.token_price_usd(mint, decimals)

    async def buy(
        self, mint: str, decimals: int, usd_amount: float, sol_price_usd: float
    ) -> Fill:
        sol_in = usd_amount / max(sol_price_usd, 1e-9)
        lamports = int(sol_in * LAMPORTS_PER_SOL)

        fees = self.friction.explicit_leg_cost(usd_amount, creates_ata=True)

        if self._rng.random() < self.cfg.friction.paper_tx_failure_rate:
            # A failed transaction still burns its fees. Ignoring that is how
            # paper trading flatters itself.
            return Fill(
                mint=mint,
                side="buy",
                at=time.time(),
                sol_amount=0.0,
                token_amount=0.0,
                price_usd=0.0,
                fee_usd=fees.fixed_usd,
                slippage_bps=0,
                success=False,
                error="simulated transaction failure",
            )

        try:
            quote = await self.jup.quote(
                WSOL_MINT, mint, lamports, self.cfg.exits.entry_slippage_bps
            )
        except (NoRouteError, JupiterError) as exc:
            return Fill(
                mint, "buy", time.time(), 0.0, 0.0, 0.0, fees.fixed_usd, 0,
                success=False, error="quote failed: {}".format(exc)[:200],
            )

        tokens = quote.out_amount
        tokens_whole = tokens / (10 ** decimals)
        if tokens_whole <= 0:
            return Fill(
                mint, "buy", time.time(), 0.0, 0.0, 0.0, fees.fixed_usd, 0,
                success=False, error="quote returned zero tokens",
            )

        return Fill(
            mint=mint,
            side="buy",
            at=time.time(),
            sol_amount=sol_in,
            token_amount=float(tokens),
            price_usd=usd_amount / tokens_whole,
            fee_usd=fees.total_usd,
            slippage_bps=quote.price_impact_bps,
            success=True,
        )

    async def sell(
        self, mint: str, decimals: int, token_amount: float, sol_price_usd: float
    ) -> Fill:
        amount = int(token_amount)
        if amount <= 0:
            return Fill(mint, "sell", time.time(), 0.0, 0.0, 0.0, 0.0, 0,
                        success=False, error="nothing to sell")

        try:
            quote = await self.jup.quote(
                mint, WSOL_MINT, amount, self.cfg.exits.exit_slippage_bps
            )
        except (NoRouteError, JupiterError) as exc:
            # A position we cannot quote out of is the honeypot outcome the
            # gates exist to prevent. Record it as a total loss, loudly.
            log.error("PAPER: no exit route for %s - position is stuck", mint[:8])
            return Fill(
                mint, "sell", time.time(), 0.0, 0.0, 0.0, 0.0, 0,
                success=False, error="no sell route: {}".format(exc)[:200],
            )

        sol_out = quote.out_amount / LAMPORTS_PER_SOL
        usd_out = sol_out * sol_price_usd
        fees = self.friction.explicit_leg_cost(usd_out)
        tokens_whole = amount / (10 ** decimals)

        return Fill(
            mint=mint,
            side="sell",
            at=time.time(),
            sol_amount=sol_out,
            token_amount=float(amount),
            price_usd=usd_out / tokens_whole if tokens_whole else 0.0,
            fee_usd=fees.total_usd,
            slippage_bps=quote.price_impact_bps,
            success=True,
        )

    async def close_token_account(self, mint: str) -> bool:
        # No account was ever created, so there is no rent to reclaim. The
        # friction model already accounts for the reclaim in round_trip().
        return True


# ==========================================================================
# Live
# ==========================================================================
class LiveExecutor(Executor):
    mode = "live"

    def __init__(
        self,
        rpc: RpcClient,
        jup: JupiterClient,
        friction: FrictionModel,
        cfg,
        secret: str,
    ):
        try:
            from solders.keypair import Keypair
        except ImportError as exc:  # pragma: no cover
            raise ExecutionError(
                "live trading needs `solders` - pip install -r requirements.txt"
            ) from exc

        self.rpc = rpc
        self.jup = jup
        self.friction = friction
        self.cfg = cfg
        self.keypair = self._load_keypair(secret)
        self.pubkey = str(self.keypair.pubkey())
        log.warning("LIVE MODE - wallet %s", self.pubkey)

    @staticmethod
    def _load_keypair(secret: str):
        from pathlib import Path

        from solders.keypair import Keypair

        secret = (secret or "").strip()
        if not secret:
            raise ExecutionError("SNIPER_WALLET_SECRET is not set")

        # A path to a keypair JSON, as written by solana-keygen.
        path = Path(secret)
        if path.exists():
            import json

            data = json.loads(path.read_text(encoding="utf-8"))
            return Keypair.from_bytes(bytes(data))

        try:
            return Keypair.from_base58_string(secret)
        except Exception as exc:  # noqa: BLE001
            raise ExecutionError(
                "SNIPER_WALLET_SECRET is neither a readable keypair path nor a "
                "valid base58 secret key"
            ) from exc

    # -- prices -----------------------------------------------------------
    async def price_usd(self, mint: str, decimals: int) -> Optional[float]:
        return await self.jup.token_price_usd(mint, decimals)

    # -- swaps ------------------------------------------------------------
    async def buy(
        self, mint: str, decimals: int, usd_amount: float, sol_price_usd: float
    ) -> Fill:
        lamports = int(usd_amount / max(sol_price_usd, 1e-9) * LAMPORTS_PER_SOL)
        fees = self.friction.explicit_leg_cost(usd_amount, creates_ata=True)
        try:
            quote = await self.jup.quote(
                WSOL_MINT, mint, lamports, self.cfg.exits.entry_slippage_bps
            )
        except (NoRouteError, JupiterError) as exc:
            return Fill(mint, "buy", time.time(), 0.0, 0.0, 0.0, 0.0, 0,
                        success=False, error="quote failed: {}".format(exc)[:200])

        sig, err = await self._execute_swap(quote, label="buy")
        if err:
            # A failed send still cost its fees.
            return Fill(mint, "buy", time.time(), 0.0, 0.0, 0.0, fees.fixed_usd, 0,
                        success=False, error=err)

        tokens_whole = quote.out_amount / (10 ** decimals)
        return Fill(
            mint=mint,
            side="buy",
            at=time.time(),
            sol_amount=lamports / LAMPORTS_PER_SOL,
            token_amount=float(quote.out_amount),
            price_usd=usd_amount / tokens_whole if tokens_whole else 0.0,
            fee_usd=fees.total_usd,
            slippage_bps=quote.price_impact_bps,
            signature=sig,
            success=True,
        )

    async def sell(
        self, mint: str, decimals: int, token_amount: float, sol_price_usd: float
    ) -> Fill:
        amount = int(token_amount)
        if amount <= 0:
            return Fill(mint, "sell", time.time(), 0.0, 0.0, 0.0, 0.0, 0,
                        success=False, error="nothing to sell")
        try:
            quote = await self.jup.quote(
                mint, WSOL_MINT, amount, self.cfg.exits.exit_slippage_bps
            )
        except (NoRouteError, JupiterError) as exc:
            log.error("LIVE: no exit route for %s - position is stuck", mint[:8])
            return Fill(mint, "sell", time.time(), 0.0, 0.0, 0.0, 0.0, 0,
                        success=False, error="no sell route: {}".format(exc)[:200])

        sig, err = await self._execute_swap(quote, label="sell")
        if err:
            return Fill(mint, "sell", time.time(), 0.0, 0.0, 0.0, 0.0, 0,
                        success=False, error=err)

        sol_out = quote.out_amount / LAMPORTS_PER_SOL
        usd_out = sol_out * sol_price_usd
        fees = self.friction.explicit_leg_cost(usd_out)
        tokens_whole = amount / (10 ** decimals)
        return Fill(
            mint=mint,
            side="sell",
            at=time.time(),
            sol_amount=sol_out,
            token_amount=float(amount),
            price_usd=usd_out / tokens_whole if tokens_whole else 0.0,
            fee_usd=fees.total_usd,
            slippage_bps=quote.price_impact_bps,
            signature=sig,
            success=True,
        )

    async def _execute_swap(self, quote: Quote, label: str) -> Tuple[Optional[str], Optional[str]]:
        """Build, simulate, sign, send, confirm. Returns (signature, error)."""
        from solders.transaction import VersionedTransaction

        priority = self.friction.priority_fee_lamports
        try:
            tx_b64 = await self.jup.swap_transaction(
                quote, self.pubkey, priority_fee_lamports=priority
            )
        except JupiterError as exc:
            return None, "swap build failed: {}".format(exc)[:200]

        # Simulate before every send, without exception. A quote cannot see a
        # transfer hook or a program-level guard; a simulation can.
        try:
            sim = await self.rpc.simulate_transaction(tx_b64)
            if sim.get("err"):
                logs = " | ".join((sim.get("logs") or [])[-4:])
                return None, "simulation failed: {} :: {}".format(sim["err"], logs)[:300]
        except RpcError as exc:
            return None, "simulation errored: {}".format(exc)[:200]

        try:
            raw = VersionedTransaction.from_bytes(base64.b64decode(tx_b64))
            signed = VersionedTransaction(raw.message, [self.keypair])
            signed_b64 = base64.b64encode(bytes(signed)).decode("ascii")
        except Exception as exc:  # noqa: BLE001
            return None, "signing failed: {}".format(exc)[:200]

        try:
            if self.cfg.friction.jito_tip_lamports > 0:
                sig = await self._send_via_jito(signed_b64)
            else:
                sig = await self.rpc.send_transaction(signed_b64, skip_preflight=True)
        except (RpcError, ExecutionError) as exc:
            return None, "send failed: {}".format(exc)[:200]

        status = await self.rpc.confirm_signature(sig)
        if not status["confirmed"]:
            return sig, "not confirmed: {}".format(status["err"])

        log.info("%s landed: %s", label, sig)
        return sig, None

    async def _send_via_jito(self, signed_b64: str) -> str:
        """Submit through Jito's block engine.

        Only worth paying for when you are actually racing someone. For the
        filtered late-entry strategy this bot implements, the tip buys
        nothing, which is why jito_tip_lamports defaults to 0.
        """
        import httpx

        payload = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "sendTransaction",
            "params": [signed_b64, {"encoding": "base64"}],
        }
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.post(JITO_TX_ENDPOINT, json=payload)
        if resp.status_code != 200:
            raise ExecutionError("jito {}: {}".format(resp.status_code, resp.text[:200]))
        body = resp.json()
        if "error" in body:
            raise ExecutionError("jito: {}".format(body["error"]))
        return body["result"]

    # -- rent reclaim -----------------------------------------------------
    async def close_token_account(self, mint: str) -> bool:
        """Close the emptied ATA and recover its rent.

        Costs one base fee (5,000 lamports) to reclaim 2,039,280. Selling the
        tokens does not do this for you - the empty account persists and keeps
        holding your SOL until it is explicitly closed.
        """
        from solders.hash import Hash
        from solders.instruction import AccountMeta, Instruction
        from solders.pubkey import Pubkey
        from solders.transaction import Transaction

        try:
            token_program, ata = await self._resolve_ata(mint)
        except (RpcError, ValueError) as exc:
            log.warning("could not resolve ATA for %s: %s", mint[:8], exc)
            return False

        info = await self.rpc.get_account_info(str(ata), encoding="jsonParsed")
        if not info:
            return True  # already closed
        parsed = ((info.get("data") or {}).get("parsed") or {}).get("info") or {}
        balance = int((parsed.get("tokenAmount") or {}).get("amount") or 0)
        if balance > 0:
            log.debug("ATA for %s still holds %d, not closing", mint[:8], balance)
            return False

        owner = self.keypair.pubkey()
        close_ix = Instruction(
            program_id=Pubkey.from_string(token_program),
            accounts=[
                AccountMeta(pubkey=ata, is_signer=False, is_writable=True),
                AccountMeta(pubkey=owner, is_signer=False, is_writable=True),
                AccountMeta(pubkey=owner, is_signer=True, is_writable=False),
            ],
            data=bytes([9]),  # CloseAccount
        )

        try:
            bh = await self.rpc.get_latest_blockhash()
            blockhash = Hash.from_string(bh["blockhash"])
            tx = Transaction.new_signed_with_payer(
                [close_ix], owner, [self.keypair], blockhash
            )
            sig = await self.rpc.send_transaction(
                base64.b64encode(bytes(tx)).decode("ascii")
            )
        except (RpcError, KeyError, Exception) as exc:  # noqa: BLE001
            log.warning("ATA close failed for %s: %s", mint[:8], exc)
            return False

        status = await self.rpc.confirm_signature(sig, timeout_s=30.0)
        if status["confirmed"]:
            log.info("reclaimed rent for %s (%s)", mint[:8], sig)
            return True
        return False

    async def _resolve_ata(self, mint: str):
        """Derive the associated token account for this wallet and mint."""
        from solders.pubkey import Pubkey

        info = await self.rpc.get_account_info(mint)
        token_program = (info or {}).get("owner") or TOKEN_PROGRAM
        if token_program not in (TOKEN_PROGRAM, TOKEN_2022_PROGRAM):
            raise ValueError("mint owned by unexpected program {}".format(token_program))

        ata, _ = Pubkey.find_program_address(
            [
                bytes(self.keypair.pubkey()),
                bytes(Pubkey.from_string(token_program)),
                bytes(Pubkey.from_string(mint)),
            ],
            Pubkey.from_string(ASSOCIATED_TOKEN_PROGRAM),
        )
        return token_program, ata

    async def sweep_empty_token_accounts(self, max_accounts: int = 20) -> int:
        """Close every zero-balance token account this wallet owns.

        Batched, because each close reclaims ~$0.21 and costs a base fee - and
        because after a few dozen trades the stranded rent is a meaningful
        fraction of a $100 bankroll.
        """
        from solders.hash import Hash
        from solders.instruction import AccountMeta, Instruction
        from solders.pubkey import Pubkey
        from solders.transaction import Transaction

        owner = self.keypair.pubkey()
        empties = []
        for program in (TOKEN_PROGRAM, TOKEN_2022_PROGRAM):
            try:
                accounts = await self.rpc.get_token_accounts_by_owner(self.pubkey, program)
            except RpcError:
                continue
            for acct in accounts:
                info = (((acct.get("account") or {}).get("data") or {}).get("parsed") or {}).get("info") or {}
                amount = int((info.get("tokenAmount") or {}).get("amount") or 0)
                if amount == 0:
                    empties.append((program, acct["pubkey"]))

        if not empties:
            log.info("no empty token accounts to sweep")
            return 0

        closed = 0
        for i in range(0, min(len(empties), max_accounts), 12):
            batch = empties[i : i + 12]
            ixs = [
                Instruction(
                    program_id=Pubkey.from_string(program),
                    accounts=[
                        AccountMeta(pubkey=Pubkey.from_string(pk), is_signer=False, is_writable=True),
                        AccountMeta(pubkey=owner, is_signer=False, is_writable=True),
                        AccountMeta(pubkey=owner, is_signer=True, is_writable=False),
                    ],
                    data=bytes([9]),
                )
                for program, pk in batch
            ]
            try:
                bh = await self.rpc.get_latest_blockhash()
                tx = Transaction.new_signed_with_payer(
                    ixs, owner, [self.keypair], Hash.from_string(bh["blockhash"])
                )
                sig = await self.rpc.send_transaction(
                    base64.b64encode(bytes(tx)).decode("ascii")
                )
                status = await self.rpc.confirm_signature(sig, timeout_s=30.0)
                if status["confirmed"]:
                    closed += len(batch)
                    log.info("closed %d accounts (%s)", len(batch), sig)
            except Exception as exc:  # noqa: BLE001
                log.warning("sweep batch failed: %s", exc)
            await asyncio.sleep(0.5)

        reclaimed = closed * self.cfg.friction.ata_rent_lamports / LAMPORTS_PER_SOL
        log.info("swept %d accounts, reclaimed ~%.5f SOL", closed, reclaimed)
        return closed


# --------------------------------------------------------------------------
# Instruction helpers (hand-built to avoid a heavyweight SDK dependency)
# --------------------------------------------------------------------------
def compute_unit_limit_ix(units: int):
    from solders.instruction import Instruction
    from solders.pubkey import Pubkey

    return Instruction(
        program_id=Pubkey.from_string(COMPUTE_BUDGET_PROGRAM),
        accounts=[],
        data=bytes([2]) + struct.pack("<I", units),
    )


def compute_unit_price_ix(micro_lamports: int):
    from solders.instruction import Instruction
    from solders.pubkey import Pubkey

    return Instruction(
        program_id=Pubkey.from_string(COMPUTE_BUDGET_PROGRAM),
        accounts=[],
        data=bytes([3]) + struct.pack("<Q", micro_lamports),
    )


def jito_tip_ix(payer, lamports: int):
    """System transfer to one of Jito's tip accounts, chosen at random to
    spread load across them as Jito asks."""
    from solders.instruction import AccountMeta, Instruction
    from solders.pubkey import Pubkey

    tip_account = Pubkey.from_string(random.choice(JITO_TIP_ACCOUNTS))
    return Instruction(
        program_id=Pubkey.from_string(SYSTEM_PROGRAM),
        accounts=[
            AccountMeta(pubkey=payer, is_signer=True, is_writable=True),
            AccountMeta(pubkey=tip_account, is_signer=False, is_writable=True),
        ],
        data=struct.pack("<I", 2) + struct.pack("<Q", lamports),
    )
