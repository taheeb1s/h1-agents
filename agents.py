"""The eight agents. Only Executor can open; only StopGuard can close."""
import json, math, statistics as st, threading, time
from collections import deque
import settings as S

clip = lambda x: max(-1.0, min(1.0, x))
now_ms = lambda: int(time.time() * 1000)


class Scanner:
    """1. Watches the coins. Holds a read-only market object, so it cannot trade."""
    def __init__(self, market):
        self.market, self.cache = market, {}

    def scan(self):
        ctx, out = self.market.contexts(), {}
        for c in S.COINS:
            when, candles = self.cache.get(c, (0, None))
            if time.time() - when > 60:
                candles = self.market.candles(c)
                self.cache[c] = (time.time(), candles)
            if len(candles) < 30:
                continue
            close = [x["c"] for x in candles]
            tr = [max(b["h"], a["c"]) - min(b["l"], a["c"]) for a, b in zip(candles, candles[1:])]
            atr = sum(tr[-14:]) / 14
            if atr <= 0:
                continue
            out[c] = {**ctx[c], "atr": atr, "trend": clip((ema(close, 8) - ema(close, 21)) / atr)}
        return out


def ema(xs, n):
    e, k = xs[0], 2 / (n + 1)
    for x in xs[1:]:
        e += k * (x - e)
    return e


class Funding:
    """2. Who is paying to stay in. Positive score favours longs."""
    def read(self, rate):
        payer = "longs pay shorts" if rate > 0 else "shorts pay longs" if rate < 0 else "nobody pays"
        score = clip(-(rate - S.FUNDING_BASE) / S.FUNDING_EXTREME)
        return score, f"{payer} {abs(rate) * 100:.4f}%/hour"


class Book:
    """3. Walls and imbalance, averaged over recent looks because walls can be pulled."""
    def __init__(self):
        self.hist = {c: deque(maxlen=5) for c in S.COINS}

    def read(self, coin, book):
        bids, asks = book["bids"], book["asks"]
        b, a = sum(p * s for p, s in bids), sum(p * s for p, s in asks)
        self.hist[coin].append((time.time(), (b - a) / (b + a)))
        recent = [v for t, v in self.hist[coin] if time.time() - t < 180]
        walls = []
        for name, side in (("bid", bids), ("ask", asks)):
            p, s = max(side, key=lambda x: x[1])
            if s >= S.WALL_X * st.median(x[1] for x in side):
                walls.append(f"{name} wall {s:g} @ {p:g}")
        score = sum(recent) / len(recent) if len(recent) >= 3 else 0.0
        return score, f"imbalance {score:+.2f}, {', '.join(walls) or 'no walls'}"


class Flow:
    """4. Real buying or selling: only trades that crossed the spread count."""
    def __init__(self):
        self.lock = threading.Lock()
        self.reset()

    def reset(self):
        with self.lock:
            self.trades = {c: {} for c in S.COINS}
            self.started = self.last = time.time()

    def on_trades(self, msg):
        with self.lock:
            self.last = time.time()
            for t in msg.get("data", []):
                if t["coin"] in self.trades:
                    sign = 1 if t["side"] == "B" else -1
                    self.trades[t["coin"]][t["tid"]] = (t["time"], sign, float(t["px"]), float(t["sz"]))

    def stale(self):
        return time.time() - self.last > 45

    def read(self, coin):
        cut = now_ms() - S.FLOW_WINDOW * 1000
        with self.lock:
            rows = {k: v for k, v in self.trades[coin].items() if v[0] >= cut}
            self.trades[coin] = rows
            warm = time.time() - self.started >= S.FLOW_WINDOW
        if not warm or len(rows) < 20:
            return 0.0, "not enough trades seen yet"
        rows = sorted(rows.values())
        net = sum(g * p * z for _, g, p, z in rows)
        total = sum(p * z for _, _, p, z in rows)
        score, move = net / total, rows[-1][2] / rows[0][2] - 1
        who = "buyers" if score > 0 else "sellers"
        if score * move <= 0:
            return 0.0, f"{who} pushing but price is not following"
        return score, f"{who} in control {score:+.2f}, ${total:,.0f} traded, price {move:+.2%}"


class Sizer:
    """5. Works backwards from the loss: size = money at risk / loss per coin."""
    def size(self, long, book, atr, decimals, equity, budget, remaining):
        best = book["asks"][0][0] if long else book["bids"][0][0]
        side = 1 if long else -1
        limit = round_px(best * (1 + side * S.ENTRY_SLIP), decimals)
        dist = min(max(S.ATR_MULT * atr / best, S.MIN_STOP), S.MAX_STOP)
        stop = round_px(best * (1 - side * dist), decimals)
        per_coin = abs(limit - stop) + limit * (2 * S.TAKER_FEE + S.STOP_SLIP)
        risk = min(budget * S.RISK_PER_TRADE, remaining)
        raw = min(risk / per_coin, equity * S.LEVERAGE * 0.9 / limit)
        q = 10 ** decimals
        size = math.floor(raw * q + 1e-9) / q       # always round down
        if size * best < S.MIN_ORDER_USD:
            return None, f"size would be ${size * best:.2f}, under the exchange minimum"
        return dict(size=size, limit=limit, stop=stop, risk=size * per_coin), "ok"


def round_px(px, decimals):
    """Hyperliquid perps: 5 significant figures, at most 6 - szDecimals decimals."""
    return round(float(f"{px:.5g}"), 6 - decimals)


class Executor:
    """6. The only agent that can open. Entry and stop go out in one signed request."""
    def __init__(self, open_with_stop):
        self._open = open_with_stop

    def enter(self, plan):
        long, stop = plan["long"], plan.get("stop")
        if not stop or (stop >= plan["limit"] if long else stop <= plan["limit"]):
            raise ValueError("refusing entry: no valid stop")
        return self._open(plan)


class StopGuard:
    """7. Cuts losers. If the stop cannot be confirmed, it closes the position."""
    def __init__(self, broker, market):
        self.broker, self.market = broker, market

    def watch(self, pos, plan):
        """Returns None while all is well, or the reason it closed the position."""
        long, coin = pos["size"] > 0, pos["coin"]
        try:
            safe = self.broker.ensure_stop(pos, plan["stop"])
        except Exception as e:
            safe, err = False, e
        if not safe:
            return self._close(coin, "stop could not be confirmed on the exchange")
        mark = self.market.mark(coin)
        if mark <= plan["stop"] if long else mark >= plan["stop"]:
            time.sleep(self.broker.grace)           # let the exchange stop fire first
            return self._close(coin, "price through stop, position still open")
        side = 1 if long else -1
        if (mark - pos["entry"]) * side * abs(pos["size"]) >= S.TARGET_R * plan["risk"]:
            return self._close(coin, f"hit {S.TARGET_R:g}x target")
        if now_ms() - plan["opened"] > S.MAX_HOLD_MIN * 60_000:
            return self._close(coin, "held too long")
        return None

    def _close(self, coin, why):
        self.broker.close(coin)
        return why


class Logger:
    """8. Writes the reason BEFORE the order. If it cannot write, there is no trade."""
    def __init__(self, path):
        self.path = path

    def write(self, event, text, **data):
        row = dict(time=time.strftime("%Y-%m-%d %H:%M:%S"), event=event, text=text, **data)
        with open(self.path, "a") as f:
            f.write(json.dumps(row) + "\n")
        print(f"{row['time']}  {event:<6} {text}", flush=True)
