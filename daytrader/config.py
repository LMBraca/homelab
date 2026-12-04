"""
Central configuration for the one-candle day-trading paper bot.

Everything tunable lives here so the strategy stays faithful to the video while
position sizing, the scan universe, and infra knobs can be adjusted in one place.
"""
import os
from zoneinfo import ZoneInfo

# ---------------------------------------------------------------------------
# Market / time
# ---------------------------------------------------------------------------
# ALL market logic is computed in US/Eastern regardless of the host/container
# timezone (the homelab runs America/Los_Angeles). Never use local time here.
ET = ZoneInfo("America/New_York")

MARKET_OPEN = (9, 30)    # 09:30 ET regular session open
MARKET_CLOSE = (16, 0)   # 16:00 ET regular session close
# The first 5-minute candle of the day: 09:30:00 -> 09:34:59 ET.
OPENING_RANGE_MINUTES = 5
# Stop trying to open a new trade after this time (ET); still manage open ones.
NO_NEW_TRADES_AFTER = (15, 30)
# Force-close any open position at this time (ET) so nothing carries overnight.
FLATTEN_AT = (15, 55)

# US market holidays we skip (2026). Half-days are treated as normal days.
HOLIDAYS_2026 = {
    "2026-01-01", "2026-01-19", "2026-02-16", "2026-04-03",
    "2026-05-25", "2026-06-19", "2026-07-03", "2026-09-07",
    "2026-11-26", "2026-12-25",
}

# ---------------------------------------------------------------------------
# Strategy parameters
# ---------------------------------------------------------------------------
# PRODUCTION strategy is now VWAP-reclaim — the one signal that showed a real,
# twice-validated directional edge (see EXPERIMENTS.md). The "one candle" method
# was retired after testing proved it had zero edge (win% = breakeven at every
# R:R). Its constants stay below only so the research/ tooling still imports.
RISK_REWARD = 3.0        # (legacy one-candle research only)
TICK = 0.01              # (legacy one-candle research only)

# VWAP-reclaim (live): enter when price closes back across the intraday VWAP;
# stop a wide multiple of ATR away (cuts cost drag); fixed R:R target.
VWAP_ATR_LEN = 15            # ATR lookback (bars) for stop sizing
VWAP_STOP_ATR_MULT = 4.0     # stop distance = 4 x ATR
VWAP_RR = 2.5                # reward:risk target
VWAP_MIN_RISK_PCT = 0.10     # skip setups whose stop is < 0.10% of price (untradeable)
VWAP_SIGNAL_START = (9, 40)  # ignore the first 10 min (VWAP is noisy at the open)

# ---------------------------------------------------------------------------
# First-candle system (forward-test CANDIDATE, not validated): 15-min opening
# range -> volume-profile value area (70% of OR volume) -> first COMPLETE
# 5-minute candle that closes past the value area -> breakout trade at 2:1.
# Transcript gaps resolved here (documented in strategy_firstcandle.py):
# the stop goes at the OPPOSITE value-area edge (the natural invalidation).
# NOTE: this is the ORB family that failed OOS twice (EXPERIMENTS.md Batch 6);
# it runs as a parallel paper account to settle the question forward.
# ---------------------------------------------------------------------------
FC_OR_MINUTES = 15           # opening range = first 15 minutes (09:30-09:44)
FC_VA_PCT = 0.70             # value area = price band holding 70% of OR volume
FC_PROFILE_BINS = 30         # price bins for the OR volume profile
FC_CONFIRM_MINUTES = 5       # breakout = a 5-minute candle CLOSE past VAH/VAL
FC_RR = 2.0                  # fixed 2:1 reward:risk (per the transcript)
FC_MIN_RISK_PCT = 0.10       # same untradeable-stop guard as VWAP

# ---------------------------------------------------------------------------
# Fundamentals screen (forward-test CANDIDATE): the 5-point "30-second" value
# checklist. It is a SCREEN, not an entry signal, so it participates only as a
# daily watchlist filter for the *_fund variants. Metrics come from Yahoo
# quoteSummary once per day; a missing metric counts as a FAIL (the checklist
# is a chain of gates: can't verify => stop). Approximations, documented in
# fundamentals.py: "revenue growing 10%/yr" -> yoy revenueGrowth; "ROE 5-yr
# avg > 5%" -> current ROE (Yahoo serves no free 5-yr history).
# ---------------------------------------------------------------------------
FUND_REV_GROWTH_MIN = 0.10   # revenue growth > 10 % / yr
FUND_PE_MAX = 25.0           # trailing P/E under 25
FUND_PEG_MAX = 2.0           # PEG below 2
FUND_ROE_MIN = 0.05          # return on equity above 5 %
FUND_QUICK_MIN = 1.5         # quick ratio above 1.5

# ---------------------------------------------------------------------------
# Parallel paper accounts ("variants") — each runs its own $100 account with
# the same one-trade-per-day rule, against the same fetched candles:
#   signals   which entry engines may fire (first valid entry of the day wins)
#   screened  True -> the watchlist is first filtered by the fundamentals screen
# The fundamentals checklist has no entry logic, so there is no fund-only
# variant. Existing DB history migrates to the 'vwap' variant untouched.
# ---------------------------------------------------------------------------
VARIANTS = {
    "vwap":         {"signals": ("vwap",),      "screened": False, "label": "VWAP-reclaim"},
    "fc":           {"signals": ("fc",),        "screened": False, "label": "First-candle"},
    "vwap_fc":      {"signals": ("vwap", "fc"), "screened": False, "label": "VWAP + First-candle"},
    "vwap_fund":    {"signals": ("vwap",),      "screened": True,  "label": "VWAP + Fundamentals"},
    "fc_fund":      {"signals": ("fc",),        "screened": True,  "label": "First-candle + Fundamentals"},
    "vwap_fc_fund": {"signals": ("vwap", "fc"), "screened": True,  "label": "All three"},
}

# ---------------------------------------------------------------------------
# Money / position sizing (paper account)
# ---------------------------------------------------------------------------
STARTING_CASH = 100.00
# Risk a fixed fraction of the account per trade, so each loss = -RISK_PCT and
# each win = +RISK_PCT*VWAP_RR. 3% is near the Kelly fraction (~3-5%) implied by
# the validated edge — small enough to survive losing streaks, unlike the earlier
# 20% which the simulation showed compounds to ruin. Set 0 to deploy full notional.
RISK_PCT = 0.03          # risk 3% of the account per trade

# ---------------------------------------------------------------------------
# Pre-market scanner — universe of liquid, day-trade-friendly names.
# Each morning we score these on the prior session and pick the single best
# candidate for this strategy (high liquidity + healthy volatility).
# ---------------------------------------------------------------------------
UNIVERSE = [
    "SPY", "QQQ", "IWM",                       # index ETFs (clean opening ranges)
    "AAPL", "MSFT", "NVDA", "AMD", "TSLA",     # mega-cap / high volume
    "META", "AMZN", "GOOGL", "NFLX", "AVGO",
    "COIN", "PLTR", "SMCI", "MARA", "RIOT",    # high-beta movers
    "MU", "INTC", "BABA", "UBER", "DIS", "BA",
]
# (legacy scanner config — research only)
FIXED_SYMBOL = os.environ.get("DAYTRADER_SYMBOL", "").strip().upper() or None
MIN_AVG_DOLLAR_VOLUME = 50_000_000

# ---------------------------------------------------------------------------
# Live watchlist for VWAP-reclaim. Testing showed the edge lives in the BROAD,
# liquid-but-not-mega-cap S&P 500 names (mega-caps had no edge). Each session the
# engine watches all of these and trades the FIRST valid VWAP-reclaim of the day.
# A single env override (DAYTRADER_SYMBOL) pins one symbol for focused testing.
# ---------------------------------------------------------------------------
WATCHLIST = [
    "AMD", "MU", "INTC", "MRVL", "AMAT", "LRCX", "NXPI", "QCOM", "ON", "MCHP",
    "BAC", "WFC", "C", "SCHW", "USB", "GS", "MS",
    "OXY", "DVN", "HAL", "SLB", "FCX",
    "F", "GM", "DAL", "UAL", "CCL", "MGM", "KMI",
    "PFE", "GILD", "WBD", "T", "UBER", "COIN", "PLTR",
]
if FIXED_SYMBOL:
    WATCHLIST = [FIXED_SYMBOL]

# ---------------------------------------------------------------------------
# Polling / infra
# ---------------------------------------------------------------------------
POLL_SECONDS = 30                    # how often to refresh 1m candles while live
SCAN_AT = (9, 0)                     # run the pre-market scan at 09:00 ET
HTTP_PORT = int(os.environ.get("DAYTRADER_PORT", "8800"))
DB_PATH = os.environ.get("DAYTRADER_DB", os.path.join(os.path.dirname(__file__), "data", "daytrader.db"))
