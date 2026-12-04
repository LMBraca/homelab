"""On-chain program IDs and protocol constants.

Everything here is a fixed mainnet address. If one of these is wrong the bot
misreads the chain, so they are isolated in one file that is easy to audit
against a block explorer.
"""

from __future__ import annotations

# --- Core SPL --------------------------------------------------------------
TOKEN_PROGRAM = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"
TOKEN_2022_PROGRAM = "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb"
ASSOCIATED_TOKEN_PROGRAM = "ATokenGPvbdGVxr1b2hvZbsiqW5xWH25efTNsLJA8knL"
SYSTEM_PROGRAM = "11111111111111111111111111111111"
WSOL_MINT = "So11111111111111111111111111111111111111112"
USDC_MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"

# --- Launchpads and AMMs ---------------------------------------------------
PUMPFUN_PROGRAM = "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P"
PUMPSWAP_PROGRAM = "pAMMBay6oceH9fJKBRHGP5D4bD4sWpmSwMn52FMfXEA"
RAYDIUM_V4_PROGRAM = "675kPX9MHTjS2zt1qfr1NYHuzeLXfQM9H24wFSUt1Mp8"
RAYDIUM_CPMM_PROGRAM = "CPMMoo8L3F4NbTegBCKVNunggL7H1ZpdTHKxQB5qKP1C"
RAYDIUM_CLMM_PROGRAM = "CAMMCzo5YL8w4VFF8KVHrK22GGUsp5VTaW7grrKgrWqK"
METEORA_DLMM_PROGRAM = "LBUZKhRxPF3XUpBCjp4YzTKgLccjZhTSDM9YuVaPwxo"

# Log lines emitted when a new pool / token is created. Matching on the log
# text is cruder than decoding the instruction, but it is stable across
# program upgrades that keep the instruction names and it costs no extra RPC.
VENUES = {
    "pumpfun": {
        "program": PUMPFUN_PROGRAM,
        "create_markers": ("Program log: Instruction: Create",),
    },
    "pumpswap": {
        "program": PUMPSWAP_PROGRAM,
        "create_markers": ("Program log: Instruction: CreatePool",),
    },
    "raydium_v4": {
        "program": RAYDIUM_V4_PROGRAM,
        "create_markers": ("initialize2", "Program log: initialize2"),
    },
    "raydium_cpmm": {
        "program": RAYDIUM_CPMM_PROGRAM,
        "create_markers": ("Program log: Instruction: Initialize",),
    },
    "meteora_dlmm": {
        "program": METEORA_DLMM_PROGRAM,
        "create_markers": ("Program log: Instruction: InitializeLbPair",),
    },
}

# --- Addresses that hold supply but are not "holders" -----------------------
# Excluded from concentration maths. A pool vault holding 80% of supply is
# the pool doing its job; a wallet holding 80% is the token's obituary.
BURN_ADDRESSES = {
    "1nc1nerator11111111111111111111111111111111",
    "11111111111111111111111111111111",
}
# Programs whose PDAs hold pool liquidity. A holder whose owner account is
# owned by one of these is the pool itself, not a whale.
#
# This has to be resolved per-token, not from a fixed list: pump.fun derives a
# separate bonding-curve PDA for every mint, so its address is different for
# every token and a static allowlist can never contain it. Counting that
# balance as a concentrated holder rejects healthy tokens for the crime of
# having liquidity.
POOL_OWNER_PROGRAMS = {
    PUMPFUN_PROGRAM,
    PUMPSWAP_PROGRAM,
    RAYDIUM_V4_PROGRAM,
    RAYDIUM_CPMM_PROGRAM,
    RAYDIUM_CLMM_PROGRAM,
    METEORA_DLMM_PROGRAM,
}

KNOWN_POOL_AUTHORITIES = {
    # Raydium AMM v4 pool authority - owns every v4 pool vault.
    "5Q544fKrFoe6tsEbD7S8EmxGTJYAKtTVhAW5Q5pge4j1",
    # Raydium CPMM / CLMM authority.
    "GpMZbSM2GgvTKHJirzeGfMFoaZ8UR2X7F4v8vHTvxFbL",
    # Meteora vault authority.
    "24Uqj9JCLxUeoC3hGfh5W3s9FM9uCHDS2SG3LYwBpyTi",
}

# --- Jito ------------------------------------------------------------------
JITO_TIP_ACCOUNTS = [
    "96gYZGLnJYVFmbjzopPSU6QiEV5fGqZNyN9nmNhvrZU5",
    "HFqU5x63VTqvQss8hp11i4wVV8bD44PvwucfZ2bU7gRe",
    "Cw8CFyM9FkoMi7K7Crf6HNQqf4uEMzpKw6QNghXLvLkY",
    "ADaUMid9yfUytqMBgopwjb2DTLSokTSzL1zt6iGPaS49",
    "DfXygSm4jCyNCybVYYK6DwvWqjKee8pbDmJGcLWNDXjh",
    "ADuUkR4vqLUMWXxW9gh6D6L8pMSawimctcNZ5pGwDcEt",
    "DttWaMuVvTiduZRnguLF7jNxTgiMBZ1hyAumKUiL2KRL",
    "3AVi9Tg9Uo68tJfuvoKvqKNWKkC5wPdSSdeBnizKZ6jT",
]
JITO_TX_ENDPOINT = "https://mainnet.block-engine.jito.wtf/api/v1/transactions"

# --- Units -----------------------------------------------------------------
LAMPORTS_PER_SOL = 1_000_000_000
# Rent-exempt minimum for a 165-byte SPL token account. Every first-time
# token purchase locks this, and selling does NOT return it.
ATA_RENT_LAMPORTS = 2_039_280
