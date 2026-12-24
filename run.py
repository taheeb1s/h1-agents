"""python run.py            paper trading (default)
python run.py --testnet  Hyperliquid's test exchange, play money
python run.py --live     real money
Add --close to close the open position and exit, --new-limit to set a new loss limit."""
import argparse, json, os, sys, time
from hyperliquid.info import Info
from hyperliquid.utils import constants
import settings as S
from agents import Scanner, Funding, Book, Flow, Sizer, Executor, StopGuard, Logger, now_ms
from exchange import Market, PaperBroker, LiveBroker, check_wallet

HERE = os.path.dirname(os.path.abspath(__file__))


class Desk:
    """Passes notes between the agents and enforces one position at a time."""
    def __init__(self, market, broker, state, save, log):
        self.market, self.broker, self.state, self.save, self.log = market, broker, state, save, log
        self.scanner, self.funding, self.book, self.flow = Scanner(market), Funding(), Book(), Flow()
        self.sizer, self.guard = Sizer(), StopGuard(broker, market)
        self.executor = Executor(broker.open_with_stop)

    def remaining(self):
        return min(self.state["limit"], self.state["limit"] + self.state["pnl"])

    def step(self):
        """One pass. Returns seconds to wait, or None once the loss limit is used up."""
        if self.state.get("trade"):
            return self.manage()
        if self.remaining() < self.state["limit"] * S.RISK_PER_TRADE * 0.1:
            self.log.write("HALT", f"loss limit of ${self.state['limit']:.2f} reached. No more trades.")
            return None
        if time.time() < self.state.get("cooldown", 0):
            return S.SCAN_SECONDS
        idea = self.look()
        if idea: self.enter(idea)
        return S.GUARD_SECONDS if self.state.get("trade") else S.SCAN_SECONDS

    def look(self):
        best = None
        for coin, d in self.scanner.scan().items():
            book = self.market.book(coin)
            bs, bt = self.book.read(coin, book)
            fs, ft = self.funding.read(d["funding"])
            ws, wt = self.flow.read(coin)
            side = 1 if d["trend"] > 0 else -1
            ok = (d["trend"] * side >= S.TREND_MIN and bs * side >= S.BOOK_MIN
                  and ws * side >= S.FLOW_MIN and fs * side >= S.FUNDING_VETO)
            why = f"trend {d['trend']:+.2f}; funding: {ft}; book: {bt}; flow: {wt}"
            print(f"  {coin:<5}{d['mark']:>10g}  {why}")
            score = side * (d["trend"] + bs + ws + 0.5 * fs)
            if ok and (best is None or score > best["score"]):
                best = dict(coin=coin, long=side > 0, score=score, why=why, d=d)
        return best

    def enter(self, idea):
        busy = self.broker.busy()
        if busy:
            return self.log.write("SKIP", busy)
        book = self.market.book(idea["coin"])       # fresh prices for sizing
        plan, note = self.sizer.size(idea["long"], book, idea["d"]["atr"], idea["d"]["decimals"],
                                     self.broker.equity(), self.state["limit"], self.remaining())
        name = f"{'LONG' if idea['long'] else 'SHORT'} {idea['coin']}"
        if not plan:
            return self.log.write("SKIP", f"{name}: {note}")
        plan.update(coin=idea["coin"], long=idea["long"], opened=now_ms())
        self.log.write("PLAN", f"{name} {plan['size']:g}, stop {plan['stop']:g}, planned loss ${plan['risk']:.2f}. "
                               f"Why: {idea['why']}", plan=plan)
        self.state["trade"] = plan; self.save()     # saved first, so a crash cannot orphan it
        try:
            pos = self.executor.enter(plan)
        except Exception as e:
            self.log.write("ERROR", f"entry: {e}"); pos = None
        if pos:
            self.log.write("OPEN", f"{name} {abs(pos['size']):g} at {pos['entry']:g}, stop {plan['stop']:g}")
            self.manage()

    def manage(self):
        plan = self.state["trade"]
        pos = self.broker.position()
        if pos is None:
            time.sleep(self.broker.grace / 2)       # one empty read is not proof
            pos = self.broker.position()
        if pos and pos["coin"] != plan["coin"]:
            raise RuntimeError(f"unexpected {pos['coin']} position; close it yourself")
        if pos:
            plan["seen"] = True; self.save()
            why = self.guard.watch(pos, plan)
            if why is None: return S.GUARD_SECONDS
            plan["exit"] = why
        elif not plan.get("seen"):
            if now_ms() - plan["opened"] < 20_000: return S.GUARD_SECONDS
            self.log.write("MISS", "entry did not fill, no position taken")
            return self.done(plan)
        pnl = self.broker.result(plan)
        self.state["pnl"] += pnl
        self.log.write("CLOSE", f"{plan['coin']} {pnl:+.2f} USD. Reason: {plan.get('exit', 'stop or manual close')}. "
                                f"Loss limit left: ${max(0, self.remaining()):.2f}", pnl=pnl)
        self.state["cooldown"] = time.time() + S.COOLDOWN_MIN * 60
        return self.done(plan)

    def done(self, plan):
        self.state["trade"] = None; self.save()
        self.broker.clean(plan["coin"])
        return S.SCAN_SECONDS


def ask_limit(equity, ask=input):
    print(f"\nAccount value: ${equity:,.2f}")
    while True:
        raw = ask("How much are you OK losing in total before the bot stops for good? $").strip().lstrip("$").replace(",", "")
        try: x = float(raw)
        except ValueError: print("Type a number, like 50."); continue
        if not 0 < x <= equity: print("It has to be more than 0 and no more than the account value."); continue
        print(f"The bot stops after about ${x:,.2f} in losses, risking about ${x * S.RISK_PER_TRADE:,.2f} per trade.")
        print("A stop can fill worse than planned in a fast market, so the real loss can be higher.")
        if ask("Is that right? (yes/no) ").strip().lower() in ("y", "yes"): return x


def load_env():
    path = os.path.join(HERE, ".env")
    if os.path.exists(path):
        if os.name == "posix": os.chmod(path, 0o600)
        for line in open(path):
            if "=" in line and not line.startswith("#"):
                k, v = line.strip().split("=", 1); os.environ.setdefault(k.strip(), v.strip())
    acct, key = os.environ.get("HL_ACCOUNT", ""), os.environ.get("HL_API_KEY", "")
    if len(acct) != 42 or len(key) not in (64, 66): sys.exit("Fill in HL_ACCOUNT and HL_API_KEY in .env first (see README).")
    return acct, key


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--live", action="store_true"); g.add_argument("--testnet", action="store_true")
    ap.add_argument("--close", action="store_true"); ap.add_argument("--new-limit", action="store_true")
    ap.add_argument("--paper-balance", type=float, default=1000)
    a = ap.parse_args()
    mode = "live" if a.live else "testnet" if a.testnet else "paper"
    url = constants.TESTNET_API_URL if a.testnet else constants.MAINNET_API_URL
    path = os.path.join(HERE, f"state_{mode}.json")
    state = json.load(open(path)) if os.path.exists(path) else {}

    def save():
        with open(path + ".tmp", "w") as f: json.dump(state, f, indent=1)
        os.replace(path + ".tmp", path)

    info = Info(url, skip_ws=True, timeout=10)
    market = Market(info)
    if mode == "paper":
        broker = PaperBroker(market, state, save, a.paper_balance)
    else:
        from eth_account import Account
        from hyperliquid.exchange import Exchange
        account, key = load_env()
        wallet = Account.from_key(key)
        bad = check_wallet(info, account, wallet.address)
        if bad: sys.exit("Stopped: " + bad)
        for w in info.extra_agents(account) or []:
            if w["address"].lower() == wallet.address.lower():
                days = (w["validUntil"] - now_ms()) / 86_400_000
                print(f"API wallet '{w['name']}' OK, trade-only, expires in {days:.0f} days.")
                if days < 3 and not a.close: sys.exit("Stopped: renew the API wallet before trading.")
        broker = LiveBroker(info, Exchange(wallet, url, account_address=account, timeout=10), account)
    log = Logger(os.path.join(HERE, f"journal_{mode}.jsonl"))
    desk = Desk(market, broker, state, save, log)

    if a.close:
        if not state.get("trade"): sys.exit("The bot has no open position.")
        pos = broker.position()
        if pos and pos["coin"] == state["trade"]["coin"]:
            broker.close(pos["coin"]); state["trade"].update(seen=True, exit="you asked to close"); save()
        desk.manage(); return

    if not state.get("trade"):
        if mode != "paper":
            print("Hyperliquid's terms exclude anyone living or located in the US or Ontario, and sanctioned places.")
            if input("Does that apply to you? (yes/no) ").strip().lower() not in ("n", "no"):
                sys.exit("Stopped. Paper mode still works: python run.py")
            busy = broker.busy()
            if busy: sys.exit(f"Stopped: {busy}. Use an account with nothing else on it.")
        if a.new_limit or "limit" not in state:
            state.update(limit=ask_limit(broker.equity()), pnl=0.0); save()
        if a.live and input("Type TRADE LIVE to use real money: ").strip() != "TRADE LIVE": sys.exit("Stopped.")
    print(f"\nMode: {mode}. Loss limit left: ${max(0, desk.remaining()):.2f}. Ctrl+C stops the bot.")

    feed = None
    def connect():
        nonlocal feed
        if feed:
            try: feed.disconnect_websocket()
            except Exception: pass
        feed = None
        desk.flow.reset()
        feed = Info(url, skip_ws=False, timeout=10)
        for c in S.COINS: feed.subscribe({"type": "trades", "coin": c}, desk.flow.on_trades)
    try:
        while True:
            wait = S.GUARD_SECONDS
            try:
                if not state.get("trade") and (feed is None or desk.flow.stale()): connect()
                wait = desk.step()
                if wait is None: break
            except Exception as e:
                log.write("ERROR", f"{type(e).__name__}: {e}")
            time.sleep(wait)
    except KeyboardInterrupt:
        if state.get("trade"):
            print("\nStopped with a position OPEN. " + ("Paper stops only work while the bot runs." if mode == "paper"
                  else "Its stop stays on Hyperliquid, but the profit target and time limit no longer run."))
            print("Close it with: python run.py" + ("" if mode == "paper" else f" --{mode}") + " --close")
    finally:
        if feed:
            try: feed.disconnect_websocket()
            except Exception: pass


if __name__ == "__main__":
    main()
