"""Offline tests: the real SDK signs everything, a fake exchange answers. python test_bot.py"""
import json, os, random, tempfile, time, unittest
from unittest.mock import patch
from eth_account import Account
from hyperliquid.api import API
from hyperliquid.exchange import Exchange
from hyperliquid.info import Info
import agents, settings as S
from agents import *
from exchange import *
from run import Desk, ask_limit

MAIN, KEY = "0x" + "ab" * 20, "0x" + "11" * 32
AGENT = Account.from_key(KEY).address
PX = dict(BTC=90000.0, ETH=3000.0, HYPE=40.0, DOGE=0.2)
DEC = dict(BTC=5, ETH=4, HYPE=2, DOGE=0)


class Fake:
    def __init__(self, fill=1.0, child=True, stops=True, drop=None, role="agent"):
        self.__dict__.update(fill=fill, child=child, stops=stops, drop=drop, role=role)
        self.px, self.pos, self.orders, self.fills, self.sent = dict(PX), None, [], [], []

    def post(self, _api, url, p=None):
        return self.info(p) if url == "/info" else self.trade(p)

    def info(self, p):
        t = p["type"]
        uni = [dict(name=c, szDecimals=DEC[c], maxLeverage=10) for c in S.COINS]
        if t == "meta": return dict(universe=uni)
        if t == "spotMeta": return dict(universe=[], tokens=[])
        if t == "metaAndAssetCtxs":
            return [dict(universe=uni), [dict(funding="0.0000125", markPx=str(self.px[c])) for c in S.COINS]]
        if t == "allMids": return {c: str(v) for c, v in self.px.items()}
        if t == "l2Book":
            m = self.px[p["coin"]]
            side = lambda s, z: [dict(px=str(m * (1 + s * 0.0001 * i)), sz=str(z), n=1) for i in range(1, 21)]
            return dict(time=now_ms(), levels=[side(-1, 9000), side(1, 3000)])
        if t == "candleSnapshot":
            c, q = p["req"]["coin"], now_ms()
            return [dict(T=q - (50 - i) * 900000, h=PX[c] * (1 + .001 * (i - 49) + .002), l=PX[c] * (1 + .001 * (i - 49) - .002),
                         c=PX[c] * (1 + .001 * (i - 49))) for i in range(50)]
        if t == "clearinghouseState":
            ps = [dict(position=dict(coin=self.pos[0], szi=str(self.pos[1]), entryPx=str(self.pos[2])))] if self.pos else []
            return dict(assetPositions=ps, marginSummary=dict(accountValue="1000"))
        if t == "userAbstraction": return "disabled"
        if t == "frontendOpenOrders": return self.orders
        if t == "userFillsByTime": return self.fills
        if t == "userFunding": return []
        if t == "userRole": return dict(role=self.role, data=dict(user=MAIN))
        raise KeyError(t)

    def _exec(self, coin, signed, px):
        old, entry = (self.pos[1], self.pos[2]) if self.pos else (0, px)
        pnl = (px - entry) * -signed if old else 0
        self.fills.append(dict(coin=coin, side="B" if signed > 0 else "A", sz=str(abs(signed)), closedPnl=str(pnl), fee="0.01"))
        new = round(old + signed, 8)
        self.pos = (coin, new, entry) if new else None

    def trade(self, p):
        a = p["action"]; self.sent.append(a)
        if a["type"] == "updateLeverage": return dict(status="ok")
        if a["type"] == "cancel":
            self.orders = [o for o in self.orders if o["oid"] != a["cancels"][0]["o"]]; return dict(status="ok")
        if self.drop == "lost" and a["grouping"] == "normalTpsl": raise TimeoutError()
        out = []
        for o in a["orders"]:
            coin, sgn, sz = S.COINS[o["a"]], 1 if o["b"] else -1, float(o["s"])
            if "trigger" in o["t"]:
                if not self.stops or (a["grouping"] == "normalTpsl" and not self.child): out.append(dict(error="no")); continue
                self.orders.append(dict(coin=coin, isTrigger=True, reduceOnly=o["r"], orderType="Stop Market", side="B" if o["b"] else "A",
                                        sz=o["s"], triggerPx=o["t"]["trigger"]["triggerPx"], oid=len(self.sent)))
                out.append("waitingForTrigger")
            else:
                sz = sz if o["r"] else round(sz * self.fill, DEC[coin])
                if sz: self._exec(coin, sgn * sz, self.px[coin])
                out.append(dict(filled=dict(totalSz=str(sz))) if sz else dict(error="could not match"))
        if self.drop == "landed" and a["grouping"] == "normalTpsl": raise TimeoutError()
        return dict(status="ok", response=dict(data=dict(statuses=out)))


class Base(unittest.TestCase):
    def desk(self, live=True, **kw):
        self.f = f = Fake(**kw)
        for x in (patch.object(API, "post", lambda api, u, p=None: f.post(api, u, p)),):
            x.start(); self.addCleanup(x.stop)
        self.clock = [time.time()]
        def sleep(s): self.clock[0] += s
        for x in (patch("time.sleep", sleep), patch("time.time", lambda: self.clock[0])):
            x.start(); self.addCleanup(x.stop)
        info = Info("https://fake", skip_ws=True); m = Market(info)
        self.state = dict(limit=100.0, pnl=0.0, trade=None)
        b = (LiveBroker(info, Exchange(Account.from_key(KEY), "https://fake", account_address=MAIN), MAIN) if live
             else PaperBroker(m, self.state, lambda: None, 1000))
        self.log = tempfile.mktemp(); d = Desk(m, b, self.state, lambda: None, Logger(self.log))
        d.flow.read = lambda c: (0.5, "buyers")
        return d

    def enter(self, d):
        for _ in range(3): d.step(); self.clock[0] += 5     # book needs three looks
        return self.state["trade"]


class Tests(Base):
    def test_entry_and_stop_in_one_request(self):
        t = self.enter(self.desk())
        o = [a for a in self.f.sent if a["type"] == "order"]
        self.assertEqual((len(o), len(o[0]["orders"]), o[0]["grouping"]), (1, 2, "normalTpsl"))
        self.assertTrue(o[0]["orders"][1]["r"]); self.assertTrue(t["seen"])

    def test_partial_fill_gets_new_stop(self):
        self.enter(self.desk(fill=0.5, child=False))
        self.assertEqual(float(self.f.orders[-1]["sz"]), self.f.pos[1])

    def test_unprotected_position_is_closed(self):
        d = self.desk(stops=False); self.enter(d)
        self.assertIsNone(self.f.pos); self.assertIsNone(self.state["trade"])

    def test_timeout_but_order_landed(self):
        self.enter(self.desk(drop="landed")); self.assertTrue(self.f.pos and self.state["trade"]["seen"] and self.f.orders)

    def test_timeout_and_order_lost(self):
        d = self.desk(drop="lost"); self.enter(d); self.clock[0] += 30; d.step()
        self.assertIsNone(self.state["trade"]); self.assertEqual(self.state["pnl"], 0)

    def test_no_fill(self):
        d = self.desk(fill=0, child=False); self.enter(d); self.clock[0] += 30; d.step()
        self.assertIsNone(self.state["trade"])

    def test_one_position_at_a_time(self):
        d = self.desk(); self.f.pos = ("ETH", 1.0, 3000.0); self.enter(d)
        self.assertFalse([a for a in self.f.sent if a["type"] == "order"])

    def test_loser_is_cut_and_counted_live_and_paper(self):
        for live in (True, False):
            d = self.desk(live); t = self.enter(d)
            self.f.px[t["coin"]] = t["stop"] * 0.9999; d.step()
            self.assertIsNone(d.broker.position()); self.assertIsNone(self.state["trade"])
            self.assertLess(self.state["pnl"], 0); self.assertGreaterEqual(self.state["pnl"], -t["risk"] * 1.02)

    def test_winner_hits_target(self):
        d = self.desk(); t = self.enter(d); self.f.px[t["coin"]] *= 1.10; d.step()
        self.assertGreater(self.state["pnl"], 0)

    def test_loss_limit_halts(self):
        d = self.desk(); self.state["pnl"] = -99.5; self.assertIsNone(d.step()); self.assertFalse(self.f.sent)

    def test_read_error_is_not_flat(self):
        d = self.desk(); self.enter(d)
        with patch.object(d.broker.info, "user_state", side_effect=TimeoutError):
            with self.assertRaises(TimeoutError): d.step()
        self.assertTrue(self.state["trade"])

    def test_no_log_no_trade(self):
        d = self.desk(); d.log.path = "/nope/x"
        with self.assertRaises(OSError): self.enter(d)
        self.assertFalse(self.f.sent)

    def test_reason_logged_before_open(self):
        self.enter(self.desk()); ev = [json.loads(x) for x in open(self.log)]
        self.assertEqual([e["event"] for e in ev], ["PLAN", "OPEN"]); self.assertIn("Why: trend", ev[0]["text"])

    def test_sizing_never_exceeds_risk(self):
        for _ in range(20000):
            c = random.choice(S.COINS); px = PX[c] * random.uniform(.2, 3); long = random.random() < .5
            lim = random.uniform(5, 5000); rem = lim * random.random(); eq = random.uniform(lim, lim * 20)
            p, _n = Sizer().size(long, dict(bids=[(px, 1)], asks=[(px, 1)]), px * random.uniform(.0005, .05), DEC[c], eq, lim, rem)
            if p:
                self.assertLessEqual(p["risk"], min(lim * S.RISK_PER_TRADE, rem) + 1e-6)
                self.assertLessEqual(p["size"] * p["limit"], eq * S.LEVERAGE)
                self.assertTrue(p["stop"] < px if long else p["stop"] > px)

    def test_short_side(self):
        d = self.desk(); idea = dict(coin="ETH", long=False, why="x", d=dict(atr=10, decimals=4)); d.enter(idea)
        self.assertLess(self.f.pos[1], 0); self.assertEqual(self.f.orders[0]["side"], "B"); self.assertGreater(self.state["trade"]["stop"], 3000)

    def test_executor_refuses_without_stop(self):
        with self.assertRaises(ValueError): Executor(lambda p: 1 / 0).enter(dict(long=True, limit=10, stop=None))

    def test_wallet_check(self):
        d = self.desk(); i = d.broker.info
        self.assertIsNone(check_wallet(i, MAIN, AGENT)); self.assertIn("MAIN", check_wallet(i, MAIN, MAIN))
        self.f.role = "user"; self.assertTrue(check_wallet(i, MAIN, AGENT))
        self.f.role = "agent"; self.assertTrue(check_wallet(i, "0x" + "cd" * 20, AGENT))

    def test_scanner_cannot_trade(self):
        d = self.desk(); self.assertFalse(hasattr(d.scanner, "broker")); self.assertFalse(hasattr(d.scanner.market._info, "order"))

    def test_flow(self):
        self.desk(); f = Flow(); self.clock[0] += 301; t = now_ms()
        f.on_trades(dict(data=[dict(coin="BTC", side="B" if i % 4 else "A", px=100 + i * .01, sz=1, time=t + i, tid=i) for i in range(40)]))
        self.assertAlmostEqual(f.read("BTC")[0], 0.5, 1)

    def test_ask_limit(self):
        a = iter(["lots", "5000", "50", "yes"]); self.assertEqual(ask_limit(1000, lambda _: next(a)), 50)


if __name__ == "__main__": unittest.main()
