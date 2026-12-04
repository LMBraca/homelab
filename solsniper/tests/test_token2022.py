"""Tests for mint parsing.

This is the module whose failure mode is "bought a token that cannot be
sold", so it gets the most coverage. Every fixture is built byte-by-byte
against the documented on-chain layout rather than captured from a node, so
a layout misunderstanding shows up here rather than in production.
"""

import struct

import base58
import pytest

from sniper.token2022 import (
    EXTENSION_NAMES,
    HOSTILE_EXTENSIONS,
    MintParseError,
    parse_mint,
)

AUTHORITY = "9WzDXwBbmkg8ZTbNMqUxvQRAyrZzDsGYdLVL9zYtAWWM"
AUTH_BYTES = base58.b58decode(AUTHORITY)


def build_mint(
    mint_authority=None,
    freeze_authority=None,
    supply=1_000_000_000_000_000,
    decimals=6,
    initialized=True,
    extensions=None,
):
    """Construct a mint account exactly as the token programs lay it out."""
    buf = bytearray(82)
    if mint_authority:
        struct.pack_into("<I", buf, 0, 1)
        buf[4:36] = base58.b58decode(mint_authority)
    struct.pack_into("<Q", buf, 36, supply)
    buf[44] = decimals
    buf[45] = 1 if initialized else 0
    if freeze_authority:
        struct.pack_into("<I", buf, 46, 1)
        buf[50:82] = base58.b58decode(freeze_authority)

    if extensions is None:
        return bytes(buf)

    # Token-2022: pad the base to 165, set the account type, then TLV.
    buf.extend(b"\x00" * (165 - len(buf)))
    buf.append(1)  # AccountType::Mint
    for ext_id, payload in extensions:
        buf.extend(struct.pack("<HH", ext_id, len(payload)))
        buf.extend(payload)
    return bytes(buf)


def transfer_fee_payload(bps=0, authority=None):
    """TransferFeeConfig: authority, withdraw authority, withheld, then the
    older and newer fee structs. basis_points is the trailing u16 of each."""
    p = bytearray(108)
    if authority:
        p[0:32] = base58.b58decode(authority)
    struct.pack_into("<H", p, 88, bps)   # older
    struct.pack_into("<H", p, 106, bps)  # newer
    return bytes(p)


class TestBaseLayout:
    def test_clean_mint_has_no_authorities(self):
        m = parse_mint(build_mint())
        assert m.mint_authority is None
        assert m.freeze_authority is None
        assert m.decimals == 6
        assert m.supply == 1_000_000_000_000_000
        assert m.is_initialized is True
        assert m.extensions == []

    def test_live_mint_authority_is_read(self):
        m = parse_mint(build_mint(mint_authority=AUTHORITY))
        assert m.mint_authority == AUTHORITY

    def test_live_freeze_authority_is_read(self):
        m = parse_mint(build_mint(freeze_authority=AUTHORITY))
        assert m.freeze_authority == AUTHORITY

    def test_both_authorities_read_independently(self):
        m = parse_mint(build_mint(mint_authority=AUTHORITY, freeze_authority=AUTHORITY))
        assert m.mint_authority == AUTHORITY
        assert m.freeze_authority == AUTHORITY

    def test_all_zero_pubkey_counts_as_revoked(self):
        """Some launchpads write the system-program key instead of clearing
        the COption tag. Treating that as a live authority would reject every
        token they produce."""
        buf = bytearray(build_mint())
        struct.pack_into("<I", buf, 0, 1)
        buf[4:36] = b"\x00" * 32
        assert parse_mint(bytes(buf)).mint_authority is None

    def test_truncated_account_raises(self):
        with pytest.raises(MintParseError):
            parse_mint(b"\x00" * 40)

    def test_decimals_zero_is_valid(self):
        assert parse_mint(build_mint(decimals=0)).decimals == 0


class TestExtensions:
    def test_plain_spl_mint_reports_no_extensions(self):
        assert parse_mint(build_mint()).extensions == []

    def test_benign_extension_is_named(self):
        m = parse_mint(build_mint(extensions=[(18, b"\x00" * 64)]))
        assert m.extensions == ["metadata_pointer"]
        assert m.hostile_extensions == []

    def test_transfer_hook_is_flagged_hostile(self):
        m = parse_mint(build_mint(extensions=[(14, b"\x00" * 64)]))
        assert "transfer_hook" in m.extensions
        assert "transfer_hook" in m.hostile_extensions

    def test_permanent_delegate_is_flagged_hostile(self):
        m = parse_mint(build_mint(extensions=[(12, b"\x00" * 32)]))
        assert "permanent_delegate" in m.hostile_extensions

    def test_pausable_is_flagged_hostile(self):
        m = parse_mint(build_mint(extensions=[(26, b"\x00" * 32)]))
        assert "pausable" in m.hostile_extensions

    def test_multiple_extensions_all_parsed(self):
        m = parse_mint(
            build_mint(extensions=[(18, b"\x00" * 64), (14, b"\x00" * 64), (19, b"ab")])
        )
        assert m.extensions == ["metadata_pointer", "transfer_hook", "token_metadata"]

    def test_unknown_extension_id_is_surfaced_not_swallowed(self):
        """An extension we have never heard of must be visible, so the
        allowlist gate can reject it. Silently dropping it would fail open."""
        m = parse_mint(build_mint(extensions=[(9999, b"\x00" * 8)]))
        assert 9999 in m.unknown_extension_ids
        assert "unknown_9999" in m.extensions

    def test_truncated_tlv_stops_cleanly(self):
        buf = bytearray(build_mint(extensions=[(18, b"\x00" * 64)]))
        buf.extend(struct.pack("<HH", 14, 200))  # claims 200 bytes, supplies none
        m = parse_mint(bytes(buf))
        assert m.extensions == ["metadata_pointer"]

    def test_uninitialised_marker_ends_the_region(self):
        buf = bytearray(build_mint(extensions=[(18, b"\x00" * 64)]))
        buf.extend(struct.pack("<HH", 0, 0))
        buf.extend(struct.pack("<HH", 14, 4) + b"\x00" * 4)
        m = parse_mint(bytes(buf))
        assert "transfer_hook" not in m.extensions


class TestTransferFee:
    def test_zero_fee_no_authority(self):
        m = parse_mint(build_mint(extensions=[(1, transfer_fee_payload(0))]))
        assert m.transfer_fee_bps == 0
        assert m.transfer_fee_authority is None

    def test_nonzero_fee_is_read(self):
        m = parse_mint(build_mint(extensions=[(1, transfer_fee_payload(500))]))
        assert m.transfer_fee_bps == 500

    def test_live_fee_authority_is_read(self):
        """A 0-bps fee is worth nothing if someone can raise it after you buy."""
        m = parse_mint(
            build_mint(extensions=[(1, transfer_fee_payload(0, authority=AUTHORITY))])
        )
        assert m.transfer_fee_bps == 0
        assert m.transfer_fee_authority == AUTHORITY

    def test_higher_of_older_and_newer_fee_wins(self):
        p = bytearray(transfer_fee_payload(0))
        struct.pack_into("<H", p, 88, 300)   # older = 300
        struct.pack_into("<H", p, 106, 100)  # newer = 100
        m = parse_mint(build_mint(extensions=[(1, bytes(p))]))
        assert m.transfer_fee_bps == 300

    def test_short_payload_does_not_crash(self):
        m = parse_mint(build_mint(extensions=[(1, b"\x00" * 10)]))
        assert m.transfer_fee_bps == 0


def test_every_hostile_extension_has_a_name():
    """Guards against a typo in HOSTILE_EXTENSIONS silently disabling a check."""
    names = set(EXTENSION_NAMES.values())
    assert HOSTILE_EXTENSIONS <= names
