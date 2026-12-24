"""One paper-trading check, run by GitHub Actions. Pretend money only: it has no way to use a key.
Settles any open trade minute by minute since the last check, then lets the eight agents watch live."""
import json, os, sys, time
from hyperliquid.info import Info
from hyperliquid.utils import constants
import settings as S
from agents import Logger, now_ms
from exchange import Market, PaperBroker
from run import Desk

ACCOUNT = float(os.environ.get("ACCOUNT", 200))
LIMIT = float(os.environ.get("LOSS_LIMIT", 50))
WATCH = int(os.environ.get("WATCH_SECONDS", 540))
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")


class CloudBroker(PaperBroker):
    why = ""

    def _fill(self, *a, **k):
        done, px = super()._fill(*a, **k)
        self.p["fill"] = px
        return done, px

    def open_with_stop(self, plan):
        pos = super().open_with_stop(plan)
        if pos:
            plan.update(entry=pos["entry"], size=abs(pos["size"]), why=self.why)
        return pos

    def settle(self, px):
        """Close at a price that was reached between checks."""
        pos = self.p["pos"]
        pnl = (px - pos["entry"]) * pos["size"] - abs(pos["size"]) * px * S.TAKER_FEE
        self.p.update(cash=self.p["cash"] + pnl, last=self.p["last"] + pnl, pos=None, fill=px)


class CloudDesk(Desk):
    def __init__(self, *a):
        super().__init__(*a)
        self.seen, self.coin = {}, None
        scan, book, fund, flow = self.scanner.scan, self.book.read, self.funding.read, self.flow.read

        def scan2():
            out = scan()
            for c, d in out.items(): self.seen[c] = dict(price=d["mark"], trend=d["trend"])
            return out

        def note(key, fn, *args):
            score, text = fn(*args)
            self.seen[self.coin][key], self.seen[self.coin][key + "_score"] = text, score
            return score, text

        def book2(coin, b):
            self.coin = coin
            return note("book", book, coin, b)
        self.scanner.scan, self.book.read = scan2, book2
        self.funding.read = lambda rate: note("funding", fund, rate)
        self.flow.read = lambda coin: note("flow", flow, coin)

    def enter(self, idea):
        self.broker.why = idea["why"]
        return super().enter(idea)

    def done(self, plan):
        if plan.get("entry"):
            self.state.setdefault("trades", []).append(dict(
                coin=plan["coin"], long=plan["long"], size=plan["size"], entry=plan["entry"], stop=plan["stop"],
                risk=plan["risk"], opened=plan["opened"], closed=plan.get("closed", now_ms()),
                exit=self.broker.p.get("fill"), pnl=self.broker.p["last"], result=plan.get("exit", "closed"), why=plan["why"]))
        return super().done(plan)

    def catch_up(self, info):
        """Walk the 1-minute prices since the last check. Stop first if one minute hit both."""
        plan, pos = self.state.get("trade"), self.broker.position()
        if not plan or not pos: return
        start = max(plan["opened"], self.state.get("checked", 0))
        side, stop, end = (1 if plan["long"] else -1), plan["stop"], now_ms()
        goal = pos["entry"] + side * S.TARGET_R * plan["risk"] / abs(pos["size"])
        for r in info.candles_snapshot(plan["coin"], "1m", start, end):
            if r["t"] < start: continue             # part of this minute was before we looked
            o, h, l, c = (float(r[k]) for k in "ohlc")
            if l <= stop if side > 0 else h >= stop:
                px, why = (min(stop, o) if side > 0 else max(stop, o)) * (1 - side * S.STOP_SLIP), "stop hit"
            elif h >= goal if side > 0 else l <= goal:
                px, why = goal, f"hit {S.TARGET_R:g}x target"
            elif r["t"] - plan["opened"] > S.MAX_HOLD_MIN * 60_000:
                px, why = c, "held too long"
            else:
                continue
            self.broker.settle(px)
            plan.update(seen=True, exit=why, closed=r["t"]); self.save()
            return self.manage()


def main():
    os.makedirs(OUT, exist_ok=True)
    path = os.path.join(OUT, "state.json")
    state = json.load(open(path)) if os.path.exists(path) else dict(pnl=0.0, started=now_ms())
    state["limit"] = min(LIMIT, ACCOUNT)

    def save():
        with open(path + ".tmp", "w") as f: json.dump(state, f, indent=1)
        os.replace(path + ".tmp", path)

    url = constants.MAINNET_API_URL
    info = Info(url, skip_ws=True, timeout=10)
    market = Market(info)
    broker = CloudBroker(market, state, save, ACCOUNT)
    desk = CloudDesk(market, broker, state, save, Logger(os.path.join(OUT, "journal.jsonl")))
    desk.catch_up(info)

    feed, good, halted, end = None, 0, False, time.time() + WATCH
    def connect():
        nonlocal feed
        if feed:
            try: feed.disconnect_websocket()
            except Exception: pass
        desk.flow.reset()
        feed = Info(url, skip_ws=False, timeout=10)
        for c in S.COINS: feed.subscribe({"type": "trades", "coin": c}, desk.flow.on_trades)
    while time.time() < end:
        wait = S.GUARD_SECONDS
        try:
            if feed is None or desk.flow.stale(): connect()
            wait = desk.step(); good += 1
            if wait is None: halted = True; break
        except Exception as e:
            print(f"problem: {type(e).__name__}: {e}", flush=True)
        time.sleep(wait)
    try:
        for _ in range(3): desk.look(); time.sleep(2)     # fresh readings for the page
    except Exception as e:
        print("could not refresh the readings:", e)
    if feed:
        try: feed.disconnect_websocket()
        except Exception: pass
    if not good: sys.exit("No check worked, so nothing was saved. See the problems above.")

    pos, plan, now = broker.position(), state.get("trade"), now_ms()
    live = 0.0
    if pos:
        mark = desk.seen.get(pos["coin"], {}).get("price", pos["entry"])
        live = (mark - pos["entry"]) * pos["size"]
    state["checked"] = now; save()
    status = dict(updated=now, started=state["started"], account=ACCOUNT, limit=state["limit"], halted=halted,
                  balance=broker.equity() + live, pnl=state["pnl"], left=max(0, desk.remaining()), coins=desk.seen,
                  open=dict(plan, live=live) if pos and plan else None, trades=state.get("trades", [])[-300:])
    with open(os.path.join(OUT, "status.json"), "w") as f: json.dump(status, f, indent=1)
    print("Saved. Balance", round(status["balance"], 2))


if __name__ == "__main__":
    main()
    os._exit(0)      # do not wait for the price feed's threads
