"""
SQLite persistence for the paper accounts (one per strategy variant).

Design goals:
  * Crash-safe & idempotent. The live loop re-evaluates the whole day on every
    poll and calls save_day() repeatedly; each call UPSERTs the single row for
    that (variant, date), so re-running never double-counts P&L or duplicates
    trades.
  * Deterministic. Position size and P&L for a day are computed against that
    variant's balance at the START of the day (sum of its prior closed days),
    so a day's recorded outcome never depends on when it was saved.
  * Self-describing for the dashboard. One row per (variant, trading day) holds
    the phase, the trade, realized P&L and the running balance.

Every variant runs its own independent $100 account. The realized balance is
always derived as STARTING_CASH + sum(pnl of that variant's closed days); we
also materialize balance_after per row for cheap reads, recomputed on every
write so it can never drift.

Migration: the pre-variant schema had `day` as the primary key (single VWAP
account). On first open the table is rebuilt with a (variant, day) key and the
old rows become the 'vwap' variant, so the live track record continues unbroken.
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
from datetime import datetime, timezone
from typing import Optional

from config import STARTING_CASH, ET
from money import shares_for, trade_pnl

_SCHEMA = """
CREATE TABLE IF NOT EXISTS days (
    variant       TEXT NOT NULL DEFAULT 'vwap',
    day           TEXT NOT NULL,      -- YYYY-MM-DD (ET)
    strategy      TEXT,               -- signal that produced the trade: vwap | fc
    symbol        TEXT,
    phase         TEXT,
    side          TEXT,
    status        TEXT,               -- open | win | loss | flat | (none)
    entry         REAL,
    stop          REAL,
    target        REAL,
    exit          REAL,
    exit_reason   TEXT,
    r_multiple    REAL,
    risk_per_share REAL,
    shares        REAL,
    pnl           REAL DEFAULT 0,
    balance_before REAL,
    balance_after REAL,
    vwap          REAL,
    atr           REAL,
    or_high       REAL,
    or_low        REAL,
    va_high       REAL,
    va_low        REAL,
    entry_time    TEXT,
    exit_time     TEXT,
    signal_time   TEXT,
    scan_json     TEXT,               -- morning scan ranking (JSON)
    updated_at    TEXT,
    PRIMARY KEY (variant, day)
);
CREATE TABLE IF NOT EXISTS events (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    ts        TEXT,
    day       TEXT,
    kind      TEXT,                   -- info | scan | entry | exit | error
    message   TEXT,
    variant   TEXT
);
"""

# Desired columns for `days`, used to auto-migrate an older DB in place (adding
# a column to a pre-existing table — CREATE TABLE IF NOT EXISTS never alters).
_DAYS_COLUMNS = {
    "strategy": "TEXT", "symbol": "TEXT", "phase": "TEXT", "side": "TEXT",
    "status": "TEXT", "entry": "REAL", "stop": "REAL", "target": "REAL",
    "exit": "REAL", "exit_reason": "TEXT", "r_multiple": "REAL",
    "risk_per_share": "REAL", "shares": "REAL", "pnl": "REAL",
    "balance_before": "REAL", "balance_after": "REAL", "vwap": "REAL",
    "atr": "REAL", "or_high": "REAL", "or_low": "REAL", "va_high": "REAL",
    "va_low": "REAL", "entry_time": "TEXT", "exit_time": "TEXT",
    "signal_time": "TEXT", "scan_json": "TEXT", "updated_at": "TEXT",
}


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone(ET).isoformat(timespec="seconds")


class Store:
    def __init__(self, path: str = None):
        from config import DB_PATH
        self.path = path or DB_PATH
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        self._lock = threading.Lock()
        self._init()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=30000;")
        return conn

    def _init(self) -> None:
        with self._lock, self._connect() as conn:
            have_days = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='days'"
            ).fetchone()
            if have_days:
                cols = {r[1] for r in conn.execute("PRAGMA table_info(days)")}
                if "variant" not in cols:
                    # Pre-variant DB: rebuild with the (variant, day) key and
                    # adopt the old single-account rows as the 'vwap' variant.
                    # Only carry columns both schemas share — ancient DBs may
                    # still hold one-candle-era columns (fvg_low, retest_time…).
                    conn.execute("ALTER TABLE days RENAME TO days_legacy")
                    conn.executescript(_SCHEMA)
                    new_cols = {r[1] for r in conn.execute("PRAGMA table_info(days)")}
                    common = ", ".join(sorted(cols & new_cols))
                    conn.execute(
                        f"INSERT INTO days (variant, {common}) "
                        f"SELECT 'vwap', {common} FROM days_legacy"
                    )
                    conn.execute("DROP TABLE days_legacy")
            conn.executescript(_SCHEMA)
            # Add any expected column missing from a pre-existing table.
            have = {r[1] for r in conn.execute("PRAGMA table_info(days)")}
            for col, typ in _DAYS_COLUMNS.items():
                if col not in have:
                    conn.execute(f"ALTER TABLE days ADD COLUMN {col} {typ}")
            have_ev = {r[1] for r in conn.execute("PRAGMA table_info(events)")}
            if "variant" not in have_ev:
                conn.execute("ALTER TABLE events ADD COLUMN variant TEXT")

    # ---- reads ------------------------------------------------------------
    def prior_balance(self, variant: str, day: str) -> float:
        """Variant balance at the open of `day` = starting + P&L of earlier days."""
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT COALESCE(SUM(pnl), 0) AS s FROM days "
                "WHERE variant = ? AND day < ? AND status IN ('win','loss','flat')",
                (variant, day),
            ).fetchone()
        return round(STARTING_CASH + (row["s"] or 0.0), 4)

    def balance(self, variant: str) -> float:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT COALESCE(SUM(pnl), 0) AS s FROM days "
                "WHERE variant = ? AND status IN ('win','loss','flat')",
                (variant,),
            ).fetchone()
        return round(STARTING_CASH + (row["s"] or 0.0), 4)

    def history(self, variant: str) -> list[dict]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM days WHERE variant = ? ORDER BY day ASC", (variant,)
            ).fetchall()
        return [dict(r) for r in rows]

    def get_day(self, variant: str, day: str) -> Optional[dict]:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM days WHERE variant = ? AND day = ?", (variant, day)
            ).fetchone()
        return dict(row) if row else None

    def recent_events(self, limit: int = 50) -> list[dict]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        return [dict(r) for r in rows]

    # ---- writes -----------------------------------------------------------
    def log(self, kind: str, message: str, day: str = "", variant: str = "") -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO events (ts, day, kind, message, variant) VALUES (?,?,?,?,?)",
                (_now_iso(), day, kind, message, variant),
            )

    def save_day(self, variant: str, res, strategy: Optional[str] = None,
                 scan_rows: Optional[list] = None) -> dict:
        """UPSERT the row for (variant, res.day). `res` is a DayResult from either
        strategy engine (they share the trade fields; strategy-specific context
        like vwap/atr or the value area is read with getattr). Shares/P&L are
        computed from the variant's opening balance so the result is stable
        regardless of how often this is called."""
        day = res.day
        bal_before = self.prior_balance(variant, day)
        t = res.trade

        shares = pnl = 0.0
        closed = bool(t and t.status in ("win", "loss", "flat") and t.exit is not None)
        if t is not None:
            shares = shares_for(t, bal_before)
            if closed:
                pnl = trade_pnl(t, bal_before)
        bal_after = round(bal_before + pnl, 4)

        # Preserve an existing scan ranking if this save didn't supply a new one.
        scan_json = None
        if scan_rows is not None:
            scan_json = json.dumps(scan_rows)
        else:
            prev = self.get_day(variant, day)
            if prev and prev.get("scan_json"):
                scan_json = prev["scan_json"]

        row = {
            "variant": variant,
            "day": day,
            "strategy": strategy,
            "symbol": res.symbol,
            "phase": res.phase,
            "side": t.side if t else None,
            "status": t.status if t else None,
            "entry": t.entry if t else None,
            "stop": t.stop if t else None,
            "target": t.target if t else None,
            "exit": t.exit if t else None,
            "exit_reason": t.exit_reason if t else None,
            "r_multiple": t.r_multiple if t else None,
            "risk_per_share": t.risk_per_share if t else None,
            "shares": round(shares, 6),
            "pnl": round(pnl, 4),
            "balance_before": bal_before,
            "balance_after": bal_after,
            "vwap": getattr(res, "vwap", None),
            "atr": getattr(res, "atr", None),
            "or_high": getattr(res, "or_high", None),
            "or_low": getattr(res, "or_low", None),
            "va_high": getattr(res, "va_high", None),
            "va_low": getattr(res, "va_low", None),
            "entry_time": t.entry_time if t else None,
            "exit_time": t.exit_time if t else None,
            "signal_time": res.signal_time,
            "scan_json": scan_json,
            "updated_at": _now_iso(),
        }
        cols = ", ".join(row.keys())
        placeholders = ", ".join(["?"] * len(row))
        updates = ", ".join(f"{k}=excluded.{k}" for k in row
                            if k not in ("variant", "day"))
        with self._lock, self._connect() as conn:
            conn.execute(
                f"INSERT INTO days ({cols}) VALUES ({placeholders}) "
                f"ON CONFLICT(variant, day) DO UPDATE SET {updates}",
                tuple(row.values()),
            )
        return row


if __name__ == "__main__":
    from config import VARIANTS
    s = Store()
    print("DB:", s.path)
    for v in VARIANTS:
        print(f"{v}: balance {s.balance(v)}, days {len(s.history(v))}")
