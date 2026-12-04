"""
Flask server + live engine in one process.

The engine runs in a daemon thread (re-evaluating the day on real timing) while
Flask serves the dashboard and a single JSON endpoint the page polls. All state
lives in SQLite, so the web layer only ever reads — the two halves communicate
through the DB, never shared memory.

/api/state now carries every strategy variant (the parallel paper-account race):
a leaderboard plus each variant's balance, stats, equity curve, today row and
history, keyed by variant name.

Run:
    python server.py            # serves on 0.0.0.0:HTTP_PORT and starts the engine
    DAYTRADER_NO_ENGINE=1 ...   # dashboard only (no trading loop), for inspection
"""
from __future__ import annotations

import os
import threading
from datetime import datetime

from flask import Flask, jsonify, send_from_directory
from flask_cors import CORS

from config import (
    STARTING_CASH, RISK_PCT, VWAP_RR, FC_RR, FIXED_SYMBOL, POLL_SECONDS,
    HTTP_PORT, ET, WATCHLIST, VARIANTS,
)
from store import Store
from engine import Engine

app = Flask(__name__)
CORS(app)
store = Store()

_HERE = os.path.dirname(os.path.abspath(__file__))


def _stats(history: list[dict]) -> dict:
    closed = [r for r in history if r.get("status") in ("win", "loss", "flat")]
    wins = sum(1 for r in closed if r["status"] == "win")
    losses = sum(1 for r in closed if r["status"] == "loss")
    flats = sum(1 for r in closed if r["status"] == "flat")
    no_trade = sum(1 for r in history if r.get("phase") in ("no_trade", "pre_market")
                   and r.get("status") not in ("win", "loss", "flat"))
    n = wins + losses + flats
    total_r = sum(r.get("r_multiple") or 0.0 for r in closed)
    return {
        "trades": n,
        "wins": wins,
        "losses": losses,
        "flats": flats,
        "no_trade_days": no_trade,
        "win_rate": round(wins / n * 100, 1) if n else None,
        "total_r": round(total_r, 2),
    }


def _equity(history: list[dict]) -> list[dict]:
    """Cumulative equity curve, one point per day that has a recorded balance,
    prefixed with the starting cash so the line begins at $100."""
    curve = [{"day": "start", "balance": round(STARTING_CASH, 2)}]
    for r in history:
        if r.get("balance_after") is not None and r.get("status") in ("win", "loss", "flat"):
            curve.append({"day": r["day"], "balance": round(r["balance_after"], 2)})
    return curve


@app.route("/")
def index():
    return send_from_directory(_HERE, "dashboard.html")


@app.route("/api/state")
def state():
    today = datetime.now(ET).strftime("%Y-%m-%d")
    variants = {}
    for name, spec in VARIANTS.items():
        history = store.history(name)
        balance = store.balance(name)
        variants[name] = {
            "label": spec["label"],
            "signals": list(spec["signals"]),
            "screened": spec["screened"],
            "balance": round(balance, 2),
            "pnl": round(balance - STARTING_CASH, 2),
            "return_pct": round((balance / STARTING_CASH - 1) * 100, 2),
            "today": store.get_day(name, today),
            "stats": _stats(history),
            "equity": _equity(history),
            "history": list(reversed(history)),
        }
    leaderboard = sorted(variants, key=lambda n: -variants[n]["balance"])
    return jsonify({
        "as_of": datetime.now(ET).isoformat(timespec="seconds"),
        "starting_cash": round(STARTING_CASH, 2),
        "variants": variants,
        "leaderboard": leaderboard,
        "events": store.recent_events(80),
        "config": {
            "risk_pct": RISK_PCT,
            "vwap_rr": VWAP_RR,
            "fc_rr": FC_RR,
            "fixed_symbol": FIXED_SYMBOL,
            "watchlist": len(WATCHLIST),
            "poll_seconds": POLL_SECONDS,
            "starting_cash": STARTING_CASH,
        },
    })


@app.route("/api/health")
def health():
    return jsonify({"ok": True, "as_of": datetime.now(ET).isoformat(timespec="seconds")})


def _start_engine() -> None:
    engine = Engine(store)
    t = threading.Thread(target=engine.run_forever, name="daytrader-engine", daemon=True)
    t.start()


if __name__ == "__main__":
    if not os.environ.get("DAYTRADER_NO_ENGINE"):
        _start_engine()
    app.run(host="0.0.0.0", port=HTTP_PORT, threaded=True)
