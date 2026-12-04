"""Outcome tracking: what happened to a token AFTER we judged it.

A snapshot records what a token looked like at the moment of evaluation. That
is the feature vector. It is only half a training example - the other half is
the label, and until now nothing recorded it: a rejected token was dropped and
never looked at again.

So the question that decides whether the gates are calibrated at all -

    of the tokens we rejected, how many went on to double?

- was unanswerable. This module answers it, by re-pricing every token we
formed an opinion about at fixed checkpoints after the decision.

Two payoffs, in order of how soon they arrive:

  1. Immediately: an empirical read on gate calibration. "Too strict" stops
     being a feeling and becomes a number.
  2. Later: a labelled dataset. Snapshot features joined to realised outcomes
     is exactly what a model would train on, and it cannot be reconstructed
     after the fact - if we do not record it now, that history is gone.

Deliberately best-effort. Tracking must never delay or fail an evaluation;
losing an observation costs one row, while blocking the evaluator costs
trades.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from .jupiter import JupiterClient
from .store import Store

log = logging.getLogger(__name__)


@dataclass
class OutcomeSummary:
    """What became of one token after we judged it."""

    mint: str
    verdict: str
    reject_gate: Optional[str]
    reference_price_usd: float
    observations: int
    max_gain_pct: float
    min_gain_pct: float
    final_gain_pct: float
    time_to_peak_s: Optional[float]
    rugged: bool           # route disappeared - could not have exited
    complete: bool         # every checkpoint taken

    @property
    def doubled(self) -> bool:
        return self.max_gain_pct >= 100.0

    def hit(self, target_pct: float) -> bool:
        return self.max_gain_pct >= target_pct


class OutcomeTracker:
    """Schedules and takes the follow-up price samples."""

    def __init__(self, store: Store, jup: JupiterClient, checkpoints_s: List[float]):
        self.store = store
        self.jup = jup
        self.checkpoints = sorted(checkpoints_s)
        self.sampled = 0
        self.failed = 0

    def track(
        self,
        mint: str,
        verdict: str,
        reject_gate: Optional[str],
        reference_price_usd: float,
        decimals: int,
        eval_at: float,
    ) -> bool:
        """Begin following a token we just judged.

        Only worth doing for tokens that had a real price: one rejected for a
        live mint authority is permanently dead, and re-pricing it would spend
        quotes to learn nothing.
        """
        if reference_price_usd <= 0 or not self.checkpoints:
            return False
        return self.store.start_tracking(
            mint=mint,
            verdict=verdict,
            reject_gate=reject_gate,
            reference_price_usd=reference_price_usd,
            decimals=decimals,
            eval_at=eval_at,
            next_at=eval_at + self.checkpoints[0],
        )

    async def tick(self, limit: int = 20) -> int:
        """Take whichever samples are due. Returns how many were recorded."""
        due = self.store.due_observations(limit=limit)
        taken = 0
        for row in due:
            try:
                await self._observe(row)
                taken += 1
            except Exception as exc:  # noqa: BLE001 - never let tracking break the run
                self.failed += 1
                log.debug("outcome sample failed for %s: %s", row["mint"][:8], exc)
                self.store.advance_tracking(row["mint"], self.checkpoints)
        return taken

    async def _observe(self, row: Dict[str, Any]) -> None:
        mint = row["mint"]
        decimals = int(row["decimals"] or 6)
        ref = float(row["reference_price_usd"])

        price = await self.jup.token_price_usd(mint, decimals)
        alive = price is not None and price > 0
        gain = ((price / ref - 1.0) * 100.0) if (alive and ref > 0) else -100.0

        self.store.record_observation(
            mint=mint,
            observed_at=time.time(),
            since_eval_s=time.time() - float(row["eval_at"]),
            price_usd=price,
            gain_pct=gain,
            route_alive=alive,
        )
        self.sampled += 1
        self.store.advance_tracking(mint, self.checkpoints)


# --------------------------------------------------------------------------
# Reading the record back
# --------------------------------------------------------------------------
def summarise(store: Store) -> List[OutcomeSummary]:
    rows = store.outcome_rows()
    out: List[OutcomeSummary] = []
    for r in rows:
        obs = r["observations"] or []
        if not obs:
            continue
        gains = [o["gain_pct"] for o in obs if o["gain_pct"] is not None]
        if not gains:
            continue
        peak = max(gains)
        peak_obs = next((o for o in obs if o["gain_pct"] == peak), None)
        out.append(
            OutcomeSummary(
                mint=r["mint"],
                verdict=r["verdict"],
                reject_gate=r["reject_gate"],
                reference_price_usd=r["reference_price_usd"],
                observations=len(obs),
                max_gain_pct=peak,
                min_gain_pct=min(gains),
                final_gain_pct=gains[-1],
                time_to_peak_s=(peak_obs or {}).get("since_eval_s"),
                rugged=any(not o["route_alive"] for o in obs),
                complete=bool(r["done"]),
            )
        )
    return out


def calibration_report(
    store: Store, targets: Optional[List[float]] = None
) -> Dict[str, Any]:
    """The question the gates could not previously answer.

    Splits tracked tokens by what the rule set said, then measures what they
    actually did. A gate that rejects tokens which routinely double is a gate
    costing money; one that rejects tokens which routinely die is earning its
    place. Both were invisible before.
    """
    targets = targets or [25.0, 50.0, 100.0, 200.0]
    summaries = summarise(store)

    def bucket(items: List[OutcomeSummary]) -> Dict[str, Any]:
        n = len(items)
        if not n:
            return {"n": 0}
        return {
            "n": n,
            "rugged_pct": sum(1 for s in items if s.rugged) / n * 100.0,
            "median_peak_pct": sorted(s.max_gain_pct for s in items)[n // 2],
            "mean_peak_pct": sum(s.max_gain_pct for s in items) / n,
            "hit_rates": {
                "+{:.0f}%".format(t): sum(1 for s in items if s.hit(t)) / n * 100.0
                for t in targets
            },
        }

    passed = [s for s in summaries if s.verdict == "pass"]
    rejected = [s for s in summaries if s.verdict != "pass"]

    by_gate: Dict[str, Any] = {}
    for s in rejected:
        gate = s.reject_gate or "unknown"
        by_gate.setdefault(gate, []).append(s)

    return {
        "tracked": len(summaries),
        "passed": bucket(passed),
        "rejected": bucket(rejected),
        "by_reject_gate": {
            g: bucket(items)
            for g, items in sorted(by_gate.items(), key=lambda kv: -len(kv[1]))
        },
        "targets": targets,
    }


# --------------------------------------------------------------------------
# The training set
# --------------------------------------------------------------------------
FEATURE_COLUMNS = [
    "mint", "venue", "eval_at", "age_s", "verdict", "reject_gate", "size_mult",
    # --- snapshot features (the X) ---
    "is_token_2022", "decimals", "supply", "mint_authority_live",
    "freeze_authority_live", "extension_count", "transfer_fee_bps",
    "price_usd", "liquidity_usd", "exit_impact_bps", "round_trip_pct",
    "holders_available", "top1_share_pct", "top10_share_pct", "holder_count",
    "bundle_analysed", "bundle_bought_pct", "bundle_held_pct",
    "deployer_known", "deployer_age_h", "deployer_prior_txs",
    "stages_completed", "error_count",
    # --- realised outcome (the y) ---
    "observations", "max_gain_pct", "min_gain_pct", "final_gain_pct",
    "time_to_peak_s", "rugged", "complete",
]


def build_dataset(store: Store) -> List[Dict[str, Any]]:
    """One row per evaluated token: snapshot features joined to the outcome.

    This is the shape a model trains on. Note the ordering column `eval_at`:
    any evaluation of this data must be walk-forward (train on early rows,
    test on later ones). A random train/test split leaks the future into
    training and will show a model that backtests beautifully and loses money.
    """
    outcomes = {s.mint: s for s in summarise(store)}
    rows: List[Dict[str, Any]] = []

    for snap, meta in store.snapshots_with_verdicts():
        mint = snap.get("mint")
        o = outcomes.get(mint)
        if not o:
            continue  # no label yet - not a training example

        mf = snap.get("mint_facts") or {}
        mk = snap.get("market") or {}
        ho = snap.get("holders") or {}
        bu = snap.get("bundle") or {}
        de = snap.get("deployer") or {}

        rows.append({
            "mint": mint,
            "venue": snap.get("venue"),
            "eval_at": meta["evaluated_at"],
            "age_s": snap.get("age_s"),
            "verdict": meta["verdict"],
            "reject_gate": meta.get("reject_gate"),
            "size_mult": meta.get("size_mult"),

            "is_token_2022": int(str(mf.get("program", "")).startswith("TokenzQd")),
            "decimals": mf.get("decimals"),
            "supply": mf.get("supply"),
            "mint_authority_live": int(bool(mf.get("mint_authority"))),
            "freeze_authority_live": int(bool(mf.get("freeze_authority"))),
            "extension_count": len(mf.get("extensions") or []),
            "transfer_fee_bps": mf.get("transfer_fee_bps"),

            "price_usd": mk.get("price_usd"),
            "liquidity_usd": mk.get("liquidity_usd"),
            "exit_impact_bps": mk.get("exit_price_impact_bps"),
            "round_trip_pct": mk.get("round_trip_return_pct"),

            "holders_available": int(bool(ho.get("available"))),
            "top1_share_pct": ho.get("top1_share_pct"),
            "top10_share_pct": ho.get("top10_share_pct"),
            "holder_count": ho.get("holder_count"),

            "bundle_analysed": int(bool(bu.get("analysed"))),
            "bundle_bought_pct": bu.get("bundle_bought_pct"),
            "bundle_held_pct": bu.get("bundle_still_held_pct"),

            "deployer_known": int(bool(de.get("address"))),
            "deployer_age_h": de.get("funded_within_h"),
            "deployer_prior_txs": de.get("prior_launches"),

            "stages_completed": snap.get("stages_completed"),
            "error_count": len(snap.get("errors") or []),

            "observations": o.observations,
            "max_gain_pct": o.max_gain_pct,
            "min_gain_pct": o.min_gain_pct,
            "final_gain_pct": o.final_gain_pct,
            "time_to_peak_s": o.time_to_peak_s,
            "rugged": int(o.rugged),
            "complete": int(o.complete),
        })

    rows.sort(key=lambda r: r["eval_at"] or 0)
    return rows


def dataset_csv(store: Store) -> str:
    import csv
    import io

    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=FEATURE_COLUMNS, extrasaction="ignore")
    writer.writeheader()
    for row in build_dataset(store):
        writer.writerow(row)
    return buf.getvalue()
