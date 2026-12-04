"""
Backfill the non-vwap variants' paper histories over the recoverable window.

The live bot only started running all six variants recently, so the five new
accounts (fc, vwap_fc, vwap_fund, fc_fund, vwap_fc_fund) begin empty. This
script reconstructs what each of them WOULD have traded on the past sessions,
starting from the vwap account's first recorded day, so the leaderboard shows a
comparable history instead of five flat lines.

It replays the EXACT same engines the live loop uses (engine.evaluate_variant +
Store.save_day), day by day in chronological order, so balances compound
correctly. It is idempotent — safe to re-run; each (variant, day) row is
UPSERTed and balances are re-derived from P&L every time.

HARD LIMIT — this is why old history can't be recovered: reconstructing the
other variants needs the full watchlist's 1-minute candles for each past day,
and the DB never stored candles (only the one symbol vwap traded). Yahoo serves
1-minute data for ~8 days only, so anything older is gone at 1m resolution and
is honestly skipped and reported, not faked.

CAVEATS:
  * vwap's own real rows are left untouched (that's the live track record).
  * Today is left to the live engine (only days strictly before today are
    written), so a running container is never raced on the current session.
  * *_fund variants are screened with TODAY's fundamentals applied to past days
    — Yahoo serves no point-in-time fundamentals, and they barely move over a
    one-week window, so this is a close approximation, not exact.

Run ON THE SERVER (fresh Yahoo access + the live DB):
    cd /opt/homelab/daytrader
    docker compose exec daytrader python backfill.py          # do it
    docker compose exec daytrader python backfill.py --dry-run # preview only
"""
from __future__ import annotations

import sys
from collections import defaultdict
from datetime import datetime, date

from config import ET, WATCHLIST, VARIANTS
from data import fetch_intraday, DataError, Candle
from engine import evaluate_variant, is_trading_day
import fundamentals
from store import Store


def _recoverable_candles() -> dict[str, dict[date, list[Candle]]]:
    """Fetch each watchlist symbol's 1m bars once (max range) and bucket them by
    session date. {symbol: {date: [candles ascending]}}."""
    out: dict[str, dict[date, list[Candle]]] = {}
    for sym in WATCHLIST:
        try:
            bars = fetch_intraday(sym, interval="1m", day_range="7d",
                                  include_prepost=False)
        except DataError as e:
            print(f"  ! {sym}: fetch failed ({e})")
            continue
        by_day: dict[date, list[Candle]] = defaultdict(list)
        for c in bars:
            if (9, 30) <= (c.t.hour, c.t.minute) < (16, 0):
                by_day[c.t.date()].append(c)
        for d in by_day:
            by_day[d].sort(key=lambda c: c.t)
        out[sym] = dict(by_day)
    return out


def _screened_universe(day: str) -> list[str]:
    """Fundamentals-passing subset (current fundamentals; see module caveat)."""
    try:
        return fundamentals.screen(WATCHLIST, day)["passed"]
    except fundamentals.FundError:
        return []


def backfill(dry_run: bool = False) -> None:
    store = Store()
    print(f"DB: {store.path}")

    vwap_days = [r["day"] for r in store.history("vwap")]
    if not vwap_days:
        print("vwap variant has no history yet — nothing to backfill against. "
              "Let the live bot take its first trade first.")
        return
    first_day = min(vwap_days)
    today = datetime.now(ET).strftime("%Y-%m-%d")
    print(f"vwap first day: {first_day} | reconstructing non-vwap variants "
          f"from there up to (but not including) {today}")

    print("fetching recoverable 1m candles for the watchlist…")
    candles = _recoverable_candles()
    # Union of session dates we actually have data for.
    have_days = sorted({d.strftime("%Y-%m-%d")
                        for sym in candles for d in candles[sym]})
    target_days = [d for d in have_days if first_day <= d < today
                   and is_trading_day(date.fromisoformat(d))]
    skipped = [d for d in vwap_days if d < today and d not in have_days]

    if skipped:
        print(f"UNRECOVERABLE (older than Yahoo's ~8-day 1m window, skipped): "
              f"{len(skipped)} day(s) {min(skipped)} .. {max(skipped)}")
    if not target_days:
        print("No recoverable days in range — nothing to write.")
        return
    print(f"reconstructing {len(target_days)} session(s): "
          f"{target_days[0]} .. {target_days[-1]}")

    variants = [v for v in VARIANTS if v != "vwap"]        # vwap is real; leave it
    screen_cache: dict[str, list[str]] = {}
    written = 0
    for day in target_days:                                 # ascending → compounds
        cbs = {sym: candles[sym][date.fromisoformat(day)]
               for sym in candles if date.fromisoformat(day) in candles[sym]}
        line = [f"{day}:"]
        for name in variants:
            if VARIANTS[name]["screened"]:
                universe = screen_cache.setdefault(day, _screened_universe(day))
            else:
                universe = WATCHLIST
            res, sig = evaluate_variant(name, universe, cbs, ended=True, day=day)
            if not dry_run:
                store.save_day(name, res, strategy=sig)
                written += 1
            t = res.trade
            if t:
                line.append(f"{name}={sig}:{t.symbol} {t.side} {t.status}")
            else:
                line.append(f"{name}=—")
        print("  " + " | ".join(line))

    print()
    if dry_run:
        print("DRY RUN — nothing written.")
        return
    print(f"wrote {written} rows. Final standings:")
    for name in VARIANTS:
        bal = store.balance(name)
        n = len([r for r in store.history(name)
                 if r.get("status") in ("win", "loss", "flat")])
        print(f"  {name:<14} ${bal:>7.2f}  ({n} trades)")
    store.log("info", f"backfill reconstructed {len(target_days)} day(s) "
                      f"for {len(variants)} variants")


if __name__ == "__main__":
    backfill(dry_run="--dry-run" in sys.argv)
