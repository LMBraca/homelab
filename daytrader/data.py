"""
Yahoo Finance data client — real market data, no API key, stdlib only.

Yahoo's public chart endpoint returns OHLCV for intraday (1m/5m) and daily bars.
We parse it, convert timestamps to US/Eastern, and hand back simple Candle objects.
"""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, date

from config import ET

_BASE = "https://query1.finance.yahoo.com/v8/finance/chart/{sym}"
_HEADERS = {
    # Yahoo blocks the default urllib UA; a browser-ish UA returns data.
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                  "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36",
    "Accept": "application/json",
}


@dataclass
class Candle:
    t: datetime          # bar open time, tz-aware US/Eastern
    open: float
    high: float
    low: float
    close: float
    volume: float

    @property
    def is_bull(self) -> bool:
        return self.close > self.open

    @property
    def is_bear(self) -> bool:
        return self.close < self.open

    @property
    def body_top(self) -> float:
        return max(self.open, self.close)

    @property
    def body_bottom(self) -> float:
        return min(self.open, self.close)


class DataError(Exception):
    pass


def _get(url: str, retries: int = 3, backoff: float = 1.5) -> dict:
    last = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers=_HEADERS)
            with urllib.request.urlopen(req, timeout=20) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, json.JSONDecodeError) as e:
            last = e
            time.sleep(backoff * (attempt + 1))
    raise DataError(f"request failed after {retries} tries: {url} ({last})")


def _parse(payload: dict) -> list[Candle]:
    chart = payload.get("chart") or {}
    if chart.get("error"):
        raise DataError(str(chart["error"]))
    results = chart.get("result") or []
    if not results:
        return []
    res = results[0]
    ts = res.get("timestamp") or []
    quote = ((res.get("indicators") or {}).get("quote") or [{}])[0]
    opens = quote.get("open") or []
    highs = quote.get("high") or []
    lows = quote.get("low") or []
    closes = quote.get("close") or []
    vols = quote.get("volume") or []

    out: list[Candle] = []
    for i, t in enumerate(ts):
        o, h, l, c = opens[i], highs[i], lows[i], closes[i]
        # Yahoo emits nulls for bars with no trades; skip them.
        if None in (o, h, l, c):
            continue
        v = vols[i] if i < len(vols) and vols[i] is not None else 0.0
        out.append(Candle(
            t=datetime.fromtimestamp(t, ET),
            open=float(o), high=float(h), low=float(l), close=float(c), volume=float(v),
        ))
    return out


def fetch_intraday(symbol: str, interval: str = "1m", day_range: str = "1d",
                   include_prepost: bool = False) -> list[Candle]:
    """Intraday candles. interval in {1m,2m,5m,...}; range like 1d/5d.

    1m data is only available from Yahoo for roughly the last 7 days.
    """
    url = (f"{_BASE.format(sym=symbol)}?interval={interval}&range={day_range}"
           f"&includePrePost={'true' if include_prepost else 'false'}")
    return _parse(_get(url))


def fetch_daily(symbol: str, day_range: str = "1mo") -> list[Candle]:
    """Daily candles for the pre-market scanner."""
    url = f"{_BASE.format(sym=symbol)}?interval=1d&range={day_range}&includePrePost=false"
    return _parse(_get(url))


def session_candles(symbol: str, on: date | None = None, interval: str = "1m",
                    day_range: str = "1d") -> list[Candle]:
    """Intraday candles filtered to the regular session (09:30–16:00 ET) of a day.

    If `on` is None, returns the most recent session present in the feed.
    """
    candles = fetch_intraday(symbol, interval=interval, day_range=day_range,
                             include_prepost=False)
    if not candles:
        return []
    if on is None:
        on = candles[-1].t.date()
    return [c for c in candles
            if c.t.date() == on
            and (c.t.hour, c.t.minute) >= (9, 30)
            and (c.t.hour, c.t.minute) < (16, 0)]


if __name__ == "__main__":
    # Quick manual smoke test.
    import sys
    sym = sys.argv[1] if len(sys.argv) > 1 else "SPY"
    cs = session_candles(sym)
    print(f"{sym}: {len(cs)} session 1m candles")
    if cs:
        print("first:", cs[0])
        print("last :", cs[-1])
