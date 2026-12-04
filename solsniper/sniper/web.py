"""Flask dashboard.

The web layer only ever READS. The engine writes to SQLite from its own thread
and the page reads from a separate read-only connection, so the two halves
communicate through the database and never through shared memory - the same
split daytrader uses.

One endpoint (`/api/state`) returns everything the page renders, because the
page polls and a dozen round trips per poll would be worse than one payload.
Per-token detail is a second endpoint, fetched only when a row is expanded.
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from flask import Flask, Response, jsonify, request, send_from_directory

from .config import Config
from .friction import FrictionModel
from .rpc import redact_url
from .stats import current_phase, evaluate_phase_gates, summarise
from .store import Store

log = logging.getLogger(__name__)

_HERE = Path(__file__).resolve().parent


def _ro_conn(db_path: Path) -> sqlite3.Connection:
    """Read-only connection. The engine owns every write."""
    conn = sqlite3.connect(
        "file:{}?mode=ro".format(db_path.as_posix()), uri=True, timeout=10.0
    )
    conn.row_factory = sqlite3.Row
    return conn


def create_app(cfg: Config) -> Flask:
    app = Flask(__name__, static_folder=None)
    db_path = cfg.path(cfg.storage.db_path)

    @app.after_request
    def _no_cache(resp: Response) -> Response:
        resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.route("/")
    def index():
        return send_from_directory(str(_HERE), "dashboard.html")

    @app.route("/healthz")
    def healthz():
        return jsonify({"ok": db_path.exists()})

    @app.route("/api/state")
    def state():
        mode = request.args.get("mode") or ("live" if cfg.is_live else "paper")
        try:
            return jsonify(build_state(cfg, db_path, mode))
        except sqlite3.OperationalError as exc:
            # The DB may not exist yet on a cold start.
            return jsonify({"error": str(exc), "cold_start": True}), 503

    @app.route("/api/decision/<mint>")
    def decision(mint: str):
        try:
            return jsonify(build_decision(db_path, mint))
        except sqlite3.OperationalError as exc:
            return jsonify({"error": str(exc)}), 503

    @app.route("/api/logs")
    def logs():
        """Tail the engine log.

        Exists so the log can be read without shell access to the host. It is
        plain text so `curl` and a browser both work.

        Everything written to this log has already passed through
        rpc.redact_url, so provider keys are masked at the point of logging
        rather than here - but the endpoint re-runs the same masking on the
        way out, because a redaction that only happens in one place is one
        refactor away from not happening at all.
        """
        lines = int(request.args.get("lines", 300))
        lines = max(1, min(lines, 5000))
        level = (request.args.get("level") or "").upper()
        grep = request.args.get("grep")

        log_path = cfg.path(cfg.storage.log_path)
        if not log_path.exists():
            return Response("no log file at {}\n".format(log_path), mimetype="text/plain")

        try:
            with log_path.open("r", encoding="utf-8", errors="replace") as fh:
                tail = fh.readlines()[-lines:]
        except OSError as exc:
            return Response("could not read log: {}\n".format(exc), mimetype="text/plain"), 500

        if level in ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"):
            tail = [ln for ln in tail if " {} ".format(level) in ln]
        if grep:
            tail = [ln for ln in tail if grep.lower() in ln.lower()]

        return Response(_scrub_log("".join(tail)), mimetype="text/plain; charset=utf-8")

    @app.route("/api/dataset.csv")
    def dataset_csv_route():
        """Snapshot features joined to realised outcomes - the training set.

        Rows are ordered by evaluation time. Any model trained on this must be
        evaluated walk-forward; a random train/test split on time-series data
        leaks the future into training.
        """
        from .outcomes import dataset_csv

        store = Store(db_path)
        try:
            body = dataset_csv(store)
        finally:
            store.close()
        return Response(
            body,
            mimetype="text/csv",
            headers={"Content-Disposition": "attachment; filename=solsniper-dataset.csv"},
        )

    @app.route("/api/trades.csv")
    def trades_csv():
        mode = request.args.get("mode", "paper")
        store = Store(db_path)
        try:
            rows = store.trades(mode)
        finally:
            store.close()
        lines = [
            "mint,venue,mode,opened_at,closed_at,hold_s,entry_usd,proceeds_usd,"
            "fees_usd,pnl_usd,r_multiple,exit_reason,size_multiplier,max_multiple"
        ]
        for t in rows:
            lines.append(
                "{},{},{},{},{},{:.1f},{:.4f},{:.4f},{:.4f},{:.4f},{:.5f},{},{:.2f},{:.3f}".format(
                    t.mint, t.venue, t.mode, t.opened_at, t.closed_at, t.hold_s,
                    t.entry_usd, t.proceeds_usd, t.fees_usd, t.pnl_usd,
                    t.r_multiple, t.exit_reason, t.size_multiplier, t.max_multiple_seen,
                )
            )
        return Response(
            "\n".join(lines),
            mimetype="text/csv",
            headers={"Content-Disposition": "attachment; filename=solsniper-trades.csv"},
        )

    return app


# --------------------------------------------------------------------------
# Payload assembly
# --------------------------------------------------------------------------
def build_state(cfg: Config, db_path: Path, mode: str) -> Dict[str, Any]:
    store = Store(db_path)
    conn = store.conn
    try:
        trades = store.trades(mode)
        perf = summarise(trades)
        gates = evaluate_phase_gates(cfg, store)
        phase = current_phase(gates)

        starting = cfg.capital.starting_bankroll_usd
        realised = sum(t.pnl_usd for t in trades)
        bankroll = starting + realised

        launches = store.count_launches()
        evals = store.evaluation_counts()
        evaluated = sum(evals.values())
        passed = evals.get("pass", 0)
        traded = int(
            conn.execute(
                "SELECT COUNT(*) c FROM positions WHERE mode = ?", (mode,)
            ).fetchone()["c"]
        )

        runtime = store.get_state("runtime", {}) or {}
        fm = FrictionModel(cfg.friction, runtime.get("sol_price_usd"))
        pos_size = starting * cfg.capital.position_fraction

        return {
            "meta": {
                "mode": mode,
                "configured_phase": cfg.phase,
                "generated_at": time.time(),
                "sol_price_usd": runtime.get("sol_price_usd", cfg.friction.sol_price_usd),
                "engine_started_at": runtime.get("started_at"),
                "last_heartbeat": runtime.get("heartbeat_at"),
                "rpc_calls_total": runtime.get("rpc_calls_total", 0),
                "rpc_per_eval": runtime.get("rpc_per_eval", 0.0),
                "listener": runtime.get("listener", {}),
            },
            "bankroll": {
                "starting": starting,
                "current": bankroll,
                "realised_pnl": realised,
                "position_size": pos_size,
                "max_concurrent": cfg.capital.max_concurrent_positions,
            },
            "friction": {
                "round_trip_pct": fm.round_trip(pos_size).as_pct_of(pos_size),
                "breakeven_move_pct": fm.breakeven_move_pct(pos_size),
                "itemised": _friction_items(fm, pos_size),
                "breakeven_win_rates": [
                    {
                        "take_profit_pct": tp,
                        "win_rate_needed": fm.breakeven_win_rate(
                            pos_size, tp, cfg.exits.hard_stop_pct + 10
                        ),
                    }
                    for tp in (10, 20, 30, 50, 100, 200, 500)
                ],
            },
            "equity": _equity_curve(trades, starting),
            "stats": _stats(perf),
            "funnel": {
                "seen": launches,
                "evaluated": evaluated,
                "passed": passed,
                "traded": traded,
                "closed": len(trades),
            },
            "gates": store.gate_firing_stats(),
            "rejections": _rejections(conn),
            "decisions": _decisions(conn, limit=200),
            "trades": [_trade(t) for t in trades][-200:],
            "positions": _open_positions(conn, mode),
            "venues": _venues(conn),
            "exit_reasons": perf.exit_reasons,
            "phase": {
                "current": phase,
                "gates": [
                    {"phase": g.phase, "name": g.name, "passed": g.passed, "detail": g.detail}
                    for g in gates
                ],
                "targets": {
                    "p1_launches": cfg.phase_gates.p1_min_launches,
                    "p2_trades": cfg.phase_gates.p2_min_paper_trades,
                    "p3_trades": cfg.phase_gates.p3_min_live_trades,
                },
            },
            "eta": _eta(conn, cfg, launches, evaluated, passed, len(trades)),
            "outcomes": _outcomes(store),
            "halt": store.active_halt(mode),
            "config": {
                "min_age_s": cfg.maturation.min_age_s,
                "max_age_s": cfg.maturation.max_age_s,
                "min_liquidity_usd": cfg.gates.liquidity.min_liquidity_usd,
                "hard_stop_pct": cfg.exits.hard_stop_pct,
                "trailing_stop_pct": cfg.exits.trailing_stop_pct,
                "time_stop_s": cfg.exits.time_stop_s,
                "ladder": [
                    {"at_multiple": s.at_multiple, "sell_fraction": s.sell_fraction}
                    for s in cfg.exits.ladder
                ],
                "bundle_analysis": cfg.gates.distribution.enable_bundle_analysis,
                "watching": cfg.listener.watch,
            },
        }
    finally:
        store.close()


def _friction_items(fm: FrictionModel, size: float) -> List[Dict[str, Any]]:
    f = fm.round_trip(size)
    rows = [
        ("base fees", f.base_fee_usd),
        ("priority fees", f.priority_fee_usd),
        ("jito tips", f.jito_tip_usd),
        ("ATA rent", f.ata_rent_usd),
        ("terminal fee", f.terminal_fee_usd),
        ("AMM take", f.amm_fee_usd),
        ("slippage", f.slippage_usd),
    ]
    return [
        {"label": k, "usd": v, "pct": (v / size * 100.0) if size else 0.0}
        for k, v in rows
    ]


def _equity_curve(trades, starting: float) -> List[Dict[str, Any]]:
    """Cumulative bankroll, one point per closed trade, prefixed with the start.

    Starts flat at the opening balance so an account that has not traded yet
    still renders a line rather than an empty frame.
    """
    if not trades:
        now = time.time()
        return [
            {"t": now - 3600, "balance": starting, "mint": None, "pnl": 0.0},
            {"t": now, "balance": starting, "mint": None, "pnl": 0.0},
        ]
    curve = [{"t": trades[0].opened_at, "balance": starting, "mint": None, "pnl": 0.0}]
    bal = starting
    for t in trades:
        bal += t.pnl_usd
        curve.append(
            {
                "t": t.closed_at,
                "balance": bal,
                "mint": t.mint,
                "pnl": t.pnl_usd,
                "r": t.r_multiple,
                "exit_reason": t.exit_reason,
            }
        )
    return curve


def _stats(perf) -> Dict[str, Any]:
    return {
        "n": perf.n,
        "wins": perf.wins,
        "win_rate": perf.win_rate,
        "win_rate_ci": perf.win_rate_ci,
        "expectancy_r": perf.expectancy_r,
        "expectancy_ci": perf.expectancy_ci,
        "expectancy_significant": perf.expectancy_significant,
        "total_pnl_usd": perf.total_pnl_usd,
        "total_fees_usd": perf.total_fees_usd,
        "profit_factor": perf.profit_factor,
        "avg_win_r": perf.avg_win_r,
        "avg_loss_r": perf.avg_loss_r,
        "max_win_r": perf.max_win_r,
        "max_loss_r": perf.max_loss_r,
        "median_hold_s": perf.median_hold_s,
    }


def _rejections(conn: sqlite3.Connection) -> List[Dict[str, Any]]:
    rows = conn.execute(
        "SELECT gate, COUNT(*) n FROM gate_results WHERE outcome='reject' "
        "GROUP BY gate ORDER BY n DESC"
    ).fetchall()
    total = sum(int(r["n"]) for r in rows) or 1
    return [
        {"gate": r["gate"], "count": int(r["n"]), "pct": int(r["n"]) / total * 100.0}
        for r in rows
    ]


def _decisions(conn: sqlite3.Connection, limit: int = 200) -> List[Dict[str, Any]]:
    """The decision feed: every evaluation, newest first, with the gate that
    decided it."""
    rows = conn.execute(
        "SELECT e.mint, e.evaluated_at, e.verdict, e.size_mult, e.summary, "
        "       l.venue, l.deployer, l.detected_at "
        "FROM evaluations e LEFT JOIN launches l ON l.mint = e.mint "
        "ORDER BY e.evaluated_at DESC LIMIT ?",
        (limit,),
    ).fetchall()
    out = []
    for r in rows:
        decided = conn.execute(
            "SELECT gate, outcome, reason, observed, threshold FROM gate_results "
            "WHERE mint = ? AND evaluated_at = ? AND outcome IN ('reject','size_down') "
            "ORDER BY id",
            (r["mint"], r["evaluated_at"]),
        ).fetchall()
        out.append(
            {
                "mint": r["mint"],
                "at": r["evaluated_at"],
                "verdict": r["verdict"],
                "size_mult": r["size_mult"],
                "summary": r["summary"],
                "venue": r["venue"],
                "deployer": r["deployer"],
                "age_s": (r["evaluated_at"] - r["detected_at"]) if r["detected_at"] else None,
                "decided_by": [dict(d) for d in decided],
            }
        )
    return out


def build_decision(db_path: Path, mint: str) -> Dict[str, Any]:
    """Everything recorded about one token: every gate outcome and the raw
    snapshot the verdict was computed from."""
    conn = _ro_conn(db_path)
    try:
        ev = conn.execute(
            "SELECT * FROM evaluations WHERE mint = ? ORDER BY evaluated_at DESC LIMIT 1",
            (mint,),
        ).fetchone()
        gates = conn.execute(
            "SELECT gate, outcome, reason, observed, threshold, evaluated_at "
            "FROM gate_results WHERE mint = ? ORDER BY id",
            (mint,),
        ).fetchall()
        snap = conn.execute(
            "SELECT payload, captured_at, age_s FROM snapshots WHERE mint = ? "
            "ORDER BY captured_at DESC LIMIT 1",
            (mint,),
        ).fetchone()
        launch = conn.execute(
            "SELECT * FROM launches WHERE mint = ?", (mint,)
        ).fetchone()
        fills = conn.execute(
            "SELECT * FROM fills WHERE mint = ? ORDER BY at", (mint,)
        ).fetchall()
        return {
            "mint": mint,
            "evaluation": dict(ev) if ev else None,
            "launch": dict(launch) if launch else None,
            "gates": [dict(g) for g in gates],
            "snapshot": json.loads(snap["payload"]) if snap else None,
            "snapshot_age_s": snap["age_s"] if snap else None,
            "fills": [dict(f) for f in fills],
        }
    finally:
        conn.close()


def _open_positions(conn: sqlite3.Connection, mode: str) -> List[Dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM positions WHERE mode = ? AND state != 'closed' "
        "ORDER BY opened_at DESC",
        (mode,),
    ).fetchall()
    return [dict(r) for r in rows]


def _venues(conn: sqlite3.Connection) -> List[Dict[str, Any]]:
    rows = conn.execute(
        "SELECT venue, COUNT(*) n FROM launches GROUP BY venue ORDER BY n DESC"
    ).fetchall()
    return [{"venue": r["venue"], "count": int(r["n"])} for r in rows]


def _trade(t) -> Dict[str, Any]:
    return {
        "mint": t.mint,
        "venue": t.venue,
        "opened_at": t.opened_at,
        "closed_at": t.closed_at,
        "hold_s": t.hold_s,
        "entry_usd": t.entry_usd,
        "proceeds_usd": t.proceeds_usd,
        "fees_usd": t.fees_usd,
        "pnl_usd": t.pnl_usd,
        "r_multiple": t.r_multiple,
        "exit_reason": t.exit_reason,
        "size_multiplier": t.size_multiplier,
        "max_multiple": t.max_multiple_seen,
    }


def _eta(
    conn: sqlite3.Connection,
    cfg: Config,
    launches: int,
    evaluated: int,
    passed: int,
    closed: int,
) -> Dict[str, Any]:
    """When does the $100 actually get funded?

    Projected from observed throughput, not from a guess. Every field is None
    until there is enough data to mean something - an ETA computed from three
    launches would be worse than no ETA.
    """
    row = conn.execute(
        "SELECT MIN(detected_at) a, MAX(detected_at) b FROM launches"
    ).fetchone()
    first, last = (row["a"], row["b"]) if row else (None, None)
    hours = ((last - first) / 3600.0) if (first and last and last > first) else 0.0

    launches_per_hour = (launches / hours) if hours > 0.25 else None

    # Pass rate is reported PER LAUNCH, not per evaluation.
    #
    # A launch is re-evaluated up to six times as it matures, so evaluations
    # outnumber launches and that ratio grows over a run. Dividing passes by
    # evaluations therefore produces a rate that falls steadily for no reason
    # other than retries accumulating - and any ETA built on it inflates by
    # the same factor. One token is one opportunity however many times it was
    # looked at.
    pass_rate = (passed / launches) if launches >= 50 else None
    evals_per_launch = (evaluated / launches) if launches else None

    need_launches = max(0, cfg.phase_gates.p1_min_launches - launches)
    need_trades = max(0, cfg.phase_gates.p2_min_paper_trades - closed)

    hours_to_p1 = (
        (need_launches / launches_per_hour) if (launches_per_hour and need_launches) else
        (0.0 if not need_launches else None)
    )

    # Measure the thing we actually want, rather than deriving it from two
    # rates in different units.
    passes_per_hour = (passed / hours) if (hours > 0.25 and passed) else None

    hours_to_p2 = None
    lo_hours = hi_hours = None
    if not need_trades:
        hours_to_p2 = 0.0
    elif passes_per_hour:
        hours_to_p2 = need_trades / passes_per_hour
        # Poisson uncertainty on a small count. With a handful of passes the
        # point estimate is nearly meaningless, and presenting it alone would
        # imply a precision that is not there.
        k = float(passed)
        lo_k = max(0.5, k - 1.96 * (k ** 0.5))
        hi_k = k + 1.96 * (k ** 0.5)
        lo_hours = need_trades / (hi_k / hours)
        hi_hours = need_trades / (lo_k / hours)

    return {
        "observed_hours": hours,
        "launches_per_hour": launches_per_hour,
        "pass_rate": pass_rate,
        "passes_per_hour": passes_per_hour,
        "evals_per_launch": evals_per_launch,
        "need_launches": need_launches,
        "need_trades": need_trades,
        "hours_to_phase1": hours_to_p1,
        "hours_to_phase2": hours_to_p2,
        "hours_to_phase2_low": lo_hours,
        "hours_to_phase2_high": hi_hours,
        "sample_passes": passed,
        # Honest about why a number is missing, rather than showing a fake one.
        "blocked_by": (
            "no passing tokens yet - cannot project a rate"
            if (passed == 0 and launches >= 50)
            else ("need 50+ launches before a rate means anything"
                  if launches < 50 else None)
        ),
    }


# --------------------------------------------------------------------------
# Serving
# --------------------------------------------------------------------------
def serve(cfg: Config, host: str = "0.0.0.0", port: int = 8801) -> None:
    app = create_app(cfg)
    log.info("dashboard on http://%s:%d", host, port)
    app.run(host=host, port=port, threaded=True, use_reloader=False)


# --------------------------------------------------------------------------
# Defence in depth for the log endpoint
# --------------------------------------------------------------------------
_URLS = re.compile(r"\b(?:https?|wss?)://[^\s\"'<>]+")


def _scrub_log(text: str) -> str:
    """Mask any credential-bearing URL on the way out of /api/logs.

    Logging already redacts at the source. This is the second layer: the
    endpoint publishes the file over HTTP, and a single un-redacted log call
    added later would otherwise leak a provider key to anyone who can reach
    the port.
    """
    return _URLS.sub(lambda m: redact_url(m.group(0)), text)


def _outcomes(store: Store) -> Dict[str, Any]:
    """Gate calibration: what the tokens we judged actually went on to do."""
    from .outcomes import calibration_report

    try:
        rep = calibration_report(store)
        rep["stats"] = store.tracking_stats()
        return rep
    except Exception as exc:  # noqa: BLE001 - never break the dashboard on this
        log.debug("calibration report failed: %s", exc)
        return {"tracked": 0, "stats": store.tracking_stats()}
