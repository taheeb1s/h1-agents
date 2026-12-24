"""Every number the agents use. Change them here, nowhere else."""
COINS = ["BTC", "ETH", "HYPE", "DOGE"]

# Money
RISK_PER_TRADE = 0.10     # share of your loss limit put at risk on one trade
LEVERAGE = 3              # isolated margin; also caps position size vs balance
MIN_ORDER_USD = 10.5      # Hyperliquid rejects orders under $10
TAKER_FEE = 0.00045       # base tier, charged on the way in and out
ENTRY_SLIP = 0.0015       # furthest the entry may fill from the best price
STOP_SLIP = 0.002         # allowance for the stop filling late

# Stop and exits
ATR_MULT = 1.5            # stop distance = this x average 15m candle range
MIN_STOP, MAX_STOP = 0.006, 0.04
TARGET_R = 2.0            # take profit at 2x the planned loss
MAX_HOLD_MIN = 8 * 60
COOLDOWN_MIN = 15         # wait after a trade closes

# What counts as a signal (scores run -1 to +1)
TREND_MIN, BOOK_MIN, FLOW_MIN = 0.3, 0.15, 0.15
FUNDING_VETO = -0.5
FUNDING_BASE = 0.0000125  # neutral hourly rate
FUNDING_EXTREME = 0.00005 # hourly rate that scores a full -1/+1
FLOW_WINDOW = 300         # seconds of trades
WALL_X = 4                # a wall is this many times the median level

SCAN_SECONDS, GUARD_SECONDS = 20, 3
