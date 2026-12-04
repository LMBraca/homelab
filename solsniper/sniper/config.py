"""Configuration loading and validation.

Config is read once at startup, validated eagerly, and passed down explicitly.
Nothing reads a global. A bad threshold should fail at boot with a clear
message, not silently at trade 300.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml


class ConfigError(Exception):
    """Raised when configuration is missing, malformed, or internally inconsistent."""


# --------------------------------------------------------------------------
# Sections
# --------------------------------------------------------------------------
@dataclass
class RpcConfig:
    http: str
    ws: str
    commitment: str = "confirmed"
    timeout_s: float = 20.0
    max_retries: int = 3
    backoff_base_s: float = 0.4
    min_interval_s: float = 0.15
    # Only used to project spend in the REPORT.budget log line and warn before
    # the provider starts refusing reads. Helius free tier is 1,000,000.
    monthly_credit_budget: int = 1000000


@dataclass
class JupiterConfig:
    base: str = "https://lite-api.jup.ag/swap/v1"
    timeout_s: float = 15.0
    min_interval_s: float = 1.1
    max_retries: int = 3


@dataclass
class ListenerConfig:
    # "poll" polls a new-pools index; "websocket" subscribes to program logs.
    source: str = "poll"
    watch: List[str] = field(default_factory=lambda: ["pumpfun"])
    max_queue: int = 5000
    reconnect_base_s: float = 1.0
    reconnect_max_s: float = 60.0
    rate_limit_max_s: float = 1800.0
    # -- polling source --
    poll_interval_s: float = 15.0
    poll_pages: int = 1
    poll_base: str = "https://api.geckoterminal.com/api/v2"
    poll_network: str = "solana"
    poll_max_age_s: float = 900.0
    poll_min_liquidity_usd: float = 3000.0


@dataclass
class MaturationConfig:
    min_age_s: int = 120
    max_age_s: int = 1800
    recheck_interval_s: int = 20
    recheck_gap_s: int = 240
    max_evaluations: int = 6


@dataclass
class CapitalConfig:
    starting_bankroll_usd: float = 100.0
    position_fraction: float = 0.09
    min_position_usd: float = 6.0
    max_position_usd: float = 25.0
    max_concurrent_positions: int = 3


@dataclass
class FrictionConfig:
    sol_price_usd: float = 104.0
    base_fee_lamports: int = 5000
    compute_unit_limit: int = 200_000
    priority_fee_micro_lamports: int = 100_000
    jito_tip_lamports: int = 0
    ata_rent_lamports: int = 2_039_280
    reclaim_ata_rent: bool = True
    terminal_fee_bps: int = 0
    amm_take_bps: int = 60
    assumed_slippage_bps_entry: int = 150
    assumed_slippage_bps_exit: int = 150
    paper_tx_failure_rate: float = 0.04


@dataclass
class AuthorityGates:
    require_mint_authority_revoked: bool = True
    require_freeze_authority_revoked: bool = True
    allowed_token2022_extensions: List[str] = field(default_factory=list)
    reject_nonzero_transfer_fee: bool = True
    reject_mutable_transfer_fee_authority: bool = True


@dataclass
class LiquidityGates:
    min_liquidity_usd: float = 15000.0
    max_exit_price_impact_bps: int = 300
    max_pool_share_bps: int = 50
    probe_size_usd: float = 2000.0


@dataclass
class HoneypotGates:
    require_round_trip_sim: bool = True
    min_round_trip_return_pct: float = 90.0


@dataclass
class DistributionGates:
    max_top1_share_pct: float = 15.0
    max_top10_share_pct: float = 35.0
    max_bundle_share_pct: float = 25.0
    min_holder_count: int = 50
    require_holder_data: bool = True
    enable_holder_count: bool = False
    enable_bundle_analysis: bool = False
    bundle_scan_max_sigs: int = 400


@dataclass
class DeployerGates:
    blocklist_path: str = "data/deployer_blocklist.txt"
    reject_if_blocklisted: bool = True
    size_down_if_funded_within_h: int = 24


@dataclass
class SoftGates:
    size_down_factor: float = 0.5
    max_flags_before_reject: int = 3


@dataclass
class GateConfig:
    authority: AuthorityGates = field(default_factory=AuthorityGates)
    liquidity: LiquidityGates = field(default_factory=LiquidityGates)
    honeypot: HoneypotGates = field(default_factory=HoneypotGates)
    distribution: DistributionGates = field(default_factory=DistributionGates)
    deployer: DeployerGates = field(default_factory=DeployerGates)
    soft: SoftGates = field(default_factory=SoftGates)


@dataclass
class LadderStep:
    at_multiple: float
    sell_fraction: float


@dataclass
class MomentumConfig:
    enabled: bool = True
    lookback_s: float = 45.0
    arm_profit_pct: float = 20.0
    max_giveback_pct: float = 45.0
    reversal_min_gain_pct: float = 12.0
    reversal_velocity_pct_per_min: float = -15.0
    stall_window_s: float = 300.0
    stall_band_pct: float = 4.0


@dataclass
class ExitConfig:
    ladder: List[LadderStep] = field(default_factory=list)
    trailing_stop_pct: float = 30.0
    hard_stop_pct: float = 35.0
    time_stop_s: int = 600
    time_stop_flat_band_pct: float = 5.0
    max_hold_s: int = 3600
    poll_interval_s: float = 3.0
    entry_slippage_bps: int = 1200
    exit_slippage_bps: int = 2500
    momentum: MomentumConfig = field(default_factory=MomentumConfig)


@dataclass
class RiskConfig:
    daily_loss_halt_pct: float = 25.0
    consecutive_loss_halt: int = 5
    max_drawdown_halt_pct: float = 50.0
    require_manual_halt_clear: bool = True


@dataclass
class OutcomeConfig:
    enabled: bool = True
    checkpoints_s: List[float] = field(
        default_factory=lambda: [300.0, 900.0, 1800.0, 3600.0]
    )
    tick_interval_s: float = 20.0
    batch_size: int = 20


@dataclass
class PhaseGateConfig:
    p1_min_launches: int = 1000
    p2_min_paper_trades: int = 500
    p3_min_live_trades: int = 100
    p3_max_divergence_pct: float = 30.0


@dataclass
class WebConfig:
    enabled: bool = True
    host: str = "0.0.0.0"
    port: int = 8801


@dataclass
class StorageConfig:
    db_path: str = "data/sniper.db"
    log_path: str = "logs/sniper.log"
    log_level: str = "INFO"


@dataclass
class Config:
    phase: str
    rpc: RpcConfig
    jupiter: JupiterConfig
    listener: ListenerConfig
    maturation: MaturationConfig
    capital: CapitalConfig
    friction: FrictionConfig
    gates: GateConfig
    exits: ExitConfig
    risk: RiskConfig
    phase_gates: PhaseGateConfig
    outcomes: OutcomeConfig
    web: WebConfig
    storage: StorageConfig
    root: Path

    # -- convenience ------------------------------------------------------
    def path(self, rel: str) -> Path:
        """Resolve a config-relative path against the project root."""
        p = Path(rel)
        return p if p.is_absolute() else (self.root / p)

    @property
    def is_live(self) -> bool:
        return self.phase == "live"


# --------------------------------------------------------------------------
# Loading
# --------------------------------------------------------------------------
def _sub(raw: Dict[str, Any], key: str) -> Dict[str, Any]:
    val = raw.get(key) or {}
    if not isinstance(val, dict):
        raise ConfigError("config section '{}' must be a mapping".format(key))
    return val


def _build(cls, data: Dict[str, Any], where: str):
    """Instantiate a dataclass from a dict, rejecting unknown keys.

    Silently ignoring a typo'd key is how a safety gate ends up disabled
    without anyone noticing, so unknown keys are a hard error.
    """
    known = {f.name for f in cls.__dataclass_fields__.values()}
    unknown = set(data) - known
    if unknown:
        raise ConfigError(
            "unknown key(s) in {}: {}".format(where, ", ".join(sorted(unknown)))
        )
    return cls(**data)


def load_config(path: Optional[str] = None, phase: Optional[str] = None) -> Config:
    root = Path(__file__).resolve().parent.parent
    cfg_path = Path(path) if path else (root / "config.yaml")
    if not cfg_path.exists():
        raise ConfigError("config file not found: {}".format(cfg_path))

    with cfg_path.open("r", encoding="utf-8") as fh:
        raw = yaml.safe_load(fh) or {}

    _load_dotenv(root / ".env")

    rpc_raw = _sub(raw, "rpc")
    rpc_raw["http"] = os.environ.get("SNIPER_RPC_HTTP") or rpc_raw.get("http")
    rpc_raw["ws"] = os.environ.get("SNIPER_RPC_WS") or rpc_raw.get("ws")
    if not rpc_raw.get("http") or not rpc_raw.get("ws"):
        raise ConfigError("rpc.http and rpc.ws must be set (config or .env)")

    gates_raw = _sub(raw, "gates")
    gates = GateConfig(
        authority=_build(AuthorityGates, _sub(gates_raw, "authority"), "gates.authority"),
        liquidity=_build(LiquidityGates, _sub(gates_raw, "liquidity"), "gates.liquidity"),
        honeypot=_build(HoneypotGates, _sub(gates_raw, "honeypot"), "gates.honeypot"),
        distribution=_build(
            DistributionGates, _sub(gates_raw, "distribution"), "gates.distribution"
        ),
        deployer=_build(DeployerGates, _sub(gates_raw, "deployer"), "gates.deployer"),
        soft=_build(SoftGates, _sub(gates_raw, "soft"), "gates.soft"),
    )

    exits_raw = dict(_sub(raw, "exits"))
    momentum_raw = exits_raw.pop("momentum", {}) or {}
    ladder_raw = exits_raw.pop("ladder", []) or []
    ladder = [
        _build(LadderStep, dict(step), "exits.ladder[{}]".format(i))
        for i, step in enumerate(ladder_raw)
    ]
    exits = _build(ExitConfig, exits_raw, "exits")
    exits.ladder = ladder
    exits.momentum = _build(MomentumConfig, momentum_raw, "exits.momentum")

    cfg = Config(
        phase=phase or raw.get("phase", "listen"),
        rpc=_build(RpcConfig, rpc_raw, "rpc"),
        jupiter=_build(JupiterConfig, _sub(raw, "jupiter"), "jupiter"),
        listener=_build(ListenerConfig, _sub(raw, "listener"), "listener"),
        maturation=_build(MaturationConfig, _sub(raw, "maturation"), "maturation"),
        capital=_build(CapitalConfig, _sub(raw, "capital"), "capital"),
        friction=_build(FrictionConfig, _sub(raw, "friction"), "friction"),
        gates=gates,
        exits=exits,
        risk=_build(RiskConfig, _sub(raw, "risk"), "risk"),
        phase_gates=_build(PhaseGateConfig, _sub(raw, "phase_gates"), "phase_gates"),
        outcomes=_build(OutcomeConfig, _sub(raw, "outcomes"), "outcomes"),
        web=_build(WebConfig, _sub(raw, "web"), "web"),
        storage=_build(StorageConfig, _sub(raw, "storage"), "storage"),
        root=root,
    )
    _validate(cfg)
    return cfg


def _load_dotenv(path: Path) -> None:
    """Minimal .env reader. Real environment variables always win."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = val


def _validate(cfg: Config) -> None:
    errs: List[str] = []

    if cfg.phase not in ("listen", "paper", "live"):
        errs.append("phase must be one of listen|paper|live, got {!r}".format(cfg.phase))

    cap = cfg.capital
    if not 0 < cap.position_fraction <= 0.5:
        errs.append("capital.position_fraction must be in (0, 0.5]")
    if cap.min_position_usd > cap.max_position_usd:
        errs.append("capital.min_position_usd exceeds max_position_usd")
    if cap.max_concurrent_positions < 1:
        errs.append("capital.max_concurrent_positions must be >= 1")
    # Sizing must not be able to commit more than the bankroll.
    if cap.position_fraction * cap.max_concurrent_positions > 1.0:
        errs.append(
            "capital: position_fraction x max_concurrent_positions = {:.2f} > 1.0; "
            "sizing could commit more than the bankroll".format(
                cap.position_fraction * cap.max_concurrent_positions
            )
        )

    mat = cfg.maturation
    if mat.min_age_s >= mat.max_age_s:
        errs.append("maturation.min_age_s must be < max_age_s")

    ex = cfg.exits
    if not 0 < ex.hard_stop_pct < 100:
        errs.append("exits.hard_stop_pct must be in (0, 100)")
    if not 0 < ex.trailing_stop_pct < 100:
        errs.append("exits.trailing_stop_pct must be in (0, 100)")
    total_ladder = sum(s.sell_fraction for s in ex.ladder)
    if total_ladder > 1.0 + 1e-9:
        errs.append(
            "exits.ladder sell_fractions sum to {:.2f}, cannot exceed 1.0".format(
                total_ladder
            )
        )
    for i, step in enumerate(ex.ladder):
        if step.at_multiple <= 1.0:
            errs.append("exits.ladder[{}].at_multiple must be > 1.0".format(i))
        if not 0 < step.sell_fraction <= 1.0:
            errs.append("exits.ladder[{}].sell_fraction must be in (0, 1]".format(i))
    if ex.entry_slippage_bps >= ex.exit_slippage_bps:
        errs.append(
            "exits: entry_slippage_bps should be well below exit_slippage_bps - "
            "never overpay to get in, always pay to get out"
        )

    fr = cfg.friction
    if fr.sol_price_usd <= 0:
        errs.append("friction.sol_price_usd must be positive")
    if not 0 <= fr.paper_tx_failure_rate < 1:
        errs.append("friction.paper_tx_failure_rate must be in [0, 1)")

    g = cfg.gates
    if not 0 < g.distribution.max_top1_share_pct <= 100:
        errs.append("gates.distribution.max_top1_share_pct must be in (0, 100]")
    if g.distribution.max_top1_share_pct > g.distribution.max_top10_share_pct:
        errs.append(
            "gates.distribution: max_top1_share_pct exceeds max_top10_share_pct, "
            "which makes the top-10 gate unreachable"
        )
    if g.authority.allowed_token2022_extensions is None:
        errs.append("gates.authority.allowed_token2022_extensions must be a list")

    from .constants import VENUES

    unknown_venues = set(cfg.listener.watch) - set(VENUES)
    if unknown_venues:
        errs.append(
            "listener.watch has unknown venue(s): {} (known: {})".format(
                ", ".join(sorted(unknown_venues)), ", ".join(sorted(VENUES))
            )
        )

    if errs:
        raise ConfigError("invalid configuration:\n  - " + "\n  - ".join(errs))
