"""The run loop.

Ties discovery, maturation, gating, sizing and exits into one system. Three
tasks run concurrently:

    listener   - websocket, records launches, never trades
    evaluator  - picks matured launches, snapshots, gates, opens positions
    manager    - polls open positions and takes exits

Phase selects which of these run and which executor the manager holds.
Nothing else differs between phases, which is what makes the Phase 3
divergence gate meaningful.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Optional

from .analysis import DeployerRegistry
from .config import Config
from .discovery import PoolDiscovery
from .execution import Executor, LiveExecutor, PaperExecutor
from .friction import FrictionModel
from .jupiter import JupiterClient
from .listener import LaunchListener
from .models import ExitReason, Launch
from .outcomes import OutcomeTracker
from .positions import PositionManager
from .risk import RiskManager
from .rpc import RpcClient, count_calls
from .snapshot import SnapshotBuilder, evaluate_staged
from .store import Store

log = logging.getLogger(__name__)


class Engine:
    def __init__(self, cfg: Config, store: Store, wallet_secret: Optional[str] = None):
        self.cfg = cfg
        self.store = store
        self.mode = cfg.phase

        self.rpc = RpcClient(
            cfg.rpc.http,
            commitment=cfg.rpc.commitment,
            timeout_s=cfg.rpc.timeout_s,
            max_retries=cfg.rpc.max_retries,
            backoff_base_s=cfg.rpc.backoff_base_s,
            min_interval_s=cfg.rpc.min_interval_s,
        )
        self.jup = JupiterClient(
            base=cfg.jupiter.base,
            timeout_s=cfg.jupiter.timeout_s,
            min_interval_s=cfg.jupiter.min_interval_s,
            max_retries=cfg.jupiter.max_retries,
        )
        self.friction = FrictionModel(cfg.friction)
        self.registry = DeployerRegistry(cfg.path(cfg.gates.deployer.blocklist_path))
        self.snapshots = SnapshotBuilder(cfg, self.rpc, self.jup, self.registry)
        self.discovery = (
            PoolDiscovery(
                base=cfg.listener.poll_base,
                network=cfg.listener.poll_network,
                pages=cfg.listener.poll_pages,
                max_age_s=cfg.listener.poll_max_age_s,
                min_liquidity_usd=cfg.listener.poll_min_liquidity_usd,
            )
            if cfg.listener.source == "poll"
            else None
        )
        self.listener = LaunchListener(
            cfg.rpc.ws,
            self.rpc,
            cfg.listener.watch,
            commitment=cfg.rpc.commitment,
            reconnect_base_s=cfg.listener.reconnect_base_s,
            reconnect_max_s=cfg.listener.reconnect_max_s,
            max_queue=cfg.listener.max_queue,
            rate_limit_max_s=cfg.listener.rate_limit_max_s,
        )

        self.tracker = (
            OutcomeTracker(store, self.jup, cfg.outcomes.checkpoints_s)
            if cfg.outcomes.enabled
            else None
        )

        self.executor: Optional[Executor] = None
        self.positions: Optional[PositionManager] = None
        self.risk: Optional[RiskManager] = None

        if self.mode in ("paper", "live"):
            self.executor = self._build_executor(wallet_secret)
            self.positions = PositionManager(cfg, store, self.executor)
            self.risk = RiskManager(cfg, store, self.executor.mode)

        self.sol_price_usd = cfg.friction.sol_price_usd
        self._stop = asyncio.Event()
        self._evaluated = 0
        self._opened = 0
        self._rpc_spent = 0
        self._started_at = time.time()
        self._last_report = {}
        self._last_report_at = time.time()

    def _build_executor(self, wallet_secret: Optional[str]) -> Executor:
        if self.mode == "live":
            if not wallet_secret:
                raise RuntimeError(
                    "live mode needs SNIPER_WALLET_SECRET - and it must be a burner "
                    "funded with exactly the bankroll and nothing else"
                )
            return LiveExecutor(self.rpc, self.jup, self.friction, self.cfg, wallet_secret)
        return PaperExecutor(self.jup, self.friction, self.cfg)

    # -- lifecycle --------------------------------------------------------
    async def run(self) -> None:
        await self._refresh_sol_price()

        if self.risk:
            halt = self.risk.check_halt()
            if halt.halted:
                log.error(
                    "HALTED (%s): %s\nRun `clear-halt` once you have looked at why.",
                    halt.reason, halt.detail,
                )
                return

        if self.positions:
            self.positions.restore()

        self._publish_runtime()

        tasks = [asyncio.ensure_future(self._run_listener())]
        if self.mode != "listen":
            tasks.append(asyncio.ensure_future(self._run_evaluator()))
            tasks.append(asyncio.ensure_future(self._run_manager()))
        if self.tracker:
            tasks.append(asyncio.ensure_future(self._run_tracker()))
        tasks.append(asyncio.ensure_future(self._run_heartbeat()))

        log.info(
            "engine up in %s mode | bankroll $%.2f | SOL $%.2f",
            self.mode,
            self.risk.bankroll_usd() if self.risk else self.cfg.capital.starting_bankroll_usd,
            self.sol_price_usd,
        )

        try:
            await self._stop.wait()
        finally:
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await self.shutdown()

    def stop(self) -> None:
        self._stop.set()

    async def shutdown(self) -> None:
        if self.positions and self.positions.open_count:
            log.warning(
                "flattening %d open position(s) on shutdown", self.positions.open_count
            )
            await self.positions.close_all(self.sol_price_usd, ExitReason.SHUTDOWN)
        self.listener.stop()
        if self.discovery:
            await self.discovery.close()
        await self.rpc.close()
        await self.jup.close()

    # -- tasks ------------------------------------------------------------
    def _record(self, launch: Launch) -> bool:
        if not self.store.record_launch(launch):
            return False
        log.info(
            "SEEN  %s  %-14s  age %.0fs",
            launch.mint[:8], launch.venue, launch.age_s,
        )
        return True

    async def _run_listener(self) -> None:
        """Discovery. Either poll a new-pools index or subscribe to logs.

        Polling is the default. A log subscription delivers every transaction
        touching the launchpad - millions a day - to find the few thousand
        that are creations, which no free RPC tier tolerates; measured live it
        was 9.1M messages for 728 launches before the provider cut us off.
        Polling returns only creations, and the poll interval costs this
        strategy nothing because it waits two minutes before acting anyway.
        """
        if self.discovery is None:
            async def on_launch(launch: Launch) -> None:
                self._record(launch)

            await self.listener.run(on_launch)
            return

        interval = self.cfg.listener.poll_interval_s
        while not self._stop.is_set():
            try:
                for launch in await self.discovery.poll():
                    self._record(launch)

                health = self.discovery.health(interval)
                if not health["keeping_up"]:
                    # Launches ageing off the end of the page between polls are
                    # missed silently, so the condition is reported loudly.
                    log.warning(
                        "discovery is falling behind: one page spans %.0fs but we "
                        "poll every %.0fs. Lower listener.poll_interval_s or raise "
                        "poll_pages.",
                        health["page_span_s"] or 0.0, interval,
                    )
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - discovery must not die
                log.warning("discovery poll failed: %s", exc)
            await asyncio.sleep(interval)

    async def _run_evaluator(self) -> None:
        """Pull matured launches, snapshot them, run the gates, size, enter."""
        cfg = self.cfg
        while not self._stop.is_set():
            try:
                await asyncio.sleep(cfg.maturation.recheck_interval_s)

                self.store.expire_stale_launches(cfg.maturation.max_age_s)

                if not self.positions or not self.risk:
                    continue

                halt = self.risk.check_halt()
                if halt.halted:
                    log.error("HALTED (%s): %s", halt.reason, halt.detail)
                    await self.positions.close_all(self.sol_price_usd, ExitReason.SHUTDOWN)
                    self.stop()
                    return

                due = self.store.due_launches(
                    cfg.maturation.min_age_s,
                    cfg.maturation.max_age_s,
                    cfg.maturation.max_evaluations,
                    cfg.maturation.recheck_gap_s,
                )
                for launch in due:
                    if self._stop.is_set():
                        return
                    # Evaluate and record even when we are full. Skipping
                    # whenever positions are open would measure the pass rate
                    # on a non-random subsample - the launches that happened
                    # to arrive while we were idle - and that number is what
                    # the whole Phase 2 decision rests on. Staged evaluation
                    # makes a rejection cost one or two RPC calls, so the
                    # dataset is cheap; the bias would not be.
                    await self._evaluate(
                        launch, can_open=self.risk.can_open(self.positions.open_count)
                    )

            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                log.exception("evaluator loop error: %s", exc)
                await asyncio.sleep(5)

    async def _evaluate(self, launch: Launch, can_open: bool = True) -> None:
        """Snapshot, gate and record one launch. Opens a position only if
        `can_open`; the record is kept either way."""
        if self.positions.holds(launch.mint) or self.store.has_traded(
            launch.mint, self.executor.mode
        ):
            self.store.update_launch(launch.mint, status="evaluated")
            return

        size_usd = self.risk.position_size_usd()
        if size_usd is None:
            log.warning("bankroll too small to open another position; pausing entries")
            return

        self.store.update_launch(launch.mint, bump_evaluations=True)

        try:
            # Staged: fetch a slice, gate it, stop the moment something
            # rejects. Most tokens die on the mint-authority check, which
            # costs one RPC call - gathering holder data for them first would
            # spend ~20 credits to learn nothing.
            #
            # count_calls attributes only THIS evaluation's calls; the
            # listener shares the client and would otherwise inflate the
            # figure with whatever it resolved in the same seconds.
            with count_calls() as spend:
                snap, report = await evaluate_staged(
                    self.snapshots, launch, size_usd, self.cfg
                )
        except Exception as exc:  # noqa: BLE001
            self.store.update_launch(launch.mint, error=str(exc)[:300])
            log.debug("evaluation failed for %s: %s", launch.mint[:8], exc)
            return

        self.store.record_snapshot(snap)
        self.store.record_gate_report(report)
        self._evaluated += 1

        # Start following what this token does next - for BOTH verdicts. The
        # rejected ones are the counterfactual: without them there is no way
        # to know whether the gates are protecting us or costing us.
        if self.tracker and snap.market.price_usd > 0:
            self.tracker.track(
                mint=launch.mint,
                verdict=report.verdict,
                reject_gate=(report.reject_reasons or [None])[0],
                reference_price_usd=snap.market.price_usd,
                decimals=snap.mint_facts.decimals,
                eval_at=report.evaluated_at,
            )
        self._rpc_spent += spend.calls

        log.info(
            "EVAL  %s  %s  [%d rpc]", launch.mint[:8], report.summary(), spend.calls
        )

        if report.rejected:
            # Only a permanent fact retires a token. A transient rejection -
            # too thin, no route yet, supply still concentrated - leaves it
            # queued for another look later in the window.
            if report.permanent:
                self.store.update_launch(launch.mint, status="evaluated")
            return

        if not can_open:
            log.info(
                "PASS  %s  but at max concurrent positions - recorded, not traded",
                launch.mint[:8],
            )
            self.store.update_launch(launch.mint, status="evaluated")
            return

        sized = self.risk.position_size_usd(report.size_multiplier)
        if sized is None:
            log.info(
                "SKIP  %s  sized below minimum after %d flag(s)",
                launch.mint[:8], len(report.soft_flags),
            )
            self.store.update_launch(launch.mint, status="evaluated")
            return

        pos = await self.positions.open(
            mint=launch.mint,
            venue=launch.venue,
            decimals=snap.mint_facts.decimals,
            usd_amount=sized,
            sol_price_usd=self.sol_price_usd,
            size_multiplier=report.size_multiplier,
        )
        self.store.update_launch(
            launch.mint, status="traded" if pos else "evaluated"
        )
        if pos:
            self._opened += 1

    async def _run_manager(self) -> None:
        while not self._stop.is_set():
            try:
                await asyncio.sleep(self.cfg.exits.poll_interval_s)
                if not self.positions or not self.positions.open_count:
                    continue
                closed = await self.positions.poll(self.sol_price_usd)
                if closed and self.risk:
                    halt = self.risk.check_halt()
                    if halt.halted:
                        log.error("HALTED (%s): %s", halt.reason, halt.detail)
                        await self.positions.close_all(
                            self.sol_price_usd, ExitReason.SHUTDOWN
                        )
                        self.stop()
                        return
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                log.exception("position manager error: %s", exc)
                await asyncio.sleep(5)

    def _publish_runtime(self) -> None:
        """Write live counters to the DB for the dashboard to read.

        The web layer never touches engine memory - it only reads SQLite, so
        the two halves stay independent and the dashboard can be restarted,
        or not run at all, without affecting trading.
        """
        try:
            self.store.set_state(
                "runtime",
                {
                    "started_at": self._started_at,
                    "heartbeat_at": time.time(),
                    "mode": self.mode,
                    "sol_price_usd": self.sol_price_usd,
                    "rpc_calls_total": self.rpc.call_count,
                    "rpc_per_eval": (
                        self._rpc_spent / self._evaluated if self._evaluated else 0.0
                    ),
                    "evaluated": self._evaluated,
                    "opened": self._opened,
                    "open_positions": self.positions.open_count if self.positions else 0,
                    "listener": (
                        self.discovery.health(self.cfg.listener.poll_interval_s)
                        if self.discovery else dict(self.listener.stats)
                    ),
                    "source": self.cfg.listener.source,
                },
            )
        except Exception as exc:  # noqa: BLE001 - telemetry must never stop trading
            log.debug("could not publish runtime state: %s", exc)

    def _report(self) -> None:
        """Periodic health report, in rates and deltas rather than totals.

        The previous STATUS line printed absolute counters, and a 13-hour
        outage was invisible in it: every number was identical run to run, so
        you had to diff two lines an hour apart to notice. Deltas make a
        frozen pipeline obvious in a single line, and rates make an
        over-budget one obvious before the provider starts refusing reads.

        Each line carries a stable prefix - REPORT.discovery, REPORT.pipeline
        and so on - so it can be grepped out of the log without parsing.
        """
        now = time.time()
        prev, prev_at = self._last_report, self._last_report_at
        elapsed = max(now - prev_at, 1.0)
        per_hour = 3600.0 / elapsed

        launches = self.store.count_launches()
        evals = self.store.evaluation_counts()
        evaluated = sum(evals.values())
        passed = evals.get("pass", 0)
        rpc = self.rpc.call_count
        trades = len(self.store.trades(self.mode)) if self.mode != "listen" else 0

        first = not prev

        def delta(key, value):
            # The first report has no baseline. Reporting (+0) there would read
            # as "nothing happened" - which is exactly the alarm this report
            # exists to raise - so the first one is labelled a baseline instead.
            return value - prev.get(key, value)

        d_launch = delta("launches", launches)
        d_eval = delta("evaluated", evaluated)
        d_rpc = delta("rpc", rpc)

        log.info(
            "REPORT ---- %s ----",
            "baseline, no deltas yet" if first
            else "{:.1f} min since last".format(elapsed / 60.0),
        )

        # --- discovery -------------------------------------------------
        if self.discovery:
            s = self.discovery.stats
            h = self.discovery.health(self.cfg.listener.poll_interval_s)
            filtered_pct = (s.below_liquidity / s.seen * 100.0) if s.seen else 0.0
            d_kept = delta("kept", s.new)
            log.info(
                "REPORT.discovery  seen=%d(%+d) filtered=%d(%.0f%%) dupes=%d "
                "kept=%d(%+d) %.0f/hr coverage=%.1fx %s errors=%d ratelimited=%d",
                s.seen, delta("seen", s.seen),
                s.below_liquidity, filtered_pct, s.duplicates,
                s.new, d_kept, d_kept * per_hour,
                h["coverage_ratio"] or 0.0,
                "OK" if h["keeping_up"] else "FALLING-BEHIND",
                s.errors, s.rate_limited,
            )
        else:
            s = self.listener.stats
            down = s.get("rate_limited") and not s.get("connected_at")
            log.info(
                "REPORT.discovery  source=websocket events=%d launches=%d(%+d) "
                "ratelimited=%d %s",
                s.get("events", 0), s.get("launches", 0), d_launch,
                s.get("rate_limited", 0), "DOWN" if down else "OK",
            )

        # --- pipeline --------------------------------------------------
        log.info(
            "REPORT.pipeline   launches=%d(%+d) evaluated=%d(%+d) passed=%d(%+d) "
            "traded=%d pass_rate=%.2f%% %s",
            launches, d_launch, evaluated, d_eval,
            passed, delta("passed", passed), trades,
            (passed / launches * 100.0) if launches else 0.0,
            "baseline" if first else
            ("STALLED-nothing-evaluated" if d_eval == 0 else "flowing"),
        )

        # --- what is doing the rejecting --------------------------------
        mix = self.store.gate_firing_stats()
        total_rejects = sum(g["reject"] for g in mix) or 1
        top = [g for g in mix if g["reject"]][:5]
        if top:
            log.info(
                "REPORT.rejects    %s",
                "  ".join(
                    "{}={:.0f}%".format(g["gate"], g["reject"] / total_rejects * 100)
                    for g in top
                ),
            )

        # --- rpc budget --------------------------------------------------
        rpc_hr = d_rpc * per_hour
        monthly = rpc_hr * 24 * 30
        budget = float(self.cfg.rpc.monthly_credit_budget or 0)
        pct = (monthly / budget * 100.0) if budget else 0.0
        verdict = "OK" if pct < 80 else ("TIGHT" if pct < 100 else "OVER-BUDGET")
        log.info(
            "REPORT.budget     rpc=%d(%+d) %.0f/hr projected=%.0fk/month "
            "of %.0fk (%.0f%%) %s",
            rpc, d_rpc, rpc_hr, monthly / 1000.0, budget / 1000.0, pct, verdict,
        )
        if pct >= 100:
            log.error(
                "REPORT.budget     projected RPC spend is %.0f%% of the monthly "
                "allowance. Raise listener.poll_min_liquidity_usd (now $%.0f) or "
                "the provider will start refusing reads - which this bot then "
                "records as tokens being bad.",
                pct, self.cfg.listener.poll_min_liquidity_usd,
            )

        # --- money -------------------------------------------------------
        if self.risk and self.positions:
            log.info(
                "REPORT.positions  open=%d/%d bankroll=$%.2f trades=%d sol=$%.2f",
                self.positions.open_count,
                self.cfg.capital.max_concurrent_positions,
                self.risk.bankroll_usd(), trades, self.sol_price_usd,
            )

        # --- learning ----------------------------------------------------
        t = self.store.tracking_stats()
        log.info(
            "REPORT.outcomes   tracked=%d(%+d) complete=%d samples=%d",
            t["tracked"], delta("tracked", t["tracked"]),
            t["complete"], t["observations"],
        )

        self._last_report = {
            "launches": launches, "evaluated": evaluated, "passed": passed,
            "rpc": rpc, "tracked": t["tracked"],
            "seen": self.discovery.stats.seen if self.discovery else 0,
            "kept": self.discovery.stats.new if self.discovery else 0,
        }
        self._last_report_at = now

    async def _run_heartbeat(self) -> None:
        """Publish counters often, report and re-price SOL rarely."""
        tick = 0
        while not self._stop.is_set():
            try:
                await asyncio.sleep(15)
                tick += 1
                self._publish_runtime()
                if tick % 20:  # everything below runs every ~5 minutes
                    continue
                await self._refresh_sol_price()
                self._report()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - telemetry never stops trading
                log.debug("report failed: %s", exc)

    async def _refresh_sol_price(self) -> None:
        price = await self.jup.sol_price_usd()
        if price and price > 0:
            self.sol_price_usd = price
            self.friction.update_sol_price(price)
            self.snapshots.sol_price_usd = price

    async def _run_tracker(self) -> None:
        """Re-price tokens we judged, at fixed checkpoints after the decision.

        Best-effort by design: this builds the training set and answers "were
        the gates too strict?", but losing a sample costs one row while
        blocking the evaluator costs trades. It therefore runs as its own task
        and swallows everything.
        """
        interval = self.cfg.outcomes.tick_interval_s
        batch = self.cfg.outcomes.batch_size
        while not self._stop.is_set():
            try:
                await asyncio.sleep(interval)
                if self.tracker:
                    await self.tracker.tick(limit=batch)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                log.debug("outcome tracker tick failed: %s", exc)
