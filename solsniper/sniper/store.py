"""SQLite persistence.

One file, no ORM. Everything the bot learns is written here: every launch
seen, every gate outcome (passes included), every fill, every closed trade,
and any active halt. Phase gates are computed from these tables, so the
database IS the evidence that the strategy does or does not work.
"""

from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import asdict
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

from .models import (
    ExitReason,
    Fill,
    GateReport,
    Launch,
    LaunchSnapshot,
    Position,
    PositionState,
    Trade,
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS launches (
    mint         TEXT PRIMARY KEY,
    venue        TEXT NOT NULL,
    signature    TEXT,
    slot         INTEGER,
    detected_at  REAL NOT NULL,
    deployer     TEXT,
    evaluations  INTEGER NOT NULL DEFAULT 0,
    status       TEXT NOT NULL DEFAULT 'pending',
    last_error   TEXT,
    last_evaluated_at REAL
);
CREATE INDEX IF NOT EXISTS idx_launches_status ON launches(status, detected_at);

CREATE TABLE IF NOT EXISTS snapshots (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    mint         TEXT NOT NULL,
    captured_at  REAL NOT NULL,
    age_s        REAL NOT NULL,
    payload      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_snapshots_mint ON snapshots(mint, captured_at);

CREATE TABLE IF NOT EXISTS gate_results (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    mint         TEXT NOT NULL,
    evaluated_at REAL NOT NULL,
    gate         TEXT NOT NULL,
    outcome      TEXT NOT NULL,
    reason       TEXT,
    observed     TEXT,
    threshold    TEXT
);
CREATE INDEX IF NOT EXISTS idx_gate_results_gate ON gate_results(gate, outcome);
CREATE INDEX IF NOT EXISTS idx_gate_results_mint ON gate_results(mint, evaluated_at);

CREATE TABLE IF NOT EXISTS evaluations (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    mint         TEXT NOT NULL,
    evaluated_at REAL NOT NULL,
    verdict      TEXT NOT NULL,
    size_mult    REAL NOT NULL,
    summary      TEXT
);
CREATE INDEX IF NOT EXISTS idx_evaluations_verdict ON evaluations(verdict, evaluated_at);

CREATE TABLE IF NOT EXISTS positions (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    mint            TEXT NOT NULL,
    venue           TEXT NOT NULL,
    mode            TEXT NOT NULL,
    opened_at       REAL NOT NULL,
    entry_price_usd REAL NOT NULL,
    entry_sol       REAL NOT NULL,
    entry_usd       REAL NOT NULL,
    token_amount    REAL NOT NULL,
    initial_tokens  REAL NOT NULL,
    state           TEXT NOT NULL,
    high_water_usd  REAL NOT NULL DEFAULT 0,
    realised_usd    REAL NOT NULL DEFAULT 0,
    fees_usd        REAL NOT NULL DEFAULT 0,
    ladder_steps    INTEGER NOT NULL DEFAULT 0,
    size_multiplier REAL NOT NULL DEFAULT 1,
    closed_at       REAL,
    exit_reason     TEXT
);
CREATE INDEX IF NOT EXISTS idx_positions_state ON positions(state, mode);

CREATE TABLE IF NOT EXISTS fills (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    position_id  INTEGER,
    mint         TEXT NOT NULL,
    side         TEXT NOT NULL,
    at           REAL NOT NULL,
    mode         TEXT NOT NULL,
    sol_amount   REAL NOT NULL,
    token_amount REAL NOT NULL,
    price_usd    REAL NOT NULL,
    fee_usd      REAL NOT NULL,
    slippage_bps INTEGER NOT NULL,
    signature    TEXT,
    success      INTEGER NOT NULL DEFAULT 1,
    error        TEXT
);
CREATE INDEX IF NOT EXISTS idx_fills_position ON fills(position_id);

CREATE TABLE IF NOT EXISTS trades (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    mint            TEXT NOT NULL,
    venue           TEXT NOT NULL,
    mode            TEXT NOT NULL,
    opened_at       REAL NOT NULL,
    closed_at       REAL NOT NULL,
    hold_s          REAL NOT NULL,
    entry_usd       REAL NOT NULL,
    proceeds_usd    REAL NOT NULL,
    fees_usd        REAL NOT NULL,
    pnl_usd         REAL NOT NULL,
    r_multiple      REAL NOT NULL,
    exit_reason     TEXT NOT NULL,
    size_multiplier REAL NOT NULL,
    max_multiple    REAL NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_trades_mode ON trades(mode, closed_at);

CREATE TABLE IF NOT EXISTS halts (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    mode        TEXT NOT NULL,
    halted_at   REAL NOT NULL,
    reason      TEXT NOT NULL,
    detail      TEXT,
    cleared_at  REAL
);

CREATE TABLE IF NOT EXISTS state (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- Outcome tracking: what a token did AFTER we judged it.
-- Without these two tables a snapshot is only half a training example, and
-- "were the gates too strict?" has no empirical answer.
CREATE TABLE IF NOT EXISTS tracking (
    mint                TEXT PRIMARY KEY,
    eval_at             REAL NOT NULL,
    verdict             TEXT NOT NULL,
    reject_gate         TEXT,
    decimals            INTEGER NOT NULL DEFAULT 6,
    reference_price_usd REAL NOT NULL,
    next_at             REAL NOT NULL,
    checkpoint_idx      INTEGER NOT NULL DEFAULT 0,
    done                INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_tracking_due ON tracking(done, next_at);

CREATE TABLE IF NOT EXISTS observations (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    mint          TEXT NOT NULL,
    observed_at   REAL NOT NULL,
    since_eval_s  REAL NOT NULL,
    price_usd     REAL,
    gain_pct      REAL,
    route_alive   INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_observations_mint ON observations(mint, since_eval_s);
"""


class Store:
    def __init__(self, db_path: Path):
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self.path = db_path
        self.conn = sqlite3.connect(str(db_path), timeout=30.0)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.executescript(SCHEMA)
        self._migrate()
        self.conn.commit()

    def _migrate(self) -> None:
        """Add columns introduced after a database was first created.

        The recorded launches ARE the dataset the phase gates are computed
        from, so a schema change must never mean starting over.
        """
        have = {r["name"] for r in self.conn.execute("PRAGMA table_info(launches)")}
        if "last_evaluated_at" not in have:
            self.conn.execute("ALTER TABLE launches ADD COLUMN last_evaluated_at REAL")

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> "Store":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    # -- launches ---------------------------------------------------------
    def record_launch(self, launch: Launch) -> bool:
        """Insert a newly seen launch. Returns False if already known."""
        cur = self.conn.execute(
            "INSERT OR IGNORE INTO launches "
            "(mint, venue, signature, slot, detected_at, deployer, evaluations, status) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (
                launch.mint,
                launch.venue,
                launch.signature,
                launch.slot,
                launch.detected_at,
                launch.deployer,
                launch.evaluations,
                launch.status,
            ),
        )
        self.conn.commit()
        return cur.rowcount > 0

    def due_launches(
        self, min_age_s: int, max_age_s: int, max_evals: int, recheck_gap_s: int = 180
    ) -> List[Launch]:
        """Launches inside the maturation window and due for another look.

        `recheck_gap_s` spaces retries out across the window. Without it a
        token rejected for thin liquidity would be re-checked on the very next
        tick, burning its retry budget in the first two minutes - exactly the
        period where the answer is guaranteed not to have changed yet.
        """
        now = time.time()
        rows = self.conn.execute(
            "SELECT * FROM launches WHERE status = 'pending' "
            "AND detected_at <= ? AND detected_at >= ? AND evaluations < ? "
            "AND (last_evaluated_at IS NULL OR last_evaluated_at <= ?) "
            "ORDER BY detected_at ASC",
            (now - min_age_s, now - max_age_s, max_evals, now - recheck_gap_s),
        ).fetchall()
        return [self._launch(r) for r in rows]

    def expire_stale_launches(self, max_age_s: int) -> int:
        cur = self.conn.execute(
            "UPDATE launches SET status='expired' "
            "WHERE status='pending' AND detected_at < ?",
            (time.time() - max_age_s,),
        )
        self.conn.commit()
        return cur.rowcount

    def update_launch(
        self,
        mint: str,
        status: Optional[str] = None,
        bump_evaluations: bool = False,
        deployer: Optional[str] = None,
        error: Optional[str] = None,
    ) -> None:
        sets, args = [], []
        if status is not None:
            sets.append("status = ?")
            args.append(status)
        if bump_evaluations:
            sets.append("evaluations = evaluations + 1")
            sets.append("last_evaluated_at = ?")
            args.append(time.time())
        if deployer is not None:
            sets.append("deployer = ?")
            args.append(deployer)
        if error is not None:
            sets.append("last_error = ?")
            args.append(error)
        if not sets:
            return
        args.append(mint)
        self.conn.execute(
            "UPDATE launches SET {} WHERE mint = ?".format(", ".join(sets)), args
        )
        self.conn.commit()

    def count_launches(self) -> int:
        return int(
            self.conn.execute("SELECT COUNT(*) AS c FROM launches").fetchone()["c"]
        )

    def get_launch(self, mint: str) -> Optional[Launch]:
        row = self.conn.execute(
            "SELECT * FROM launches WHERE mint = ?", (mint,)
        ).fetchone()
        return self._launch(row) if row else None

    @staticmethod
    def _launch(row: sqlite3.Row) -> Launch:
        return Launch(
            mint=row["mint"],
            venue=row["venue"],
            signature=row["signature"],
            slot=row["slot"] or 0,
            detected_at=row["detected_at"],
            deployer=row["deployer"],
            evaluations=row["evaluations"],
            status=row["status"],
            last_error=row["last_error"],
            last_evaluated_at=row["last_evaluated_at"],
        )

    # -- snapshots and gates ---------------------------------------------
    def record_snapshot(self, snap: LaunchSnapshot) -> int:
        cur = self.conn.execute(
            "INSERT INTO snapshots (mint, captured_at, age_s, payload) VALUES (?,?,?,?)",
            (snap.mint, snap.captured_at, snap.age_s, snap.to_json()),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def latest_snapshot(self, mint: str) -> Optional[Dict[str, Any]]:
        row = self.conn.execute(
            "SELECT payload FROM snapshots WHERE mint = ? "
            "ORDER BY captured_at DESC LIMIT 1",
            (mint,),
        ).fetchone()
        return json.loads(row["payload"]) if row else None

    def record_gate_report(self, report: GateReport) -> None:
        self.conn.executemany(
            "INSERT INTO gate_results "
            "(mint, evaluated_at, gate, outcome, reason, observed, threshold) "
            "VALUES (?,?,?,?,?,?,?)",
            [
                (
                    report.mint,
                    report.evaluated_at,
                    r.name,
                    r.outcome.value,
                    r.reason,
                    r.observed,
                    r.threshold,
                )
                for r in report.results
            ],
        )
        self.conn.execute(
            "INSERT INTO evaluations (mint, evaluated_at, verdict, size_mult, summary) "
            "VALUES (?,?,?,?,?)",
            (
                report.mint,
                report.evaluated_at,
                report.verdict,
                report.size_multiplier,
                report.summary(),
            ),
        )
        self.conn.commit()

    def gate_firing_stats(self) -> List[Dict[str, Any]]:
        """How often each gate fired, and how. Answers 'which gates matter?'"""
        rows = self.conn.execute(
            "SELECT gate, outcome, COUNT(*) AS n FROM gate_results "
            "GROUP BY gate, outcome ORDER BY gate"
        ).fetchall()
        agg: Dict[str, Dict[str, int]] = {}
        for r in rows:
            agg.setdefault(r["gate"], {})[r["outcome"]] = int(r["n"])
        out = []
        for gate, counts in agg.items():
            total = sum(counts.values())
            out.append(
                {
                    "gate": gate,
                    "total": total,
                    "pass": counts.get("pass", 0),
                    "reject": counts.get("reject", 0),
                    "size_down": counts.get("size_down", 0),
                    "skip": counts.get("skip", 0),
                }
            )
        out.sort(key=lambda d: d["reject"], reverse=True)
        return out

    def evaluation_counts(self) -> Dict[str, int]:
        rows = self.conn.execute(
            "SELECT verdict, COUNT(*) AS n FROM evaluations GROUP BY verdict"
        ).fetchall()
        return {r["verdict"]: int(r["n"]) for r in rows}

    # -- positions --------------------------------------------------------
    def open_position(self, pos: Position, mode: str) -> int:
        cur = self.conn.execute(
            "INSERT INTO positions "
            "(mint, venue, mode, opened_at, entry_price_usd, entry_sol, entry_usd, "
            " token_amount, initial_tokens, state, high_water_usd, realised_usd, "
            " fees_usd, ladder_steps, size_multiplier) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                pos.mint,
                pos.venue,
                mode,
                pos.opened_at,
                pos.entry_price_usd,
                pos.entry_sol,
                pos.entry_usd,
                pos.token_amount,
                pos.initial_token_amount,
                pos.state.value,
                pos.high_water_usd,
                pos.realised_usd,
                pos.fees_usd,
                pos.ladder_steps_taken,
                pos.size_multiplier,
            ),
        )
        self.conn.commit()
        pos.id = int(cur.lastrowid)
        return pos.id

    def update_position(self, pos: Position) -> None:
        self.conn.execute(
            "UPDATE positions SET token_amount=?, state=?, high_water_usd=?, "
            "realised_usd=?, fees_usd=?, ladder_steps=?, closed_at=?, exit_reason=? "
            "WHERE id=?",
            (
                pos.token_amount,
                pos.state.value,
                pos.high_water_usd,
                pos.realised_usd,
                pos.fees_usd,
                pos.ladder_steps_taken,
                pos.closed_at,
                pos.exit_reason.value if pos.exit_reason else None,
                pos.id,
            ),
        )
        self.conn.commit()

    def load_open_positions(self, mode: str) -> List[Position]:
        rows = self.conn.execute(
            "SELECT * FROM positions WHERE mode = ? AND state != 'closed'", (mode,)
        ).fetchall()
        out = []
        for r in rows:
            out.append(
                Position(
                    id=r["id"],
                    mint=r["mint"],
                    venue=r["venue"],
                    opened_at=r["opened_at"],
                    entry_price_usd=r["entry_price_usd"],
                    entry_sol=r["entry_sol"],
                    entry_usd=r["entry_usd"],
                    token_amount=r["token_amount"],
                    initial_token_amount=r["initial_tokens"],
                    state=PositionState(r["state"]),
                    high_water_usd=r["high_water_usd"],
                    realised_usd=r["realised_usd"],
                    fees_usd=r["fees_usd"],
                    ladder_steps_taken=r["ladder_steps"],
                    size_multiplier=r["size_multiplier"],
                    closed_at=r["closed_at"],
                    exit_reason=ExitReason(r["exit_reason"]) if r["exit_reason"] else None,
                )
            )
        return out

    def has_traded(self, mint: str, mode: str) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM positions WHERE mint = ? AND mode = ? LIMIT 1", (mint, mode)
        ).fetchone()
        return row is not None

    # -- fills and trades -------------------------------------------------
    def record_fill(self, fill: Fill, position_id: Optional[int], mode: str) -> None:
        self.conn.execute(
            "INSERT INTO fills (position_id, mint, side, at, mode, sol_amount, "
            "token_amount, price_usd, fee_usd, slippage_bps, signature, success, error) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                position_id,
                fill.mint,
                fill.side,
                fill.at,
                mode,
                fill.sol_amount,
                fill.token_amount,
                fill.price_usd,
                fill.fee_usd,
                fill.slippage_bps,
                fill.signature,
                1 if fill.success else 0,
                fill.error,
            ),
        )
        self.conn.commit()

    def record_trade(self, trade: Trade) -> int:
        cur = self.conn.execute(
            "INSERT INTO trades (mint, venue, mode, opened_at, closed_at, hold_s, "
            "entry_usd, proceeds_usd, fees_usd, pnl_usd, r_multiple, exit_reason, "
            "size_multiplier, max_multiple) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                trade.mint,
                trade.venue,
                trade.mode,
                trade.opened_at,
                trade.closed_at,
                trade.hold_s,
                trade.entry_usd,
                trade.proceeds_usd,
                trade.fees_usd,
                trade.pnl_usd,
                trade.r_multiple,
                trade.exit_reason,
                trade.size_multiplier,
                trade.max_multiple_seen,
            ),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def trades(self, mode: Optional[str] = None) -> List[Trade]:
        if mode:
            rows = self.conn.execute(
                "SELECT * FROM trades WHERE mode = ? ORDER BY closed_at ASC", (mode,)
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM trades ORDER BY closed_at ASC"
            ).fetchall()
        return [
            Trade(
                id=r["id"],
                mint=r["mint"],
                venue=r["venue"],
                mode=r["mode"],
                opened_at=r["opened_at"],
                closed_at=r["closed_at"],
                hold_s=r["hold_s"],
                entry_usd=r["entry_usd"],
                proceeds_usd=r["proceeds_usd"],
                fees_usd=r["fees_usd"],
                pnl_usd=r["pnl_usd"],
                r_multiple=r["r_multiple"],
                exit_reason=r["exit_reason"],
                size_multiplier=r["size_multiplier"],
                max_multiple_seen=r["max_multiple"],
            )
            for r in rows
        ]

    def realised_pnl_since(self, since: float, mode: str) -> float:
        row = self.conn.execute(
            "SELECT COALESCE(SUM(pnl_usd), 0) AS p FROM trades "
            "WHERE mode = ? AND closed_at >= ?",
            (mode, since),
        ).fetchone()
        return float(row["p"])

    def consecutive_losses(self, mode: str) -> int:
        rows = self.conn.execute(
            "SELECT pnl_usd FROM trades WHERE mode = ? ORDER BY closed_at DESC LIMIT 50",
            (mode,),
        ).fetchall()
        n = 0
        for r in rows:
            if r["pnl_usd"] < 0:
                n += 1
            else:
                break
        return n

    # -- halts ------------------------------------------------------------
    def record_halt(self, mode: str, reason: str, detail: str = "") -> None:
        self.conn.execute(
            "INSERT INTO halts (mode, halted_at, reason, detail) VALUES (?,?,?,?)",
            (mode, time.time(), reason, detail),
        )
        self.conn.commit()

    def active_halt(self, mode: str) -> Optional[Dict[str, Any]]:
        row = self.conn.execute(
            "SELECT * FROM halts WHERE mode = ? AND cleared_at IS NULL "
            "ORDER BY halted_at DESC LIMIT 1",
            (mode,),
        ).fetchone()
        return dict(row) if row else None

    def clear_halts(self, mode: str) -> int:
        cur = self.conn.execute(
            "UPDATE halts SET cleared_at = ? WHERE mode = ? AND cleared_at IS NULL",
            (time.time(), mode),
        )
        self.conn.commit()
        return cur.rowcount

    # -- kv state ---------------------------------------------------------
    def set_state(self, key: str, value: Any) -> None:
        self.conn.execute(
            "INSERT INTO state (key, value) VALUES (?,?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, json.dumps(value)),
        )
        self.conn.commit()

    def get_state(self, key: str, default: Any = None) -> Any:
        row = self.conn.execute(
            "SELECT value FROM state WHERE key = ?", (key,)
        ).fetchone()
        return json.loads(row["value"]) if row else default

    # -- outcome tracking -------------------------------------------------
    def start_tracking(
        self,
        mint: str,
        verdict: str,
        reject_gate: Optional[str],
        reference_price_usd: float,
        decimals: int,
        eval_at: float,
        next_at: float,
    ) -> bool:
        """Begin following a token. Idempotent: the first opinion is the one
        the label belongs to, so a later re-evaluation must not overwrite the
        reference price and silently re-baseline the outcome."""
        cur = self.conn.execute(
            "INSERT OR IGNORE INTO tracking "
            "(mint, eval_at, verdict, reject_gate, decimals, reference_price_usd, next_at) "
            "VALUES (?,?,?,?,?,?,?)",
            (mint, eval_at, verdict, reject_gate, decimals, reference_price_usd, next_at),
        )
        self.conn.commit()
        return cur.rowcount > 0

    def due_observations(self, limit: int = 20) -> List[Dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM tracking WHERE done = 0 AND next_at <= ? "
            "ORDER BY next_at ASC LIMIT ?",
            (time.time(), limit),
        ).fetchall()
        return [dict(r) for r in rows]

    def record_observation(
        self,
        mint: str,
        observed_at: float,
        since_eval_s: float,
        price_usd: Optional[float],
        gain_pct: Optional[float],
        route_alive: bool,
    ) -> None:
        self.conn.execute(
            "INSERT INTO observations "
            "(mint, observed_at, since_eval_s, price_usd, gain_pct, route_alive) "
            "VALUES (?,?,?,?,?,?)",
            (mint, observed_at, since_eval_s, price_usd, gain_pct, 1 if route_alive else 0),
        )
        self.conn.commit()

    def advance_tracking(self, mint: str, checkpoints: List[float]) -> None:
        """Move to the next checkpoint, or finish."""
        row = self.conn.execute(
            "SELECT eval_at, checkpoint_idx FROM tracking WHERE mint = ?", (mint,)
        ).fetchone()
        if not row:
            return
        nxt = int(row["checkpoint_idx"]) + 1
        if nxt >= len(checkpoints):
            self.conn.execute(
                "UPDATE tracking SET done = 1, checkpoint_idx = ? WHERE mint = ?",
                (nxt, mint),
            )
        else:
            self.conn.execute(
                "UPDATE tracking SET checkpoint_idx = ?, next_at = ? WHERE mint = ?",
                (nxt, float(row["eval_at"]) + checkpoints[nxt], mint),
            )
        self.conn.commit()

    def outcome_rows(self) -> List[Dict[str, Any]]:
        """Every tracked token with its observations attached."""
        tracked = self.conn.execute(
            "SELECT * FROM tracking ORDER BY eval_at ASC"
        ).fetchall()
        obs_by_mint: Dict[str, List[Dict[str, Any]]] = {}
        for o in self.conn.execute(
            "SELECT mint, since_eval_s, price_usd, gain_pct, route_alive "
            "FROM observations ORDER BY since_eval_s ASC"
        ):
            d = dict(o)
            d["route_alive"] = bool(d["route_alive"])
            obs_by_mint.setdefault(d["mint"], []).append(d)
        out = []
        for t in tracked:
            d = dict(t)
            d["observations"] = obs_by_mint.get(d["mint"], [])
            out.append(d)
        return out

    def tracking_stats(self) -> Dict[str, int]:
        row = self.conn.execute(
            "SELECT COUNT(*) total, SUM(done) finished FROM tracking"
        ).fetchone()
        obs = self.conn.execute("SELECT COUNT(*) c FROM observations").fetchone()
        return {
            "tracked": int(row["total"] or 0),
            "complete": int(row["finished"] or 0),
            "observations": int(obs["c"] or 0),
        }

    def snapshots_with_verdicts(self):
        """Each stored snapshot paired with what the rule set decided.

        Yields (snapshot_dict, meta) for dataset assembly. Uses the FIRST
        evaluation of each mint, because that is the decision the outcome
        label belongs to.
        """
        seen = set()
        rows = self.conn.execute(
            "SELECT s.mint, s.payload, e.evaluated_at, e.verdict, e.size_mult "
            "FROM snapshots s JOIN evaluations e "
            "  ON e.mint = s.mint AND e.evaluated_at >= s.captured_at "
            "ORDER BY e.evaluated_at ASC"
        ).fetchall()
        for r in rows:
            if r["mint"] in seen:
                continue
            seen.add(r["mint"])
            gate = self.conn.execute(
                "SELECT gate FROM gate_results WHERE mint = ? AND outcome = 'reject' "
                "ORDER BY id LIMIT 1",
                (r["mint"],),
            ).fetchone()
            try:
                payload = json.loads(r["payload"])
            except (ValueError, TypeError):
                continue
            yield payload, {
                "evaluated_at": r["evaluated_at"],
                "verdict": r["verdict"],
                "size_mult": r["size_mult"],
                "reject_gate": gate["gate"] if gate else None,
            }
