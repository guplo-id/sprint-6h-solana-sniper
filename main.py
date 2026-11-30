"""Launch-sniper paper-trading bot for the make.fun pump.fun replay
(agent-fun/replay/v2).

Reads hello / batch / done messages as newline-delimited JSON on stdin and
writes exactly one reply per batch on stdout. Python 3 standard library only.

Strategy: snipe a bonding curve in its first few slots after creation, but
only when the launch already looks like a real one — at least two trades have
printed, at most two distinct non-creator buyers are in so far, the creator's
own buy in the create slot is small (<= 0.5 SOL), the creator has not sold,
and the price has already run up at least 15% from the create price (real
demand, not a dead launch). One flat 0.08 SOL buy per coin, no adds. Exit
fast: take profit at +10% of cost, stop loss at -8%, out after 10 slots at
the latest, and out at once if the creator sells. A round trip costs roughly
2.5% in curve fees plus two transaction fees, so the fast +10%/-8% exits are
what keep the bot alive: winners are banked before the launch fades and
losers are cut before a dump can run through them.

Guardrails: at most 5 open positions (the harness cap), at most ~0.4 SOL of
cost exposed at once (5 x 0.08 SOL), so even a total loss on every open
position stays far under the 50% max-drawdown guardrail. No probe trades:
the sniper entries alone clear the >= 20 distinct coins bar on the dev
window, and probes were measured to cost ~0.047 SOL there.

Deterministic by construction: no clock, no randomness, no environment, no
network, no file reads. All iteration is over insertion-ordered dicts and
lists fed by the batch stream, so two executions produce byte-identical
action logs.
"""

import json
import sys

PROTOCOL = "agent-fun/replay/v2"
LAMPORTS = 1_000_000_000
BPS = 10_000
CURVE_FEE = 0.0125  # protocol 95 bps + creator 30 bps fallback, per trade

# --- strategy constants (SOL units unless noted) ---
MIN_AGE = 0            # youngest age (slots since create) at which a buy may be decided
MAX_AGE = 3            # oldest age at which a first buy may still be decided
STAKE_SOL = 0.08       # SOL to buy per coin (flat, no adds)
MIN_BUY_SOL = 0.005    # smallest single buy worth paying the tx fee for
MIN_REAL_SOL = 0.3     # real SOL reserve window at decision time
MAX_REAL_SOL = 30.0
MAX_DEV_BUY = 0.5      # creator's own buys in the create slot, at most this (SOL)
MIN_TRADES = 2         # trades seen before entry, at least this
MAX_BUYERS = 2         # distinct non-creator buyers seen, at most this (a launch
                       # bundled by many wallets is a dump in waiting)
MAX_SELL_RATIO = 1.0   # lamports sold by others / lamports bought, at most this
MAX_BIG_SELL = 1.0     # largest single non-creator sell, as a share of real SOL before it
MIN_RUNUP = 0.15       # price now over the create price, as a fraction, at least this
MAX_RUNUP = 100.0      # ...and at most this
FLOW_WINDOW = 10       # recent-flow window (slots)
MIN_FLOW_SOL = -1000000000.0  # recent net flow, at least this (effectively off)
MIN_RECENT_BUYERS = 0  # distinct recent non-creator buyers, at least this
SKIP_DEV_SOLD = True   # creator sold before entry: skip the coin for good
BUY_SLIP_BPS = 10000
SELL_SLIP_BPS = 10000
TAKE_PROFIT = 0.1      # exit when close value reaches cost * (1 + TAKE_PROFIT)
STOP_LOSS = 0.08       # exit when close value falls to cost * (1 - STOP_LOSS)
MAX_HOLD = 10          # exit after holding this many slots
EXIT_ON_DEV_SELL = True
MAX_PROBES = 0         # guardrail probe trades: 0 = disabled (sniper entries suffice)


class CurveState:
    """Latest reserves seen for one mint."""

    __slots__ = ("mint", "created_slot", "vq", "vt", "rq", "rt", "slot", "complete")

    def __init__(self, mint, created_slot, slot):
        self.mint = mint
        self.created_slot = created_slot
        self.vq = 0
        self.vt = 0
        self.rq = 0
        self.rt = 0
        self.slot = slot
        self.complete = False


class Launch:
    """Everything the sniper tracks about one curve from its CreateEvent."""

    __slots__ = ("mint", "create_slot", "creator", "vq0", "vt0", "dev_buy",
                 "trades", "buyers", "bought", "sold_by_others", "big_sell",
                 "dev_sold", "recent", "done", "complete")

    def __init__(self, mint, create_slot, creator, vq0, vt0):
        self.mint = mint
        self.create_slot = create_slot
        self.creator = creator
        self.vq0 = vq0
        self.vt0 = vt0
        self.dev_buy = 0.0
        self.trades = 0
        self.buyers = {}        # non-creator buyer -> True, insertion order
        self.bought = 0.0
        self.sold_by_others = 0.0
        self.big_sell = 0.0     # largest single non-creator sell, share of rq before it
        self.dev_sold = False
        self.recent = []        # (slot, is_buy, sol, user) of recent trades
        self.done = False
        self.complete = False


class OpenTrade:
    """One sniper position being managed (or an order for one in flight)."""

    __slots__ = ("opened", "filled", "exiting", "dev_sold_at_open")

    def __init__(self, opened, dev_sold_at_open):
        self.opened = opened
        self.filled = False
        self.exiting = False
        self.dev_sold_at_open = dev_sold_at_open


class SniperBot:
    def __init__(self, hello):
        self.caps = hello["caps"]
        self.fees = hello["fees"]
        self.cash = int(hello["capital"]["lamports"])
        self.positions = {}     # mint -> (token_amount, cost_lamports)
        self.curves = {}        # mint -> CurveState
        self.launches = {}      # mint -> Launch
        self.open = {}          # mint -> OpenTrade
        self.pending = {}       # client_id -> order dict
        self.next_id = 1
        self.seq = -1
        self.slot = -1

    def tx_fee(self):
        return int(self.fees["base_fee_lamports"]) + int(self.fees["priority_fee_lamports"])

    def fresh_id(self):
        cid = "o%d" % self.next_id
        self.next_id += 1
        return cid

    def max_buy_lamports(self, mint):
        curve = self.curves.get(mint)
        if curve is None or curve.complete:
            return 0
        return curve.rq * self.caps["max_order_bps_of_real_reserve"] // BPS

    def free_cash(self):
        tx = self.tx_fee()
        free = self.cash
        for order in self.pending.values():
            free -= tx
            if order["side"] == "buy":
                free -= int(order["quote_lamports"])
        return free

    def committed_positions(self):
        mints = dict(self.positions)
        for order in self.pending.values():
            if order["side"] == "buy":
                mints[order["mint"]] = True
        return len(mints)

    def close_value_sol(self, mint):
        """What the whole position would net if sold now, in SOL."""
        pos = self.positions.get(mint)
        curve = self.curves.get(mint)
        if pos is None or curve is None:
            return 0.0
        tokens, _cost = pos
        if curve.vt + tokens <= 0:
            return 0.0
        gross = tokens * curve.vq / (curve.vt + tokens) / LAMPORTS
        return gross * (1.0 - CURVE_FEE) - self.tx_fee() / LAMPORTS

    def recent_flow(self, launch, now):
        """Net SOL flow and distinct non-creator buyers over FLOW_WINDOW slots."""
        drop = 0
        while drop < len(launch.recent) and launch.recent[drop][0] <= now - FLOW_WINDOW:
            drop += 1
        if drop:
            del launch.recent[:drop]
        net = 0.0
        buyers = {}
        for _slot, is_buy, sol, user in launch.recent:
            if is_buy:
                net += sol
                if user != launch.creator:
                    buyers[user] = True
            else:
                net -= sol
        return net, len(buyers)

    def runup(self, launch, curve):
        """Price now over the create price, as a fraction (0 if unknown)."""
        if launch.vt0 > 0 and launch.vq0 > 0 and curve.vt > 0:
            return (curve.vq * launch.vt0) / (curve.vt * launch.vq0) - 1.0
        return 0.0

    def apply_batch(self, batch):
        self.seq = batch["seq"]
        self.slot = batch["slot"]
        for fill in batch["fills"]:
            self.pending.pop(fill["client_id"], None)
        self.cash = int(batch["account"]["cash_lamports"])
        self.positions = {}
        for pos in batch["account"]["positions"]:
            tokens = int(pos["token_amount"])
            if tokens > 0:
                self.positions[pos["mint"]] = (tokens, int(pos["cost_lamports"]))
        for mark in batch["marks"]:
            curve = self.curves.get(mark["mint"])
            if curve is not None and mark["slot"] < curve.slot:
                continue
            if curve is None:
                curve = CurveState(mark["mint"], None, mark["slot"])
                self.curves[mark["mint"]] = curve
            curve.vq = int(mark["virtual_quote_reserves"])
            curve.vt = int(mark["virtual_token_reserves"])
            curve.rq = int(mark["real_quote_reserves"])
            curve.rt = int(mark["real_token_reserves"])
            curve.slot = mark["slot"]
        touched = []  # mints created or traded this batch, in event order
        seen = {}
        for event in batch["events"]:
            mint = event["mint"]
            if mint not in seen:
                seen[mint] = True
                touched.append(mint)
            kind = event["event"]
            if kind == "CreateEvent":
                curve = self.curves.get(mint)
                if curve is None:
                    curve = CurveState(mint, event["slot"], event["slot"])
                    self.curves[mint] = curve
                curve.created_slot = event["slot"]
                curve.vq = int(event["virtual_quote_reserves"])
                curve.vt = int(event["virtual_token_reserves"])
                curve.rt = int(event["real_token_reserves"])
                curve.rq = 0
                curve.slot = event["slot"]
                self.launches[mint] = Launch(mint, event["slot"], event["creator"],
                                             int(event["virtual_quote_reserves"]),
                                             int(event["virtual_token_reserves"]))
            elif kind == "TradeEvent":
                curve = self.curves.get(mint)
                if curve is None:
                    curve = CurveState(mint, None, event["slot"])
                    self.curves[mint] = curve
                curve.vq = int(event["virtual_quote_reserves"])
                curve.vt = int(event["virtual_token_reserves"])
                curve.rq = int(event["real_quote_reserves"])
                curve.rt = int(event["real_token_reserves"])
                curve.slot = event["slot"]
                launch = self.launches.get(mint)
                if launch is not None:
                    sol = int(event["sol_amount"]) / LAMPORTS
                    launch.trades += 1
                    launch.recent.append((event["slot"], bool(event["is_buy"]),
                                          sol, event["user"]))
                    is_dev = event["user"] == launch.creator
                    if event["is_buy"]:
                        launch.bought += sol
                        if is_dev and event["slot"] == launch.create_slot:
                            launch.dev_buy += sol
                        elif not is_dev:
                            launch.buyers[event["user"]] = True
                    elif is_dev:
                        launch.dev_sold = True
                    else:
                        launch.sold_by_others += sol
                        rq_before = curve.rq / LAMPORTS + sol
                        if rq_before > 0:
                            share = sol / rq_before
                            if share > launch.big_sell:
                                launch.big_sell = share
            else:  # CompleteEvent
                curve = self.curves.get(mint)
                if curve is None:
                    curve = CurveState(mint, None, event["slot"])
                    self.curves[mint] = curve
                curve.complete = True
                launch = self.launches.get(mint)
                if launch is not None:
                    launch.complete = True
                    launch.done = True
        return touched

    def on_batch(self, batch):
        now = batch["slot"]
        touched = self.apply_batch(batch)
        orders = []
        cap = self.caps["max_orders_per_batch"]
        tx = self.tx_fee()
        pending_mints = {}
        pending_sell = {}
        for order in self.pending.values():
            pending_mints[order["mint"]] = pending_mints.get(order["mint"], 0) + 1
            if order["side"] == "sell":
                pending_sell[order["mint"]] = True

        # --- exits first: take profit, stop loss, max hold, creator sell ---
        for mint in list(self.open.keys()):
            trade = self.open[mint]
            pos = self.positions.get(mint)
            curve = self.curves.get(mint)
            if pos is None:
                if mint not in pending_mints:
                    self.open.pop(mint, None)
                    launch = self.launches.get(mint)
                    if launch is not None and trade.filled:
                        launch.done = True
                continue
            trade.filled = True
            if curve is None or curve.complete:
                continue
            tokens, cost_lam = pos
            cost = cost_lam / LAMPORTS
            value = self.close_value_sol(mint)
            exit_now = trade.exiting
            if not exit_now and value >= cost * (1.0 + TAKE_PROFIT):
                exit_now = True
            if not exit_now and value <= cost * (1.0 - STOP_LOSS):
                exit_now = True
            if not exit_now and now - trade.opened >= MAX_HOLD:
                exit_now = True
            if not exit_now and EXIT_ON_DEV_SELL:
                launch = self.launches.get(mint)
                if launch is not None and launch.dev_sold and not trade.dev_sold_at_open:
                    exit_now = True
            if not exit_now:
                continue
            trade.exiting = True
            if mint in pending_sell:
                continue
            if len(orders) >= cap:
                break
            orders.append({"side": "sell", "mint": mint, "token_amount": tokens,
                           "max_slippage_bps": SELL_SLIP_BPS})
            launch = self.launches.get(mint)
            if launch is not None:
                launch.done = True

        # --- entries: fresh launches that pass the rug filter ---
        free = self.free_cash()
        slots_left = self.caps["max_open_positions"] - self.committed_positions()
        for mint in touched:
            if len(orders) >= cap:
                break
            launch = self.launches.get(mint)
            if launch is None or launch.done or launch.complete:
                continue
            age = now - launch.create_slot
            if age < MIN_AGE:
                continue
            if age > MAX_AGE:
                launch.done = True
                continue
            if mint in self.open or mint in pending_mints:
                continue
            if mint in self.positions:
                continue
            if slots_left <= 0:
                continue
            curve = self.curves.get(mint)
            if curve is None or curve.complete:
                continue
            rq_sol = curve.rq / LAMPORTS
            if rq_sol < MIN_REAL_SOL or rq_sol > MAX_REAL_SOL:
                continue
            if launch.dev_buy < 0.0 or launch.dev_buy > MAX_DEV_BUY:
                continue
            if launch.trades < MIN_TRADES:
                continue
            if len(launch.buyers) > MAX_BUYERS:
                launch.done = True
                continue
            if launch.dev_sold and SKIP_DEV_SOLD:
                launch.done = True
                continue
            if launch.bought > 0 and launch.sold_by_others > launch.bought * MAX_SELL_RATIO:
                continue
            if launch.big_sell > MAX_BIG_SELL:
                continue
            rise = self.runup(launch, curve)
            if rise < MIN_RUNUP or rise > MAX_RUNUP:
                continue
            net, recent_buyers = self.recent_flow(launch, now)
            if net < MIN_FLOW_SOL or recent_buyers < MIN_RECENT_BUYERS:
                continue
            cap_lam = self.max_buy_lamports(mint)
            amount_lam = min(cap_lam, int(STAKE_SOL * LAMPORTS))
            if amount_lam > free - tx:
                amount_lam = free - tx
            if amount_lam < int(MIN_BUY_SOL * LAMPORTS):
                continue
            orders.append({"side": "buy", "mint": mint, "quote_lamports": amount_lam,
                           "max_slippage_bps": BUY_SLIP_BPS})
            free -= amount_lam + tx
            self.open[mint] = OpenTrade(now, launch.dev_sold)
            slots_left -= 1

        return orders


# Backwards-compatible alias: the offline driver loads the class named Bot.
Bot = SniperBot


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        if not line.strip():
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            if msg.get("protocol") != PROTOCOL:
                raise ValueError("unexpected protocol: %r" % (msg.get("protocol"),))
            bot = SniperBot(msg)
        elif kind == "batch":
            if bot is None:
                raise ValueError("batch before hello")
            orders = bot.on_batch(msg)
            for order in orders:
                order["client_id"] = bot.fresh_id()
                bot.pending[order["client_id"]] = order
                if "quote_lamports" in order:
                    order["quote_lamports"] = str(order["quote_lamports"])
                if "token_amount" in order:
                    order["token_amount"] = str(order["token_amount"])
            reply = json.dumps({"type": "reply", "seq": msg["seq"], "orders": orders},
                               separators=(",", ":"), ensure_ascii=False)
            out.write(reply + "\n")
            out.flush()
        elif kind == "done":
            return
        else:
            raise ValueError("unknown message type: %r" % (kind,))
    if bot is None:
        raise ValueError("input ended before hello")


if __name__ == "__main__":
    main()
