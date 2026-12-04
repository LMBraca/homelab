"""
The 5-point "30-second" fundamentals checklist — a daily WATCHLIST SCREEN for
the *_fund variants (it has no entry logic, so it never trades on its own):

  1. revenue growing 10%+ a year        -> financialData.revenueGrowth  > 0.10
  2. P/E under 25                       -> summaryDetail.trailingPE     < 25
  3. PEG below 2                        -> defaultKeyStatistics.pegRatio < 2
  4. return on equity above 5%          -> financialData.returnOnEquity > 0.05
  5. quick ratio above 1.5              -> financialData.quickRatio     > 1.5

Faithfulness notes (approximations, since Yahoo's free API is the data source):
  * "revenue growing 10% a year" -> Yahoo's `revenueGrowth` (yoy, most recent
    quarter) — the closest free proxy for annual growth.
  * "ROE averaged >5% over the last 5 years" -> current ROE. Yahoo serves no
    free 5-year ROE history; the current value is the available proxy.
  * The checklist is a chain of gates ("No? stop right there."), so a MISSING
    metric counts as a FAIL — can't verify means stop, not pass.

Fundamentals don't move intraday, so the screen runs once per trading day and
is cached. Unlike the chart endpoint, quoteSummary requires Yahoo's cookie +
crumb handshake; on total failure the last successful screen is reused (stale
beats empty for a forward test), and only if none exists do the *_fund
variants sit the day out.
"""
from __future__ import annotations

import http.cookiejar
import json
import time
import urllib.error
import urllib.parse
import urllib.request

from config import (FUND_REV_GROWTH_MIN, FUND_PE_MAX, FUND_PEG_MAX,
                    FUND_ROE_MIN, FUND_QUICK_MIN)

# Same browser-ish UA the chart client uses, but Accept must be */* — Yahoo's
# getcrumb endpoint answers 406 to an Accept: application/json request.
_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                  "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36",
    "Accept": "*/*",
}

_QS_URL = ("https://query1.finance.yahoo.com/v10/finance/quoteSummary/{sym}"
           "?modules=financialData%2CsummaryDetail%2CdefaultKeyStatistics"
           "&crumb={crumb}")

_CHECKS = [
    # (label, module, field, predicate)
    ("revenue growth > 10%", "financialData", "revenueGrowth",
     lambda v: v > FUND_REV_GROWTH_MIN),
    ("P/E < 25", "summaryDetail", "trailingPE",
     lambda v: 0 < v < FUND_PE_MAX),
    ("PEG < 2", "defaultKeyStatistics", "pegRatio",
     lambda v: 0 < v < FUND_PEG_MAX),
    ("ROE > 5%", "financialData", "returnOnEquity",
     lambda v: v > FUND_ROE_MIN),
    ("quick ratio > 1.5", "financialData", "quickRatio",
     lambda v: v > FUND_QUICK_MIN),
]


class FundError(Exception):
    pass


class _Client:
    """Cookie+crumb session for Yahoo quoteSummary (lazy, refreshed on 401)."""

    def __init__(self):
        self._jar = http.cookiejar.CookieJar()
        self._opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self._jar))
        self._crumb: str | None = None

    def _fetch(self, url: str) -> bytes:
        req = urllib.request.Request(url, headers=_HEADERS)
        with self._opener.open(req, timeout=20) as resp:
            return resp.read()

    def _handshake(self) -> None:
        # Any yahoo.com hit sets the session cookie (fc.yahoo.com 404s but
        # still sets it); then getcrumb returns the matching crumb.
        try:
            self._fetch("https://fc.yahoo.com/")
        except urllib.error.HTTPError:
            pass  # 404 expected — the Set-Cookie is what we came for
        crumb = self._fetch(
            "https://query1.finance.yahoo.com/v1/test/getcrumb").decode("utf-8").strip()
        if not crumb or "<" in crumb:
            raise FundError("could not obtain Yahoo crumb")
        self._crumb = crumb

    def quote_summary(self, symbol: str) -> dict:
        if self._crumb is None:
            self._handshake()
        url = _QS_URL.format(sym=symbol, crumb=urllib.parse.quote(self._crumb))
        try:
            payload = json.loads(self._fetch(url).decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):     # stale crumb — redo the handshake once
                self._handshake()
                url = _QS_URL.format(sym=symbol, crumb=urllib.parse.quote(self._crumb))
                payload = json.loads(self._fetch(url).decode("utf-8"))
            else:
                raise
        results = (payload.get("quoteSummary") or {}).get("result") or []
        if not results:
            raise FundError(f"no quoteSummary result for {symbol}")
        return results[0]


_client = _Client()
# day -> {"passed": [syms], "detail": {sym: {...}}}; only successful screens land here.
_cache: dict[str, dict] = {}
_last_good: dict | None = None


def _metric(summary: dict, module: str, field: str) -> float | None:
    v = ((summary.get(module) or {}).get(field) or {})
    raw = v.get("raw") if isinstance(v, dict) else None
    return float(raw) if isinstance(raw, (int, float)) else None


def check_symbol(summary: dict) -> tuple[bool, list[str]]:
    """Run the 5 gates over one quoteSummary. Returns (passed, failed_labels)."""
    failed = []
    for label, module, field, pred in _CHECKS:
        v = _metric(summary, module, field)
        if v is None or not pred(v):
            failed.append(label + (" (no data)" if v is None else f" ({v:.2f})"))
    return not failed, failed


def screen(symbols: list[str], day: str) -> dict:
    """Screen `symbols` for `day` (cached). Returns
    {"passed": [syms], "detail": {sym: {"passed": bool, "failed": [labels]}}}.

    Raises FundError only if NOTHING could be screened and no earlier screen
    exists to fall back on.
    """
    global _last_good
    if day in _cache:
        return _cache[day]
    detail: dict[str, dict] = {}
    passed: list[str] = []
    errors = 0
    for sym in symbols:
        try:
            ok, failed = check_symbol(_client.quote_summary(sym))
        except Exception as e:                      # per-symbol failure: fail closed
            errors += 1
            detail[sym] = {"passed": False, "failed": [f"fetch failed: {e}"]}
            continue
        finally:
            time.sleep(0.3)                          # be polite to Yahoo
        detail[sym] = {"passed": ok, "failed": failed}
        if ok:
            passed.append(sym)
    if errors == len(symbols):                       # total outage
        if _last_good is not None:
            return _last_good                        # stale beats empty
        raise FundError("fundamentals screen failed for every symbol")
    result = {"passed": passed, "detail": detail, "day": day}
    _cache[day] = result
    _last_good = result
    return result


if __name__ == "__main__":
    # Quick manual smoke test: screen a few names and print the verdicts.
    import sys
    syms = sys.argv[1:] or ["AMD", "PFE", "COIN"]
    res = screen(syms, day="manual")
    for sym in syms:
        d = res["detail"][sym]
        print(f"{sym}: {'PASS' if d['passed'] else 'fail'}"
              + ("" if d["passed"] else f"  — {'; '.join(d['failed'])}"))
