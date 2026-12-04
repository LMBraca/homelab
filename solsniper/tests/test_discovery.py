"""Tests for poll-based launch discovery.

This replaced a websocket subscription that delivered 9,137,063 messages to
find 728 launches - roughly 40-80 GB/day - and got the connection refused with
HTTP 429 for 13 hours. Polling returns only creations.

The properties that matter here are the ones whose failure is SILENT: missing
launches because the poll interval outran the page, and double-counting a
token that appears in two pools.
"""

import asyncio
import json
import time

import pytest

from sniper.discovery import DEX_VENUES, PoolDiscovery, _parse_ts


def pool(mint, dex="pump-fun", created=None, name="X / SOL", liq="1000"):
    """One row shaped like the real API response."""
    return {
        "id": "solana_pool_" + mint,
        "attributes": {
            "name": name,
            "pool_created_at": created,
            "reserve_in_usd": liq,
        },
        "relationships": {
            "base_token": {"data": {"id": "solana_" + mint}},
            "dex": {"data": {"id": dex}},
        },
    }


def body(pools, tokens=True):
    included = []
    if tokens:
        for p in pools:
            mint = p["relationships"]["base_token"]["data"]["id"].split("_", 1)[1]
            included.append(
                {"id": "solana_" + mint, "type": "token",
                 "attributes": {"address": mint}}
            )
    return {"data": pools, "included": included}


def iso(offset_s=0):
    return time.strftime(
        "%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - offset_s)
    )


class StubDiscovery(PoolDiscovery):
    """Serves canned pages instead of hitting the network."""

    def __init__(self, pages, **kw):
        super().__init__(**kw)
        self.pages_data = pages
        self.fetches = 0

    async def _fetch(self, page):
        self.fetches += 1
        if isinstance(self.pages_data, Exception):
            raise self.pages_data
        return self.pages_data[page - 1]


def run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


class TestExtraction:
    def test_it_pulls_the_mint_not_the_pool(self):
        """The pool address is not the token. Confusing them would evaluate
        the wrong account entirely."""
        d = StubDiscovery([body([pool("MINTAAA", created=iso(30))])])
        out = run(d.poll())
        assert [l.mint for l in out] == ["MINTAAA"]

    def test_it_falls_back_to_the_composite_id(self):
        """When the token is not sideloaded, the id still carries the mint."""
        d = StubDiscovery([body([pool("MINTBBB", created=iso(30))], tokens=False)])
        assert run(d.poll())[0].mint == "MINTBBB"

    def test_detected_at_is_the_real_creation_time(self):
        """Not the poll time - otherwise every token looks freshly born and
        the maturation window measures the wrong thing."""
        d = StubDiscovery([body([pool("M", created=iso(300))])])
        launch = run(d.poll())[0]
        assert 290 < launch.age_s < 320

    @pytest.mark.parametrize("dex,venue", list(DEX_VENUES.items()))
    def test_known_dexes_map_to_venues(self, dex, venue):
        d = StubDiscovery([body([pool("M" + dex, dex=dex, created=iso(10))])])
        assert run(d.poll())[0].venue == venue

    def test_an_unknown_dex_is_recorded_not_dropped(self):
        """A new launchpad appearing is information, not an error."""
        d = StubDiscovery([body([pool("M", dex="brand-new-dex", created=iso(10))])])
        assert run(d.poll())[0].venue == "brand_new_dex"


class TestDeduplication:
    def test_the_same_token_in_two_pools_is_one_launch(self):
        """A pump.fun bonding curve and its PumpSwap pool after graduation are
        two rows describing one asset."""
        pools = [
            pool("SAME", dex="pump-fun", created=iso(20)),
            pool("SAME", dex="pumpswap", created=iso(20)),
        ]
        d = StubDiscovery([body(pools)])
        assert len(run(d.poll())) == 1
        assert d.stats.duplicates == 1

    def test_a_token_seen_in_an_earlier_poll_is_not_re_emitted(self):
        page = body([pool("M", created=iso(20))])
        d = StubDiscovery([page])
        assert len(run(d.poll())) == 1
        assert len(run(d.poll())) == 0


class TestFiltering:
    def test_pools_older_than_the_window_are_skipped(self):
        d = StubDiscovery(
            [body([pool("OLD", created=iso(5000)), pool("NEW", created=iso(30))])],
            max_age_s=900.0,
        )
        assert [l.mint for l in run(d.poll())] == ["NEW"]

    def test_venue_filter_is_applied_when_set(self):
        pools = [
            pool("A", dex="pump-fun", created=iso(10)),
            pool("B", dex="orca", created=iso(10)),
        ]
        d = StubDiscovery([body(pools)], venues=["pumpfun"])
        assert [l.mint for l in run(d.poll())] == ["A"]

    def test_a_pool_with_no_timestamp_is_skipped(self):
        """Without a creation time the maturation window is meaningless."""
        d = StubDiscovery([body([pool("M", created=None)])])
        assert run(d.poll()) == []


class TestKeepingUp:
    """The silent failure: launches ageing off the page between polls."""

    def test_it_reports_falling_behind(self):
        # A page spanning 30s, polled every 60s, misses half of everything.
        pools = [pool("M%d" % i, created=iso(i * 2)) for i in range(16)]
        d = StubDiscovery([body(pools)])
        run(d.poll())
        assert d.health(poll_interval_s=60.0)["keeping_up"] is False

    def test_it_reports_healthy_with_margin(self):
        pools = [pool("M%d" % i, created=iso(i * 2)) for i in range(16)]
        d = StubDiscovery([body(pools)])
        run(d.poll())
        h = d.health(poll_interval_s=5.0)
        assert h["keeping_up"] is True
        assert h["coverage_ratio"] > 2.0

    def test_health_is_safe_before_any_poll(self):
        d = StubDiscovery([body([])])
        assert d.health(poll_interval_s=15.0)["keeping_up"] is True


class TestResilience:
    def test_a_failed_poll_does_not_raise(self):
        """Discovery dying takes the whole bot down with it."""
        d = StubDiscovery(RuntimeError("boom"))
        assert run(d.poll()) == []
        assert d.stats.errors == 1

    def test_a_429_is_counted_separately(self):
        d = StubDiscovery(RuntimeError("429 rate limited by discovery API"))
        run(d.poll())
        assert d.stats.rate_limited == 1

    def test_an_empty_page_is_not_an_error(self):
        d = StubDiscovery([body([])])
        assert run(d.poll()) == []
        assert d.stats.errors == 0

    def test_malformed_rows_are_skipped_individually(self):
        pools = [{"id": "junk"}, pool("GOOD", created=iso(10))]
        d = StubDiscovery([body(pools, tokens=False)])
        assert [l.mint for l in run(d.poll())] == ["GOOD"]


class TestTimestamps:
    def test_it_parses_the_api_format_as_utc(self):
        """Asserted by round-trip rather than a hardcoded epoch: the timestamp
        is UTC, and reading it as local time would shift every launch age by
        the host's offset - silently breaking the maturation window."""
        import calendar

        stamp = "2026-09-09T15:12:05Z"
        expected = calendar.timegm(time.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ"))
        assert _parse_ts(stamp) == pytest.approx(expected, abs=1)

    def test_a_known_offset_yields_that_age(self):
        assert time.time() - _parse_ts(iso(300)) == pytest.approx(300, abs=2)

    @pytest.mark.parametrize("bad", [None, "", "not-a-date", "2026-09-09"])
    def test_bad_timestamps_return_none(self, bad):
        assert _parse_ts(bad) is None


class TestLiquidityPreFilter:
    """Filtering at discovery is what keeps RPC inside a free-tier budget.

    Polling finds ~30x more launches than the old subscription. Evaluating all
    of them ran roughly 6M RPC credits/month against a 1M allowance, the
    provider began refusing every getAccountInfo, and the bot recorded 719
    perfectly good tokens as bad. The index reports liquidity for free, so the
    cheapest place to drop a token is before any RPC is spent on it.
    """

    def test_thin_pools_are_dropped_before_any_rpc(self):
        pools = [
            pool("THIN", created=iso(10), liq="120"),
            pool("DEEP", created=iso(10), liq="42000"),
        ]
        d = StubDiscovery([body(pools)], min_liquidity_usd=8000.0)
        assert [l.mint for l in run(d.poll())] == ["DEEP"]
        assert d.stats.below_liquidity == 1

    def test_zero_disables_the_filter(self):
        d = StubDiscovery([body([pool("M", created=iso(10), liq="0")])],
                          min_liquidity_usd=0.0)
        assert len(run(d.poll())) == 1

    def test_a_missing_reserve_counts_as_zero(self):
        """Absent is not the same as large - treating it as passing would put
        the RPC cost back."""
        p = pool("M", created=iso(10))
        p["attributes"]["reserve_in_usd"] = None
        d = StubDiscovery([body([p])], min_liquidity_usd=8000.0)
        assert run(d.poll()) == []

    def test_reserves_arrive_as_strings(self):
        d = StubDiscovery([body([pool("M", created=iso(10), liq="9500.25")])],
                          min_liquidity_usd=8000.0)
        assert len(run(d.poll())) == 1

    def test_the_filter_sits_below_the_gate_threshold(self):
        """Discovery must not discard tokens still building toward the gate's
        floor, or the retry mechanism never gets to see them mature."""
        from sniper.config import load_config

        cfg = load_config()
        assert (cfg.listener.poll_min_liquidity_usd
                < cfg.gates.liquidity.min_liquidity_usd)
