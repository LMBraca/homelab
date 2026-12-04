"""SPL Token and Token-2022 mint account parsing.

This is the safety-critical module. If it misreads an authority or misses an
extension, the bot buys a token it can be prevented from selling. It is
hand-written rather than delegated to a library so the parse is auditable
against the on-chain layout, and it is the most heavily tested module here.

Layout (both programs share the first 82 bytes):
    0..4    mint_authority COption tag   (u32 LE, 1 = Some)
    4..36   mint_authority pubkey
    36..44  supply                       (u64 LE)
    44      decimals                     (u8)
    45      is_initialized               (u8)
    46..50  freeze_authority COption tag (u32 LE, 1 = Some)
    50..82  freeze_authority pubkey

Token-2022 appends, after padding the base to 165 bytes:
    165     account type                 (u8, 1 = Mint)
    166..   TLV entries: u16 type, u16 length, <length> bytes of data
"""

from __future__ import annotations

import struct
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

import base58

BASE_MINT_LEN = 82
ACCOUNT_TYPE_OFFSET = 165
TLV_START = 166
ACCOUNT_TYPE_MINT = 1

# Extension discriminants from spl-token-2022. Names are the snake_case form
# used in config so an allowlist entry reads the same as the on-chain concept.
EXTENSION_NAMES: Dict[int, str] = {
    0: "uninitialized",
    1: "transfer_fee_config",
    2: "transfer_fee_amount",
    3: "mint_close_authority",
    4: "confidential_transfer_mint",
    5: "confidential_transfer_account",
    6: "default_account_state",
    7: "immutable_owner",
    8: "memo_transfer",
    9: "non_transferable",
    10: "interest_bearing_config",
    11: "cpi_guard",
    12: "permanent_delegate",
    13: "non_transferable_account",
    14: "transfer_hook",
    15: "transfer_hook_account",
    16: "confidential_transfer_fee_config",
    17: "confidential_transfer_fee_amount",
    18: "metadata_pointer",
    19: "token_metadata",
    20: "group_pointer",
    21: "token_group",
    22: "group_member_pointer",
    23: "token_group_member",
    24: "confidential_mint_burn",
    25: "scaled_ui_amount",
    26: "pausable",
}

# Extensions that can stop, tax, or seize a transfer. Kept for reporting;
# the gate itself uses the config allowlist, which fails closed on anything
# it has never heard of.
HOSTILE_EXTENSIONS = {
    "transfer_fee_config",
    "default_account_state",
    "non_transferable",
    "interest_bearing_config",
    "permanent_delegate",
    "transfer_hook",
    "pausable",
    "scaled_ui_amount",
    "confidential_transfer_mint",
    "mint_close_authority",
}

NULL_PUBKEY = "11111111111111111111111111111111"


@dataclass
class ParsedMint:
    decimals: int
    supply: int
    mint_authority: Optional[str]
    freeze_authority: Optional[str]
    is_initialized: bool
    extensions: List[str]
    unknown_extension_ids: List[int]
    transfer_fee_bps: int = 0
    transfer_fee_authority: Optional[str] = None

    @property
    def hostile_extensions(self) -> List[str]:
        return [e for e in self.extensions if e in HOSTILE_EXTENSIONS]


class MintParseError(Exception):
    pass


def _pubkey(data: bytes) -> str:
    return base58.b58encode(data).decode("ascii")


def _coption_pubkey(data: bytes, offset: int) -> Optional[str]:
    """Read a COption<Pubkey>: 4-byte LE tag then 32 bytes.

    Tag 0 means None (revoked). Anything else means Some. We additionally
    treat the all-zero system-program pubkey as revoked, because a few
    launchpads write that instead of clearing the tag.
    """
    tag = struct.unpack_from("<I", data, offset)[0]
    if tag == 0:
        return None
    key = _pubkey(data[offset + 4 : offset + 36])
    return None if key == NULL_PUBKEY else key


def parse_mint(raw: bytes) -> ParsedMint:
    """Parse a mint account. Works for both SPL Token and Token-2022."""
    if len(raw) < BASE_MINT_LEN:
        raise MintParseError(
            "mint account too short: {} bytes, need {}".format(len(raw), BASE_MINT_LEN)
        )

    mint_authority = _coption_pubkey(raw, 0)
    supply = struct.unpack_from("<Q", raw, 36)[0]
    decimals = raw[44]
    is_initialized = raw[45] == 1
    freeze_authority = _coption_pubkey(raw, 46)

    extensions: List[str] = []
    unknown: List[int] = []
    transfer_fee_bps = 0
    transfer_fee_authority: Optional[str] = None

    # A plain SPL Token mint is exactly 82 bytes and has no TLV region.
    if len(raw) > ACCOUNT_TYPE_OFFSET and raw[ACCOUNT_TYPE_OFFSET] == ACCOUNT_TYPE_MINT:
        for ext_id, payload in _iter_tlv(raw):
            name = EXTENSION_NAMES.get(ext_id)
            if name is None:
                unknown.append(ext_id)
                extensions.append("unknown_{}".format(ext_id))
                continue
            extensions.append(name)
            if name == "transfer_fee_config":
                fee_bps, fee_auth = _parse_transfer_fee_config(payload)
                transfer_fee_bps = fee_bps
                transfer_fee_authority = fee_auth

    return ParsedMint(
        decimals=decimals,
        supply=supply,
        mint_authority=mint_authority,
        freeze_authority=freeze_authority,
        is_initialized=is_initialized,
        extensions=extensions,
        unknown_extension_ids=unknown,
        transfer_fee_bps=transfer_fee_bps,
        transfer_fee_authority=transfer_fee_authority,
    )


def _iter_tlv(raw: bytes) -> List[Tuple[int, bytes]]:
    """Walk the TLV region. Stops cleanly on truncation rather than raising.

    A malformed tail is itself suspicious, so callers see whatever was parsed
    before the break plus, in practice, an allowlist that rejects surprises.
    """
    out: List[Tuple[int, bytes]] = []
    offset = TLV_START
    n = len(raw)
    while offset + 4 <= n:
        ext_type, length = struct.unpack_from("<HH", raw, offset)
        offset += 4
        if ext_type == 0:  # uninitialized: end of the initialised region
            break
        if offset + length > n:
            break
        out.append((ext_type, raw[offset : offset + length]))
        offset += length
        if len(out) > 64:  # nothing legitimate carries this many extensions
            break
    return out


def _parse_transfer_fee_config(payload: bytes) -> Tuple[int, Optional[str]]:
    """Extract the current fee in bps and the authority that can change it.

    TransferFeeConfig layout:
        0..32    transfer_fee_config_authority (Pubkey, zero = None)
        32..64   withdraw_withheld_authority   (Pubkey)
        64..72   withheld_amount               (u64)
        72..     older_transfer_fee { epoch u64, maximum_fee u64, basis_points u16 }
        ..       newer_transfer_fee { same }

    We read the NEWER fee, since that is what will apply, and report the
    authority: a 0-bps fee is worth nothing if someone can raise it later.
    """
    if len(payload) < 108:
        return 0, None
    auth_bytes = payload[0:32]
    authority = None if auth_bytes == b"\x00" * 32 else _pubkey(auth_bytes)
    # older at 72..90, newer at 90..108; basis_points is the trailing u16.
    try:
        newer_bps = struct.unpack_from("<H", payload, 106)[0]
        older_bps = struct.unpack_from("<H", payload, 88)[0]
    except struct.error:
        return 0, authority
    return max(newer_bps, older_bps), authority


def decode_account_data(value: Dict) -> bytes:
    """Pull raw bytes out of an RPC account value with base64 encoding."""
    import base64 as _b64

    data = value.get("data")
    if isinstance(data, list) and data:
        return _b64.b64decode(data[0])
    if isinstance(data, str):
        return _b64.b64decode(data)
    raise MintParseError("unrecognised account data encoding: {!r}".format(type(data)))
