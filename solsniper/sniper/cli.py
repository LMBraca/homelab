"""Command line interface.

    listen        Phase 1 - record launches, trade nothing
    paper         Phase 2 - full rule set, simulated fills
    live          Phase 3 - real money, minimum size
    status        where the project stands against the phase gates
    report        performance, gate firing rates, exit mix
    friction      what a trade costs and what it must clear to break even
    check <mint>  run the rule set against one token, right now
    serve         dashboard only, no trading loop
    calibration   what happened to the tokens the gates judged
    dataset       export snapshot features + outcomes as CSV
    replay        re-run the current rules over stored snapshots
    sweep-rent    close empty token accounts and reclaim their rent
    clear-halt    lift a circuit breaker, deliberately
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
import time
from pathlib import Path
from typing import List, Optional

from .analysis import DeployerRegistry
from .config import Config, ConfigError, load_config
from .engine import Engine
from .friction import FrictionModel
from .gates import evaluate
from .jupiter import JupiterClient
from .models import Launch
from .rpc import RpcClient
from .snapshot import SnapshotBuilder
from .stats import current_phase, evaluate_phase_gates, summarise
from .store import Store

log = logging.getLogger("sniper")

TICK = "PASS"
CROSS = "FAIL"


# --------------------------------------------------------------------------
# Presentation helpers
# --------------------------------------------------------------------------
def rule(title: str = "", width: int = 74) -> str:
    if not title:
        return "-" * width
    return "-- {} {}".format(title, "-" * max(0, width - len(title) - 4))


def setup_logging(cfg: Config, verbose: bool = False) -> None:
    level = logging.DEBUG if verbose else getattr(logging, cfg.storage.log_level, logging.INFO)
    log_path = cfg.path(cfg.storage.log_path)
    log_path.parent.mkdir(parents=True, exist_ok=True)

    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(name)-18s %(message)s", "%H:%M:%S")
    root = logging.getLogger()
    root.setLevel(level)
    root.handlers.clear()

    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(fmt)
    root.addHandler(console)

    fh = logging.FileHandler(str(log_path), encoding="utf-8")
    fh.setFormatter(fmt)
    root.addHandler(fh)

    # Third-party debug logging is louder than our own by two orders of
    # magnitude and buries the only lines worth reading.
    for noisy in ("httpx", "httpcore", "websockets", "asyncio", "hpack", "anyio"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


# --------------------------------------------------------------------------
# Commands
# --------------------------------------------------------------------------
def cmd_run(cfg: Config, store: Store) -> int:
    """listen / paper / live all share one engine; the phase picks the wiring.

    With the dashboard enabled the engine runs in a daemon thread on its own
    event loop and Flask owns the main thread. The two never share objects -
    the engine writes SQLite, the web layer opens its own read-only
    connection - so the dashboard cannot interfere with trading, and killing
    it would not stop the bot.
    """
    if cfg.phase == "live":
        if not _confirm_live(cfg, store):
            return 1

    secret = os.environ.get("SNIPER_WALLET_SECRET")

    if not cfg.web.enabled:
        return _run_engine_foreground(cfg, secret)

    import threading

    box: dict = {}
    ready = threading.Event()

    def _engine_thread() -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        # The engine gets its own Store: sqlite3 connections belong to the
        # thread that made them.
        engine_store = Store(cfg.path(cfg.storage.db_path))
        try:
            engine = Engine(cfg, engine_store, wallet_secret=secret)
            box["engine"] = engine
            box["loop"] = loop
            ready.set()
            loop.run_until_complete(engine.run())
        except Exception as exc:  # noqa: BLE001
            log.exception("engine stopped: %s", exc)
            box["error"] = exc
            ready.set()
        finally:
            engine_store.close()
            loop.close()

    thread = threading.Thread(target=_engine_thread, name="engine", daemon=True)
    thread.start()
    ready.wait(timeout=30)

    if box.get("error"):
        print("engine failed to start: {}".format(box["error"]), file=sys.stderr)
        return 1

    from .web import serve

    print()
    print("  dashboard  ->  http://localhost:{}".format(cfg.web.port))
    print("  mode       ->  {}".format(cfg.phase))
    print()

    try:
        serve(cfg, cfg.web.host, cfg.web.port)
    except KeyboardInterrupt:
        pass
    finally:
        engine = box.get("engine")
        loop = box.get("loop")
        if engine and loop and not loop.is_closed():
            print("\nstopping engine (flattening any open positions)...")
            loop.call_soon_threadsafe(engine.stop)
            thread.join(timeout=60)
    return 0


def _run_engine_foreground(cfg: Config, secret: Optional[str]) -> int:
    """No dashboard: engine owns the main thread, as before."""
    store = Store(cfg.path(cfg.storage.db_path))
    engine = Engine(cfg, store, wallet_secret=secret)
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        import signal

        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, engine.stop)
            except (NotImplementedError, RuntimeError):
                pass  # Windows: KeyboardInterrupt below handles it
    except ImportError:
        pass
    try:
        loop.run_until_complete(engine.run())
    except KeyboardInterrupt:
        print("\ninterrupted - flattening positions")
        engine.stop()
        loop.run_until_complete(engine.shutdown())
    finally:
        store.close()
    return 0


def cmd_serve(cfg: Config) -> int:
    """Dashboard only, no trading loop. For inspecting a database."""
    from .web import serve

    print("  dashboard (read-only, engine NOT running)")
    print("  http://localhost:{}".format(cfg.web.port))
    serve(cfg, cfg.web.host, cfg.web.port)
    return 0


def _confirm_live(cfg: Config, store: Store) -> bool:
    """Live mode is a decision, not a flag.

    Phase 3 in the plan is gated on Phase 2 having produced an edge. If it
    has not, say so plainly and make the operator type past it.
    """
    gates = evaluate_phase_gates(cfg, store)
    p2 = [g for g in gates if g.phase == 2]
    unmet = [g for g in p2 if not g.passed]

    print(rule("LIVE MODE"))
    print("Wallet will be read from SNIPER_WALLET_SECRET.")
    print("Bankroll:        ${:,.2f}".format(cfg.capital.starting_bankroll_usd))
    print("Position size:   ${:,.2f} x {} concurrent".format(
        cfg.capital.starting_bankroll_usd * cfg.capital.position_fraction,
        cfg.capital.max_concurrent_positions,
    ))
    print()

    if unmet:
        print("Phase 2 gates NOT met:")
        for g in unmet:
            print("  {}  {:<38} {}".format(CROSS, g.name, g.detail))
        print()
        print("The plan says do not fund this until paper trading shows an edge.")
        print("Proceeding anyway means you are choosing to skip that evidence.")
    else:
        print("Phase 2 gates met. Live trading is the next step in the plan.")

    print()
    reply = input("Type LIVE to fund real trades, anything else to abort: ").strip()
    if reply != "LIVE":
        print("aborted")
        return False
    return True


async def cmd_check(cfg: Config, store: Store, mint: str) -> int:
    """Run the full rule set against one token and print every gate outcome."""
    rpc = RpcClient(cfg.rpc.http, commitment=cfg.rpc.commitment,
                    min_interval_s=cfg.rpc.min_interval_s)
    jup = JupiterClient(base=cfg.jupiter.base, min_interval_s=cfg.jupiter.min_interval_s)
    registry = DeployerRegistry(cfg.path(cfg.gates.deployer.blocklist_path))
    builder = SnapshotBuilder(cfg, rpc, jup, registry)

    try:
        sol_price = await builder.refresh_sol_price()
        size = cfg.capital.starting_bankroll_usd * cfg.capital.position_fraction

        launch = Launch(mint=mint, venue="manual", signature="", slot=0,
                        detected_at=time.time())
        print("checking {} at ${:.2f} position size (SOL ${:.2f})...\n".format(
            mint[:12] + "...", size, sol_price))

        snap = await builder.build(launch, size)
        report = evaluate(snap, cfg)

        mf, m, h, b = snap.mint_facts, snap.market, snap.holders, snap.bundle
        print(rule("TOKEN"))
        print("  program        {}".format("Token-2022" if mf.is_token_2022 else "SPL Token"))
        print("  decimals       {}".format(mf.decimals))
        print("  supply         {:,}".format(mf.supply))
        print("  mint auth      {}".format(mf.mint_authority or "revoked"))
        print("  freeze auth    {}".format(mf.freeze_authority or "revoked"))
        if mf.extensions:
            print("  extensions     {}".format(", ".join(mf.extensions)))
        print()
        print(rule("MARKET"))
        print("  price          ${:.10f}".format(m.price_usd))
        print("  liquidity      ${:,.0f} (implied from exit impact)".format(m.liquidity_usd))
        print("  exit impact    {} bps".format(m.exit_price_impact_bps))
        print("  round trip     {}".format(
            "{:.1f}% returned".format(m.round_trip_return_pct)
            if m.round_trip_return_pct is not None else "not priced"))
        print()
        print(rule("DISTRIBUTION"))
        print("  holders        {}".format(h.holder_count or "unavailable"))
        print("  top 1          {:.1f}%".format(h.top1_share_pct))
        print("  top 10         {:.1f}%".format(h.top10_share_pct))
        print("  bundle held    {}".format(
            "{:.1f}% across {} wallets".format(b.bundle_still_held_pct, b.bundle_wallets)
            if b.analysed else "not analysed ({})".format(b.note)))
        print()

        print(rule("GATES"))
        for r in report.results:
            mark = {"pass": TICK, "reject": CROSS, "size_down": "FLAG", "skip": "skip"}[
                r.outcome.value
            ]
            line = "  {:<5} {:<22} {}".format(mark, r.name, r.reason)
            print(line)
            if r.observed:
                detail = "         observed: {}".format(r.observed)
                if r.threshold:
                    detail += "   (limit: {})".format(r.threshold)
                print(detail)
        print()
        print(rule())
        print("  VERDICT: {}".format(report.summary()))
        if not report.rejected:
            sized = size * report.size_multiplier
            fm = FrictionModel(cfg.friction, sol_price)
            be = fm.breakeven_move_pct(sized)
            print("  would open ${:.2f}; needs +{:.1f}% to break even".format(sized, be))
        print(rule())
        return 0 if not report.rejected else 2
    finally:
        await rpc.close()
        await jup.close()


def cmd_friction(cfg: Config, sizes: Optional[List[float]] = None) -> int:
    """What a trade costs, and what it therefore has to clear.

    This is the calculation that decides the whole strategy: at small size
    the fixed costs dominate, and a target below the break-even move is a
    losing trade even when it wins.
    """
    fm = FrictionModel(cfg.friction)
    sizes = sizes or [5.0, 9.0, 25.0, 100.0, 1000.0]

    print(rule("ROUND-TRIP FRICTION"))
    print("SOL at ${:.2f} | terminal fee {} bps | AMM take {} bps | "
          "jito tip {:,} lamports | rent {}".format(
              fm.sol_price_usd, cfg.friction.terminal_fee_bps, cfg.friction.amm_take_bps,
              cfg.friction.jito_tip_lamports,
              "reclaimed" if cfg.friction.reclaim_ata_rent else "NOT reclaimed"))
    print()
    print("  {:>10}  {:>10}  {:>9}  {:>13}".format(
        "position", "friction", "as %", "break-even"))
    print("  " + "-" * 48)
    for size in sizes:
        f = fm.round_trip(size)
        be = fm.breakeven_move_pct(size)
        print("  {:>10}  {:>10}  {:>8.2f}%  {:>12}".format(
            "${:,.2f}".format(size),
            "${:,.4f}".format(f.total_usd),
            f.as_pct_of(size),
            "+{:.1f}%".format(be) if be != float("inf") else "impossible",
        ))

    default_size = cfg.capital.starting_bankroll_usd * cfg.capital.position_fraction
    print()
    print(rule("ITEMISED AT ${:.2f}".format(default_size)))
    print(fm.round_trip(default_size).itemised(default_size))

    print()
    print(rule("BREAK-EVEN WIN RATE"))
    print("  Win rate needed at a {:.0f}% stop, by take-profit target.".format(
        cfg.exits.hard_stop_pct))
    print("  A target that cannot clear its own friction is marked impossible:")
    print("  no win rate saves it, because the winners lose money too.")
    print()
    print("  {:>14}  {:>16}".format("take-profit", "win rate needed"))
    print("  " + "-" * 32)
    for tp in (10, 20, 30, 50, 100, 200, 500):
        wr = fm.breakeven_win_rate(default_size, tp, cfg.exits.hard_stop_pct + 10)
        print("  {:>13}%  {:>16}".format(
            tp, "{:.1f}%".format(wr) if wr is not None else "impossible"))
    print()
    print("  Plausible filtered win rates run 25-40%. Any target whose")
    print("  requirement sits above that band cannot be traded profitably.")
    print(rule())
    return 0


def cmd_status(cfg: Config, store: Store) -> int:
    gates = evaluate_phase_gates(cfg, store)
    phase = current_phase(gates)

    print(rule("PHASE GATES"))
    for p in (1, 2, 3, 4):
        pg = [g for g in gates if g.phase == p]
        if not pg:
            continue
        state = "COMPLETE" if all(g.passed for g in pg) else "in progress"
        print("\n  Phase {} - {}".format(p, state))
        for g in pg:
            print("    {}  {:<38} {}".format(
                TICK if g.passed else CROSS, g.name, g.detail))

    print()
    print(rule())
    print("  You are working on PHASE {}.".format(phase))
    if phase == 1:
        print("  Keep the listener running. Nothing else is worth doing yet.")
    elif phase == 2:
        print("  Run paper mode until the trade count and expectancy gates clear.")
    elif phase == 3:
        print("  Paper shows an edge. Live at minimum size is the next step.")
    else:
        print("  All gates green. Scaling is now a rational decision.")

    halt = store.active_halt("live") or store.active_halt("paper")
    if halt:
        print()
        print("  HALTED: {} - {}".format(halt["reason"], halt.get("detail") or ""))
        print("  Look at why before running `clear-halt`.")
    print(rule())
    return 0


def cmd_report(cfg: Config, store: Store, mode: Optional[str] = None) -> int:
    for m in ([mode] if mode else ["paper", "live"]):
        trades = store.trades(m)
        perf = summarise(trades)
        print(rule("{} PERFORMANCE".format(m.upper())))
        if perf.n == 0:
            print("  no closed trades yet\n")
            continue

        print("  trades           {:,}".format(perf.n))
        print("  win rate         {:.1f}%{}".format(
            perf.win_rate * 100,
            "  (95% CI {:.1f}-{:.1f}%)".format(
                perf.win_rate_ci[0] * 100, perf.win_rate_ci[1] * 100)
            if perf.win_rate_ci else ""))
        print("  expectancy       {:+.4f}R per trade{}".format(
            perf.expectancy_r,
            "  (95% CI {:+.4f} to {:+.4f})".format(*perf.expectancy_ci)
            if perf.expectancy_ci else ""))
        print("  net PnL          ${:+,.2f}".format(perf.total_pnl_usd))
        print("  fees paid        ${:,.2f}  ({:.0f}% of gross wins)".format(
            perf.total_fees_usd,
            perf.total_fees_usd / perf.gross_win_usd * 100 if perf.gross_win_usd else 0))
        print("  profit factor    {}".format(
            "{:.2f}".format(perf.profit_factor) if perf.profit_factor else "no losses"))
        print("  avg win / loss   {:+.2f}R / {:+.2f}R".format(perf.avg_win_r, perf.avg_loss_r))
        print("  best / worst     {:+.2f}R / {:+.2f}R".format(perf.max_win_r, perf.max_loss_r))
        print("  median hold      {:.0f}s".format(perf.median_hold_s))
        print("  exits            {}".format(", ".join(
            "{} {}".format(v, k) for k, v in sorted(
                perf.exit_reasons.items(), key=lambda kv: -kv[1]))))

        if not perf.expectancy_significant and perf.n > 0:
            print()
            print("  NOTE: expectancy is not distinguishable from zero at 95%.")
            print("  Whatever this number looks like, you do not yet have evidence")
            print("  of an edge - only of not enough trades.")
        print()

    print(rule("GATE FIRING RATES"))
    stats = store.gate_firing_stats()
    if not stats:
        print("  no evaluations recorded yet")
    else:
        print("  {:<24} {:>7} {:>8} {:>7} {:>7} {:>7}".format(
            "gate", "seen", "rejected", "flagged", "passed", "skipped"))
        print("  " + "-" * 64)
        for s in stats:
            print("  {:<24} {:>7,} {:>8,} {:>7,} {:>7,} {:>7,}".format(
                s["gate"], s["total"], s["reject"], s["size_down"], s["pass"], s["skip"]))
        print()
        dead = [s["gate"] for s in stats if s["reject"] == 0 and s["size_down"] == 0]
        if dead:
            print("  Never fired: {}".format(", ".join(dead)))
            print("  A gate that never fires is either redundant or mis-thresholded.")

    counts = store.evaluation_counts()
    total = sum(counts.values())
    if total:
        print()
        print("  {:,} evaluations -> {:,} passed ({:.1f}%)".format(
            total, counts.get("pass", 0), counts.get("pass", 0) / total * 100))
    print(rule())
    return 0


async def cmd_replay(cfg: Config, store: Store) -> int:
    """Re-run the CURRENT rule set over every stored snapshot.

    This is what makes tuning honest: change a threshold, replay, and see
    what it would have rejected - without waiting for new launches and
    without the temptation to fit the rule to the last trade that hurt.
    """
    import json

    from .models import (
        BundleStats, DeployerFacts, HolderStats, LaunchSnapshot, MarketFacts, MintFacts,
    )

    rows = store.conn.execute(
        "SELECT payload FROM snapshots ORDER BY captured_at ASC"
    ).fetchall()
    if not rows:
        print("no snapshots stored - run `listen` then `paper` first")
        return 1

    passed = rejected = 0
    reasons: dict = {}

    for row in rows:
        d = json.loads(row["payload"])
        try:
            snap = LaunchSnapshot(
                mint=d["mint"],
                venue=d["venue"],
                captured_at=d["captured_at"],
                age_s=d["age_s"],
                mint_facts=MintFacts(**d["mint_facts"]),
                market=MarketFacts(**d["market"]),
                holders=HolderStats(**d["holders"]),
                bundle=BundleStats(**d["bundle"]),
                deployer=DeployerFacts(**d["deployer"]),
                errors=d.get("errors") or [],
            )
        except (KeyError, TypeError) as exc:
            log.debug("skipping unreadable snapshot: %s", exc)
            continue

        report = evaluate(snap, cfg)
        if report.rejected:
            rejected += 1
            for name in report.reject_reasons:
                reasons[name] = reasons.get(name, 0) + 1
        else:
            passed += 1

    total = passed + rejected
    print(rule("REPLAY - current rules over {:,} stored snapshots".format(total)))
    print("  passed    {:,}  ({:.2f}%)".format(passed, passed / total * 100 if total else 0))
    print("  rejected  {:,}  ({:.2f}%)".format(rejected, rejected / total * 100 if total else 0))
    print()
    print("  rejection reasons, most frequent first:")
    for name, n in sorted(reasons.items(), key=lambda kv: -kv[1]):
        print("    {:<24} {:>6,}  {:>5.1f}%".format(name, n, n / total * 100 if total else 0))
    print(rule())
    return 0


async def cmd_sweep_rent(cfg: Config, store: Store) -> int:
    """Close empty token accounts and recover their rent.

    Every first-time token purchase locks ~0.00204 SOL. Selling does not
    return it. After a hundred trades that is ~$21 stranded - a fifth of a
    $100 bankroll sitting in dead accounts.
    """
    from .execution import LiveExecutor

    secret = os.environ.get("SNIPER_WALLET_SECRET")
    if not secret:
        print("SNIPER_WALLET_SECRET is not set - nothing to sweep")
        return 1

    rpc = RpcClient(cfg.rpc.http, commitment=cfg.rpc.commitment,
                    min_interval_s=cfg.rpc.min_interval_s)
    jup = JupiterClient(base=cfg.jupiter.base, min_interval_s=cfg.jupiter.min_interval_s)
    try:
        ex = LiveExecutor(rpc, jup, FrictionModel(cfg.friction), cfg, secret)
        closed = await ex.sweep_empty_token_accounts()
        reclaimed_sol = closed * cfg.friction.ata_rent_lamports / 1e9
        print("closed {} account(s), reclaimed ~{:.5f} SOL (~${:.2f})".format(
            closed, reclaimed_sol, reclaimed_sol * cfg.friction.sol_price_usd))
        return 0
    finally:
        await rpc.close()
        await jup.close()


def cmd_clear_halt(cfg: Config, store: Store, mode: str) -> int:
    halt = store.active_halt(mode)
    if not halt:
        print("no active halt for {}".format(mode))
        return 0
    print("Active halt: {} - {}".format(halt["reason"], halt.get("detail") or ""))
    reply = input("Clear it? The breaker fired for a reason. [y/N] ").strip().lower()
    if reply != "y":
        print("left in place")
        return 1
    n = store.clear_halts(mode)
    print("cleared {} halt(s) for {}".format(n, mode))
    return 0


# --------------------------------------------------------------------------
# Entry point
# --------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="solsniper",
        description="Filtered late-entry Solana memecoin bot. Not a sniper - see README.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    p.add_argument("-c", "--config", help="path to config.yaml")
    p.add_argument("-v", "--verbose", action="store_true")
    sub = p.add_subparsers(dest="command", required=True)

    sub.add_parser("listen", help="Phase 1: record launches, trade nothing")
    sub.add_parser("paper", help="Phase 2: full rules, simulated fills")
    sub.add_parser("live", help="Phase 3: real money at minimum size")
    sub.add_parser("status", help="progress against the phase gates")
    sub.add_parser("replay", help="re-run current rules over stored snapshots")
    sub.add_parser("sweep-rent", help="close empty token accounts, reclaim rent")
    sub.add_parser("serve", help="dashboard only, no trading loop")
    sub.add_parser("calibration", help="what happened to tokens the gates judged")

    ds = sub.add_parser("dataset", help="export features+outcomes for training")
    ds.add_argument("--out", help="write CSV here instead of stdout")

    r = sub.add_parser("report", help="performance and gate firing rates")
    r.add_argument("--mode", choices=["paper", "live"])

    c = sub.add_parser("check", help="run the rule set against one mint")
    c.add_argument("mint")

    f = sub.add_parser("friction", help="trade costs and break-even maths")
    f.add_argument("--sizes", type=float, nargs="+")

    h = sub.add_parser("clear-halt", help="lift a circuit breaker")
    h.add_argument("--mode", choices=["paper", "live"], default="live")
    return p


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)

    phase_for = {"listen": "listen", "paper": "paper", "live": "live"}
    try:
        cfg = load_config(args.config, phase=phase_for.get(args.command))
    except ConfigError as exc:
        print("config error: {}".format(exc), file=sys.stderr)
        return 1

    setup_logging(cfg, args.verbose)
    store = Store(cfg.path(cfg.storage.db_path))

    try:
        if args.command in ("listen", "paper", "live"):
            return cmd_run(cfg, store)
        if args.command == "serve":
            return cmd_serve(cfg)
        if args.command == "calibration":
            return cmd_calibration(cfg, store)
        if args.command == "dataset":
            return cmd_dataset(cfg, store, args.out)
        if args.command == "status":
            return cmd_status(cfg, store)
        if args.command == "report":
            return cmd_report(cfg, store, args.mode)
        if args.command == "friction":
            return cmd_friction(cfg, args.sizes)
        if args.command == "check":
            return asyncio.get_event_loop().run_until_complete(
                cmd_check(cfg, store, args.mint)
            )
        if args.command == "replay":
            return asyncio.get_event_loop().run_until_complete(cmd_replay(cfg, store))
        if args.command == "sweep-rent":
            return asyncio.get_event_loop().run_until_complete(cmd_sweep_rent(cfg, store))
        if args.command == "clear-halt":
            return cmd_clear_halt(cfg, store, args.mode)
    except KeyboardInterrupt:
        print("\ninterrupted")
        return 130
    finally:
        store.close()

    return 1


def cmd_calibration(cfg: Config, store: Store) -> int:
    """What actually happened to the tokens the gates judged.

    The question the rule set could not previously answer. A gate that rejects
    tokens which routinely double is costing money; one that rejects tokens
    which routinely die is earning its place. Both looked identical before.
    """
    from .outcomes import calibration_report

    rep = calibration_report(store)
    stats = store.tracking_stats()

    print(rule("OUTCOME TRACKING"))
    print("  tokens followed   {:,}".format(stats["tracked"]))
    print("  fully observed    {:,}".format(stats["complete"]))
    print("  price samples     {:,}".format(stats["observations"]))
    print()

    if not rep["tracked"]:
        print("  Nothing observed yet. Checkpoints are at {}".format(
            ", ".join("{:.0f}m".format(c / 60) for c in cfg.outcomes.checkpoints_s)))
        print("  after each evaluation, so the first results land shortly.")
        print(rule())
        return 0

    def show(title: str, b: dict) -> None:
        print("  {}".format(title))
        if not b.get("n"):
            print("    (none yet)")
            return
        print("    count            {:,}".format(b["n"]))
        print("    rugged           {:.1f}%  (route died - could not have exited)".format(
            b["rugged_pct"]))
        print("    median peak      {:+.1f}%".format(b["median_peak_pct"]))
        print("    reached:         " + "   ".join(
            "{} {:.0f}%".format(k, v) for k, v in b["hit_rates"].items()))

    show("Tokens the gates PASSED", rep["passed"])
    print()
    show("Tokens the gates REJECTED", rep["rejected"])
    print()

    print(rule("BY REJECTING GATE"))
    print("  {:<22} {:>6} {:>8} {:>10} {:>10}".format(
        "gate", "n", "rugged", "med peak", "hit +100%"))
    print("  " + "-" * 60)
    for gate, b in rep["by_reject_gate"].items():
        if not b.get("n"):
            continue
        print("  {:<22} {:>6,} {:>7.0f}% {:>+9.1f}% {:>9.0f}%".format(
            gate, b["n"], b["rugged_pct"], b["median_peak_pct"],
            b["hit_rates"].get("+100%", 0.0)))
    print()
    print("  Read this as: a gate whose rejects rarely rug and often double is")
    print("  costing you money. One whose rejects mostly rug is doing its job.")
    print(rule())
    return 0


def cmd_dataset(cfg: Config, store: Store, out: Optional[str] = None) -> int:
    """Export snapshot features joined to realised outcomes, for training."""
    from .outcomes import build_dataset, dataset_csv

    rows = build_dataset(store)
    if not rows:
        print("No labelled examples yet - a row needs both a snapshot and at")
        print("least one outcome observation. Let the tracker run for an hour.")
        return 1

    csv_text = dataset_csv(store)
    if out:
        path = Path(out)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(csv_text, encoding="utf-8")
        print("wrote {:,} rows to {}".format(len(rows), path))
    else:
        sys.stdout.write(csv_text)
        return 0

    labelled = [r for r in rows if r["complete"]]
    doubled = [r for r in rows if (r["max_gain_pct"] or 0) >= 100]
    rugged = [r for r in rows if r["rugged"]]
    print()
    print("  rows                {:,}".format(len(rows)))
    print("  fully observed      {:,}".format(len(labelled)))
    print("  positive class      {:,}  ({:.1f}% doubled)".format(
        len(doubled), len(doubled) / len(rows) * 100))
    print("  rugged              {:,}  ({:.1f}%)".format(
        len(rugged), len(rugged) / len(rows) * 100))
    print()
    print("  Rows are ordered by eval_at. Any model trained on this MUST be")
    print("  evaluated walk-forward - train on early rows, test on later ones.")
    print("  A random train/test split leaks the future into training and will")
    print("  produce a model that backtests beautifully and loses money.")
    return 0

if __name__ == "__main__":
    sys.exit(main())
