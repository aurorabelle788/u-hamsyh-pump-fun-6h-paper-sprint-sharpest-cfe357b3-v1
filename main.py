#!/usr/bin/env python3
"""Sharpest Sprint bot: probe early breakouts, arm winners, cut the rest.

Protocol agent-fun/replay/v2: hello / batch / done in on stdin, one reply
per batch on stdout. Deterministic: no clock, no randomness, no network;
every decision is a pure function of the batch stream so the grader's two
executions produce byte-identical order logs.

Idea, in one paragraph: most fresh pump.fun coins die quietly and a round
trip on one costs roughly the two curve fees (~2.5%) plus two tx fees.
A tiny minority run several hundred percent, and the run almost always
starts in the first slots after creation, announced by a large amount of
real SOL landing on the curve immediately. So this bot only probes coins
that show that immediate inflow, probes them small, cuts anything that
does not move within a few slots, and once a position is clearly working
("armed", price +22% over entry) it pyramids size on the way up with no
partial take-profit, letting only a wide trailing stop or a 4.5x
take-profit take it out. A slow pace-keeper tops up the
distinct-coin count with minimum-size round trips if the strict entry
filter is passing too few coins to clear the 20-coin guardrail in 6h.
"""

import json
import sys

SOL = 1_000_000_000

# --- entry filter -------------------------------------------------------
ENTRY_MAX_AGE_SLOTS = 2          # breakout must show almost immediately
ENTRY_MIN_REAL_SOL = 12.0        # real SOL on curve within that window
ENTRY_MAX_RUNUP = 3.0            # price vs create price; later = chasing
ENTRY_MAX_CREATOR_BUY_SOL = 2.5  # creator already loaded: skip
PROBE_LAMPORTS = 15_000_000      # 0.015 SOL first buy

# --- position management -------------------------------------------------
ARM_RATIO = 1.22                 # price / entry price that arms a position
UNARMED_MAX_HOLD_SLOTS = 5       # cut quiet probes by the clock
UNARMED_STOP_RATIO = 0.88        # hard stop (net value / cost) pre-arm
STALL_SLOTS = 3                  # no trades at all while unarmed: cut
TRAIL_KEEP = 0.78                # armed exit: price <= peak price * this
TAKE_PROFIT_RATIO = 4.50         # armed exit: bank everything (gap guard)
# Pyramid steps on price ratio (not value/cost, which adds dilute). No
# partial take-profit: banking half early caps exactly the fat tail this
# design exists to catch; the trailing stop is the exit.
ADD_STEPS = ((1.25, 105_000_000), (1.60, 150_000_000), (2.20, 210_000_000))
MAX_INVESTED_LAMPORTS = 540_000_000

# --- guardrail pace-keeper ----------------------------------------------
PACE_COINS_PER_6H = 27           # target distinct coins per 6 hours
PACE_PROBE_LAMPORTS = 11_000_000  # just above the 0.01 SOL round-trip bar
PACE_MIN_REAL_SOL = 2.0
PACE_MAX_AGE_SLOTS = 900
PACE_HOLD_SLOTS = 2

BUY_SLIPPAGE_BPS = 5000
SELL_SLIPPAGE_BPS = 10000
SELL_FEE_KEEP = 0.9875           # 1 - (95 + 30) bps curve fee, approx


class Coin:
    __slots__ = ("mint", "created_slot", "creator", "create_price",
                 "price", "real_sol", "trades", "last_trade_slot",
                 "creator_buy_sol", "creator_sold", "complete",
                 "buy_sol_recent", "sell_sol_recent", "seen_buyers",
                 "trigger_slot", "trigger_price")

    def __init__(self, mint):
        self.mint = mint
        self.created_slot = None
        self.creator = None
        self.create_price = None
        self.price = None        # lamports per token unit (float, ratios only)
        self.real_sol = 0.0
        self.trades = 0
        self.last_trade_slot = None
        self.creator_buy_sol = 0.0
        self.creator_sold = False
        self.complete = False
        self.buy_sol_recent = 0.0
        self.sell_sol_recent = 0.0
        self.seen_buyers = set()
        self.trigger_slot = None   # first slot real reserves crossed the bar
        self.trigger_price = None


class Position:
    __slots__ = ("mint", "decided_slot", "armed", "best_ratio",
                 "adds_done", "invested", "pace_probe",
                 "sell_pending", "buy_pending", "entry_price")

    def __init__(self, mint, slot, invested, pace_probe):
        self.mint = mint
        self.decided_slot = slot
        self.armed = False
        self.best_ratio = 0.0
        self.entry_price = None
        self.adds_done = 0
        self.invested = invested
        self.pace_probe = pace_probe
        self.sell_pending = False
        self.buy_pending = True


class Bot:
    def __init__(self, hello):
        self.caps = hello["caps"]
        fees = hello["fees"]
        self.tx_fee = int(fees["base_fee_lamports"]) + int(fees["priority_fee_lamports"])
        self.cash = int(hello["capital"]["lamports"])
        self.coins = {}          # mint -> Coin, first-seen order
        self.positions = {}      # mint -> Position (ours, incl. pending buys)
        self.holdings = {}       # mint -> (tokens, cost) from account
        self.traded = set()      # mints we have ever bought
        self.pending = {}        # client_id -> (side, mint)
        self.counter = 0
        self.first_block_time = None
        self.last_block_time = None

    # -- helpers ---------------------------------------------------------
    def _id(self):
        self.counter += 1
        return "o%d" % self.counter

    def _coin(self, mint):
        coin = self.coins.get(mint)
        if coin is None:
            coin = Coin(mint)
            self.coins[mint] = coin
        return coin

    @staticmethod
    def _price(virtual_quote, virtual_token):
        vt = int(virtual_token)
        if vt <= 0:
            return None
        return int(virtual_quote) / vt

    def _free_cash(self):
        free = self.cash
        for side, _mint in self.pending.values():
            free -= self.tx_fee
        for pos in self.positions.values():
            if pos.buy_pending:
                free -= pos.invested
        return free

    def _committed(self):
        return len(self.positions)

    def _max_buy(self, coin):
        bps = self.caps["max_order_bps_of_real_reserve"]
        return int(coin.real_sol * SOL) * bps // 10000

    def _buy(self, orders, coin, lamports, slot, pace_probe=False):
        cap = self._max_buy(coin)
        amount = min(lamports, cap)
        if amount < 10_000_000:
            return False
        if self._free_cash() < amount + self.tx_fee:
            return False
        if len(orders) >= self.caps["max_orders_per_batch"]:
            return False
        cid = self._id()
        orders.append({"side": "buy", "client_id": cid, "mint": coin.mint,
                       "quote_lamports": str(amount),
                       "max_slippage_bps": BUY_SLIPPAGE_BPS})
        self.pending[cid] = ("buy", coin.mint)
        pos = self.positions.get(coin.mint)
        if pos is None:
            self.positions[coin.mint] = Position(coin.mint, slot, amount, pace_probe)
        else:
            pos.invested += amount
            pos.buy_pending = True
        self.traded.add(coin.mint)
        return True

    def _sell(self, orders, mint, tokens):
        if tokens <= 0 or len(orders) >= self.caps["max_orders_per_batch"]:
            return False
        cid = self._id()
        orders.append({"side": "sell", "client_id": cid, "mint": mint,
                       "token_amount": str(tokens),
                       "max_slippage_bps": SELL_SLIPPAGE_BPS})
        self.pending[cid] = ("sell", mint)
        pos = self.positions.get(mint)
        if pos is not None:
            pos.sell_pending = True
        return True

    # -- event intake ------------------------------------------------------
    def _ingest(self, batch):
        for fill in batch["fills"]:
            self.pending.pop(fill["client_id"], None)
            pos = self.positions.get(fill["mint"])
            if pos is not None:
                if fill["side"] == "buy":
                    pos.buy_pending = False
                    if fill["status"] != "filled" and fill["mint"] not in self.holdings:
                        # probe never landed; forget it so the slot frees up
                        if pos.adds_done == 0 and not pos.armed:
                            del self.positions[fill["mint"]]
                else:
                    pos.sell_pending = False
        account = batch["account"]
        self.cash = int(account["cash_lamports"])
        self.holdings = {}
        for p in account["positions"]:
            tokens = int(p["token_amount"])
            if tokens > 0:
                self.holdings[p["mint"]] = (tokens, int(p["cost_lamports"]))
        # positions fully sold (no holding, nothing pending) are closed
        for mint in list(self.positions):
            pos = self.positions[mint]
            if mint not in self.holdings and not pos.buy_pending and not pos.sell_pending:
                del self.positions[mint]
        for mark in batch["marks"]:
            coin = self._coin(mark["mint"])
            price = self._price(mark["virtual_quote_reserves"],
                                mark["virtual_token_reserves"])
            if price is not None:
                coin.price = price
            coin.real_sol = int(mark["real_quote_reserves"]) / SOL
        touched = []
        for e in batch["events"]:
            if e.get("block_time") is not None:
                if self.first_block_time is None:
                    self.first_block_time = e["block_time"]
                self.last_block_time = e["block_time"]
            kind = e["event"]
            coin = self._coin(e["mint"])
            if kind == "CreateEvent":
                coin.created_slot = e["slot"]
                coin.creator = e["creator"]
                coin.create_price = self._price(e["virtual_quote_reserves"],
                                                e["virtual_token_reserves"])
                coin.price = coin.create_price
                coin.real_sol = 0.0
            elif kind == "TradeEvent":
                coin.trades += 1
                coin.last_trade_slot = e["slot"]
                price = self._price(e["virtual_quote_reserves"],
                                    e["virtual_token_reserves"])
                if price is not None:
                    coin.price = price
                coin.real_sol = int(e["real_quote_reserves"]) / SOL
                if (coin.trigger_slot is None
                        and coin.real_sol >= ENTRY_MIN_REAL_SOL):
                    coin.trigger_slot = e["slot"]
                    coin.trigger_price = coin.price
                sol = int(e["sol_amount"]) / SOL
                if e["is_buy"]:
                    coin.buy_sol_recent += sol
                    if len(coin.seen_buyers) < 64:
                        coin.seen_buyers.add(e["user"])
                    if (coin.creator is not None and e["user"] == coin.creator
                            and coin.created_slot is not None
                            and e["slot"] - coin.created_slot <= 1):
                        coin.creator_buy_sol += sol
                else:
                    coin.sell_sol_recent += sol
                    if coin.creator is not None and e["user"] == coin.creator:
                        coin.creator_sold = True
                touched.append(coin)
            elif kind == "CompleteEvent":
                coin.complete = True
        return touched

    # -- decisions ---------------------------------------------------------
    def on_batch(self, batch):
        slot = batch["slot"]
        touched = self._ingest(batch)
        orders = []
        self._manage_positions(orders, slot)
        self._enter_breakouts(orders, touched, slot)
        self._pace_keeper(orders, touched, slot)
        for coin in touched:
            coin.buy_sol_recent = 0.0
            coin.sell_sol_recent = 0.0
        return orders

    def _value_ratio(self, mint):
        """Net-of-sell-fee value over cost, or None if not measurable."""
        holding = self.holdings.get(mint)
        coin = self.coins.get(mint)
        if holding is None or coin is None or coin.price is None:
            return None
        tokens, cost = holding
        if cost <= 0:
            return None
        net = tokens * coin.price * SELL_FEE_KEEP - self.tx_fee
        return net / cost

    def _manage_positions(self, orders, slot):
        for mint in list(self.positions):
            pos = self.positions[mint]
            if pos.sell_pending or mint not in self.holdings:
                continue
            coin = self.coins.get(mint)
            if coin is not None and coin.complete:
                continue  # harness flattens completed curves itself
            ratio = self._value_ratio(mint)
            if ratio is None or coin is None or coin.price is None:
                continue
            if pos.entry_price is None:
                pos.entry_price = coin.price
            price_ratio = coin.price / pos.entry_price
            if price_ratio > pos.best_ratio:
                pos.best_ratio = price_ratio
            if not pos.armed and price_ratio >= ARM_RATIO:
                pos.armed = True
            tokens = self.holdings[mint][0]
            age = slot - pos.decided_slot
            if pos.armed:
                if (price_ratio >= TAKE_PROFIT_RATIO
                        or price_ratio <= pos.best_ratio * TRAIL_KEEP):
                    self._sell(orders, mint, tokens)
                    continue
                # pyramid only while flow in this batch is net buying
                if (pos.adds_done < len(ADD_STEPS) and not pos.buy_pending
                        and pos.invested < MAX_INVESTED_LAMPORTS
                        and coin.buy_sol_recent > coin.sell_sol_recent):
                    step_ratio, step_lamports = ADD_STEPS[pos.adds_done]
                    if price_ratio >= step_ratio:
                        if self._buy(orders, coin, step_lamports, slot):
                            pos.adds_done += 1
            else:
                hold_limit = PACE_HOLD_SLOTS if pos.pace_probe else UNARMED_MAX_HOLD_SLOTS
                stalled = (coin is not None and coin.last_trade_slot is not None
                           and slot - coin.last_trade_slot >= STALL_SLOTS)
                creator_left = coin is not None and coin.creator_sold
                if (age >= hold_limit or ratio <= UNARMED_STOP_RATIO
                        or stalled or creator_left):
                    self._sell(orders, mint, tokens)

    def _enter_breakouts(self, orders, touched, slot):
        seen = set()
        for coin in touched:
            if coin.mint in seen or coin.mint in self.traded:
                continue
            seen.add(coin.mint)
            if self._committed() >= self.caps["max_open_positions"]:
                return
            if coin.complete or coin.created_slot is None:
                continue
            # judge the breakout by the triggering trade's slot, not the
            # batch slot: batches can land several slots after the trade
            if coin.trigger_slot is None:
                continue
            if coin.trigger_slot - coin.created_slot > ENTRY_MAX_AGE_SLOTS:
                continue
            if slot - coin.trigger_slot > 10:
                continue  # signal is stale by the time we could act
            if coin.real_sol < ENTRY_MIN_REAL_SOL * 0.7:
                continue  # inflow already left again
            if coin.creator_buy_sol > ENTRY_MAX_CREATOR_BUY_SOL:
                continue
            if coin.create_price and coin.trigger_price:
                if coin.trigger_price / coin.create_price > ENTRY_MAX_RUNUP:
                    continue
            if coin.trigger_price and coin.price:
                if coin.price < coin.trigger_price * 0.75:
                    continue  # already dumping before we can enter
            self._buy(orders, coin, PROBE_LAMPORTS, slot)

    def _pace_keeper(self, orders, touched, slot):
        if self.first_block_time is None or self.last_block_time is None:
            return
        elapsed = self.last_block_time - self.first_block_time
        if elapsed < 600:
            return
        # coins we should have touched by now to clear 20 in any 6h window
        want = PACE_COINS_PER_6H * elapsed / 21600.0
        if len(self.traded) >= want:
            return
        if self._committed() >= self.caps["max_open_positions"]:
            return
        for coin in touched:
            if coin.mint in self.traded or coin.complete:
                continue
            if coin.real_sol < PACE_MIN_REAL_SOL:
                continue
            if coin.created_slot is not None and slot - coin.created_slot > PACE_MAX_AGE_SLOTS:
                continue
            if self._buy(orders, coin, PACE_PROBE_LAMPORTS, slot, pace_probe=True):
                return


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch":
            orders = bot.on_batch(msg) if bot is not None else []
            out.write(json.dumps({"type": "reply", "seq": msg["seq"],
                                  "orders": orders}, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
