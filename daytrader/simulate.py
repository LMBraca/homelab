"""
As-if-live simulation: replays the bot day-by-day over a historical window with
NO hindsight, and writes an HTML + JSON report.

No-hindsight guarantees:
  * Each morning the scanner picks the day's symbol using ONLY daily bars dated
    strictly before that day (scan_asof). It never peeks at the day it's trading.
  * The strategy itself is already causal within a day (run_day walks candles in
    order), so intraday decisions use no future bars.

Data caveat: Yahoo only serves 1-minute history for ~8 days, so to cover a full
month we use 2-minute candles — the closest available proxy to the method's
1-minute entries. Results are therefore an APPROXIMATION of the 1-minute bot.

Usage:
    python simulate.py [START_YYYY-MM-DD] [INTERVAL]
    python simulate.py 2026-05-16 2m
"""
from __future__ import annotations

import json
import sys
import time
from collections import defaultdict
from datetime import datetime

from config import (UNIVERSE, MIN_AVG_DOLLAR_VOLUME, STARTING_CASH, RISK_PCT,
                    RISK_REWARD)
from data import fetch_intraday, fetch_daily
from strategy import run_day
from money import shares_for, trade_pnl
from scanner import _atr_pct, _range_expansion, _avg_dollar_vol

START = sys.argv[1] if len(sys.argv) > 1 else "2026-05-16"
INTERVAL = sys.argv[2] if len(sys.argv) > 2 else "2m"


def session_by_day(candles):
    d = defaultdict(list)
    for c in candles:
        if (c.t.hour, c.t.minute) >= (9, 30) and (c.t.hour, c.t.minute) < (16, 0):
            d[c.t.strftime("%Y-%m-%d")].append(c)
    return dict(d)


def scan_asof(daily, day):
    """Replicate scanner scoring using only daily bars dated < `day` (no hindsight)."""
    rows = []
    for s in UNIVERSE:
        ds = [c for c in daily.get(s, []) if c.t.strftime("%Y-%m-%d") < day]
        if len(ds) < 6:
            continue
        adv = _avg_dollar_vol(ds)
        rows.append({"symbol": s, "adv": adv, "atr": _atr_pct(ds),
                     "rexp": _range_expansion(ds), "liquid": adv >= MIN_AVG_DOLLAR_VOLUME})
    if not rows:
        return None, []
    liq = [r for r in rows if r["liquid"]] or rows
    max_atr = max((r["atr"] for r in liq), default=1.0) or 1.0
    max_exp = max((r["rexp"] for r in liq), default=1.0) or 1.0
    for r in rows:
        base = 0.75 * (r["atr"] / max_atr) + 0.25 * min(r["rexp"] / max_exp, 1.0)
        r["score"] = round(base * (1.0 if r["liquid"] else 0.4), 4)
    rows.sort(key=lambda r: r["score"], reverse=True)
    return rows[0]["symbol"], rows


def main():
    print(f"Fetching data for {len(UNIVERSE)} symbols (daily 3mo + intraday {INTERVAL} 1mo)...")
    daily, intraday, all_days = {}, {}, set()
    for s in UNIVERSE:
        try:
            daily[s] = fetch_daily(s, "3mo")
        except Exception:
            daily[s] = []
        try:
            intraday[s] = session_by_day(fetch_intraday(s, INTERVAL, "1mo"))
        except Exception:
            intraday[s] = {}
        all_days.update(intraday[s].keys())
        time.sleep(0.12)

    trading_days = sorted(d for d in all_days if d >= START)
    print(f"Simulating {len(trading_days)} sessions: {trading_days[0]} -> {trading_days[-1]}\n")

    balance = STARTING_CASH
    peak = balance
    max_dd = 0.0
    results = []
    for day in trading_days:
        sym, ranked = scan_asof(daily, day)
        row = {"day": day, "symbol": sym, "phase": "no_scan", "pnl": 0.0,
               "balance": round(balance, 2),
               "top": [{"s": r["symbol"], "score": r["score"]} for r in ranked[:3]]}
        if sym:
            res = run_day(sym, intraday.get(sym, {}).get(day, []))
            t = res.trade
            row["phase"] = res.phase
            if t and t.status in ("win", "loss", "flat") and t.exit is not None:
                sh = shares_for(t, balance)
                pnl = trade_pnl(t, balance)
                balance += pnl
                row.update(side=t.side, entry=t.entry, stop=t.stop, target=t.target,
                           exit=t.exit, reason=t.exit_reason, r=t.r_multiple,
                           status=t.status, shares=round(sh, 4), pnl=round(pnl, 2),
                           balance=round(balance, 2))
        peak = max(peak, balance)
        max_dd = max(max_dd, (peak - balance) / peak * 100 if peak else 0)
        results.append(row)

    trades = [r for r in results if r.get("status") in ("win", "loss", "flat")]
    wins = sum(1 for r in trades if r["status"] == "win")
    losses = sum(1 for r in trades if r["status"] == "loss")
    n = len(trades)
    summary = {
        "start_date": trading_days[0], "end_date": trading_days[-1],
        "interval": INTERVAL, "sessions": len(trading_days),
        "starting_cash": STARTING_CASH, "final_balance": round(balance, 2),
        "return_pct": round((balance / STARTING_CASH - 1) * 100, 2),
        "risk_pct": RISK_PCT, "risk_reward": RISK_REWARD,
        "trades": n, "wins": wins, "losses": losses,
        "no_trade_days": len(trading_days) - n,
        "win_rate": round(wins / n * 100, 1) if n else None,
        "max_drawdown_pct": round(max_dd, 1),
        "best_day": max((r.get("pnl", 0) for r in trades), default=0),
        "worst_day": min((r.get("pnl", 0) for r in trades), default=0),
    }

    with open("simulation.json", "w", encoding="utf-8") as f:
        json.dump({"summary": summary, "days": results}, f, indent=2)
    with open("simulation.html", "w", encoding="utf-8") as f:
        f.write(render_html(summary, results))

    print("=== SUMMARY ===")
    for k, v in summary.items():
        print(f"  {k:18} {v}")
    print("\nWrote simulation.html and simulation.json")


def render_html(s, days):
    pos = s["final_balance"] >= s["starting_cash"]
    # equity curve points
    eq = [s["starting_cash"]] + [r["balance"] for r in days]
    mn, mx = min(eq), max(eq)
    span = (mx - mn) or 1
    W, H, pad = 900, 200, 10
    pts = " ".join(f"{pad+(W-2*pad)*i/(len(eq)-1):.1f},{pad+(H-2*pad)*(1-(v-mn)/span):.1f}"
                   for i, v in enumerate(eq))
    stroke = "#3fb950" if pos else "#f85149"

    rows = []
    for r in days:
        st = r.get("status", r.get("phase", ""))
        if r.get("side"):
            pnlc = "#3fb950" if r.get("pnl", 0) >= 0 else "#f85149"
            badge = {"win": "win", "loss": "loss", "flat": "flat"}.get(r["status"], st)
            rows.append(
                f"<tr><td>{r['day']}</td><td class='sym'>{r['symbol']}</td>"
                f"<td>{r['side']}</td><td>{r['entry']:.2f}</td><td>{r['stop']:.2f}</td>"
                f"<td>{r['target']:.2f}</td><td>{r['exit']:.2f}</td><td class='muted'>{r.get('reason','')}</td>"
                f"<td>{r.get('r',''):.2f}</td><td style='color:{pnlc}'>{r['pnl']:+.2f}</td>"
                f"<td>{r['balance']:.2f}</td></tr>")
        else:
            label = "no setup" if r["phase"] in ("no_trade", "waiting_confirm", "waiting_fvg", "waiting_or") else r["phase"]
            rows.append(
                f"<tr class='nt'><td>{r['day']}</td><td class='sym'>{r['symbol'] or '—'}</td>"
                f"<td colspan='7' class='muted'>{label}</td>"
                f"<td class='muted'>—</td><td>{r['balance']:.2f}</td></tr>")

    return f"""<!DOCTYPE html><html><head><meta charset="utf-8">
<title>Daytrader simulation</title><style>
body{{background:#0d1117;color:#e6edf3;font-family:-apple-system,Segoe UI,Roboto,sans-serif;margin:0;padding:24px}}
.wrap{{max-width:960px;margin:0 auto}}
h1{{font-size:20px;margin:0 0 4px}} .sub{{color:#8b949e;font-size:13px;margin-bottom:18px}}
.cards{{display:grid;grid-template-columns:repeat(4,1fr);gap:12px;margin-bottom:18px}}
.card{{background:#161b22;border:1px solid #283040;border-radius:10px;padding:14px}}
.card .l{{font-size:11px;color:#8b949e;text-transform:uppercase;letter-spacing:.05em}}
.card .v{{font-size:24px;font-weight:700;margin-top:4px;font-variant-numeric:tabular-nums}}
.green{{color:#3fb950}} .red{{color:#f85149}} .muted{{color:#8b949e}}
.panel{{background:#161b22;border:1px solid #283040;border-radius:10px;padding:14px;margin-bottom:18px}}
table{{width:100%;border-collapse:collapse;font-size:13px;font-variant-numeric:tabular-nums}}
th,td{{padding:6px 8px;text-align:right;border-bottom:1px solid #283040;white-space:nowrap}}
th:first-child,td:first-child,td.sym{{text-align:left}} th{{color:#8b949e;font-size:11px;text-transform:uppercase}}
tr.nt td{{color:#6e7681}} .sym{{color:#58a6ff}}
.disc{{background:#1c1908;border:1px solid #594b12;border-radius:8px;padding:12px 14px;font-size:12px;color:#d2a93a;margin-bottom:18px}}
svg{{width:100%;height:200px}}
</style></head><body><div class="wrap">
<h1>One-Candle Paper Trader — historical simulation</h1>
<div class="sub">{s['start_date']} → {s['end_date']} · {s['sessions']} sessions · {INTERVAL} candles · 20% risk/trade · started ${s['starting_cash']:.0f} · daily scanner pick (no hindsight)</div>

<div class="disc"><b>Approximation:</b> Yahoo only keeps 1-minute history for ~8 days, so this run uses
<b>{INTERVAL} candles</b> — the closest proxy available back to {s['start_date']}. The real 1-minute bot would
differ. Symbol selection used only data dated before each session (no hindsight). Educational, not advice.</div>

<div class="cards">
  <div class="card"><div class="l">Final balance</div><div class="v {'green' if pos else 'red'}">${s['final_balance']:.2f}</div></div>
  <div class="card"><div class="l">Return</div><div class="v {'green' if pos else 'red'}">{s['return_pct']:+.1f}%</div></div>
  <div class="card"><div class="l">Win rate</div><div class="v">{s['win_rate'] if s['win_rate'] is not None else '—'}%</div></div>
  <div class="card"><div class="l">Max drawdown</div><div class="v red">-{s['max_drawdown_pct']:.1f}%</div></div>
  <div class="card"><div class="l">Trades</div><div class="v">{s['trades']}</div></div>
  <div class="card"><div class="l">W / L</div><div class="v">{s['wins']} / {s['losses']}</div></div>
  <div class="card"><div class="l">No-trade days</div><div class="v">{s['no_trade_days']}</div></div>
  <div class="card"><div class="l">Best / worst day</div><div class="v" style="font-size:16px">{s['best_day']:+.2f} / {s['worst_day']:+.2f}</div></div>
</div>

<div class="panel"><div class="l muted" style="font-size:11px;text-transform:uppercase;margin-bottom:8px">Equity curve</div>
<svg viewBox="0 0 {W} {H}" preserveAspectRatio="none">
  <polyline fill="none" stroke="{stroke}" stroke-width="2" points="{pts}"/>
</svg></div>

<div class="panel"><table>
<thead><tr><th>Date</th><th>Pick</th><th>Side</th><th>Entry</th><th>Stop</th><th>Target</th>
<th>Exit</th><th>Why</th><th>R</th><th>P&amp;L</th><th>Balance</th></tr></thead>
<tbody>{''.join(rows)}</tbody></table></div>
</div></body></html>"""


if __name__ == "__main__":
    main()
