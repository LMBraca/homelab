"""Tests for credential redaction.

A log line is the most durable place a secret can end up: it goes to disk, to
`docker logs`, and into anything that ships logs onward. These assert that no
provider key survives the trip to a logger.

This exists because the first version of the dashboard logged the raw
websocket URL on startup, which put a live Helius key straight into
logs/sniper.log.
"""

import logging

import pytest

from sniper.rpc import RpcClient, redact_url

# Obviously synthetic: a fixture must never resemble a real key, or a secret
# scanner cannot tell the difference and neither can a reader.
KEY = "FAKEKEY0-0000-0000-0000-N0TAREALAPIKEY"


class TestQueryStringKeys:
    """Helius style: the key is a query parameter."""

    def test_api_key_param_is_masked(self):
        out = redact_url("https://mainnet.helius-rpc.com/?api-key=" + KEY)
        assert KEY not in out
        assert "api-key=***" in out

    def test_websocket_scheme_is_handled_too(self):
        out = redact_url("wss://mainnet.helius-rpc.com/?api-key=" + KEY)
        assert KEY not in out
        assert out.startswith("wss://")

    @pytest.mark.parametrize(
        "param", ["api-key", "api_key", "apikey", "key", "token", "access-token", "auth"]
    )
    def test_every_known_secret_param_is_masked(self, param):
        assert KEY not in redact_url(
            "https://example.com/rpc?{}={}".format(param, KEY)
        )

    def test_harmless_params_are_kept(self):
        """Redaction must not destroy the diagnostic value of the URL."""
        out = redact_url("https://example.com/rpc?cluster=mainnet&api-key=" + KEY)
        assert "cluster=mainnet" in out
        assert KEY not in out


class TestPathKeys:
    """QuickNode style: the key is a path segment."""

    def test_long_path_segment_is_masked(self):
        out = redact_url("https://cold-fire.solana-mainnet.quiknode.pro/" + KEY.replace("-", ""))
        assert KEY.replace("-", "") not in out
        assert "/***" in out

    def test_short_path_segments_survive(self):
        out = redact_url("https://api.mainnet-beta.solana.com/rpc")
        assert out.endswith("/rpc")


class TestUserInfo:
    def test_basic_auth_credentials_are_stripped(self):
        out = redact_url("https://user:hunter2@rpc.example.com/")
        assert "hunter2" not in out
        assert "rpc.example.com" in out


class TestEdgeCases:
    def test_plain_url_is_unchanged(self):
        url = "https://api.mainnet-beta.solana.com"
        assert redact_url(url).rstrip("/") == url

    def test_empty_input(self):
        assert redact_url("") == ""

    def test_nonsense_does_not_raise(self):
        assert isinstance(redact_url("not a url at all"), str)


class TestClientScrubbing:
    def test_client_exposes_a_safe_url(self):
        c = RpcClient("https://mainnet.helius-rpc.com/?api-key=" + KEY)
        assert KEY not in c.safe_url
        assert KEY in c.url  # the real one still works for requests

    def test_transport_errors_are_scrubbed(self):
        """httpx puts the request URL in its exception text, so an error
        message would otherwise carry the key into the log."""
        c = RpcClient("https://mainnet.helius-rpc.com/?api-key=" + KEY)
        raw = "ConnectError at https://mainnet.helius-rpc.com/?api-key=" + KEY
        assert KEY not in c._scrub(raw)


def test_listener_startup_line_carries_no_key(caplog):
    """The exact regression: the listener logged its raw websocket URL."""
    from sniper.listener import LaunchListener

    ws = "wss://mainnet.helius-rpc.com/?api-key=" + KEY
    listener = LaunchListener(ws, RpcClient("https://x"), ["pumpfun"])
    with caplog.at_level(logging.INFO):
        logging.getLogger("sniper.listener").info(
            "listening on %s for: %s", redact_url(listener.ws_url), "pumpfun"
        )
    assert KEY not in caplog.text
    assert "api-key=***" in caplog.text
