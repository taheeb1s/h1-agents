"""Market data (read-only), the paper broker and the live broker."""
import time
import settings as S
from agents import now_ms, round_px


class Market:
    def __init__(self, info):
        self._info = info

    def contexts(self):
        meta, ctxs = self._info.meta_and_asset_ctxs()
        return {u["name"]: dict(decimals=u["szDecimals"], funding=float(c["funding"]), mark=float(c["markPx"]))
                for u, c in zip(meta["universe"], ctxs) if u["name"] in S.COINS}

    def mark(self, coin):
        return self.contexts()[coin]["mark"]

    def candles(self, coin):
        end = now_ms()
        rows = self._info.candles_snapshot(coin, "15m", end - 60 * 900_000, end)
        return [{k: float(r[k]) for k in "hlc"} for r in rows if r["T"] < end]  # finished candles only

    def book(self, coin):
        b = self._info.l2_snapshot(coin)
        if abs(now_ms() - b["time"]) > 10_000:
            raise RuntimeError("order book is stale, or this computer's clock is wrong")
        bids, asks = [[(float(x["px"]), float(x["sz"])) for x in side] for side in b["levels"]]
        if not bids or not asks:
            raise RuntimeError("order book is empty")
        return dict(bids=bids, asks=asks)


class PaperBroker:
    """Real prices, pretend money. Ignores funding. The stop only works while running."""
    grace = 0

    def __init__(self, market, state, save, balance):
        self.market, self.save = market, save
        self.p = state.setdefault("paper", dict(cash=balance, pos=None, last=0.0))

    def equity(self): return self.p["cash"]
    def position(self): return self.p["pos"]
    def busy(self): return None

    def _fill(self, coin, buy, size, limit=None):
        left, cost, last = size, 0.0, None
        for px, sz in self.market.book(coin)["asks" if buy else "bids"]:
            if limit and (px > limit if buy else px < limit):
                break
            take = min(left, sz); cost += take * px; left -= take; last = px
            if left <= 1e-12: break
        if left > 1e-12 and not limit and last:      # deeper than the visible book
            cost += left * last * (1.005 if buy else 0.995); left = 0
        done = size - left
        return done, cost / done if done else 0

    def open_with_stop(self, plan):
        size, px = self._fill(plan["coin"], plan["long"], plan["size"], plan["limit"])
        if not size: return None
        fee = size * px * S.TAKER_FEE
        self.p.update(cash=self.p["cash"] - fee, last=-fee,
                      pos=dict(coin=plan["coin"], size=size if plan["long"] else -size, entry=px))
        self.save()
        return self.p["pos"]

    def ensure_stop(self, pos, stop): return True

    def close(self, coin):
        pos = self.p["pos"]
        _, px = self._fill(coin, pos["size"] < 0, abs(pos["size"]))
        pnl = (px - pos["entry"]) * pos["size"] - abs(pos["size"]) * px * S.TAKER_FEE
        self.p.update(cash=self.p["cash"] + pnl, last=self.p["last"] + pnl, pos=None)
        self.save()

    def result(self, plan): return self.p["last"]
    def clean(self, coin): pass


class LiveBroker:
    grace = 4

    def __init__(self, info, ex, account):
        self.info, self.ex, self.account = info, ex, account

    # --- reading. Errors are raised, never read as "no position".
    def _state(self):
        s = self.info.user_state(self.account)
        if "assetPositions" not in s: raise RuntimeError(f"bad account reply: {s}")
        return s

    def positions(self):
        return [dict(coin=p["position"]["coin"], size=float(p["position"]["szi"]),
                     entry=float(p["position"]["entryPx"]))
                for p in self._state()["assetPositions"] if float(p["position"]["szi"])]

    def position(self):
        ps = self.positions()
        if len(ps) > 1: raise RuntimeError("more than one position on this account; close the extra one yourself")
        return ps[0] if ps else None

    def equity(self):
        perp = float(self._state()["marginSummary"]["accountValue"])
        if self.info.query_user_abstraction_state(self.account) in ("unifiedAccount", "portfolioMargin") or not perp:
            for b in self.info.spot_user_state(self.account)["balances"]:
                if b["coin"] == "USDC": return float(b["total"]) - float(b.get("hold", 0))
        return perp

    def busy(self):
        if self.positions(): return "a position is already open on this account"
        if self.info.frontend_open_orders(self.account): return "there are other open orders on this account"

    # --- opening
    def _stop_order(self, coin, long, size, stop):
        d = self.info.asset_to_sz_decimals[self.info.name_to_asset(coin)]
        worst = round_px(stop * (0.9 if long else 1.1), d)
        return dict(coin=coin, is_buy=not long, sz=size, limit_px=worst, reduce_only=True,
                    order_type={"trigger": {"isMarket": True, "triggerPx": stop, "tpsl": "sl"}})

    def open_with_stop(self, plan):
        coin, long = plan["coin"], plan["long"]
        r = self.ex.update_leverage(S.LEVERAGE, coin, is_cross=False)
        if r.get("status") != "ok": raise RuntimeError(f"leverage not set: {r}")
        entry = dict(coin=coin, is_buy=long, sz=plan["size"], limit_px=plan["limit"],
                     reduce_only=False, order_type={"limit": {"tif": "Ioc"}})
        deadline = now_ms() + 8_000                 # exchange refuses it after this
        self.ex.set_expires_after(deadline)
        try:
            reply = self.ex.bulk_orders([entry, self._stop_order(coin, long, plan["size"], plan["stop"])],
                                        grouping="normalTpsl")
        except Exception as e:                      # may still have landed: find out
            reply = {"unknown": str(e)}
        finally:
            self.ex.set_expires_after(None)
        refused = self._error(reply)
        filled = "filled" in str(reply)
        while True:
            try:
                pos = self.position()
                if pos: return pos
                if refused and not filled: return None
            except Exception:
                pass
            if now_ms() > deadline + 4_000:
                return None                         # main loop keeps checking as well
            time.sleep(1)

    @staticmethod
    def _error(reply):
        if "unknown" in reply: return None
        if reply.get("status") != "ok": return str(reply)
        first = reply["response"]["data"]["statuses"][0]
        return first.get("error") if isinstance(first, dict) else None

    # --- protecting and closing. Never use schedule_cancel here: it would cancel the stop.
    def _has_stop(self, pos, stop):
        long = pos["size"] > 0
        for o in self.info.frontend_open_orders(self.account):
            if (o["coin"] == pos["coin"] and o.get("isTrigger") and o.get("reduceOnly")
                    and str(o.get("orderType", "")).startswith("Stop") and o["side"] == ("A" if long else "B")
                    and (o.get("isPositionTpsl") or float(o["sz"]) >= abs(pos["size"]) - 1e-9)):
                t = float(o["triggerPx"])
                if t >= stop * 0.9999 if long else t <= stop * 1.0001: return True
        return False

    def ensure_stop(self, pos, stop):
        for attempt in range(3):
            try:
                if self._has_stop(pos, stop): return True
                if attempt:                         # first miss may only be a slow read
                    o = self._stop_order(pos["coin"], pos["size"] > 0, abs(pos["size"]), stop)
                    self.ex.bulk_orders([o])
            except Exception as e:
                print("stop check failed, retrying:", e)
            time.sleep(1)
        if self._has_stop(pos, stop): return True
        return self.position() is None              # already closed by the stop: fine

    def close(self, coin):
        for slip in (0.01, 0.03, 0.08):
            try:
                if not any(p["coin"] == coin for p in self.positions()): return
                self.ex.market_close(coin, slippage=slip)
            except Exception as e:
                print("close failed, retrying:", e)
            time.sleep(1.5)
        if any(p["coin"] == coin for p in self.positions()):
            raise RuntimeError(f"COULD NOT CLOSE {coin}. Close it by hand in the Hyperliquid app now.")

    def result(self, plan):
        """Profit after fees and funding. If fills are missing, assume the full planned loss."""
        since = plan["opened"] - 2_000
        for _ in range(5):
            fills = [f for f in self.info.user_fills_by_time(self.account, since) if f["coin"] == plan["coin"]]
            net = sum(float(f["sz"]) * (1 if f["side"] == "B" else -1) for f in fills)
            if fills and abs(net) < 1e-9:
                fund = sum(float(x["delta"]["usdc"]) for x in self.info.user_funding_history(self.account, since)
                           if x["delta"].get("coin") == plan["coin"])
                return sum(float(f["closedPnl"]) - float(f["fee"]) for f in fills) + fund
            time.sleep(1.5)
        return -plan["risk"]

    def clean(self, coin):
        for o in self.info.frontend_open_orders(self.account):
            if o["coin"] == coin and o.get("isTrigger") and o.get("reduceOnly"):
                self.ex.cancel(coin, o["oid"])


def check_wallet(info, account, key_address):
    """Refuses anything but an API wallet approved by this account."""
    if key_address.lower() == account.lower():
        return "that is your MAIN wallet's key, which can withdraw. Use an API wallet key."
    r = info.user_role(key_address)
    if r.get("role") != "agent":
        return "that key is not an approved API wallet (expired, removed, or a normal wallet)."
    if r["data"]["user"].lower() != account.lower():
        return "that API wallet belongs to a different account."
    return None
