#!/usr/bin/env python3
"""Selective trend-rider for the agent-fun/replay/v2 pump.fun replay.

Where a scalper chases the first green candles, this bot waits.  A coin
must first prove itself: a deep real-SOL reserve (many SOL already
committed by other people), a broad base of distinct buyers over a long
look-back, a price well above where it started, and then -- the actual
trigger -- a modest pullback from its peak while buy flow still
dominates sell flow.  Buying the dip inside an established uptrend
avoids paying the top tick of a one-wallet spike.

Positions are deliberately larger than a scalp (fees of ~125 bps a side
plus a fixed per-tx charge punish small, frequent trades), exits are
patient: a wide take-profit, a trailing stop that only arms after a
real gain, a firm stop-loss, and a long time stop.  A pacing controller
compares completed round trips with elapsed window time and gradually
relaxes the selectivity if the 20-distinct-coin guardrail is at risk,
shrinking order size as it does so.  Buys stop half an hour before the
window ends; everything is sold in the final quarter hour.

Deterministic throughout (sorted iteration, no randomness, no wall
clock) and defensive about malformed input: bad lines are skipped and
every batch still receives exactly one reply echoing its seq.
"""

import json
import sys
from collections import deque

SOL = 1_000_000_000
WINDOW = 6 * 3600                  # seconds in the frozen window
NO_NEW_BUYS_AFTER = WINDOW - 1800
SELL_ALL_AFTER = WINDOW - 900
GOAL_TRIPS = 24                    # guardrail needs 20 distinct coins

# Entry gates at full selectivity (pacing may relax them).
MIN_RESERVE = 12 * SOL             # real SOL already in the curve
PREFERRED_SIZE = int(0.38 * SOL)
SMALLEST_SIZE = int(0.03 * SOL)
RESERVE_BPS = 85                   # under the 100 bps per-order cap
LOOKBACK_SLOTS = 1800              # ~12 minutes of flow history
MIN_BUYERS = 11                    # distinct non-creator buyers
MIN_BUY_SHARE = 0.62               # buy SOL / (buy + sell SOL)
MIN_TREND = 0.35                   # price >= +35% vs first sight
MAX_TREND = 3.0                    # but not already a 4x (exhausted)
PULLBACK_MIN = 0.03                # at least 3% below the peak...
PULLBACK_MAX = 0.18                # ...and no more than 18% below it
MAX_TOP_BUYER = 0.35               # no single wallet dominates flow
MIN_AGE_SLOTS = 300                # let the coin prove itself first
MAX_AGE_SLOTS = 27000              # ~3 hours; older trends are tired
BUY_SLIPPAGE = 350

# Exit gates.
TAKE_PROFIT = 0.45
STOP_LOSS = -0.16
TRAIL_ARM = 0.18                   # arm trailing after +18%
TRAIL_FLOOR = 0.45                 # keep at least 45% of peak gain
TIME_STOP_SLOTS = 9000             # ~1 hour maximum hold
DEAD_FLOW_SLOTS = 1800             # no trades ~12 min: trend is over
SELL_SLIPPAGE = 600


def num(value, fallback=0):
    try:
        if isinstance(value, bool):
            return fallback
        return int(value)
    except (TypeError, ValueError):
        return fallback


class CoinState:
    __slots__ = ("mint", "creator", "born_slot", "seen_slot", "open_price",
                 "price", "peak", "reserve", "reserve_trail", "flow",
                 "finished")

    def __init__(self, mint, slot):
        self.mint = mint
        self.creator = None
        self.born_slot = slot
        self.seen_slot = slot
        self.open_price = None
        self.price = None
        self.peak = None
        self.reserve = 0
        self.reserve_trail = deque()   # (slot, real_reserve) samples
        self.flow = deque()            # (slot, sol, is_buy, user)
        self.finished = False

    def update_price(self, virtual_sol, virtual_tokens):
        if virtual_sol > 0 and virtual_tokens > 0:
            self.price = virtual_sol / virtual_tokens
            if self.open_price is None:
                self.open_price = self.price
            if self.peak is None or self.price > self.peak:
                self.peak = self.price

    def update_reserve(self, slot, reserve):
        self.reserve = reserve
        if not self.reserve_trail or slot - self.reserve_trail[-1][0] >= 150:
            self.reserve_trail.append((slot, reserve))
        while self.reserve_trail and slot - self.reserve_trail[0][0] > 3600:
            self.reserve_trail.popleft()

    def reserve_growing(self):
        """True if the reserve is higher than its oldest recent sample."""
        if len(self.reserve_trail) < 2:
            return True
        return self.reserve >= self.reserve_trail[0][1]


class TrendRider:
    def __init__(self):
        self.coins = {}
        self.cash = 10 * SOL
        self.position_cap = 5
        self.batch_order_cap = 16
        self.reserve_bps_cap = 100
        self.holdings = {}         # mint -> [tokens, cost]
        self.bought_at = {}        # mint -> slot first held
        self.best_ratio = {}       # mint -> best mark/cost
        self.buy_inflight = {}     # mint -> slot sent
        self.sell_inflight = {}    # mint -> slot sent
        self.retry_after = {}      # mint -> slot; a rejected/failed buy
        # (e.g. slippage on a fast dip) must not be resent every batch,
        # or failed-transaction fees quietly eat the edge.
        self.ever_bought = set()
        self.round_trips = set()
        self.counter = 0
        self.start_slot = None
        self.start_time = None
        self.slot = 0
        self.time = None
        self.batches = 0

    # ---- time and pacing -------------------------------------------------
    def elapsed(self):
        if self.start_time is not None and self.time is not None:
            return max(0, self.time - self.start_time)
        if self.start_slot is not None:
            return int((self.slot - self.start_slot) * 0.4)
        return 0

    def pressure(self):
        """How far behind the round-trip schedule we are, 0..1."""
        frac = min(1.0, self.elapsed() / WINDOW)
        # Schedule: all trips done by 85% of the window.
        due = GOAL_TRIPS * min(1.0, frac / 0.85)
        behind = due - len(self.round_trips)
        if behind <= 0:
            return 0.0
        return min(1.0, behind / 7.0)

    # ---- input handling --------------------------------------------------
    def state(self, mint, slot):
        c = self.coins.get(mint)
        if c is None:
            c = CoinState(mint, slot)
            self.coins[mint] = c
        return c

    def handle_hello(self, msg):
        self.cash = num((msg.get("capital") or {}).get("lamports"), self.cash)
        caps = msg.get("caps") or {}
        self.position_cap = max(1, num(caps.get("max_open_positions"), 5))
        self.batch_order_cap = max(0, num(caps.get("max_orders_per_batch"), 16))
        self.reserve_bps_cap = max(0, num(
            caps.get("max_order_bps_of_real_reserve"), 100))

    def handle_event(self, ev):
        if not isinstance(ev, dict):
            return
        mint = ev.get("mint")
        if not isinstance(mint, str) or not mint:
            return
        slot = num(ev.get("slot"), self.slot)
        stamp = num(ev.get("timestamp"), 0)
        if stamp > 0:
            if self.start_time is None:
                self.start_time = stamp
            self.time = stamp if self.time is None else max(self.time, stamp)
        c = self.state(mint, slot)
        c.seen_slot = max(c.seen_slot, slot)
        kind = ev.get("event")
        if kind == "CreateEvent":
            who = ev.get("creator") or ev.get("user")
            if isinstance(who, str):
                c.creator = who
            c.update_price(num(ev.get("virtual_sol_reserves")),
                           num(ev.get("virtual_token_reserves")))
        elif kind == "TradeEvent":
            c.update_price(num(ev.get("virtual_sol_reserves")),
                           num(ev.get("virtual_token_reserves")))
            c.update_reserve(slot, num(ev.get("real_sol_reserves"), c.reserve))
            amount = num(ev.get("sol_amount"))
            user = ev.get("user")
            if amount > 0 and isinstance(user, str):
                c.flow.append((slot, amount, bool(ev.get("is_buy")), user))
                horizon = slot - LOOKBACK_SLOTS - 600
                while c.flow and c.flow[0][0] < horizon:
                    c.flow.popleft()
        elif kind == "CompleteEvent":
            c.finished = True

    def handle_mark(self, mark):
        if not isinstance(mark, dict):
            return
        mint = mark.get("mint")
        if not isinstance(mint, str) or not mint:
            return
        c = self.state(mint, self.slot)
        c.update_price(num(mark.get("virtual_quote_reserves")),
                       num(mark.get("virtual_token_reserves")))
        reserve = num(mark.get("real_quote_reserves"), -1)
        if reserve >= 0:
            c.update_reserve(self.slot, reserve)

    def handle_fill(self, fill):
        if not isinstance(fill, dict):
            return
        mint = fill.get("mint")
        if not isinstance(mint, str):
            return
        if fill.get("side") == "buy":
            self.buy_inflight.pop(mint, None)
            if fill.get("status") == "filled":
                self.ever_bought.add(mint)
            elif fill.get("status") in ("rejected", "failed"):
                self.retry_after[mint] = self.slot + 900
        elif fill.get("side") == "sell":
            self.sell_inflight.pop(mint, None)
            if fill.get("status") == "filled":
                self.round_trips.add(mint)

    def handle_account(self, account):
        if not isinstance(account, dict):
            return
        self.cash = num(account.get("cash_lamports"), self.cash)
        current = {}
        for entry in account.get("positions") or []:
            if not isinstance(entry, dict):
                continue
            mint = entry.get("mint")
            tokens = num(entry.get("token_amount"))
            if isinstance(mint, str) and tokens > 0:
                current[mint] = [tokens, num(entry.get("cost_lamports"))]
        for mint in sorted(current):
            if mint not in self.holdings:
                self.bought_at[mint] = self.slot
                self.best_ratio[mint] = 1.0
                self.ever_bought.add(mint)
        for mint in sorted(self.holdings):
            if mint not in current:
                self.round_trips.add(mint)
                self.bought_at.pop(mint, None)
                self.best_ratio.pop(mint, None)
        self.holdings = current

    # ---- exits -----------------------------------------------------------
    def order_id(self, prefix):
        self.counter += 1
        return "%s-%d" % (prefix, self.counter)

    def ratio(self, mint):
        held = self.holdings.get(mint)
        c = self.coins.get(mint)
        if not held or not c or c.price is None or held[1] <= 0:
            return None
        return held[0] * c.price / held[1]

    def exits(self, sell_all):
        orders = []
        for mint in sorted(self.holdings):
            sent = self.sell_inflight.get(mint)
            if sent is not None and self.slot - sent < 450:
                continue
            tokens = self.holdings[mint][0]
            c = self.coins.get(mint)
            r = self.ratio(mint)
            if r is not None and r > self.best_ratio.get(mint, 1.0):
                self.best_ratio[mint] = r
            best_gain = self.best_ratio.get(mint, 1.0) - 1.0
            held_for = self.slot - self.bought_at.get(mint, self.slot)
            leave = sell_all or (c is not None and c.finished)
            if r is not None:
                gain = r - 1.0
                if gain >= TAKE_PROFIT or gain <= STOP_LOSS:
                    leave = True
                elif best_gain >= TRAIL_ARM and gain < best_gain * TRAIL_FLOOR:
                    leave = True
            if held_for >= TIME_STOP_SLOTS:
                leave = True
            if c is not None and self.slot - c.seen_slot > DEAD_FLOW_SLOTS \
                    and held_for >= 600:
                leave = True
            if leave and tokens > 0:
                orders.append({
                    "side": "sell",
                    "client_id": self.order_id("x"),
                    "mint": mint,
                    "token_amount": str(tokens),
                    "max_slippage_bps": SELL_SLIPPAGE,
                })
                self.sell_inflight[mint] = self.slot
        return orders

    # ---- entries ---------------------------------------------------------
    def flow_summary(self, c):
        cutoff = self.slot - LOOKBACK_SLOTS
        buys = sells = 0
        by_buyer = {}
        for slot, amount, is_buy, user in c.flow:
            if slot < cutoff:
                continue
            if is_buy:
                buys += amount
                if user != c.creator:
                    by_buyer[user] = by_buyer.get(user, 0) + amount
            else:
                sells += amount
        top = max(by_buyer.values()) if by_buyer else 0
        return buys, sells, len(by_buyer), (top / buys if buys else 1.0)

    def candidates(self):
        p = self.pressure()
        min_reserve = int(MIN_RESERVE * (1.0 - 0.72 * p))
        min_buyers = max(4, int(round(MIN_BUYERS - 7 * p)))
        min_share = MIN_BUY_SHARE - 0.14 * p
        min_trend = MIN_TREND * (1.0 - 0.75 * p)
        pullback_min = PULLBACK_MIN * (1.0 - p)   # late: any dip will do
        ranked = []
        for mint in sorted(self.coins):
            c = self.coins[mint]
            if (c.finished or mint in self.holdings
                    or mint in self.buy_inflight or mint in self.ever_bought
                    or self.slot < self.retry_after.get(mint, 0)):
                continue
            if c.price is None or not c.open_price or not c.peak:
                continue
            age = self.slot - c.born_slot
            if age < MIN_AGE_SLOTS or age > MAX_AGE_SLOTS:
                continue
            if self.slot - c.seen_slot > 300:
                continue
            if c.reserve < min_reserve or not c.reserve_growing():
                continue
            trend = c.price / c.open_price - 1.0
            if trend < min_trend or trend > MAX_TREND:
                continue
            pullback = 1.0 - c.price / c.peak
            if pullback < pullback_min or pullback > PULLBACK_MAX + 0.1 * p:
                continue
            buys, sells, buyers, top_share = self.flow_summary(c)
            if buyers < min_buyers or buys <= 0:
                continue
            if top_share > MAX_TOP_BUYER + 0.15 * p:
                continue
            if buys / (buys + sells) < min_share:
                continue
            if buys < 2 * SOL:
                continue
            score = (min(c.reserve / SOL, 60.0) + buyers * 1.5
                     + min(trend, 1.5) * 12.0
                     + (buys / SOL if buys < 10 * SOL else 10.0))
            ranked.append((-score, mint))
        ranked.sort()
        return [mint for _s, mint in ranked]

    def entries(self, room):
        orders = []
        if room <= 0:
            return orders
        p = self.pressure()
        # Behind schedule: trade smaller so more distinct coins fit, and
        # accept a smaller minimum -- under full pressure the reserve
        # gate has already dropped, so the 85 bps cap alone would push
        # every order under the old floor and nothing would ever trade.
        wanted = int(PREFERRED_SIZE * (1.0 - 0.55 * p))
        floor = int(SMALLEST_SIZE * (1.0 - 0.4 * p))
        for mint in self.candidates():
            if len(orders) >= room:
                break
            c = self.coins[mint]
            cap = c.reserve * min(RESERVE_BPS, self.reserve_bps_cap) // 10000
            # Scale up modestly into deeper reserves, where impact is
            # lower and the trend has more committed capital behind it.
            depth_bonus = 1.0 + min(c.reserve / (80 * SOL), 0.35)
            size = min(int(wanted * depth_bonus), cap, self.cash // 4)
            if size < floor:
                continue
            orders.append({
                "side": "buy",
                "client_id": self.order_id("e"),
                "mint": mint,
                "quote_lamports": str(size),
                "max_slippage_bps": BUY_SLIPPAGE,
            })
            self.buy_inflight[mint] = self.slot
            self.cash -= size
        return orders

    def housekeeping(self):
        if self.batches % 200 != 0:
            return
        stale = [m for m in sorted(self.coins)
                 if m not in self.holdings
                 and self.slot - self.coins[m].seen_slot > 30000]
        for mint in stale:
            del self.coins[mint]

    # ---- protocol --------------------------------------------------------
    def handle_batch(self, msg):
        self.batches += 1
        self.slot = num(msg.get("slot"), self.slot)
        if self.start_slot is None:
            self.start_slot = self.slot
        for ev in msg.get("events") or []:
            self.handle_event(ev)
        for mark in msg.get("marks") or []:
            self.handle_mark(mark)
        for fill in msg.get("fills") or []:
            self.handle_fill(fill)
        self.handle_account(msg.get("account"))
        for mint in sorted(self.buy_inflight):
            if self.slot - self.buy_inflight[mint] > 450:
                del self.buy_inflight[mint]

        elapsed = self.elapsed()
        orders = self.exits(elapsed >= SELL_ALL_AFTER)
        if elapsed < NO_NEW_BUYS_AFTER:
            room = self.position_cap - len(self.holdings) \
                - len(self.buy_inflight)
            orders.extend(self.entries(room))
        self.housekeeping()
        if self.batch_order_cap:
            orders = orders[:self.batch_order_cap]
        return orders


def run():
    bot = TrendRider()
    out = sys.stdout
    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        try:
            msg = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(msg, dict):
            continue
        kind = msg.get("type")
        try:
            if kind == "hello":
                bot.handle_hello(msg)
            elif kind == "batch":
                orders = bot.handle_batch(msg)
                out.write(json.dumps(
                    {"type": "reply", "seq": num(msg.get("seq")),
                     "orders": orders}, separators=(",", ":")) + "\n")
                out.flush()
            elif kind == "done":
                break
        except Exception:
            if kind == "batch":
                try:
                    out.write(json.dumps(
                        {"type": "reply", "seq": num(msg.get("seq")),
                         "orders": []}, separators=(",", ":")) + "\n")
                    out.flush()
                except Exception:
                    pass


if __name__ == "__main__":
    run()
